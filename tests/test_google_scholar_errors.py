"""Offline source-error regressions for Google Scholar issue #74."""

import asyncio
import hashlib
import json
import logging
import traceback
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qsl, urlsplit

import pytest
import requests

from paper_search_mcp import cli, server
from paper_search_mcp.academic_platforms import google_scholar
from paper_search_mcp.academic_platforms.google_scholar import (
    GoogleScholarSearchError,
    GoogleScholarSearcher,
)
from paper_search_mcp.search_cache import search_key


RESULT_HTML = """
<html><body><div class="gs_ri">
  <h3 class="gs_rt"><a href="https://example.test/paper">Test Paper</a></h3>
  <div class="gs_a">Ada Lovelace - Journal, 2024</div>
  <div class="gs_rs">Abstract</div>
</div></body></html>
"""
EMPTY_HTML = "<html><body>Your search did not match any articles.</body></html>"
CONSENT_HTML = "<html><body>Before you continue to Google Scholar</body></html>"


def response(status=200, text=EMPTY_HTML, headers=None):
    return SimpleNamespace(status_code=status, text=text, headers=headers or {})


@pytest.fixture
def searcher(monkeypatch):
    # Advance a simulated clock: all pacing/backoff/deadline tests stay offline
    # and do not rely on wall-clock sleeps or patch another thread's clock.
    clock = SimpleNamespace(now=0.0, sleeps=[])

    def sleep(delay):
        clock.sleeps.append(delay)
        clock.now += delay

    monkeypatch.setattr(
        google_scholar, "time",
        SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep),
    )
    monkeypatch.setattr(google_scholar.random, "uniform", lambda low, high: low)
    searcher = GoogleScholarSearcher()
    searcher.session.get = Mock(return_value=response())
    searcher.test_clock = clock
    return searcher


@pytest.mark.parametrize("status", [403, 429, 503])
def test_retry_exhaustion_raises_source_error(searcher, status):
    searcher.session.get.return_value = response(status)

    with pytest.raises(GoogleScholarSearchError, match=f"HTTP {status}"):
        searcher.search("test")

    assert searcher.session.get.call_count == searcher.max_retries
    # Pacing before each attempt; backoff only when another retry remains.
    assert searcher.test_clock.sleeps == [1.0, 2.0, 1.0, 4.0, 1.0]


@pytest.mark.parametrize("status", [400, 404, 500, 502])
def test_nonretryable_http_error_fails_without_extra_requests(searcher, status):
    searcher.session.get.return_value = response(status)

    with pytest.raises(GoogleScholarSearchError, match=f"HTTP {status}"):
        searcher.search("test")

    assert searcher.session.get.call_count == 1


@pytest.mark.parametrize("text,expected", [(EMPTY_HTML, []), (RESULT_HTML, ["Test Paper"])])
def test_retry_can_recover_to_genuine_empty_or_nonempty_results(searcher, text, expected):
    searcher.session.get.side_effect = [response(429), response(text=text)]

    papers = searcher.search("test", max_results=1)

    assert [paper.title for paper in papers] == expected
    assert searcher.session.get.call_count == 2


def test_genuine_empty_result_is_still_successful(searcher):
    assert searcher.search("no such paper") == []
    assert searcher.session.get.call_count == 1


@pytest.mark.parametrize("text", [
    '<form id="gs_captcha_f"></form>',
    '<form><input name="captcha"></form>',
    "Please show you're not a robot",
    "Unusual traffic from your computer network",
])
def test_captcha_is_reported_without_retry_or_solving(searcher, text):
    searcher.session.get.return_value = response(text=text)

    with pytest.raises(GoogleScholarSearchError, match="bot-detection/captcha"):
        searcher.search("test")

    assert searcher.session.get.call_count == 1


def test_persistent_consent_is_reported_after_one_retry(searcher):
    searcher.session.get.return_value = response(text=CONSENT_HTML)

    with pytest.raises(GoogleScholarSearchError, match="consent page after retry"):
        searcher.search("test")

    assert searcher.session.get.call_count == 2


def test_consent_retry_can_recover(searcher):
    searcher.session.get.side_effect = [response(text=CONSENT_HTML), response(text=RESULT_HTML)]
    assert [p.title for p in searcher.search("test", max_results=1)] == ["Test Paper"]
    assert searcher.session.get.call_count == 2


@pytest.mark.parametrize("error", [requests.Timeout, requests.ConnectionError, requests.exceptions.ProxyError])
def test_network_failure_is_observable_without_exposing_request_details(searcher, error):
    searcher.session.get.side_effect = error("https://user:secret@proxy.example")

    with pytest.raises(GoogleScholarSearchError, match="request failed") as caught:
        searcher.search("test")

    assert "secret" not in str(caught.value)
    assert searcher.session.get.call_count == 1


def test_network_failure_after_429_is_not_false_empty_success(searcher):
    searcher.session.get.side_effect = [response(429), requests.ConnectionError("offline")]

    with pytest.raises(GoogleScholarSearchError, match="request failed"):
        searcher.search("test")

    assert searcher.session.get.call_count == 2


def test_deadline_during_rate_limit_backoff_preserves_source_error(searcher):
    searcher.session.get.return_value = response(429)

    with pytest.raises(GoogleScholarSearchError, match="HTTP 429"):
        searcher.search("test", timeout_seconds=2.0)

    assert searcher.session.get.call_count == 1
    assert searcher.test_clock.now == 2.0
    assert searcher.session.get.call_args.kwargs["timeout"] == 1.0


def test_failure_on_later_page_is_not_returned_as_complete_search(searcher):
    searcher.session.get.side_effect = [response(text=RESULT_HTML), response(text="<input name='captcha'>")]

    with pytest.raises(GoogleScholarSearchError, match="captcha"):
        searcher.search("test", max_results=2)

    assert searcher.session.get.call_count == 2


def test_expired_deadline_keeps_existing_no_request_contract(searcher):
    assert searcher.search("test", timeout_seconds=0.0) == []
    searcher.session.get.assert_not_called()


def test_nonpositive_limit_does_not_request(searcher):
    assert searcher.search("test", max_results=0) == []
    searcher.session.get.assert_not_called()


def test_direct_mcp_scholar_tool_surfaces_source_error(searcher, monkeypatch):
    searcher.session.get.return_value = response(429)
    monkeypatch.setattr(server, "google_scholar_searcher", searcher)

    with pytest.raises(GoogleScholarSearchError, match="HTTP 429"):
        asyncio.run(server.search_google_scholar("test"))


def test_unified_mcp_keeps_other_sources_and_reports_scholar_error(searcher, monkeypatch):
    searcher.session.get.return_value = response(text="<input name='captcha'>")
    monkeypatch.setattr(server, "google_scholar_searcher", searcher)
    good_papers = [{"paper_id": "good", "title": "Good paper", "source": "arxiv"}]
    monkeypatch.setattr(server, "search_arxiv", AsyncMock(return_value=good_papers))

    result = asyncio.run(server.search_papers("test", sources="google_scholar,arxiv"))

    assert "captcha" in result["errors"]["google_scholar"]
    assert result["source_results"] == {"google_scholar": 0, "arxiv": 1}
    assert result["papers"] == good_papers
    assert result["total"] == 1


def test_cli_reports_scholar_error_without_corrupting_json(searcher, monkeypatch, capsys):
    searcher.session.get.return_value = response(429)
    good_paper = {"paper_id": "good", "title": "Good paper", "source": "arxiv"}
    good_searcher = Mock()
    good_searcher.search.return_value = [Mock(to_dict=Mock(return_value=good_paper))]
    monkeypatch.setattr(cli, "SEARCHERS", {"google_scholar": searcher, "arxiv": good_searcher})
    args = cli.build_parser().parse_args(["search", "test", "--sources", "google_scholar,arxiv"])

    assert asyncio.run(cli.cmd_search(args)) == 0
    result = json.loads(capsys.readouterr().out)

    assert "HTTP 429" in result["errors"]["google_scholar"]
    assert result["source_results"] == {"google_scholar": 0, "arxiv": 1}
    assert result["papers"] == [good_paper]
    assert result["total"] == 1


def test_live_smoke_test_skips_only_expected_upstream_failure():
    from tests import test_google_scholar as live_tests

    smoke = live_tests.TestGoogleScholarSearcher(methodName="test_search")
    smoke.scholar_accessible = True
    smoke.searcher = Mock()
    smoke.searcher.search.side_effect = GoogleScholarSearchError("HTTP 429")

    with pytest.raises(unittest.SkipTest, match="Google Scholar is unavailable"):
        smoke.test_search()

    smoke.searcher.search.side_effect = AssertionError("Unexpected regression")
    with pytest.raises(AssertionError, match="Unexpected regression"):
        smoke.test_search()


@pytest.mark.parametrize("status", [403, 429, 503])
def test_exhausted_backoff_blocks_following_queries_without_requests(searcher, status):
    searcher.session.get.return_value = response(status)
    with pytest.raises(GoogleScholarSearchError, match=f"HTTP {status}"):
        searcher.search("first")
    calls = searcher.session.get.call_count
    sleeps = list(searcher.test_clock.sleeps)
    with pytest.raises(GoogleScholarSearchError, match="cooling down.*Retry after 60 seconds"):
        searcher.search("different query")
    assert searcher.session.get.call_count == calls
    assert searcher.test_clock.sleeps == sleeps


@pytest.mark.parametrize("status", [200, 403, 429, 503])
def test_captcha_cooldown_never_retries_or_rotates_identity(searcher, status):
    original_ua = searcher.session.headers["User-Agent"]
    searcher.session.get.return_value = response(status, text="<input name='captcha'>")
    with pytest.raises(GoogleScholarSearchError, match="captcha"):
        searcher.search("first")
    with pytest.raises(GoogleScholarSearchError, match="cooling down"):
        searcher.search("second")
    assert searcher.session.get.call_count == 1
    assert searcher.session.headers["User-Agent"] == original_ua


def test_cooldown_expires_and_success_resets_exponential_streak(searcher):
    searcher.max_retries = 1
    searcher.session.get.return_value = response(429)
    for expected in (60, 120, 240, 480, 900, 900):
        with pytest.raises(GoogleScholarSearchError, match=f"Retry after {expected} seconds"):
            searcher.search("blocked")
        searcher.test_clock.now += expected
    searcher.session.get.return_value = response(text=RESULT_HTML)
    assert len(searcher.search("recovered", max_results=1)) == 1
    assert searcher._consecutive_blocks == 0
    searcher.session.get.return_value = response(429)
    with pytest.raises(GoogleScholarSearchError, match="Retry after 60 seconds"):
        searcher.search("blocked again")


def test_retry_after_seconds_paces_retry_without_rotating_identity(searcher):
    original_ua = searcher.session.headers["User-Agent"]
    searcher.session.get.side_effect = [response(429, headers={"Retry-After": "7"}), response()]
    assert searcher.search("retry") == []
    assert searcher.test_clock.sleeps == [1.0, 7.0, 1.0]
    assert searcher.session.headers["User-Agent"] == original_ua


def test_retry_after_http_date_is_honored(searcher, monkeypatch):
    from datetime import datetime, timezone
    from email.utils import format_datetime
    now = datetime(2026, 10, 2, tzinfo=timezone.utc)
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr(google_scholar, "datetime", FixedDateTime)
    retry_at = datetime(2026, 10, 2, 0, 2, tzinfo=timezone.utc)
    searcher.max_retries = 1
    searcher.session.get.return_value = response(503, headers={"Retry-After": format_datetime(retry_at)})
    with pytest.raises(GoogleScholarSearchError, match="Retry after 120 seconds"):
        searcher.search("retry")


@pytest.mark.parametrize("header,expected", [
    ("", 0), ("garbage", 0), ("-1", 0), ("nan", 0), ("inf", 0),
    ("1.5", 0), ("99999999999999999", float("inf")), ("86401", float("inf")),
    ("Wed, 21 Oct 2015 07:28:00 GMT", 0), (None, 0), (" 7 ", 7),
])
def test_retry_after_untrusted_values_are_bounded(header, expected):
    assert GoogleScholarSearcher._retry_after(response(429, headers={"Retry-After": header})) == expected


def test_retry_after_beyond_deadline_carries_over_to_next_search(searcher):
    searcher.session.get.return_value = response(429, headers={"Retry-After": "120"})
    with pytest.raises(GoogleScholarSearchError, match="HTTP 429"):
        searcher.search("first", timeout_seconds=3)
    assert searcher.test_clock.now == 1  # A long Retry-After fails fast.
    with pytest.raises(GoogleScholarSearchError, match="cooling down"):
        searcher.search("second", timeout_seconds=3)
    assert searcher.session.get.call_count == 1


def test_cooldown_survives_network_error_during_retry(searcher):
    searcher.session.get.side_effect = [response(429), requests.ConnectionError("private")]
    with pytest.raises(GoogleScholarSearchError, match="request failed"):
        searcher.search("first")
    with pytest.raises(GoogleScholarSearchError, match="cooling down"):
        searcher.search("second")
    assert searcher.session.get.call_count == 2


def test_deadline_during_pacing_is_not_empty_success(searcher):
    with pytest.raises(GoogleScholarSearchError, match="timed out"):
        searcher.search("query", timeout_seconds=0.5)
    searcher.session.get.assert_not_called()


def test_deadline_after_first_page_is_not_partial_success(searcher):
    searcher.session.get.return_value = response(text=RESULT_HTML)
    with pytest.raises(GoogleScholarSearchError, match="timed out"):
        searcher.search("query", max_results=2, timeout_seconds=1.5)
    assert searcher.session.get.call_count == 1


def test_wait_for_busy_session_is_bounded_and_never_issues_request(searcher):
    searcher._search_lock.acquire()
    try:
        with pytest.raises(GoogleScholarSearchError, match="timed out waiting"):
            searcher.search("query", timeout_seconds=0.01)
    finally:
        searcher._search_lock.release()
    searcher.session.get.assert_not_called()


def test_concurrent_calls_share_session_and_cooldown(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    entered, release = Event(), Event()
    searcher = GoogleScholarSearcher(max_retries=1)
    monkeypatch.setattr(searcher, "_sleep_with_deadline", lambda delay, deadline: True)
    def blocked_request(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=3)
        return response(429)
    searcher.session.get = Mock(side_effect=blocked_request)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(searcher.search, "first", timeout_seconds=5)
        assert entered.wait(timeout=2)
        second = pool.submit(searcher.search, "second", timeout_seconds=5)
        release.set()
        with pytest.raises(GoogleScholarSearchError, match="HTTP 429"):
            first.result(timeout=3)
        with pytest.raises(GoogleScholarSearchError, match="cooling down"):
            second.result(timeout=3)
    assert searcher.session.get.call_count == 1


def test_unified_search_preserves_public_alternatives_during_cooldown(searcher, monkeypatch):
    searcher._begin_cooldown()
    monkeypatch.setattr(server, "google_scholar_searcher", searcher)
    papers = [{"paper_id": "W1", "title": "Alternative", "source": "openalex"}]
    monkeypatch.setattr(server, "search_openalex", AsyncMock(return_value=papers))
    result = asyncio.run(server.search_papers("query", sources="google_scholar,openalex"))
    assert "cooling down" in result["errors"]["google_scholar"]
    assert result["papers"] == papers
    assert result["source_results"] == {"google_scholar": 0, "openalex": 1}
    searcher.session.get.assert_not_called()


def test_long_valid_retry_after_never_retries_early_at_local_horizon(searcher):
    searcher.session.get.return_value = response(429, headers={"Retry-After": "172800"})
    with pytest.raises(GoogleScholarSearchError, match="automatic requests are paused"):
        searcher.search("first")
    assert searcher.test_clock.sleeps == [1.0]
    for elapsed in (86401, 172801):
        searcher.test_clock.now += elapsed
        with pytest.raises(GoogleScholarSearchError, match="automatic requests are paused"):
            searcher.search("next")
    assert searcher.session.get.call_count == 1


def test_long_supported_retry_after_extends_exponential_cooldown_without_sleep(searcher):
    searcher.session.get.return_value = response(429, headers={"Retry-After": "3600"})
    with pytest.raises(GoogleScholarSearchError, match="Retry after 3600 seconds"):
        searcher.search("first")
    assert searcher.test_clock.sleeps == [1.0]
    searcher.test_clock.now += 901
    with pytest.raises(GoogleScholarSearchError, match="cooling down"):
        searcher.search("next")
    assert searcher.session.get.call_count == 1


def test_captcha_returned_after_deadline_still_starts_cooldown(searcher):
    def late_response(*args, **kwargs):
        searcher.test_clock.now += 2
        return response(text="<input name='captcha'>")
    searcher.session.get.side_effect = late_response
    with pytest.raises(GoogleScholarSearchError, match="captcha"):
        searcher.search("first", timeout_seconds=2)
    with pytest.raises(GoogleScholarSearchError, match="cooling down"):
        searcher.search("second")
    assert searcher.session.get.call_count == 1


# --- Optional SerpApi backend, tested against a loopback HTTP server ---

# Raw, percent-encoded and form-encoded spellings all differ.
SERPAPI_KEY = "k/e y+1"
SERPAPI_KEY_FORMS = (SERPAPI_KEY, "k%2Fe%20y%2B1", "k%2Fe+y%2B1", "k/e%20y%2B1")
SERPAPI_RESULT = {
    "title": "Attention is all you need",
    "result_id": "abc123",
    "link": "https://doi.org/10.1000/attention",
    "snippet": "We propose a new architecture.",
    "publication_info": {
        "summary": "A Vaswani, JP Smith-Jones… - Advances in neural systems, 2017 - example.org",
        "authors": [{"name": "A Vaswani"}],
    },
    "resources": [
        {"title": "example.org", "file_format": "HTML", "link": "https://example.org/html"},
        {"title": "example.org", "file_format": "PDF", "link": "https://example.org/paper.pdf"},
    ],
    "inline_links": {"cited_by": {"total": 1234}},
}
SERPAPI_SUCCESS = {"search_metadata": {"status": "Success"}}
SERPAPI_EMPTY = {
    **SERPAPI_SUCCESS,
    "search_information": {"organic_results_state": "Fully empty"},
    "error": "Google hasn't returned any results for this query.",
}


def serpapi_page(count, has_next=False):
    pagination = {"next": "https://serpapi.com/search.json?start=20"} if has_next else {}
    return {
        **SERPAPI_SUCCESS,
        "organic_results": [SERPAPI_RESULT] * count,
        "serpapi_pagination": pagination,
    }


@pytest.fixture
def serpapi_server():
    """Replies are (status, body, headers); the last one repeats."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            httpd.requests.append((url.path, dict(parse_qsl(url.query))))
            status, body, headers = (
                httpd.replies.pop(0) if len(httpd.replies) > 1 else httpd.replies[0]
            )
            payload = (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.requests = []
    httpd.reply = lambda *bodies: setattr(httpd, "replies", [(200, b, {}) for b in bodies])
    thread = Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    thread.join()


@pytest.fixture
def serpapi_env(monkeypatch):
    """No SerpApi configuration, whatever the developer's shell or .env file has."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    for name in ("SERPAPI_API_KEY", "GOOGLE_SCHOLAR_BACKEND"):
        monkeypatch.setenv(name, "")
        monkeypatch.setenv(f"PAPER_SEARCH_MCP_{name}", "")
    return monkeypatch


@pytest.fixture
def serpapi_searcher(serpapi_server, serpapi_env):
    serpapi_env.setenv("PAPER_SEARCH_MCP_SERPAPI_API_KEY", SERPAPI_KEY)
    searcher = GoogleScholarSearcher()
    searcher.SERPAPI_URL = f"http://127.0.0.1:{serpapi_server.server_port}/search.json"
    searcher.session.get = Mock(side_effect=AssertionError("Scholar was contacted directly"))
    return searcher


def assert_serpapi_key_not_disclosed(error, caplog):
    text = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    chain, seen = [error], []
    while chain:
        current = chain.pop()
        if current is not None and current not in seen:
            seen.append(current)
            text += repr(current)
            chain += [current.__cause__, current.__context__]
    text += caplog.text
    assert not [form for form in SERPAPI_KEY_FORMS if form in text]


@pytest.mark.parametrize("env,expected_key", [
    ({}, ""),
    ({"SERPAPI_API_KEY": "shared"}, ""),
    ({"PAPER_SEARCH_MCP_SERPAPI_API_KEY": "own"}, "own"),
    ({"PAPER_SEARCH_MCP_GOOGLE_SCHOLAR_BACKEND": "serpapi", "SERPAPI_API_KEY": "shared"}, "shared"),
    ({"PAPER_SEARCH_MCP_GOOGLE_SCHOLAR_BACKEND": "serpapi", "SERPAPI_API_KEY": "shared",
      "PAPER_SEARCH_MCP_SERPAPI_API_KEY": "own"}, "own"),
])
def test_serpapi_needs_a_prefixed_key_or_explicit_backend(serpapi_env, env, expected_key):
    for name, value in env.items():
        serpapi_env.setenv(name, value)
    assert GoogleScholarSearcher().serpapi_api_key == expected_key


def test_shared_serpapi_key_alone_keeps_the_scholar_connector(serpapi_env):
    serpapi_env.setenv("SERPAPI_API_KEY", "shared")
    serpapi_env.setattr(requests, "get", Mock(side_effect=AssertionError("SerpApi was contacted")))
    serpapi_env.setattr(GoogleScholarSearcher, "_sleep_with_deadline", lambda *args: True)
    searcher = GoogleScholarSearcher()
    searcher.session.get = Mock(return_value=response())

    assert searcher.search("test") == []
    assert searcher.session.get.call_args.args == (searcher.SCHOLAR_URL,)
    with pytest.raises(GoogleScholarSearchError, match="year filter requires the SerpApi backend"):
        searcher.search("test", year="2019")


def test_serpapi_backend_without_a_key_is_an_error(serpapi_env):
    serpapi_env.setenv("PAPER_SEARCH_MCP_GOOGLE_SCHOLAR_BACKEND", "serpapi")
    searcher = GoogleScholarSearcher()
    searcher.session.get = Mock(side_effect=AssertionError("Scholar was contacted directly"))
    with pytest.raises(GoogleScholarSearchError, match="needs an API key"):
        searcher.search("test")


def test_serpapi_results_map_to_papers(serpapi_server, serpapi_searcher):
    serpapi_server.reply(serpapi_page(1))

    [paper] = serpapi_searcher.search("attention", max_results=5)

    assert serpapi_server.requests == [("/search.json", {
        "engine": "google_scholar", "q": "attention", "hl": "en",
        "num": "5", "start": "0", "api_key": SERPAPI_KEY,
    })]
    assert paper.paper_id == "gs_abc123"
    assert paper.authors == ["A Vaswani", "JP Smith-Jones"]
    assert paper.abstract == "We propose a new architecture."
    assert paper.published_date.year == 2017
    assert paper.doi == "10.1000/attention"
    assert paper.pdf_url == "https://example.org/paper.pdf"
    assert paper.citations == 1234
    assert paper.source == "google_scholar"
    assert paper.extra == {"provider": "serpapi"}


def test_serpapi_sparse_citations_get_distinct_repeatable_ids(serpapi_server, serpapi_searcher):
    serpapi_server.reply({**SERPAPI_SUCCESS, "organic_results": [
        {"title": "Cited only"},
        {"title": "Cited only", "publication_info": {"summary": "A Author - 1999"}},
        {"title": "Linked", "link": "https://example.org/a"},
    ]})

    first = serpapi_searcher.search("test")
    again = serpapi_searcher.search("test")

    assert (first[0].url, first[0].pdf_url, first[0].authors) == ("", "", [])
    assert (first[0].citations, first[0].published_date) == (0, None)
    ids = [paper.paper_id for paper in first]
    assert len(set(ids)) == 3
    assert ids == [paper.paper_id for paper in again]
    # Known digest: the id must survive a process restart, unlike hash().
    assert ids[2] == "gs_" + hashlib.sha256(b"https://example.org/a").hexdigest()[:12]


def test_serpapi_pages_until_limit_and_stops_without_next_page(serpapi_server, serpapi_searcher):
    serpapi_server.reply(serpapi_page(20, has_next=True), serpapi_page(20, has_next=True))
    assert len(serpapi_searcher.search("test", max_results=25)) == 25
    assert [params["start"] for _, params in serpapi_server.requests] == ["0", "20"]

    serpapi_server.requests.clear()
    serpapi_server.reply(serpapi_page(7))
    assert len(serpapi_searcher.search("test", max_results=50)) == 7
    assert len(serpapi_server.requests) == 1


@pytest.mark.parametrize("year,expected", [
    ("2019", {"as_ylo": "2019", "as_yhi": "2019"}),
    ("2016-2020", {"as_ylo": "2016", "as_yhi": "2020"}),
    ("2010-", {"as_ylo": "2010"}),
    ("-2015", {"as_yhi": "2015"}),
])
def test_mcp_scholar_tool_sends_year_bounds_to_serpapi(
    serpapi_server, serpapi_searcher, monkeypatch, year, expected
):
    monkeypatch.setattr(server, "google_scholar_searcher", serpapi_searcher)
    serpapi_server.reply(serpapi_page(1))

    [paper] = asyncio.run(server.search_google_scholar("test", 1, year=year))

    assert paper["citations"] == 1234
    params = serpapi_server.requests[0][1]
    assert {k: v for k, v in params.items() if k.startswith("as_")} == expected


@pytest.mark.parametrize("year", ["-", "19", "2019-20", "last year"])
def test_serpapi_invalid_year_is_rejected_without_a_request(serpapi_server, serpapi_searcher, year):
    with pytest.raises(ValueError, match="year must look like"):
        serpapi_searcher.search("test", year=year)
    assert serpapi_server.requests == []


def test_serpapi_no_hits_is_an_empty_result(serpapi_server, serpapi_searcher):
    serpapi_server.reply(SERPAPI_EMPTY)
    assert serpapi_searcher.search("no such paper") == []

    serpapi_server.reply(serpapi_page(20, has_next=True), SERPAPI_EMPTY)
    assert len(serpapi_searcher.search("test", max_results=40)) == 20


@pytest.mark.parametrize("status,body,message", [
    (200, {**SERPAPI_SUCCESS, "error": "Unsupported value"}, "Unsupported value"),
    (200, {**SERPAPI_EMPTY, "error": "Backend unavailable"}, "Backend unavailable"),
    (200, {"search_metadata": {"status": "Error"}, "organic_results": []}, "HTTP 200"),
    (200, {**SERPAPI_EMPTY, "search_metadata": {"status": "Error"}}, "HTTP 200"),
    (200, SERPAPI_SUCCESS, "unexpected response"),
    (200, "<html>", "unexpected response"),
    (401, {"error": "Invalid API key: " + " ".join(SERPAPI_KEY_FORMS)}, "Invalid API key"),
    (429, {"error": "Your account has run out of searches."}, "run out of searches"),
])
def test_serpapi_failures_are_source_errors_without_the_key(
    serpapi_server, serpapi_searcher, caplog, status, body, message
):
    caplog.set_level(logging.DEBUG)
    serpapi_server.replies = [(status, body, {})]

    with pytest.raises(GoogleScholarSearchError, match=message) as caught:
        serpapi_searcher.search("test")

    assert len(serpapi_server.requests) == 1
    assert "api_key=[redacted]" in caplog.text
    assert_serpapi_key_not_disclosed(caught.value, caplog)


def test_serpapi_log_redaction_leaves_other_requests_alone(
    serpapi_server, serpapi_searcher, caplog
):
    caplog.set_level(logging.DEBUG)
    serpapi_server.reply(serpapi_page(1))
    serpapi_searcher.search("test")
    caplog.clear()

    requests.get(serpapi_searcher.SERPAPI_URL, params={"api_key": "other"}, timeout=5)

    assert "api_key=other" in caplog.text


def test_serpapi_failure_on_later_page_is_not_a_partial_success(serpapi_server, serpapi_searcher):
    serpapi_server.reply(
        serpapi_page(20, has_next=True), {**SERPAPI_SUCCESS, "error": "Search failed"}
    )
    with pytest.raises(GoogleScholarSearchError, match="Search failed"):
        serpapi_searcher.search("test", max_results=40)


def test_serpapi_redirect_is_not_followed(serpapi_server, serpapi_searcher):
    serpapi_server.replies = [(302, "", {"Location": "/elsewhere"})]
    with pytest.raises(GoogleScholarSearchError, match="HTTP 302"):
        serpapi_searcher.search("test")
    assert [path for path, _ in serpapi_server.requests] == ["/search.json"]


def test_serpapi_connection_failure_does_not_disclose_the_key(serpapi_searcher, caplog):
    caplog.set_level(logging.DEBUG)
    # The real requests exception for a refused connection quotes the full URL.
    serpapi_searcher.SERPAPI_URL = "http://127.0.0.1:1/search.json"
    with pytest.raises(GoogleScholarSearchError, match="request failed") as caught:
        serpapi_searcher.search("test")
    assert_serpapi_key_not_disclosed(caught.value, caplog)


def test_serpapi_timeout_does_not_disclose_the_key(serpapi_searcher, monkeypatch, caplog):
    monkeypatch.setattr(requests, "get", Mock(side_effect=requests.Timeout(SERPAPI_KEY)))
    with pytest.raises(GoogleScholarSearchError, match="timed out") as caught:
        serpapi_searcher.search("test", timeout_seconds=5)
    assert_serpapi_key_not_disclosed(caught.value, caplog)


def test_serpapi_searches_bypass_the_result_cache(serpapi_searcher):
    assert search_key(serpapi_searcher, "test", 10, {}) is None

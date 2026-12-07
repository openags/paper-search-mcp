"""Deterministic CrossRef rate-limit coverage: a refusal must never look like "no record"."""

import asyncio
from unittest.mock import Mock

import pytest
import requests

from paper_search_mcp.academic_platforms import crossref
from paper_search_mcp.academic_platforms.acm import ACMSearcher
from paper_search_mcp.academic_platforms.chemrxiv import ChemRxivSearcher

WORK = {
    "DOI": "10.1145/3194164.3194186",
    "type": "proceedings-article",
    "title": ["Cognitive complexity: an overview and evaluation"],
    "author": [{"given": "G. Ann", "family": "Campbell"}],
    "issued": {"date-parts": [[2018, 5, 27]]},
}


def response(status, headers=None, payload=None):
    r = Mock(status_code=status, headers=headers or {})
    r.json.return_value = payload or {}
    if status >= 400:
        r.raise_for_status.side_effect = requests.HTTPError(response=r)
    return r


@pytest.fixture
def searcher(monkeypatch):
    monkeypatch.delenv("PAPER_SEARCH_MCP_CROSSREF_EMAIL", raising=False)
    monkeypatch.delenv("CROSSREF_EMAIL", raising=False)
    return crossref.CrossRefSearcher()


@pytest.fixture
def sleep(monkeypatch):
    mock = Mock()
    monkeypatch.setattr(crossref.time, "sleep", mock)
    return mock


def test_doi_lookup_retries_429_honouring_retry_after(searcher, sleep, monkeypatch):
    get = Mock(side_effect=[response(429, {"Retry-After": "3"}),
                            response(200, payload={"message": WORK})])
    monkeypatch.setattr(searcher.session, "get", get)
    paper = searcher.get_paper_by_doi(WORK["DOI"])
    assert paper is not None and paper.doi == WORK["DOI"]
    assert get.call_count == 2
    sleep.assert_called_once_with(3.0)


def test_doi_lookup_raises_when_retries_run_out(searcher, sleep, monkeypatch):
    get = Mock(return_value=response(429))
    monkeypatch.setattr(searcher.session, "get", get)
    with pytest.raises(crossref.CrossRefRequestError, match="429.*CROSSREF_EMAIL"):
        searcher.get_paper_by_doi(WORK["DOI"])
    assert get.call_count == searcher.MAX_ATTEMPTS
    assert sleep.call_count == searcher.MAX_ATTEMPTS - 1


def test_retry_wait_is_capped(searcher, sleep, monkeypatch):
    get = Mock(side_effect=[response(503, {"Retry-After": "3600"}),
                            response(200, payload={"message": WORK})])
    monkeypatch.setattr(searcher.session, "get", get)
    searcher.get_paper_by_doi(WORK["DOI"])
    sleep.assert_called_once_with(searcher.MAX_RETRY_WAIT)


def test_doi_not_found_returns_none(searcher, sleep, monkeypatch):
    monkeypatch.setattr(searcher.session, "get", Mock(return_value=response(404)))
    assert searcher.get_paper_by_doi("10.0000/missing") is None
    sleep.assert_not_called()


@pytest.mark.parametrize("status", [400, 500])
def test_doi_lookup_raises_on_other_http_errors(searcher, sleep, monkeypatch, status):
    monkeypatch.setattr(searcher.session, "get", Mock(return_value=response(status)))
    with pytest.raises(crossref.CrossRefRequestError):
        searcher.get_paper_by_doi(WORK["DOI"])


def test_network_error_raises(searcher, monkeypatch):
    get = Mock(side_effect=requests.ConnectionError("down"))
    monkeypatch.setattr(searcher.session, "get", get)
    with pytest.raises(crossref.CrossRefRequestError, match="down"):
        searcher.get_paper_by_doi(WORK["DOI"])


def test_search_raises_instead_of_returning_empty(searcher, sleep, monkeypatch):
    monkeypatch.setattr(searcher.session, "get", Mock(return_value=response(429)))
    with pytest.raises(crossref.CrossRefRequestError):
        searcher.search("cyclomatic complexity")


def test_search_retries_then_returns_results(searcher, sleep, monkeypatch):
    get = Mock(side_effect=[response(429),
                            response(200, payload={"message": {"items": [WORK]}})])
    monkeypatch.setattr(searcher.session, "get", get)
    papers = searcher.search("cyclomatic complexity", max_results=1)
    assert [p.doi for p in papers] == [WORK["DOI"]]
    sleep.assert_called_once_with(searcher.RETRY_DELAY)


def test_default_mailto_is_placeholder(searcher, monkeypatch):
    get = Mock(return_value=response(404))
    monkeypatch.setattr(searcher.session, "get", get)
    searcher.get_paper_by_doi("10.0000/missing")
    assert get.call_args.kwargs["params"]["mailto"] == crossref.DEFAULT_MAILTO


@pytest.mark.parametrize("name", ["PAPER_SEARCH_MCP_CROSSREF_EMAIL", "CROSSREF_EMAIL"])
def test_configured_email_used_in_mailto_and_user_agent(monkeypatch, name):
    monkeypatch.delenv("PAPER_SEARCH_MCP_CROSSREF_EMAIL", raising=False)
    monkeypatch.delenv("CROSSREF_EMAIL", raising=False)
    monkeypatch.setenv(name, "someone@university.example")
    instance = crossref.CrossRefSearcher()
    assert "mailto:someone@university.example" in instance.session.headers["User-Agent"]
    get = Mock(return_value=response(404))
    monkeypatch.setattr(instance.session, "get", get)
    instance.get_paper_by_doi("10.0000/missing")
    assert get.call_args.kwargs["params"]["mailto"] == "someone@university.example"


def test_explicit_email_argument_wins(monkeypatch):
    monkeypatch.setenv("CROSSREF_EMAIL", "env@university.example")
    instance = crossref.CrossRefSearcher(email="arg@university.example")
    assert instance.email == "arg@university.example"


@pytest.mark.parametrize("cls", [ACMSearcher, ChemRxivSearcher])
def test_subclasses_still_construct(cls):
    instance = cls()
    assert instance.email


def test_mcp_tool_reports_refusal_instead_of_empty_dict(monkeypatch):
    server = pytest.importorskip("paper_search_mcp.server")

    def refuse(doi):
        raise crossref.CrossRefRequestError("CrossRef answered HTTP 429")

    monkeypatch.setattr(server.crossref_searcher, "get_paper_by_doi", refuse)
    with pytest.raises(crossref.CrossRefRequestError):
        asyncio.run(server.get_crossref_paper_by_doi(WORK["DOI"]))


def test_mcp_tool_returns_empty_dict_for_missing_doi(monkeypatch):
    server = pytest.importorskip("paper_search_mcp.server")
    monkeypatch.setattr(server.crossref_searcher, "get_paper_by_doi", lambda doi: None)
    assert asyncio.run(server.get_crossref_paper_by_doi("10.0000/missing")) == {}

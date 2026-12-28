"""Offline deterministic coverage for Semantic Scholar metadata, graph, and recommendations."""

import asyncio
from concurrent.futures import Future
import json
from unittest.mock import Mock, patch

import pytest
import requests

from paper_search_mcp import cli, server
from paper_search_mcp.academic_platforms.semantic import SemanticSearcher
from paper_search_mcp.academic_platforms.semantic_relations import (
    SemanticScholarRelationError,
    _Budget,
    normalize_semantic_identifier,
    parse_identifier_list,
)

HEX_A = "204e3073870fae3d05bcbc2f6a8e263d9b72e776"
HEX_B = "649def34f8be52c8b66281af98ae884c09aef38b"
HEX_C = "5bbfdf2e62f0508c65ba6de9c72fe2066fd98138"


def mock_response(data=None, status=200, headers=None):
    result = Mock(status_code=status, headers=headers or {})
    result.json.return_value = data
    return result


def raw_paper(idx=1, **overrides):
    pid = f"{idx:040x}"
    base = {
        "paperId": pid,
        "title": f"Paper {idx}",
        "authors": [{"authorId": f"a{idx}", "name": f"Author {idx}"}],
        "abstract": f"Abstract {idx}",
        "year": 2024,
        "publicationDate": "2024-05-01",
        "venue": "NeurIPS",
        "publicationVenue": {"name": "Neural Information Processing Systems"},
        "journal": {"name": "NeurIPS"},
        "citationCount": 100 + idx,
        "influentialCitationCount": 10 + idx,
        "referenceCount": 30,
        "url": f"https://www.semanticscholar.org/paper/{pid}",
        "externalIds": {"DOI": f"10.1234/p{idx}", "ArXiv": f"2405.0000{idx}"},
        "fieldsOfStudy": ["Computer Science"],
        "openAccessPdf": {"url": f"https://example.org/{idx}.pdf"},
    }
    base.update(overrides)
    return base


@pytest.fixture
def searcher(monkeypatch):
    instance = SemanticSearcher()
    monkeypatch.setattr(instance, "get_api_key", lambda: "test-s2-secret")
    return instance


@pytest.mark.parametrize(
    "given,expected",
    [
        (HEX_A, HEX_A),
        (HEX_A.upper(), HEX_A),
        ("10.1038/nature14539", "DOI:10.1038/nature14539"),
        ("doi: 10.1038/nature14539", "DOI:10.1038/nature14539"),
        ("https://doi.org/10.1038/nature14539", "DOI:10.1038/nature14539"),
        ("http://dx.doi.org/10.1038/nature14539", "DOI:10.1038/nature14539"),
        ("1706.03762", "ARXIV:1706.03762"),
        ("arxiv:2106.15928v2", "ARXIV:2106.15928v2"),
        ("hep-th/9901001", "ARXIV:hep-th/9901001"),
        ("https://arxiv.org/abs/1706.03762", "ARXIV:1706.03762"),
        ("https://arxiv.org/pdf/1706.03762.pdf", "ARXIV:1706.03762"),
        (f"https://www.semanticscholar.org/paper/Attention-Is-All-You-Need/{HEX_A}", HEX_A),
        ("PMID:19872477", "PMID:19872477"),
        ("PMCID:2323736", "PMCID:PMC2323736"),
        ("pmcid:pmc2323736", "PMCID:PMC2323736"),
        ("MAG:112218234", "MAG:112218234"),
        ("CorpusId:215416146", "CorpusId:215416146"),
        ("ACL:W12-3903", "ACL:W12-3903"),
    ],
)
def test_identifier_normalization(given, expected):
    assert normalize_semantic_identifier(given) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        None,
        "Attention Is All You Need",
        "10.1/bad",
        "10.1234/has space",
        "10.1234/a?x=1",
        "10.1234/a#frag",
        "DOI:not-a-doi",
        "ARXIV:not-arxiv",
        "PMID:abc",
        "ACL:../../etc/passwd",
        "https://evil.example/paper/" + HEX_A,
        "https://doi.org/10.1038/nature14539?x=1",
        "https://arxiv.org/abs/1706.03762#top",
        "https://www.semanticscholar.org/paper/not-a-hex-id",
    ],
)
def test_invalid_identifiers_rejected_before_network(searcher, bad):
    searcher.session.get = Mock(side_effect=AssertionError("Unexpected network call"))
    with pytest.raises(ValueError):
        searcher.get_citations(bad)
    searcher.session.get.assert_not_called()


def test_parse_identifier_list_dedupes_and_enforces_cap():
    ids = parse_identifier_list(f"1706.03762, ARXIV:1706.03762, {HEX_A}")
    assert ids == ["ARXIV:1706.03762", HEX_A]
    assert parse_identifier_list("", allow_empty=True) == []
    with pytest.raises(ValueError):
        parse_identifier_list("", allow_empty=False)
    with pytest.raises(ValueError):
        parse_identifier_list(",".join(["1706.03762"] * 6))


def test_search_enriches_paper_extra_without_extra_requests(searcher):
    item = raw_paper(
        1,
        tldr={"model": "tldr@v2", "text": "Concise summary."},
    )
    searcher.session.get = Mock(return_value=mock_response({"data": [item]}))

    papers = searcher.search("transformers", max_results=1)

    assert len(papers) == 1
    assert papers[0].extra == {
        "venue": "Neural Information Processing Systems",
        "journal": "NeurIPS",
        "tldr": "Concise summary.",
        "influential_citation_count": 11,
        "reference_count": 30,
        "year": 2024,
    }
    searcher.session.get.assert_called_once()


def test_get_paper_metadata_returns_rich_fields_and_author_details(searcher):
    item = raw_paper(
        1,
        tldr={"text": "Key takeaway."},
        citationStyles={"bibtex": "@article{test2024, title={Paper 1}}"},
        authors=[
            {
                "authorId": "1846258",
                "name": "Ada Lovelace",
                "affiliations": ["Analytical Engine Lab"],
                "hIndex": 42,
            }
        ],
    )
    searcher.session.get = Mock(return_value=mock_response(item))

    result = searcher.get_paper_metadata("1706.03762")

    assert result["title"] == "Paper 1"
    assert result["authors"] == "Ada Lovelace"
    assert result["venue"] == "Neural Information Processing Systems"
    assert result["tldr"] == "Key takeaway."
    assert result["influential_citation_count"] == 11
    assert result["reference_count"] == 30
    assert result["bibtex"] == "@article{test2024, title={Paper 1}}"
    assert result["author_details"] == [
        {
            "author_id": "1846258",
            "name": "Ada Lovelace",
            "affiliations": ["Analytical Engine Lab"],
            "h_index": 42,
        }
    ]
    assert result["requests_made"] == 1
    call = searcher.session.get.call_args
    assert call.args[0].endswith("/paper/ARXIV:1706.03762")
    assert "authors.name" in call.kwargs["params"]["fields"]
    assert "authors.hIndex" in call.kwargs["params"]["fields"]
    assert call.kwargs["headers"] == {"x-api-key": "test-s2-secret"}
    assert call.kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    "method,endpoint,nested_key,direction",
    [
        ("get_citations", "citations", "citingPaper", "citing"),
        ("get_references", "references", "citedPaper", "referenced"),
    ],
)
def test_relations_with_contexts_and_influential_filter(
    searcher, method, endpoint, nested_key, direction
):
    edges = [
        {
            "isInfluential": False,
            "contexts": ["Background mention."],
            "intents": ["background"],
            nested_key: raw_paper(1),
        },
        {
            "isInfluential": True,
            "contexts": ["Directly extends the attention mechanism."],
            "intents": ["methodology"],
            nested_key: raw_paper(2),
        },
    ]
    searcher.session.get = Mock(return_value=mock_response({"data": edges}))

    result = getattr(searcher, method)(
        "10.1038/nature14539",
        max_results=5,
        include_contexts=True,
        influential_only=True,
    )

    assert result["paper_id"] == "DOI:10.1038/nature14539"
    assert result["direction"] == direction
    assert result["total"] == 1
    assert result["truncated"] is False
    assert result["stop_reason"] == "complete"
    assert result["pages_fetched"] == 1
    assert result["requests_made"] == 1
    paper = result["papers"][0]
    assert paper["title"] == "Paper 2"
    assert paper["is_influential"] is True
    assert paper["contexts"] == ["Directly extends the attention mechanism."]
    assert paper["intents"] == ["methodology"]
    assert paper["venue"] == "Neural Information Processing Systems"
    call = searcher.session.get.call_args
    assert call.args[0].endswith(f"/paper/DOI:10.1038%2Fnature14539/{endpoint}")
    assert "contexts,intents" in call.kwargs["params"]["fields"]


def test_relations_pagination_dedupe_and_budgets(searcher):
    page1 = {
        "data": [
            {"isInfluential": True, "citingPaper": raw_paper(1)},
            {"isInfluential": True, "citingPaper": raw_paper(1)},  # duplicate
            {"isInfluential": False, "citingPaper": {"paperId": HEX_C, "title": ""}},  # untitled
        ],
        "next": 3,
    }
    page2 = {
        "data": [
            {"isInfluential": True, "citingPaper": raw_paper(2)},
            {"isInfluential": False, "citingPaper": raw_paper(3)},
        ],
        "next": 5,
    }
    searcher.session.get = Mock(side_effect=[mock_response(page1), mock_response(page2)])

    result = searcher.get_citations(HEX_A, max_results=2, max_pages=5)

    assert result["total"] == 2
    assert result["skipped_results"] == 2
    assert result["pages_fetched"] == 2
    assert result["requests_made"] == 2
    assert result["truncated"] is True
    assert result["stop_reason"] == "max_results"
    assert result["next_offset"] == 5


@pytest.mark.parametrize(
    "options,reason",
    [
        ({"max_pages": 1}, "page_budget"),
        ({"max_requests": 1}, "request_budget"),
    ],
)
def test_relations_page_and_request_budgets_mark_truncated(searcher, options, reason):
    page1 = {"data": [{"isInfluential": True, "citedPaper": raw_paper(1)}], "next": 1}
    searcher.session.get = Mock(return_value=mock_response(page1))

    result = searcher.get_references(HEX_A, max_results=5, **options)

    assert result["total"] == 1
    assert result["truncated"] is True
    assert result["stop_reason"] == reason
    searcher.session.get.assert_called_once()


def test_later_page_failure_raises_instead_of_partial_success(searcher):
    page1 = {"data": [{"isInfluential": True, "citingPaper": raw_paper(1)}], "next": 1}
    searcher.session.get = Mock(
        side_effect=[mock_response(page1), mock_response({"error": "limit"}, status=429)]
    )
    with pytest.raises(SemanticScholarRelationError, match="HTTP 429"):
        searcher.get_citations(HEX_A, max_results=5)
    assert searcher.session.get.call_count == 2


def test_single_seed_recommendations_uses_get_endpoint(searcher):
    searcher.session.get = Mock(
        return_value=mock_response({"recommendedPapers": [raw_paper(1), raw_paper(2)]})
    )

    result = searcher.get_recommendations("1706.03762", pool="recent", max_results=2)

    assert result["positive_paper_ids"] == ["ARXIV:1706.03762"]
    assert result["negative_paper_ids"] == []
    assert result["pool"] == "recent"
    assert result["total"] == 2
    assert result["requests_made"] == 1
    call = searcher.session.get.call_args
    assert call.args[0].endswith("/recommendations/v1/papers/forpaper/ARXIV:1706.03762")
    assert call.kwargs["params"]["from"] == "recent"
    assert call.kwargs["headers"] == {"x-api-key": "test-s2-secret"}


def test_multi_seed_recommendations_resolves_non_hex_ids_and_posts(searcher):
    searcher.session.get = Mock(return_value=mock_response({"paperId": HEX_A}))
    searcher.session.post = Mock(
        return_value=mock_response({"recommendedPapers": [raw_paper(3)]})
    )

    result = searcher.get_recommendations(
        f"1706.03762, {HEX_B}",
        negative_identifiers=HEX_C,
        max_results=5,
    )

    assert result["positive_paper_ids"] == [HEX_A, HEX_B]
    assert result["negative_paper_ids"] == [HEX_C]
    assert result["pool"] == "multi-seed"
    assert result["total"] == 1
    assert result["requests_made"] == 2  # 1 resolve + 1 POST (hex IDs need no resolve)
    searcher.session.get.assert_called_once()
    post_call = searcher.session.post.call_args
    assert post_call.args[0].endswith("/recommendations/v1/papers/")
    assert post_call.kwargs["json"] == {
        "positivePaperIds": [HEX_A, HEX_B],
        "negativePaperIds": [HEX_C],
    }


@pytest.mark.parametrize(
    "options",
    [
        {"max_results": 0},
        {"max_results": 501},
        {"max_results": True},
        {"max_pages": 0},
        {"max_pages": 6},
        {"max_requests": 0},
        {"max_requests": 9},
        {"timeout_seconds": 0},
        {"timeout_seconds": 61},
        {"timeout_seconds": float("nan")},
        {"timeout_seconds": float("inf")},
        {"include_contexts": "yes"},
        {"influential_only": 1},
    ],
)
def test_invalid_relation_options_fail_before_network(searcher, options):
    searcher.session.get = Mock(side_effect=AssertionError("Unexpected call"))
    with pytest.raises(ValueError):
        searcher.get_citations(HEX_A, **options)
    searcher.session.get.assert_not_called()


@pytest.mark.parametrize("pool", ["", "invalid", None])
def test_invalid_recommendation_pool_fails_before_network(searcher, pool):
    searcher.session.get = Mock(side_effect=AssertionError("Unexpected call"))
    with pytest.raises(ValueError):
        searcher.get_recommendations(HEX_A, pool=pool)
    searcher.session.get.assert_not_called()


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429, 500, 503])
def test_http_errors_never_leak_api_key_or_response_body(searcher, status):
    searcher.session.get = Mock(
        return_value=mock_response({"detail": "test-s2-secret"}, status=status)
    )
    with pytest.raises(SemanticScholarRelationError, match=f"HTTP {status}") as err:
        searcher.get_citations(HEX_A)
    assert "test-s2-secret" not in str(err.value)
    searcher.session.get.assert_called_once()


@pytest.mark.parametrize("exc", [requests.Timeout("secret"), requests.ConnectionError("secret")])
def test_transport_errors_are_sanitized(searcher, exc):
    searcher.session.get = Mock(side_effect=exc)
    with pytest.raises(SemanticScholarRelationError, match="network/timeout") as err:
        searcher.get_references(HEX_A)
    assert "secret" not in str(err.value)


def test_invalid_json_and_malformed_payload_raise(searcher):
    bad = mock_response()
    bad.json.side_effect = ValueError("bad json")
    searcher.session.get = Mock(return_value=bad)
    with pytest.raises(SemanticScholarRelationError, match="invalid JSON"):
        searcher.get_paper_metadata(HEX_A)

    searcher.session.get = Mock(return_value=mock_response({"data": "not-a-list"}))
    with pytest.raises(SemanticScholarRelationError, match="invalid relationship page"):
        searcher.get_citations(HEX_A)


def test_safe_redirect_consumes_budget_and_unsafe_redirect_is_rejected(searcher):
    searcher.session.get = Mock(
        side_effect=[
            mock_response(status=302, headers={"Location": f"/graph/v1/paper/{HEX_B}"}),
            mock_response(raw_paper(1)),
        ]
    )
    result = searcher.get_paper_metadata(HEX_A)
    assert result["requests_made"] == 2
    assert searcher.session.get.call_args_list[1].args[0] == (
        f"https://api.semanticscholar.org/graph/v1/paper/{HEX_B}"
    )

    searcher.session.get = Mock(
        return_value=mock_response(status=302, headers={"Location": "https://evil.example/steal"})
    )
    with pytest.raises(SemanticScholarRelationError, match="unsafe or unsupported redirect"):
        searcher.get_paper_metadata(HEX_A)

    searcher.session.get = Mock(
        return_value=mock_response(status=302, headers={"Location": f"/graph/v1/paper/{HEX_A}"})
    )
    with pytest.raises(SemanticScholarRelationError, match="request budget"):
        searcher.get_citations(HEX_A, max_requests=3)
    assert searcher.session.get.call_count == 3


def test_multi_seed_recommendations_respects_request_budget(searcher):
    searcher.session.get = Mock(return_value=mock_response({"paperId": HEX_A}))
    searcher.session.post = Mock(side_effect=AssertionError("Should exhaust budget before POST"))
    with pytest.raises(SemanticScholarRelationError, match="request budget"):
        searcher.get_recommendations("1706.03762, 1810.04805", max_requests=2)
    assert searcher.session.get.call_count == 2
    searcher.session.post.assert_not_called()


def test_budget_enforces_wall_clock_deadline():
    with patch(
        "paper_search_mcp.academic_platforms.semantic_relations.time.monotonic",
        side_effect=[0.0, 2.0],
    ):
        budget = _Budget(max_requests=2, seconds=1.0)
        with pytest.raises(SemanticScholarRelationError, match="time budget"):
            budget.request_json(Mock(get_api_key=lambda: None), "https://api.semanticscholar.org/graph/v1/paper/x")
    assert budget.requests_made == 0


def test_mcp_tools_forward_arguments_and_enforce_wall_clock_timeout():
    expected = {"papers": [], "total": 0}
    with patch.object(server.semantic_searcher, "get_citations", return_value=expected) as lookup:
        assert (
            asyncio.run(
                server.get_semantic_citations(
                    "1706.03762",
                    max_results=5,
                    include_contexts=True,
                    influential_only=True,
                    max_pages=2,
                    max_requests=4,
                    timeout_seconds=12.0,
                )
            )
            == expected
        )
    lookup.assert_called_once_with(
        "1706.03762",
        max_results=5,
        include_contexts=True,
        influential_only=True,
        max_pages=2,
        max_requests=4,
        timeout_seconds=12.0,
    )

    future = Future()
    future.set_running_or_notify_cancel()
    with patch.object(server._SEARCH_EXECUTOR, "submit", return_value=future):
        with pytest.raises(TimeoutError, match="time budget"):
            asyncio.run(server.get_semantic_paper(HEX_A, timeout_seconds=0.01))
    future.set_result({"paper_id": HEX_A})


def test_cli_tool_adapter_exposes_new_semantic_tools(monkeypatch, capsys):
    lookup = Mock(return_value={"papers": [], "total": 0, "truncated": False})
    monkeypatch.setattr(server.semantic_searcher, "get_recommendations", lookup)
    args = cli.build_parser().parse_args(
        [
            "tool",
            "get_semantic_recommendations",
            "1706.03762",
            "--pool",
            "all-cs",
            "--max-results",
            "4",
        ]
    )
    assert asyncio.run(cli.cmd_tool(args)) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 0
    lookup.assert_called_once_with(
        "1706.03762",
        negative_identifiers="",
        pool="all-cs",
        max_results=4,
        max_requests=8,
        timeout_seconds=30.0,
    )

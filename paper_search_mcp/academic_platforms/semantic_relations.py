"""Bounded Semantic Scholar metadata, one-hop citation graph, and recommendations.

Follows the same safety and budget contract as ``openalex_relations``:
- strict identifier validation (never guesses ambiguous paper titles),
- hard ceilings on results, pages, HTTP requests, and wall-clock time,
- credentials sent only via request headers and never leaked on redirects/errors,
- explicit errors for upstream HTTP/JSON/transport failures rather than empty lists.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
import time
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit

import requests

from .semantic import SemanticScholarRequestError

GRAPH_BASE_URL = "https://api.semanticscholar.org/graph/v1"
RECOMMENDATIONS_BASE_URL = "https://api.semanticscholar.org/recommendations/v1"

_HEX_PAPER_ID_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_DOI_RE = re.compile(r"^10\.\d{4,9}/[^\s\x00-\x1f\x7f?#]+$")
_ARXIV_NEW_RE = re.compile(r"^\d{4}\.\d{4,5}(?:v\d+)?$")
_ARXIV_OLD_RE = re.compile(r"^[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?$")
_DIGITS_RE = re.compile(r"^\d+$")
_PMCID_RE = re.compile(r"^PMC\d+$", re.IGNORECASE)
_ACL_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_CONTROL_RE = re.compile(r"[\s\x00-\x1f\x7f?#]")

_VALID_POOLS = {"all-cs", "recent"}
_MAX_SEED_IDS = 5

PAPER_DETAIL_FIELDS = (
    "paperId,corpusId,externalIds,url,title,abstract,year,publicationDate,"
    "venue,publicationVenue,journal,referenceCount,citationCount,"
    "influentialCitationCount,isOpenAccess,openAccessPdf,fieldsOfStudy,"
    "tldr,authors.authorId,authors.name,authors.affiliations,authors.hIndex,"
    "citationStyles"
)

_NESTED_PAPER_FIELDS = (
    "paperId",
    "externalIds",
    "url",
    "title",
    "abstract",
    "year",
    "publicationDate",
    "venue",
    "publicationVenue",
    "journal",
    "citationCount",
    "influentialCitationCount",
    "referenceCount",
    "isOpenAccess",
    "openAccessPdf",
    "fieldsOfStudy",
    "authors",
)

RECOMMENDATION_FIELDS = (
    "paperId,externalIds,url,title,abstract,year,publicationDate,venue,"
    "publicationVenue,journal,citationCount,influentialCitationCount,"
    "referenceCount,isOpenAccess,openAccessPdf,fieldsOfStudy,authors"
)


class SemanticScholarRelationError(SemanticScholarRequestError):
    """Raised when a Semantic Scholar graph/recommendation request fails."""


def normalize_semantic_identifier(identifier: str) -> str:
    """Normalize and strictly validate a Semantic Scholar paper identifier.

    Accepted forms:
    - 40-char hex Semantic Scholar paper ID
    - Prefixed IDs: DOI:, ARXIV:, PMID:, PMCID:, ACL:, MAG:, CorpusId:
    - Bare DOIs (``10.xxxx/...``) and arXiv IDs (``1706.03762`` / ``hep-th/9901001``)
    - Canonical URLs from ``doi.org``, ``dx.doi.org``, ``arxiv.org``, or
      ``semanticscholar.org/paper/.../<40-hex-id>`` (without query or fragment)

    Paper titles and arbitrary URLs are rejected to avoid ambiguous resolution
    and SSRF/path injection.
    """
    if not isinstance(identifier, str):
        raise ValueError("identifier must be a valid Semantic Scholar ID, DOI, or arXiv ID")
    value = identifier.strip()
    if not value:
        raise ValueError("identifier must not be empty")

    if value.lower().startswith(("https://", "http://")):
        parsed = urlsplit(value)
        host = parsed.netloc.lower()
        if parsed.query or parsed.fragment:
            raise ValueError("identifier URL must not contain a query or fragment")
        path = unquote(parsed.path).strip("/")
        if host in {"doi.org", "dx.doi.org"}:
            if not _DOI_RE.fullmatch(path):
                raise ValueError("expected a valid DOI path in doi.org URL")
            return f"DOI:{path}"
        if host in {"arxiv.org", "www.arxiv.org"}:
            match = re.fullmatch(r"(?:abs|pdf)/(.+?)(?:\.pdf)?", path)
            if not match:
                raise ValueError("expected an arxiv.org /abs/ or /pdf/ URL")
            arxiv_id = match.group(1)
            if not (_ARXIV_NEW_RE.fullmatch(arxiv_id) or _ARXIV_OLD_RE.fullmatch(arxiv_id)):
                raise ValueError("expected a valid arXiv ID in arxiv.org URL")
            return f"ARXIV:{arxiv_id}"
        if host in {"semanticscholar.org", "www.semanticscholar.org"}:
            segments = [seg for seg in path.split("/") if seg]
            if len(segments) >= 2 and segments[0] == "paper" and _HEX_PAPER_ID_RE.fullmatch(segments[-1]):
                return segments[-1].lower()
            raise ValueError("expected a semanticscholar.org /paper/.../<paperId> URL")
        raise ValueError(
            "identifier URL must be from doi.org, arxiv.org, or semanticscholar.org"
        )

    lower = value.lower()
    if lower.startswith("doi:"):
        raw = value[4:].strip()
        if not _DOI_RE.fullmatch(raw):
            raise ValueError("invalid DOI identifier")
        return f"DOI:{raw}"
    if lower.startswith("arxiv:"):
        raw = value[6:].strip()
        if not (_ARXIV_NEW_RE.fullmatch(raw) or _ARXIV_OLD_RE.fullmatch(raw)):
            raise ValueError("invalid arXiv identifier")
        return f"ARXIV:{raw}"
    if lower.startswith("pmid:"):
        raw = value[5:].strip()
        if not _DIGITS_RE.fullmatch(raw):
            raise ValueError("invalid PMID identifier")
        return f"PMID:{raw}"
    if lower.startswith("pmcid:"):
        raw = value[6:].strip()
        if _DIGITS_RE.fullmatch(raw):
            return f"PMCID:PMC{raw}"
        if _PMCID_RE.fullmatch(raw):
            return f"PMCID:{raw.upper()}"
        raise ValueError("invalid PMCID identifier")
    if lower.startswith("mag:"):
        raw = value[4:].strip()
        if not _DIGITS_RE.fullmatch(raw):
            raise ValueError("invalid MAG identifier")
        return f"MAG:{raw}"
    if lower.startswith("corpusid:"):
        raw = value[9:].strip()
        if not _DIGITS_RE.fullmatch(raw):
            raise ValueError("invalid CorpusId identifier")
        return f"CorpusId:{raw}"
    if lower.startswith("acl:"):
        raw = value[4:].strip()
        if not _ACL_RE.fullmatch(raw) or ".." in raw:
            raise ValueError("invalid ACL identifier")
        return f"ACL:{raw}"

    if _SAFE_CONTROL_RE.search(value):
        raise ValueError("use a canonical paper ID, DOI, or arXiv ID; paper titles are ambiguous")
    if _HEX_PAPER_ID_RE.fullmatch(value):
        return value.lower()
    if _DOI_RE.fullmatch(value):
        return f"DOI:{value}"
    if _ARXIV_NEW_RE.fullmatch(value) or _ARXIV_OLD_RE.fullmatch(value):
        return f"ARXIV:{value}"

    raise ValueError("use a canonical paper ID, DOI, or arXiv ID; paper titles are ambiguous")


def parse_identifier_list(identifiers: str, *, allow_empty: bool = False) -> list[str]:
    """Parse and normalize a comma-separated list of paper identifiers."""
    if not isinstance(identifiers, str):
        raise ValueError("identifiers must be a string")
    raw_items = [part.strip() for part in identifiers.split(",") if part.strip()]
    if not raw_items:
        if allow_empty:
            return []
        raise ValueError("at least one paper identifier is required")
    if len(raw_items) > _MAX_SEED_IDS:
        raise ValueError(f"at most {_MAX_SEED_IDS} identifiers are allowed per list")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        norm = normalize_semantic_identifier(item)
        if norm not in seen:
            seen.add(norm)
            normalized.append(norm)
    return normalized


def validate_timeout(timeout_seconds: float) -> None:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or not 0 < timeout_seconds <= 60
    ):
        raise ValueError("timeout_seconds must be greater than 0 and at most 60")


def validate_relation_options(
    max_results: int,
    max_pages: int,
    max_requests: int,
    timeout_seconds: float,
) -> None:
    for name, value, minimum, maximum in (
        ("max_results", max_results, 1, 500),
        ("max_pages", max_pages, 1, 5),
        ("max_requests", max_requests, 1, 8),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    validate_timeout(timeout_seconds)


def validate_recommendation_options(
    pool: str,
    max_results: int,
    max_requests: int,
    timeout_seconds: float,
) -> None:
    if not isinstance(pool, str) or pool not in _VALID_POOLS:
        raise ValueError(f"pool must be one of: {', '.join(sorted(_VALID_POOLS))}")
    for name, value, minimum, maximum in (
        ("max_results", max_results, 1, 500),
        ("max_requests", max_requests, 1, 8),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    validate_timeout(timeout_seconds)


@dataclass
class _Budget:
    max_requests: int
    seconds: float
    requests_made: int = 0
    deadline: float = field(init=False)

    def __post_init__(self) -> None:
        self.deadline = time.monotonic() + self.seconds

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise SemanticScholarRelationError("Semantic Scholar lookup exceeded its time budget")
        return remaining

    def request_json(
        self,
        searcher: Any,
        url: str,
        *,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        api_key = searcher.get_api_key()
        headers = {"x-api-key": api_key} if api_key else {}
        current_url = url
        current_params = params

        while True:
            remaining = self.remaining()
            if self.requests_made >= self.max_requests:
                raise SemanticScholarRelationError(
                    "Semantic Scholar lookup exhausted its request budget"
                )
            self.requests_made += 1
            try:
                if method == "POST":
                    response = searcher.session.post(
                        current_url,
                        params=current_params,
                        json=json_body,
                        headers=headers,
                        timeout=min(10.0, remaining),
                        allow_redirects=False,
                    )
                else:
                    response = searcher.session.get(
                        current_url,
                        params=current_params,
                        headers=headers,
                        timeout=min(10.0, remaining),
                        allow_redirects=False,
                    )
            except requests.RequestException as exc:
                raise SemanticScholarRelationError(
                    "Semantic Scholar lookup failed: network/timeout error"
                ) from exc

            try:
                self.remaining()
                if response.status_code in (301, 302, 307, 308):
                    target = urljoin(current_url, response.headers.get("Location", ""))
                    parts = urlsplit(target)
                    if (
                        parts.scheme != "https"
                        or parts.netloc != "api.semanticscholar.org"
                        or not parts.path.startswith(("/graph/v1/", "/recommendations/v1/"))
                        or parts.fragment
                    ):
                        raise SemanticScholarRelationError(
                            "Semantic Scholar returned an unsafe or unsupported redirect"
                        )
                    current_url = target
                    if parts.query:
                        current_params = None
                    continue

                if response.status_code == 404:
                    raise SemanticScholarRelationError(
                        "Semantic Scholar paper was not found (HTTP 404)"
                    )
                if response.status_code != 200:
                    # Never echo upstream response bodies or API keys.
                    raise SemanticScholarRelationError(
                        f"Semantic Scholar lookup failed (HTTP {response.status_code}); "
                        "check API access, key, or rate/request budget"
                    )
                try:
                    data = response.json()
                except ValueError as exc:
                    raise SemanticScholarRelationError(
                        "Semantic Scholar returned invalid JSON"
                    ) from exc
                self.remaining()
                if not isinstance(data, dict):
                    raise SemanticScholarRelationError(
                        "Semantic Scholar returned an invalid response object"
                    )
                return data
            finally:
                response.close()


def _extract_author_details(raw_authors: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_authors, list):
        return []
    details: list[dict[str, Any]] = []
    for author in raw_authors:
        if not isinstance(author, dict):
            continue
        entry: dict[str, Any] = {
            "author_id": author.get("authorId") or "",
            "name": author.get("name") or "",
        }
        affiliations = author.get("affiliations")
        if isinstance(affiliations, list) and affiliations:
            entry["affiliations"] = [str(a) for a in affiliations if a]
        h_index = author.get("hIndex")
        if isinstance(h_index, int) and not isinstance(h_index, bool):
            entry["h_index"] = h_index
        if entry["name"] or entry["author_id"]:
            details.append(entry)
    return details


def paper_details(
    searcher: Any,
    identifier: str,
    *,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Fetch rich metadata (venue, TLDR, influential citations, BibTeX, authors)."""
    validate_timeout(timeout_seconds)
    normalized = normalize_semantic_identifier(identifier)
    budget = _Budget(max_requests=3, seconds=timeout_seconds)
    encoded = quote(normalized, safe=":")
    data = budget.request_json(
        searcher,
        f"{GRAPH_BASE_URL}/paper/{encoded}",
        params={"fields": PAPER_DETAIL_FIELDS},
    )
    paper = searcher._parse_paper(data)
    if paper is None or not paper.paper_id:
        raise SemanticScholarRelationError("Semantic Scholar returned a malformed paper object")

    result = paper.to_dict()
    extra = paper.extra or {}
    result.update(
        {
            "venue": extra.get("venue", ""),
            "journal": extra.get("journal", ""),
            "tldr": extra.get("tldr", ""),
            "influential_citation_count": extra.get("influential_citation_count"),
            "reference_count": extra.get("reference_count"),
            "bibtex": extra.get("bibtex", ""),
            "author_details": _extract_author_details(data.get("authors")),
            "requests_made": budget.requests_made,
        }
    )
    return result


def related_papers(
    searcher: Any,
    identifier: str,
    direction: str,
    max_results: int = 10,
    *,
    include_contexts: bool = False,
    influential_only: bool = False,
    max_pages: int = 5,
    max_requests: int = 8,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Fetch one hop of Semantic Scholar citations or references with bounded budgets."""
    if direction not in {"citations", "references"}:
        raise ValueError("direction must be 'citations' or 'references'")
    if not isinstance(include_contexts, bool) or not isinstance(influential_only, bool):
        raise ValueError("include_contexts and influential_only must be booleans")
    validate_relation_options(max_results, max_pages, max_requests, timeout_seconds)
    normalized = normalize_semantic_identifier(identifier)

    nested_key = "citingPaper" if direction == "citations" else "citedPaper"
    field_list = ["isInfluential"]
    if include_contexts:
        field_list.extend(["contexts", "intents"])
    field_list.extend(f"{nested_key}.{name}" for name in _NESTED_PAPER_FIELDS)
    fields_param = ",".join(field_list)

    budget = _Budget(max_requests=max_requests, seconds=timeout_seconds)
    encoded = quote(normalized, safe=":")
    endpoint = f"{GRAPH_BASE_URL}/paper/{encoded}/{direction}"

    page_size = min(100, max_results * 2 if influential_only else max_results)
    papers: list[dict[str, Any]] = []
    seen: set[str] = set()
    pages = 0
    skipped = 0
    offset = 0
    next_offset: int | None = None
    stop_reason = "complete"

    for _ in range(max_pages):
        budget.remaining()
        if budget.requests_made >= max_requests:
            stop_reason = "request_budget"
            break

        data = budget.request_json(
            searcher,
            endpoint,
            params={"fields": fields_param, "limit": page_size, "offset": offset},
        )
        items = data.get("data")
        if not isinstance(items, list):
            raise SemanticScholarRelationError(
                "Semantic Scholar returned an invalid relationship page"
            )
        pages += 1
        raw_next = data.get("next")
        next_offset = raw_next if isinstance(raw_next, int) and not isinstance(raw_next, bool) else None

        for edge in items:
            if not isinstance(edge, dict):
                skipped += 1
                continue
            is_influential = bool(edge.get("isInfluential"))
            if influential_only and not is_influential:
                continue
            nested = edge.get(nested_key)
            if not isinstance(nested, dict):
                skipped += 1
                continue
            paper = searcher._parse_paper(nested)
            if paper is None or not paper.paper_id or not paper.title or paper.paper_id in seen:
                skipped += 1
                continue
            seen.add(paper.paper_id)
            record = paper.to_dict()
            extra = paper.extra or {}
            record["venue"] = extra.get("venue", "")
            record["influential_citation_count"] = extra.get("influential_citation_count")
            record["is_influential"] = is_influential
            if include_contexts:
                contexts = edge.get("contexts")
                intents = edge.get("intents")
                record["contexts"] = [str(c) for c in contexts if c] if isinstance(contexts, list) else []
                record["intents"] = [str(i) for i in intents if i] if isinstance(intents, list) else []
            papers.append(record)
            if len(papers) == max_results:
                break

        if len(papers) >= max_results:
            if next_offset is not None or len(items) >= page_size:
                stop_reason = "max_results"
            break
        if next_offset is None or not items:
            break
        offset = next_offset
    else:
        if next_offset is not None:
            stop_reason = "page_budget"

    budget.remaining()
    return {
        "paper_id": normalized,
        "direction": "citing" if direction == "citations" else "referenced",
        "papers": papers,
        "total": len(papers),
        "truncated": stop_reason != "complete",
        "stop_reason": stop_reason,
        "pages_fetched": pages,
        "requests_made": budget.requests_made,
        "skipped_results": skipped,
        "next_offset": next_offset,
    }


def _resolve_to_s2_paper_id(searcher: Any, budget: _Budget, normalized_id: str) -> str:
    if _HEX_PAPER_ID_RE.fullmatch(normalized_id):
        return normalized_id
    encoded = quote(normalized_id, safe=":")
    data = budget.request_json(
        searcher,
        f"{GRAPH_BASE_URL}/paper/{encoded}",
        params={"fields": "paperId"},
    )
    paper_id = data.get("paperId")
    if not isinstance(paper_id, str) or not _HEX_PAPER_ID_RE.fullmatch(paper_id):
        raise SemanticScholarRelationError(
            "Semantic Scholar seed response did not contain a valid paperId"
        )
    return paper_id.lower()


def recommended_papers(
    searcher: Any,
    positive_identifiers: str,
    *,
    negative_identifiers: str = "",
    pool: str = "all-cs",
    max_results: int = 10,
    max_requests: int = 8,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Fetch Semantic Scholar recommendations for one or more seed papers."""
    validate_recommendation_options(pool, max_results, max_requests, timeout_seconds)
    pos_ids = parse_identifier_list(positive_identifiers, allow_empty=False)
    neg_ids = parse_identifier_list(negative_identifiers, allow_empty=True)

    budget = _Budget(max_requests=max_requests, seconds=timeout_seconds)

    if len(pos_ids) == 1 and not neg_ids:
        encoded = quote(pos_ids[0], safe=":")
        data = budget.request_json(
            searcher,
            f"{RECOMMENDATIONS_BASE_URL}/papers/forpaper/{encoded}",
            params={
                "fields": RECOMMENDATION_FIELDS,
                "limit": max_results,
                "from": pool,
            },
        )
        effective_pool = pool
        resolved_pos = pos_ids
        resolved_neg: list[str] = []
    else:
        resolved_pos = [_resolve_to_s2_paper_id(searcher, budget, pid) for pid in pos_ids]
        resolved_neg = [_resolve_to_s2_paper_id(searcher, budget, pid) for pid in neg_ids]
        data = budget.request_json(
            searcher,
            f"{RECOMMENDATIONS_BASE_URL}/papers/",
            method="POST",
            params={"fields": RECOMMENDATION_FIELDS, "limit": max_results},
            json_body={
                "positivePaperIds": resolved_pos,
                "negativePaperIds": resolved_neg,
            },
        )
        effective_pool = "multi-seed"

    raw_papers = data.get("recommendedPapers")
    if not isinstance(raw_papers, list):
        raise SemanticScholarRelationError(
            "Semantic Scholar returned an invalid recommendations response"
        )

    papers: list[dict[str, Any]] = []
    seen: set[str] = set()
    skipped = 0
    for item in raw_papers:
        if not isinstance(item, dict):
            skipped += 1
            continue
        paper = searcher._parse_paper(item)
        if paper is None or not paper.paper_id or not paper.title or paper.paper_id in seen:
            skipped += 1
            continue
        seen.add(paper.paper_id)
        record = paper.to_dict()
        extra = paper.extra or {}
        record["venue"] = extra.get("venue", "")
        record["influential_citation_count"] = extra.get("influential_citation_count")
        papers.append(record)
        if len(papers) == max_results:
            break

    budget.remaining()
    return {
        "positive_paper_ids": resolved_pos,
        "negative_paper_ids": resolved_neg,
        "pool": effective_pool,
        "papers": papers,
        "total": len(papers),
        "requests_made": budget.requests_made,
        "skipped_results": skipped,
    }

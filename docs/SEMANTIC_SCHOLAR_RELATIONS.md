# Semantic Scholar metadata, citation graph, and recommendations

Semantic Scholar search and detail parsing now populate `Paper.extra` with
`venue`, `journal`, `tldr`, `influential_citation_count`, `reference_count`,
`year`, and `bibtex` (on detail lookups) directly from the existing API
responses, with no additional search-time HTTP requests.

Four read-only MCP tools expose bounded Semantic Scholar graph and
recommendation lookups (automatically mirrored via `paper-search tool`):

- `get_semantic_paper(identifier, timeout_seconds=30.0)`
- `get_semantic_citations(identifier, max_results=10, include_contexts=False,
  influential_only=False, max_pages=5, max_requests=8, timeout_seconds=30.0)`
- `get_semantic_references(identifier, max_results=10, include_contexts=False,
  influential_only=False, max_pages=5, max_requests=8, timeout_seconds=30.0)`
- `get_semantic_recommendations(positive_identifiers, negative_identifiers="",
  pool="all-cs", max_results=10, max_requests=8, timeout_seconds=30.0)`

## Identifier rules

Identifiers must be canonical:
- 40-character hex Semantic Scholar paper IDs,
- prefixed IDs (`DOI:`, `ARXIV:`, `PMID:`, `PMCID:`, `ACL:`, `MAG:`, `CorpusId:`),
- bare DOIs (`10.1038/nature14539`) or arXiv IDs (`1706.03762`, `hep-th/9901001`),
- canonical URLs from `doi.org`, `dx.doi.org`, `arxiv.org`, or
  `semanticscholar.org/paper/.../<paperId>` without query strings or fragments.

Paper titles and arbitrary URLs are rejected rather than guessed.

## Budgets, safety, and error contract

- Hard ceilings mirror `docs/OPENALEX_RELATIONSHIPS.md`: up to 500 results,
  5 pages, 8 HTTP requests, and 60 seconds wall-clock budget (smaller defaults:
  10 results, 30 seconds).
- `PAPER_SEARCH_MCP_SEMANTIC_SCHOLAR_API_KEY` (or `SEMANTIC_SCHOLAR_API_KEY`)
  is sent only via the `x-api-key` request header and never echoed in errors.
- Redirects are disabled by default and only followed to canonical
  `https://api.semanticscholar.org/graph/v1/` or `/recommendations/v1/` paths
  within the same request budget.
- No automatic retry sleeps are added in bounded relation/recommendation calls.
  HTTP 4xx/429/5xx, invalid JSON, malformed responses, and transport/timeout
  failures raise `SemanticScholarRelationError` rather than returning empty
  success. Page/request caps return explicit partial results with
  `truncated=true` and `stop_reason` (`complete`, `max_results`, `page_budget`,
  or `request_budget`).
- Multi-seed or negative-seed recommendations accept up to 5 comma-separated
  IDs per list, resolve non-hex IDs to canonical Semantic Scholar paper IDs
  within the same `max_requests` budget, and call the Recommendations `POST`
  endpoint. Single-seed recommendations call the `GET /forpaper/{id}` endpoint
  with `pool` (`all-cs` or `recent`).

## Verification

Offline deterministic tests live in `tests/test_semantic_relations.py` and run
in both `.github/workflows/ci.yml` and `.github/workflows/publish.yml`.

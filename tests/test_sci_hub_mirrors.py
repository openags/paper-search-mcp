"""Deterministic tests for automatic Sci-Hub mirror discovery (no network)."""
from unittest.mock import MagicMock, patch

from paper_search_mcp.academic_platforms import sci_hub_mirrors
from paper_search_mcp.academic_platforms.sci_hub import SciHubFetcher
from paper_search_mcp.academic_platforms.sci_hub_mirrors import (
    FALLBACK_MIRRORS,
    MirrorResolver,
    fetch_mirrors,
    parse_mirrors,
)

SAMPLE_PAGE = """
<script>
const mirrors = [
  { domain: 'sci-hub.al', http: 'http://sci-hub.al', https: 'https://sci-hub.al', www: 'https://www.sci-hub.al' },
  { domain: 'sci-hub.mk', http: 'http://sci-hub.mk', https: 'https://sci-hub.mk', www: 'https://www.sci-hub.mk' },
  { domain: 'sci-hub.al', http: 'http://sci-hub.al', https: 'https://sci-hub.al', www: 'https://www.sci-hub.al' },
];
</script>
"""


def test_parse_mirrors_extracts_dedupes_and_keeps_order():
    assert parse_mirrors(SAMPLE_PAGE) == ["https://sci-hub.al", "https://sci-hub.mk"]


def test_parse_mirrors_rejects_foreign_and_insecure_hosts():
    html = """
    { https: 'https://evil.example/sci-hub.se' },
    { https: 'http://sci-hub.se' },
    { https: 'https://sci-hub.se.evil.example' },
    { https: 'https://sci-hub.ru' },
    """
    assert parse_mirrors(html) == ["https://sci-hub.ru"]


def test_parse_mirrors_falls_back_to_bare_urls():
    html = '<a href="https://www.sci-hub.st/">x</a> <a href="https://sci-hub.ee">y</a>'
    assert parse_mirrors(html) == ["https://sci-hub.st", "https://sci-hub.ee"]


def test_fetch_mirrors_returns_empty_on_error_and_bad_status():
    with patch.object(sci_hub_mirrors.requests, "get", side_effect=OSError("down")):
        assert fetch_mirrors("https://example.test/") == []
    with patch.object(
        sci_hub_mirrors.requests, "get", return_value=MagicMock(status_code=503, text="")
    ):
        assert fetch_mirrors("https://example.test/") == []


def test_resolver_caches_and_orders_last_good_first():
    resolver = MirrorResolver(source_url="https://example.test/", ttl_seconds=3600)
    with patch.object(
        sci_hub_mirrors, "fetch_mirrors", return_value=["https://sci-hub.al", "https://sci-hub.mk"]
    ) as fetch:
        first = resolver.get_mirrors()
        resolver.get_mirrors()
        assert fetch.call_count == 1  # cached
    assert first[:2] == ["https://sci-hub.al", "https://sci-hub.mk"]
    assert all(m in first for m in FALLBACK_MIRRORS)

    resolver.mark_good("https://sci-hub.mk")
    assert resolver.get_mirrors()[0] == "https://sci-hub.mk"


def test_resolver_uses_static_fallback_when_discovery_fails():
    resolver = MirrorResolver(source_url="https://example.test/")
    with patch.object(sci_hub_mirrors, "fetch_mirrors", return_value=[]):
        assert resolver.get_mirrors() == FALLBACK_MIRRORS


def test_resolver_refreshes_after_ttl_expiry():
    resolver = MirrorResolver(source_url="https://example.test/", ttl_seconds=0)
    with patch.object(
        sci_hub_mirrors, "fetch_mirrors", return_value=["https://sci-hub.al"]
    ) as fetch:
        resolver.get_mirrors()
        resolver.get_mirrors()
    assert fetch.call_count == 2


def test_resolver_reads_source_from_environment(monkeypatch):
    monkeypatch.setenv("PAPER_SEARCH_MCP_SCIHUB_MIRROR_SOURCE", "https://list.example/")
    assert MirrorResolver().source_url == "https://list.example/"


def test_explicit_base_url_is_never_replaced(tmp_path):
    resolver = MagicMock()
    fetcher = SciHubFetcher(base_url="https://sci-hub.ru/", output_dir=str(tmp_path), resolver=resolver)
    assert fetcher.auto_mirror is False
    with patch.object(fetcher, "_download_from_base", return_value=None) as attempt:
        assert fetcher.download_pdf("10.1000/x") is None
    attempt.assert_called_once()
    resolver.get_mirrors.assert_not_called()
    assert fetcher.base_url == "https://sci-hub.ru"


def test_auto_mode_fails_over_and_remembers_working_mirror(tmp_path):
    resolver = MirrorResolver(source_url="https://example.test/")
    with patch.object(
        sci_hub_mirrors, "fetch_mirrors", return_value=["https://sci-hub.al", "https://sci-hub.mk"]
    ):
        fetcher = SciHubFetcher(base_url="auto", output_dir=str(tmp_path), resolver=resolver)
        tried = []

        def fake_attempt(identifier):
            tried.append(fetcher.base_url)
            return "paper.pdf" if fetcher.base_url == "https://sci-hub.mk" else None

        with patch.object(fetcher, "_download_from_base", side_effect=fake_attempt):
            assert fetcher.download_pdf("10.1000/x") == "paper.pdf"
        assert tried == ["https://sci-hub.al", "https://sci-hub.mk"]
        assert resolver.get_mirrors()[0] == "https://sci-hub.mk"


def test_auto_mode_returns_none_when_every_mirror_fails(tmp_path):
    resolver = MirrorResolver(source_url="https://example.test/")
    with patch.object(sci_hub_mirrors, "fetch_mirrors", return_value=[]):
        fetcher = SciHubFetcher(base_url="", output_dir=str(tmp_path), resolver=resolver)
        with patch.object(fetcher, "_download_from_base", return_value=None) as attempt:
            assert fetcher.download_pdf("10.1000/x") is None
    assert attempt.call_count == len(FALLBACK_MIRRORS)


def _blank_pdf_bytes():
    import io

    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_readable_pdf_check_accepts_valid_and_rejects_corrupt():
    from paper_search_mcp.academic_platforms.sci_hub import _is_readable_pdf

    good = _blank_pdf_bytes()
    assert _is_readable_pdf(good)
    assert not _is_readable_pdf(b"<html>not a pdf</html>")
    assert not _is_readable_pdf(b"%PDF-1.6\ngarbage with no structure")
    assert not _is_readable_pdf(good[: len(good) // 2])


def test_corrupt_pdf_is_discarded_and_not_saved(tmp_path):
    fetcher = SciHubFetcher(base_url="https://sci-hub.ru", output_dir=str(tmp_path))
    response = MagicMock(
        status_code=200,
        url="https://sci-hub.ru/x.pdf",
        content=b"%PDF-1.6\ngarbage",
        headers={"Content-Type": "application/pdf"},
    )
    with patch.object(fetcher, "_get_direct_url", return_value="https://sci-hub.ru/x.pdf"), patch.object(
        fetcher.session, "get", return_value=response
    ):
        assert fetcher.download_pdf("10.1000/x") is None
    assert list(tmp_path.iterdir()) == []


def test_valid_pdf_is_saved(tmp_path):
    fetcher = SciHubFetcher(base_url="https://sci-hub.ru", output_dir=str(tmp_path))
    response = MagicMock(
        status_code=200,
        url="https://sci-hub.ru/x.pdf",
        content=_blank_pdf_bytes(),
        headers={"Content-Type": "application/pdf"},
    )
    with patch.object(fetcher, "_get_direct_url", return_value="https://sci-hub.ru/x.pdf"), patch.object(
        fetcher.session, "get", return_value=response
    ):
        result = fetcher.download_pdf("10.1000/x")
    assert result and result.endswith(".pdf")

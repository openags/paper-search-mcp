import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from paper_search_mcp.path_safety import resolve_pdf_output_path


class TestPathSafety(unittest.TestCase):
    def test_allows_root_and_subdirectory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads"
            root.mkdir()
            with patch.dict(os.environ, {"PAPER_SEARCH_MCP_DOWNLOAD_ROOT": str(root)}):
                self.assertEqual(
                    resolve_pdf_output_path(str(root), "iacr_2025_1014.pdf"),
                    root.resolve() / "iacr_2025_1014.pdf",
                )
                self.assertEqual(
                    resolve_pdf_output_path(str(root / "nested"), "zenodo_12345.pdf"),
                    root.resolve() / "nested" / "zenodo_12345.pdf",
                )

    def test_rejects_escape_and_invalid_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads"
            outside = Path(tmp) / "outside"
            root.mkdir()
            outside.mkdir()
            with patch.dict(os.environ, {"PAPER_SEARCH_MCP_DOWNLOAD_ROOT": str(root)}):
                with self.assertRaises(ValueError):
                    resolve_pdf_output_path(str(outside), "paper.pdf")
                with self.assertRaises(ValueError):
                    resolve_pdf_output_path(str(root / ".." / "outside"), "paper.pdf")
                with self.assertRaises(ValueError):
                    resolve_pdf_output_path(str(root), "../evil.pdf")
                with self.assertRaises(ValueError):
                    resolve_pdf_output_path(str(root), "evil.txt")
                with self.assertRaises(ValueError):
                    resolve_pdf_output_path("   ", "paper.pdf")
                with self.assertRaises(ValueError):
                    resolve_pdf_output_path(f"{root}\x00x", "paper.pdf")

    def test_rejects_symlink_inside_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads"
            target = Path(tmp) / "outside"
            root.mkdir()
            target.mkdir()
            link = root / "link"
            try:
                os.symlink(target, link, target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink creation unavailable: {exc}")
            with patch.dict(os.environ, {"PAPER_SEARCH_MCP_DOWNLOAD_ROOT": str(root)}):
                with self.assertRaises(ValueError):
                    resolve_pdf_output_path(str(link), "paper.pdf")


if __name__ == "__main__":
    unittest.main()

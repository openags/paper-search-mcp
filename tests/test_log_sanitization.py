import unittest

from paper_search_mcp.utils import sanitize_log_value


class TestLogSanitization(unittest.TestCase):
    def test_escapes_crlf_and_tab(self):
        raw = "deep learning\r\nINFO:forged entry\tvalue"
        sanitized = sanitize_log_value(raw)
        self.assertNotIn("\r", sanitized)
        self.assertNotIn("\n", sanitized)
        self.assertNotIn("\t", sanitized)
        self.assertEqual(sanitized, r"deep learning\r\nINFO:forged entry\tvalue")

    def test_escapes_other_ascii_control_chars(self):
        raw = "query\x00\x1b[31m\x7f"
        sanitized = sanitize_log_value(raw)
        self.assertEqual(sanitized, r"query\x00\x1b[31m\x7f")

    def test_preserves_normal_text_and_unicode(self):
        raw = "PMC1234567 — transformer attention (2025)"
        self.assertEqual(sanitize_log_value(raw), raw)


if __name__ == "__main__":
    unittest.main()

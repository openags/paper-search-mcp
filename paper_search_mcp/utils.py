import re

_LOG_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def extract_doi(text: str) -> str:
    """Extract DOI from arbitrary text or URL if present."""
    if not text:
        return ""
    match = re.search(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", text, re.IGNORECASE)
    return match.group(0).rstrip(".,;)") if match else ""


def sanitize_log_value(value: object) -> str:
    """Escape CR/LF and other ASCII control characters before logging untrusted text."""
    def _escape(match: re.Match[str]) -> str:
        ch = match.group(0)
        if ch == "\r":
            return "\\r"
        if ch == "\n":
            return "\\n"
        if ch == "\t":
            return "\\t"
        return f"\\x{ord(ch):02x}"

    return _LOG_CONTROL_CHARS_RE.sub(_escape, str(value))

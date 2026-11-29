"""Automatic Sci-Hub mirror discovery.

Sci-Hub mirrors come and go, so a hard-coded domain stops working sooner or
later. This module fetches a public mirror-list page, extracts the advertised
domains, validates them, caches the result, and returns them in the order they
should be tried.

Safety properties:

* Only ``https://`` URLs whose host looks like ``sci-hub.<tld>`` (optionally
  ``www.``) are accepted, so a compromised or malformed list page cannot point
  the downloader at an arbitrary host.
* Discovery is only used when the caller opts in with ``base_url="auto"``.
  An explicit ``base_url`` is never replaced.
* Discovery failures never raise; a static fallback list is used instead.

Configuration (environment variables):

``PAPER_SEARCH_MCP_SCIHUB_MIRROR_SOURCE``
    URL of the mirror-list page (default: ``https://sci-hub.shop/``).
``PAPER_SEARCH_MCP_SCIHUB_MIRROR_TTL_SECONDS``
    How long a discovered list is cached in memory (default: 3600).
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import List, Optional
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

DEFAULT_MIRROR_SOURCE = "https://sci-hub.shop/"
DEFAULT_TTL_SECONDS = 3600
FALLBACK_MIRRORS: List[str] = [
    "https://sci-hub.se",
    "https://sci-hub.st",
    "https://sci-hub.ru",
]

_HOST_RE = re.compile(r"^(?:www\.)?sci-hub\.[a-z]{2,24}$")
# Matches the ``https: 'https://sci-hub.xx'`` entries in the list page's script.
_ENTRY_RE = re.compile(r"""https\s*:\s*['"](https://[^'"\s]+)['"]""", re.IGNORECASE)
# Fallback: any bare https URL pointing at a sci-hub host.
_URL_RE = re.compile(r"""https://(?:www\.)?sci-hub\.[a-z]{2,24}""", re.IGNORECASE)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def _normalize(url: str) -> Optional[str]:
    """Return a clean ``https://host`` origin for a valid mirror, else ``None``."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not _HOST_RE.match(host):
        return None
    return f"https://{host}"


def parse_mirrors(html: str) -> List[str]:
    """Extract valid, de-duplicated mirror origins from a mirror-list page.

    ``www.`` variants are collapsed onto the bare domain. The order of first
    appearance is preserved.
    """
    candidates = _ENTRY_RE.findall(html) or _URL_RE.findall(html)
    seen: set = set()
    mirrors: List[str] = []
    for raw in candidates:
        origin = _normalize(raw)
        if not origin:
            continue
        origin = origin.replace("https://www.", "https://", 1)
        if origin not in seen:
            seen.add(origin)
            mirrors.append(origin)
    return mirrors


def fetch_mirrors(source_url: str = DEFAULT_MIRROR_SOURCE, timeout: float = 10.0) -> List[str]:
    """Download ``source_url`` and parse the advertised mirrors.

    Returns an empty list on any network or parsing problem.
    """
    try:
        response = requests.get(
            source_url, headers={"User-Agent": _USER_AGENT}, timeout=timeout
        )
        if response.status_code != 200:
            logger.warning("Sci-Hub mirror list returned HTTP %s", response.status_code)
            return []
        return parse_mirrors(response.text)
    except Exception as exc:  # network errors must never break downloads
        logger.warning("Could not fetch Sci-Hub mirror list from %s: %s", source_url, exc)
        return []


class MirrorResolver:
    """Cached, thread-safe provider of ordered Sci-Hub mirror candidates."""

    def __init__(
        self,
        source_url: Optional[str] = None,
        ttl_seconds: Optional[float] = None,
    ) -> None:
        self._source_url = source_url
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._mirrors: List[str] = []
        self._fetched_at = 0.0
        self._last_good: Optional[str] = None

    @property
    def source_url(self) -> str:
        return (
            self._source_url
            or os.environ.get("PAPER_SEARCH_MCP_SCIHUB_MIRROR_SOURCE", "").strip()
            or DEFAULT_MIRROR_SOURCE
        )

    @property
    def ttl_seconds(self) -> float:
        if self._ttl_seconds is not None:
            return self._ttl_seconds
        try:
            return float(os.environ["PAPER_SEARCH_MCP_SCIHUB_MIRROR_TTL_SECONDS"])
        except (KeyError, ValueError):
            return DEFAULT_TTL_SECONDS

    def get_mirrors(self, force_refresh: bool = False) -> List[str]:
        """Return mirrors to try, most promising first.

        The last mirror that worked is moved to the front. Static fallbacks are
        appended so a failed discovery still yields usable candidates.
        """
        with self._lock:
            expired = (time.monotonic() - self._fetched_at) >= self.ttl_seconds
            if force_refresh or not self._mirrors or expired:
                discovered = fetch_mirrors(self.source_url)
                if discovered:
                    self._mirrors = discovered
                self._fetched_at = time.monotonic()

            ordered: List[str] = []
            for mirror in [self._last_good, *self._mirrors, *FALLBACK_MIRRORS]:
                if mirror and mirror not in ordered:
                    ordered.append(mirror)
            return ordered

    def mark_good(self, mirror: str) -> None:
        with self._lock:
            self._last_good = mirror


# Shared across fetchers so the list is fetched at most once per TTL.
default_resolver = MirrorResolver()

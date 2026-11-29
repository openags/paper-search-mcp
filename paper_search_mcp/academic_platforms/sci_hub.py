"""Sci-Hub downloader integration.

Simple wrapper adapted from scihub.py for downloading PDFs via Sci-Hub.
"""
import hashlib
import io
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from .sci_hub_mirrors import MirrorResolver, default_resolver

#: Pass this as ``base_url`` to discover working mirrors automatically.
AUTO_MIRROR = "auto"
#: Upper bound on mirrors tried per download in auto mode.
MAX_MIRROR_ATTEMPTS = 5


class _ErrorCollector(logging.Handler):
    """Collect ERROR-level records (pypdf logs corruption instead of raising)."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.records: list = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _is_readable_pdf(content: bytes, max_pages: int = 3) -> bool:
    """Return True if ``content`` parses as a PDF whose leading pages decode.

    Some mirrors occasionally serve files that carry a valid ``%PDF`` header
    but have broken streams (blank pages, zlib errors). Rejecting them lets the
    caller fail over to another mirror instead of saving an unusable file.
    """
    if not content.startswith(b"%PDF"):
        return False

    collector = _ErrorCollector()
    pypdf_logger = logging.getLogger("pypdf")
    pypdf_logger.addHandler(collector)
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(content))
        if len(reader.pages) == 0:
            return False
        for page in reader.pages[:max_pages]:
            contents = page.get_contents()
            if contents is not None:
                contents.get_data()
            page.extract_text()
        return not collector.records
    except Exception as exc:
        logging.debug("PDF readability check failed: %s", exc)
        return False
    finally:
        pypdf_logger.removeHandler(collector)


class SciHubFetcher:
    """Simple Sci-Hub PDF downloader."""

    def __init__(
        self,
        base_url: str = "https://sci-hub.se",
        output_dir: str = "./downloads",
        resolver: Optional[MirrorResolver] = None,
    ):
        """Initialize with Sci-Hub URL and output directory.

        Args:
            base_url: Mirror to use. Pass ``"auto"`` (or an empty string) to
                discover mirrors automatically and fail over between them.
                Any explicit URL is used as-is and never replaced.
            output_dir: Directory the PDFs are saved to.
            resolver: Mirror resolver override (mainly for tests).
        """
        base_url = (base_url or "").strip()
        self.auto_mirror = not base_url or base_url.lower() == AUTO_MIRROR
        self.resolver = resolver or default_resolver
        # In auto mode the real base_url is chosen per attempt.
        self.base_url = "" if self.auto_mirror else base_url.rstrip("/")
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.session = requests.Session()
        self.session.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.5',
            'Accept-Encoding': 'gzip, deflate',
            'DNT': '1',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
        }

    def download_pdf(self, identifier: str) -> Optional[str]:
        """Download a PDF from Sci-Hub using a DOI, PMID, or URL.

        Args:
            identifier: DOI, PMID, or URL to the paper

        Returns:
            Path to saved PDF or None on failure
        """
        if not identifier.strip():
            return None

        if not self.auto_mirror:
            return self._download_from_base(identifier)

        for mirror in self.resolver.get_mirrors()[:MAX_MIRROR_ATTEMPTS]:
            self.base_url = mirror
            logging.info("Trying Sci-Hub mirror %s", mirror)
            result = self._download_from_base(identifier)
            if result:
                self.resolver.mark_good(mirror)
                return result
        logging.error("All Sci-Hub mirrors failed for identifier: %s", identifier)
        return None

    def _download_from_base(self, identifier: str) -> Optional[str]:
        """Download ``identifier`` using the currently selected ``base_url``."""
        try:
            # Get direct URL to PDF
            pdf_url = self._get_direct_url(identifier)
            if not pdf_url:
                logging.error(f"Could not find PDF URL for identifier: {identifier}")
                return None

            # Download the PDF
            response = self.session.get(pdf_url, verify=False, timeout=30)
            
            if response.status_code != 200:
                logging.error(f"Failed to download PDF, status {response.status_code}")
                return None

            if response.headers.get('Content-Type') != 'application/pdf':
                logging.error("Response is not a PDF")
                return None

            if not _is_readable_pdf(response.content):
                logging.error("Downloaded PDF is corrupt or unreadable; discarding")
                return None

            # Generate filename and save
            filename = self._generate_filename(response, identifier)
            file_path = self.output_dir / filename
            
            with open(file_path, 'wb') as f:
                f.write(response.content)
                
            return str(file_path)

        except Exception as e:
            logging.error(f"Error downloading PDF for {identifier}: {e}")
            return None

    def _get_direct_url(self, identifier: str) -> Optional[str]:
        """Get the direct PDF URL from Sci-Hub."""
        try:
            # If it's already a direct PDF URL, return it
            if identifier.endswith('.pdf'):
                return identifier

            # Search on Sci-Hub
            search_url = f"{self.base_url}/{identifier}"
            response = self.session.get(search_url, verify=False, timeout=20)
            
            if response.status_code != 200:
                return None

            effective_url = str(getattr(response, 'url', '') or search_url)

            soup = BeautifulSoup(response.content, 'html.parser')
            
            # Check for article not found
            if "article not found" in response.text.lower():
                logging.warning("Article not found on Sci-Hub")
                return None

            # Look for embed tag with PDF (most common in modern Sci-Hub)
            embed = soup.find('embed', {'type': 'application/pdf'})
            logging.debug(f"Found embed tag: {embed}")
            if embed:
                src = embed.get('src') if hasattr(embed, 'get') else None
                logging.debug(f"Embed src: {src}")
                if src and isinstance(src, str):
                    pdf_url = urljoin(effective_url, src)
                    logging.debug(f"Returning PDF URL: {pdf_url}")
                    return pdf_url

            # Look for iframe with PDF (fallback)
            iframe = soup.find('iframe')
            if iframe:
                src = iframe.get('src') if hasattr(iframe, 'get') else None
                if src and isinstance(src, str):
                    return urljoin(effective_url, src)

            # Look for download button with onclick
            for button in soup.find_all('button'):
                onclick = button.get('onclick', '') if hasattr(button, 'get') else ''
                if isinstance(onclick, str) and 'pdf' in onclick.lower():
                    # Extract URL from onclick JavaScript
                    url_match = re.search(r"location\.href='([^']+)'", onclick)
                    if url_match:
                        url = url_match.group(1)
                        return urljoin(effective_url, url)

            # Look for direct download links
            for link in soup.find_all('a'):
                href = link.get('href', '') if hasattr(link, 'get') else ''
                if isinstance(href, str) and href and ('pdf' in href.lower() or href.endswith('.pdf')):
                    return urljoin(effective_url, href)

            return None

        except Exception as e:
            logging.error(f"Error getting direct URL for {identifier}: {e}")
            return None

    def _generate_filename(self, response: requests.Response, identifier: str) -> str:
        """Generate a unique filename for the PDF."""
        # Try to get filename from URL
        url_parts = response.url.split('/')
        if url_parts:
            name = url_parts[-1]
            # Remove view parameters
            name = re.sub(r'#view=(.+)', '', name)
            if name.endswith('.pdf'):
                # Generate hash for uniqueness
                pdf_hash = hashlib.md5(response.content).hexdigest()[:8]
                base_name = name[:-4]  # Remove .pdf
                return f"{pdf_hash}_{base_name}.pdf"

        # Fallback: use identifier
        clean_identifier = re.sub(r'[^\w\-_.]', '_', identifier)
        pdf_hash = hashlib.md5(response.content).hexdigest()[:8]
        return f"{pdf_hash}_{clean_identifier}.pdf"

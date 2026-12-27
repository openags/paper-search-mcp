"""Containment helpers for caller-supplied PDF download directories."""

from __future__ import annotations

import os
from pathlib import Path
import stat

from .config import get_env


def _download_root() -> Path:
    configured = get_env("DOWNLOAD_ROOT", "./downloads") or "./downloads"
    return Path(configured).expanduser().resolve(strict=False)


def _is_link_or_reparse(path: Path) -> bool:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    attributes = getattr(st, "st_file_attributes", 0)
    reparse_point = attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return (
        stat.S_ISLNK(st.st_mode)
        or bool(reparse_point)
        or getattr(path, "is_junction", lambda: False)()
    )


def resolve_pdf_output_path(save_path: str | os.PathLike[str], filename: str) -> Path:
    """Resolve a PDF destination strictly inside PAPER_SEARCH_MCP_DOWNLOAD_ROOT."""
    if not isinstance(filename, str) or not filename or "\x00" in filename:
        raise ValueError("filename must be a non-empty .pdf basename")
    if (
        "/" in filename
        or "\\" in filename
        or ":" in filename
        or filename in (".", "..")
        or Path(filename).suffix.lower() != ".pdf"
    ):
        raise ValueError("filename must be a plain .pdf basename without path separators")

    if not isinstance(save_path, (str, os.PathLike)):
        raise ValueError("save_path must be a directory path inside the download root")
    raw_save = os.fspath(save_path)
    if not isinstance(raw_save, str) or not raw_save.strip() or "\x00" in raw_save:
        raise ValueError("save_path must be a non-empty directory path inside the download root")

    root = _download_root()
    raw_dir = Path(raw_save).expanduser()
    target_dir = raw_dir.resolve(strict=False)
    if not target_dir.is_relative_to(root):
        raise ValueError(
            "save_path must be inside PAPER_SEARCH_MCP_DOWNLOAD_ROOT (default ./downloads)"
        )

    lexical_dir = raw_dir if raw_dir.is_absolute() else (Path.cwd() / raw_dir)
    lexical_norm = Path(os.path.normpath(os.fspath(lexical_dir)))
    if lexical_norm.is_relative_to(root):
        current = root
        for part in lexical_norm.relative_to(root).parts:
            current = current / part
            if _is_link_or_reparse(current):
                raise ValueError("Symlinks and junctions are not allowed in save_path")

    current = root
    for part in target_dir.relative_to(root).parts:
        current = current / part
        if _is_link_or_reparse(current):
            raise ValueError("Symlinks and junctions are not allowed in save_path")

    candidate = current / filename
    if _is_link_or_reparse(candidate):
        raise ValueError("Symlinks and junctions are not allowed in PDF paths")
    if not candidate.resolve(strict=False).is_relative_to(root):
        raise ValueError(
            "PDF path escapes PAPER_SEARCH_MCP_DOWNLOAD_ROOT (default ./downloads)"
        )
    return candidate

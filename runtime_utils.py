"""Shared runtime helpers for CLI scripts."""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path
from typing import Iterable, Optional


def configure_windows_stdio() -> None:
    """Best-effort UTF-8 configuration for Windows console streams."""
    if sys.platform != "win32":
        return
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        # Non-fatal: continue with default stream encoding.
        return


def read_text_file_strip(file_path: Path) -> Optional[str]:
    """Read text file and return stripped content if available."""
    if not file_path.exists():
        return None
    try:
        value = file_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return value or None


def load_api_key(env_keys: Iterable[str], fallback_file: Optional[Path] = None) -> Optional[str]:
    """Load API key from env vars first, then optional file."""
    for key in env_keys:
        value = os.environ.get(key)
        if value:
            return value

    if fallback_file is None:
        return None
    return read_text_file_strip(fallback_file)

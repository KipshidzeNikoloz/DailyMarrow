#!/usr/bin/env python3
"""Small shared text/time helpers used across modules."""

from __future__ import annotations

import datetime
import html
import re
import time
from email.utils import parsedate_to_datetime

_WS_RE = re.compile(r"\s+")


def now_iso() -> str:
    """Current UTC timestamp as an ISO-8601 ``...Z`` string."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def clean_text(value) -> str:
    """Collapse all whitespace runs and strip the result."""
    if value is None:
        return ""
    return _WS_RE.sub(" ", str(value)).strip()


def strip_html(value) -> str:
    """Convert a small HTML fragment to plain text, preserving line breaks."""
    text = str(value or "")
    if not text:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    lines = [clean_text(line) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def parse_iso_epoch(value) -> float | None:
    """Parse ISO-8601 or RFC-822 date strings (or numbers) to an epoch."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt is not None:
            return dt.timestamp()
    except (TypeError, ValueError, IndexError):
        pass
    return None

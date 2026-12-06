"""Helpers shared by the source adapters."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from ..model import to_utc

_MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def parse_date(value) -> datetime | None:
    """Best-effort conversion of the date formats feeds actually use to aware UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return to_utc(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _from_epoch(float(value))
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d{9,17}(\.\d+)?", text):
        return _from_epoch(float(text))
    # ISO 8601 (2026-12-01T10:00:00Z, 2026-12-01 10:00:00+02:00, 2026-12-01)
    iso = text.replace("Z", "+00:00").replace("z", "+00:00")
    iso = re.sub(r"(\.\d{6})\d+", r"\1", iso)                 # trim nanoseconds
    iso = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", iso)       # +0200 -> +02:00
    try:
        return to_utc(datetime.fromisoformat(iso))
    except ValueError:
        pass
    # RFC 822 (Tue, 01 Dec 2026 10:00:00 GMT)
    try:
        return to_utc(parsedate_to_datetime(text))
    except (TypeError, ValueError, IndexError):
        pass
    # "December 1, 2026" / "Dec 1 2026" / "1 December 2026" / "12/01/2026"
    m = re.search(r"([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", text)
    if m and m.group(1)[:3].lower() in _MONTHS:
        return _ymd(int(m.group(3)), _MONTHS[m.group(1)[:3].lower()], int(m.group(2)))
    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})", text)
    if m and m.group(2)[:3].lower() in _MONTHS:
        return _ymd(int(m.group(3)), _MONTHS[m.group(2)[:3].lower()], int(m.group(1)))
    m = re.fullmatch(r"(\d{4})[/.](\d{1,2})[/.](\d{1,2})", text)
    if m:
        return _ymd(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if m:   # US order
        return _ymd(int(m.group(3)), int(m.group(1)), int(m.group(2)))
    return None


def _ymd(y: int, mo: int, d: int) -> datetime | None:
    try:
        return datetime(y, mo, d, 12, 0, tzinfo=timezone.utc)
    except ValueError:
        return None


def _from_epoch(num: float) -> datetime | None:
    if num > 1e14:      # microseconds
        num /= 1e6
    elif num > 1e11:    # milliseconds
        num /= 1e3
    try:
        dt = datetime.fromtimestamp(num, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    if dt.year < 2000 or dt > datetime.now(timezone.utc) + timedelta(days=370):
        return None
    return dt


_PART = re.compile(r"^([^\[\]]*)\[([^=\]]+)=([^\]]*)\]$")


def dig(obj, path: str | None, default=None):
    """Walk dicts/lists with a dotted path. '' or None returns obj.

      data.items.0.title        plain keys and list indexes
      blades[type=grid].items   in the list `blades`, take the first element whose
                                `type` equals "grid" (use [type=grid] alone when the
                                current value already is the list)
    """
    if path is None or path == "":
        return obj
    cur = obj
    for part in str(path).split("."):
        m = _PART.match(part)
        if m:
            key, fkey, fval = m.group(1), m.group(2), m.group(3)
            if key:
                if not isinstance(cur, dict) or key not in cur:
                    return default
                cur = cur[key]
            if not isinstance(cur, list):
                return default
            for el in cur:
                if isinstance(el, dict) and str(el.get(fkey)) == fval:
                    cur = el
                    break
            else:
                return default
            continue
        if isinstance(cur, dict):
            if part not in cur:
                return default
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return default
        else:
            return default
    return cur


def first(obj, paths, default=None):
    """First non-empty value among several dotted paths (a string or a list of strings)."""
    if isinstance(paths, str):
        paths = [paths]
    for p in paths or []:
        v = dig(obj, p)
        if v not in (None, "", [], {}):
            return v
    return default


def absolute(url: str | None, base: str | None) -> str | None:
    import urllib.parse

    url = (url or "").strip()
    if not url:
        return None
    if url.startswith("//"):
        url = "https:" + url
    elif base and not re.match(r"[a-z][a-z0-9+.-]*:", url, re.I):
        url = urllib.parse.urljoin(base, url)
    return url if re.match(r"https?://", url, re.I) else None


def compile_filter(pattern):
    if not pattern:
        return None
    return re.compile(pattern, re.I)

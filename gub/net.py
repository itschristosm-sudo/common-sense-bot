"""Small HTTP helper on top of urllib: timeouts, retries, gzip and per-host politeness.

Standard library only, so the bot runs anywhere Python 3.10+ exists.
"""
from __future__ import annotations

import gzip
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field

USER_AGENT = "Mozilla/5.0 (compatible; GameUpdatesBot/1.0)"
DEFAULT_TIMEOUT = 20
MAX_BYTES = 8_000_000
MIN_TRY = 1.0               # never start a request with less time than this left before the deadline

# host -> (max parallel requests, minimum seconds between request starts)
HOST_RULES = {
    "api.steampowered.com": (4, 0.12),
    "store.steampowered.com": (2, 0.35),
    "steamcommunity.com": (1, 1.0),
    "discord.com": (1, 0.0),
}
DEFAULT_RULE = (2, 0.4)


class FetchError(Exception):
    """A request failed for good (after retries)."""

    def __init__(self, message: str, status: int | None = None, url: str | None = None):
        super().__init__(message)
        self.status = status
        self.url = url


class OutOfTime(FetchError):
    """The run's time budget ran out before this request could finish."""


# Each run gives its sources a time budget: a site that is slow today is skipped and asked
# again next run, instead of holding up every other source (and the billed minutes).
_local = threading.local()


def set_deadline(at: float | None) -> None:
    """Requests made from the calling thread give up at this time.monotonic() value (None: no limit)."""
    _local.deadline = at


def time_left() -> float | None:
    """Seconds left before the calling thread's deadline, or None when it has none."""
    at = getattr(_local, "deadline", None)
    return None if at is None else at - time.monotonic()


@dataclass
class Response:
    url: str
    status: int
    headers: dict = field(default_factory=dict)
    body: bytes = b""

    def text(self, encoding: str | None = None) -> str:
        enc = encoding
        if not enc:
            m = re.search(r"charset=([\w.:-]+)", self.headers.get("content-type", ""), re.I)
            enc = m.group(1) if m else "utf-8"
        try:
            out = self.body.decode(enc, errors="replace")
        except LookupError:
            out = self.body.decode("utf-8", errors="replace")
        return out.lstrip("﻿")

    def json(self):
        return json.loads(self.text("utf-8"))


class _Host:
    def __init__(self, max_parallel: int, min_interval: float):
        self.sem = threading.BoundedSemaphore(max_parallel)
        self.lock = threading.Lock()
        self.next_at = 0.0
        self.min_interval = min_interval


_hosts: dict[str, _Host] = {}
_hosts_lock = threading.Lock()


def _host_for(url: str) -> _Host:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    with _hosts_lock:
        h = _hosts.get(host)
        if h is None:
            par, gap = HOST_RULES.get(host, DEFAULT_RULE)
            h = _hosts[host] = _Host(par, gap)
        return h


def _wait_turn(h: _Host) -> None:
    with h.lock:
        now = time.monotonic()
        start = max(now, h.next_at)
        h.next_at = start + h.min_interval
    delay = start - now
    if delay > 0:
        time.sleep(delay)


def _decode_body(raw: bytes, encoding: str) -> bytes:
    enc = (encoding or "").lower()
    try:
        if "gzip" in enc:
            return gzip.decompress(raw)
        if "deflate" in enc:
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
    except (OSError, EOFError, zlib.error) as exc:
        raise FetchError(f"could not decompress response: {exc}") from exc
    return raw


def _socket_of(resp):
    try:
        return resp.fp.raw._sock            # http.client.HTTPResponse over a socket file
    except AttributeError:
        return None


def _read_limited(resp, max_bytes: int, url: str) -> bytes:
    """Read the body piece by piece (one receive at a time), stopping at max_bytes and at the
    deadline: before each receive the socket may wait only for the time that is left, so a
    slow trickle cannot hold the run past its budget."""
    chunks, size = [], 0
    sock = _socket_of(resp)
    read = getattr(resp, "read1", None) or resp.read
    while True:
        left = time_left()
        if left is not None:
            if left <= 0:
                raise OutOfTime(f"out of time while reading {url}", url=url)
            if sock is not None:
                try:
                    sock.settimeout(max(0.05, left))
                except OSError:
                    pass
        chunk = read(65536)
        if not chunk:
            return b"".join(chunks)
        size += len(chunk)
        if size > max_bytes:
            raise FetchError(f"response larger than {max_bytes} bytes", url=url)
        chunks.append(chunk)
        if resp.isclosed():                 # the whole body is in: never drop it for being late
            return b"".join(chunks)


def _retry_after(headers: dict, default: float) -> float:
    value = headers.get("retry-after", "")
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return default


def fetch(
    url: str,
    *,
    headers: dict | None = None,
    data: bytes | None = None,
    method: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = 2,
    max_bytes: int = MAX_BYTES,
    ok_statuses: tuple = (),
    max_retry_wait: float = 20.0,
) -> Response:
    """GET (or send) a URL and return the response.

    Raises FetchError for network trouble and for HTTP errors, except statuses
    listed in ok_statuses (those come back as a normal Response, e.g. 304).
    With a deadline set for the calling thread (set_deadline) it raises OutOfTime
    instead of waiting, retrying or reading past it.
    """
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise FetchError(f"unsupported URL scheme: {scheme!r}", url=url)

    hdrs = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate",
        "Accept-Language": "en-US,en;q=0.9",
    }
    for k, v in (headers or {}).items():
        if v is None:
            hdrs.pop(k, None)
        else:
            hdrs[k] = v

    host = _host_for(url)
    # A POST that failed in transit may still have been processed (a Discord message
    # created): never send it twice. 429 is safe to repeat (the request was refused).
    idempotent = (method or ("POST" if data is not None else "GET")).upper() != "POST"
    last_error: FetchError | None = None
    out_of_time = False
    waited = False                      # just slept for a 429's Retry-After: no extra pause
    for attempt in range(retries + 1):
        if attempt and not waited:
            pause = min(max_retry_wait, 1.5 * attempt)
            left = time_left()
            if left is not None and left < pause + MIN_TRY:
                out_of_time = True
                break
            time.sleep(pause)
        waited = False
        left = time_left()
        if left is not None and (left < MIN_TRY or not host.sem.acquire(timeout=left)):
            out_of_time = True
            break
        if left is None:
            host.sem.acquire()
        try:
            _wait_turn(host)
            left = time_left()
            if left is not None and left < MIN_TRY:
                out_of_time = True
                break
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout if left is None else min(timeout, left)) as resp:
                    raw = _read_limited(resp, max_bytes, url)
                    rh = {k.lower(): v for k, v in resp.headers.items()}
                    body = _decode_body(raw, rh.get("content-encoding", ""))
                    return Response(url=resp.geturl(), status=resp.status, headers=rh, body=body)
            except urllib.error.HTTPError as exc:
                rh = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
                try:
                    raw = exc.read(max_bytes)
                except Exception:  # noqa: BLE001 - body is optional on errors
                    raw = b""
                try:
                    body = _decode_body(raw, rh.get("content-encoding", ""))
                except FetchError:
                    body = raw
                if exc.code in ok_statuses:
                    return Response(url=url, status=exc.code, headers=rh, body=body)
                last_error = FetchError(f"HTTP {exc.code} for {url}", status=exc.code, url=url)
                if exc.code == 429:
                    wait = _retry_after(rh, 5.0)
                    left = time_left()
                    if wait > max_retry_wait or attempt >= retries:
                        break
                    if left is not None and left < wait + MIN_TRY:
                        out_of_time = True
                        break
                    time.sleep(wait)
                    waited = True
                    continue
                if exc.code >= 500 and attempt < retries and idempotent:
                    continue
                break
            except FetchError as exc:
                last_error = exc
                break
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
                reason = getattr(exc, "reason", None) or exc.__class__.__name__
                last_error = FetchError(f"network error for {url}: {reason}", url=url)
                if not idempotent:
                    break
                continue
        finally:
            host.sem.release()
    if out_of_time:
        after = f" (last try: {last_error})" if last_error else ""
        raise OutOfTime(f"out of time for {url}{after}", url=url)
    raise last_error or FetchError(f"request failed: {url}", url=url)


def get_text(url: str, **kwargs) -> str:
    return fetch(url, **kwargs).text()


def get_json(url: str, **kwargs):
    resp = fetch(url, **kwargs)
    try:
        return resp.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise FetchError(f"invalid JSON from {url}: {exc}", status=resp.status, url=url) from exc

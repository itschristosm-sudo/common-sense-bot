"""What the bot remembers between runs: which items it already posted, per source.

The file only changes when something real happened (new items, failures crossing a
threshold, board edits), so committing it from a scheduled job stays quiet.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone

VERSION = 1
MAX_SEEN = 400          # remembered item ids per source
MAX_TITLES = 60         # remembered title fingerprints per game


def fingerprint(title: str) -> str:
    """Loose title key used to catch the same article arriving from two sources."""
    t = (title or "").lower()
    t = re.sub(r"&[a-z]+;", " ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())[:120]


class State:
    def __init__(self, path: str | None = None, data: dict | None = None):
        self.path = path
        self.data = data or {"version": VERSION, "sources": {}, "games": {}, "board": {}}
        self.data.setdefault("sources", {})
        self.data.setdefault("games", {})
        self.data.setdefault("board", {})
        self._dirty = False

    # ------------------------------------------------------------------ load / save

    @classmethod
    def load(cls, path: str) -> "State":
        if not os.path.exists(path):
            return cls(path)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError(f"state file {path} is not a JSON object")
        st = cls(path, data)
        # older files: every known source gets a start time (used to keep its backlog quiet)
        now = int(time.time())
        for entry in st.data["sources"].values():
            if isinstance(entry, dict) and "seen" in entry and "since" not in entry:
                entry["since"] = now
                st._dirty = True
        # older files: bare title fingerprints get a time, so recent posts still count as duplicates
        for entry in st.data["games"].values():
            titles = entry.get("titles") if isinstance(entry, dict) else None
            if titles and any(not isinstance(t, list) for t in titles):
                entry["titles"] = [t if isinstance(t, list) else [str(t), now] for t in titles]
                st._dirty = True
        return st

    @property
    def dirty(self) -> bool:
        return self._dirty

    def touch(self) -> None:
        self._dirty = True

    def save(self, force: bool = False) -> bool:
        if not self.path or not (self._dirty or force):
            return False
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(self.data, fh, ensure_ascii=False, indent=1, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        self._dirty = False
        return True

    # ------------------------------------------------------------------ sources

    def source(self, source_id: str) -> dict:
        return self.data["sources"].get(source_id) or {}

    def is_known_source(self, source_id: str) -> bool:
        """True once the source has been read successfully at least once (its backlog is handled)."""
        return "seen" in (self.data["sources"].get(source_id) or {})

    def seen(self, source_id: str, uid: str) -> bool:
        return uid in (self.data["sources"].get(source_id, {}).get("seen") or [])

    def mark_seen(self, source_id: str, uids) -> None:
        uids = [u for u in uids if u]
        entry = self.data["sources"].setdefault(source_id, {})
        seen = entry.setdefault("seen", [])
        known = set(seen)
        added = False
        for uid in uids:
            if uid not in known:
                seen.append(uid)
                known.add(uid)
                added = True
        if len(seen) > MAX_SEEN:
            del seen[: len(seen) - MAX_SEEN]
            added = True
        if added:
            self._dirty = True

    def register_source(self, source_id: str, now: int | None = None) -> None:
        entry = self.data["sources"].setdefault(source_id, {})
        if "seen" not in entry:
            entry["seen"] = []
            entry["since"] = int(now if now is not None else time.time())
            self._dirty = True

    def source_since(self, source_id: str) -> int | None:
        """When the bot started watching this source (unix seconds), if known."""
        value = (self.data["sources"].get(source_id) or {}).get("since")
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def note_ok(self, source_id: str) -> None:
        entry = self.data["sources"].get(source_id)
        if entry and entry.get("fails"):
            entry.pop("fails", None)
            entry.pop("error", None)
            entry.pop("failing_since", None)
            self._dirty = True

    def note_fail(self, source_id: str, error: str, now: datetime | None = None) -> int:
        """Count a failed fetch. Returns the consecutive failure count.
        (Does not make the source "known": its backlog is still handled on the first good read.)"""
        entry = self.data["sources"].setdefault(source_id, {})
        fails = int(entry.get("fails") or 0) + 1
        entry["fails"] = fails
        # keep the file stable: only store details at 1, 5, 25, 100 ... failures
        if fails in (1, 5, 25, 100, 500):
            entry["error"] = (error or "")[:200]
            entry.setdefault("failing_since", (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%MZ"))
            self._dirty = True
        return fails

    def prune_sources(self, keep_ids) -> int:
        keep = set(keep_ids)
        gone = [sid for sid in self.data["sources"] if sid not in keep]
        for sid in gone:
            del self.data["sources"][sid]
        if gone:
            self._dirty = True
        return len(gone)

    # ------------------------------------------------------------------ games

    @staticmethod
    def _title_entry(entry) -> tuple[str, int]:
        if isinstance(entry, list) and entry:
            try:
                return str(entry[0]), int(entry[1]) if len(entry) > 1 else 0
            except (TypeError, ValueError):
                return str(entry[0]), 0
        return str(entry), 0          # old files stored bare fingerprints

    def title_seen(self, game: str, title: str, within_seconds: float | None = None, now: float | None = None) -> bool:
        """Was an update with this title posted for this game recently? Recurring titles
        ("Scheduled Maintenance", "Update") count only inside the window."""
        fp = fingerprint(title)
        if not fp:
            return False
        now = now if now is not None else time.time()
        for raw in self.data["games"].get(game, {}).get("titles") or []:
            efp, ts = self._title_entry(raw)
            if efp == fp and (within_seconds is None or ts >= now - within_seconds):
                return True
        return False

    def remember_title(self, game: str, title: str, now: float | None = None) -> None:
        fp = fingerprint(title)
        if not fp:
            return
        ts = int(now if now is not None else time.time())
        entry = self.data["games"].setdefault(game, {})
        titles = [t for t in entry.get("titles") or [] if self._title_entry(t)[0] != fp]
        titles.append([fp, ts])
        if len(titles) > MAX_TITLES:
            del titles[: len(titles) - MAX_TITLES]
        entry["titles"] = titles
        self._dirty = True

    def latest(self, game: str) -> dict | None:
        return self.data["games"].get(game, {}).get("latest")

    def set_latest(self, game: str, info: dict) -> None:
        entry = self.data["games"].setdefault(game, {})
        cur = entry.get("latest") or {}
        if (info.get("ts") or 0) >= (cur.get("ts") or 0) and info != cur:
            entry["latest"] = info
            self._dirty = True

    # ------------------------------------------------------------------ board

    @property
    def board(self) -> dict:
        return self.data["board"]

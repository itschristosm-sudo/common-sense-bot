"""Shared data types."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

# Update kinds. "promo" is marketing noise (sales, streams, merch) and is skipped by default.
KINDS = ("maintenance", "hotfix", "patch", "major", "event", "news", "promo")

KIND_LABELS = {
    "patch": ("\U0001F6E0️", "PATCH NOTES"),
    "hotfix": ("\U0001F527", "HOTFIX"),
    "major": ("\U0001F680", "MAJOR UPDATE"),
    "maintenance": ("⏱️", "MAINTENANCE"),
    "event": ("\U0001F389", "EVENT / SEASON"),
    "news": ("\U0001F4F0", "NEWS"),
    "promo": ("\U0001F6D2", "PROMO"),
}


@dataclass
class Item:
    """One update from one source, already cleaned for Discord."""

    uid: str                      # stable id inside its source
    title: str
    url: str
    published: datetime | None = None   # timezone-aware UTC
    body: str = ""                # Discord markdown (may be only a teaser until enriched)
    image: str | None = None
    kind: str | None = None       # hint from the source; the classifier has the last word
    tags: tuple = ()
    source_label: str = ""        # shown in the embed footer, e.g. "Steam"
    alt_uids: tuple = ()          # other ids of the same item (bridges two id spaces of one source)
    detail: dict | None = None    # adapter-private data for enrich(): fetch the full text when posting
    stub: bool = False            # known to exist but not read yet: never posted, only remembered
    ignore: bool = False          # read, but filtered out (include/exclude): remembered, never posted

    def sort_key(self) -> float:
        if self.published is None:
            return 0.0
        return self.published.timestamp()

    def all_uids(self) -> list:
        return [u for u in (self.uid, *self.alt_uids) if u]


@dataclass
class Game:
    key: str
    name: str
    genre: str
    sources: list = field(default_factory=list)   # list[SourceSpec]
    icon: str | None = None
    role: str | None = None       # key into settings["roles"]
    short: str | None = None      # short name for the pinned index
    enabled: bool = True
    skip_kinds: tuple = ("promo",)
    icon_appid: int | None = None # use this Steam app's icon as the avatar


@dataclass
class SourceSpec:
    id: str                       # stable id used as the state key
    game: str                     # game key
    type: str                     # adapter name
    options: dict = field(default_factory=dict)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)

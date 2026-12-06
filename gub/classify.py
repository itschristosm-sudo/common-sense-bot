"""Decide what kind of update an item is: maintenance, hotfix, patch, major, event, news or promo.

"promo" covers marketing and noise (sales, merch, award campaigns, ban lists, esports match
days, streams) and is skipped by default.
"""
from __future__ import annotations

import re

_F = re.I

MAINTENANCE = re.compile(
    r"\b(maintenance|downtime|server\s+(?:restart|outage|issues?|status)|servers?\s+(?:are\s+|will\s+be\s+)?(?:down|offline)"
    r"|scheduled\s+(?:restart|downtime)|service\s+(?:interruption|outage)|realm\s+restarts?)\b",
    _F,
)
HOTFIX = re.compile(r"\bhot\s*-?\s*fix(?:es|ed)?\b", _F)
MAJOR = re.compile(r"\bmajor\s+update\b", _F)
PATCH = re.compile(
    r"\b(patch\s*notes?|update\s*notes?|release\s*notes?|change\s*-?\s*logs?|title\s+update|balance\s+(?:changes?|update|patch|adjustments?)"
    r"|bug\s*-?\s*fix(?:es)?|content\s+update|game\s+update|client\s+update|server\s+update|small\s+update|minor\s+update"
    r"|patch\s+v?\d|update\s+v?\d+(?:\.\d+)+|update\s+summary|build\s+\d{3,}|v(?:er(?:sion)?)?\.?\s?\d+(?:\.\d+)+"
    r"|\d+\.\d+(?:\.\d+)*\s+(?:patch|update|notes)|known\s+issues|dev(?:eloper)?\s+notes|tuning\s+(?:update|changes)"
    r"|ptr\s+(?:patch|update|notes)|pbe\s+(?:patch|update)|experimental\s+(?:update|branch|build))\b"
    r"|\bupdate(?:\s+(?:released|is\s+live|now\s+live))?\s*[!.]?\s*$"
    r"|(?<!community\s)\bupdate\s*[\-–—:|]\s",
    _F,
)
NOISE = re.compile(
    r"\b(crackdown|ban\s*(?:wave|list|report)s?|bans?\s+(?:notice|announcement)s?|banned\s+(?:accounts?|players?)"
    r"|notice\s+of\s+penalt(?:y|ies)|penalt(?:y|ies)\s+(?:notice|list|report)s?|account\s+restrictions?|cheat(?:ers|ing)\s+(?:report|bans?)"
    r"|steam\s+awards?|nominat(?:e|ed|ion|ions)|labor\s+of\s+love|vote\s+for|game\s+of\s+the\s+year|screenshot\s+(?:contest|competition)"
    r"|twitch\s+drops?|survey|merch(?:andise)?|soundtrack|vinyl|plush|cosplay|fan\s*-?\s*art|esports?|grand\s+finals?|tournament"
    r"|championship|day\s+\d+\s+(?:is\s+)?live|watch\s+party|livestream|live\s+stream|dev\s*stream"
    r"|shop\s+new|at\s+the\s+[\w\s]{0,24}\bstore)\b",
    _F,
)
PROMO = re.compile(
    r"\b(sale|discount|giveaway|sweepstakes|bundle|skin\s+(?:shop|sale)|store\s+rotation|item\s+shop"
    r"|weekly\s+(?:deals|shop)|community\s+(?:spotlight|creations|showcase|highlights?)|wallpapers?|creator\s+(?:program|spotlight)"
    r"|\d\s*for\s*\d)\b"
    r"|\d{1,3}\s?%\s*off\b|\bsave\s+(?:up\s+to\s+)?\d{1,3}\s?%|-\d{1,3}\s?%",
    _F,
)
EVENT = re.compile(
    r"\b(season\s+\d+|new\s+season|pre-?season|battle\s*pass|double\s+xp|2\s*xp|free\s+weekend|free\s+to\s+play\s+weekend"
    r"|road\s*map|now\s+(?:live|available)|out\s+now|is\s+live|launch(?:es|ed|ing)?|release\s+date|expansion|dlc|anniversary"
    r"|collab(?:oration)?|limited[- ]time|event|early\s+access|open\s+beta|closed\s+beta|playtest|pre-?load|reveal(?:ed)?|trailer)\b",
    _F,
)

_VALID = {"maintenance", "hotfix", "patch", "major", "event", "news", "promo"}
_PATCH_TAGS = {"patchnotes", "patch", "gameupdates", "updates", "update", "releasenotes", "changelog", "patchnote"}


def classify(title: str, tags=(), hint: str | None = None, default: str = "news") -> str:
    """Return the update kind for a title.

    `hint` comes from the source (Steam's event type, a feed that only carries patch notes,
    a status page) and is trusted for patch/major/hotfix/maintenance; the title refines it.
    """
    title = title or ""
    tagset = {str(t).lower().replace(" ", "").replace("_", "").replace("-", "") for t in (tags or ())}
    hint = hint if hint in _VALID else None

    if MAINTENANCE.search(title) or tagset & {"maintenance", "status", "serverstatus"}:
        return "maintenance"
    if HOTFIX.search(title) or tagset & {"hotfix", "hotfixes"}:
        return "hotfix"
    if hint in ("patch", "major", "hotfix", "maintenance"):
        return hint
    if MAJOR.search(title):
        return "major"
    if PATCH.search(title) or tagset & _PATCH_TAGS:
        return "patch"
    if NOISE.search(title):
        return "promo"
    if PROMO.search(title) and not EVENT.search(title):
        return "promo"
    if hint in ("event", "promo"):
        return hint
    if EVENT.search(title) or tagset & {"event", "events", "season"}:
        return "event"
    if hint == "news":
        return "news"
    return default if default in _VALID else "news"

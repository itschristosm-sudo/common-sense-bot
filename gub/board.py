"""The pinned index: one message per channel, one embed per genre, every tracked game.

Games with an update in the last few days are bold and link to their latest post; the
rest are listed plainly. The message is edited in place, so the pin stays valid. When
the text gets too long for Discord the index drops detail step by step instead of
growing a second message.

state.board = {"channels": {channel key: {"message": id, "hash": digest}}}. Older state
files had one board at the top level; a run with a single webhook keeps using it, and it is
retired (left as it is in the old channel) once every genre has its own channel.
"""
from __future__ import annotations

import hashlib
import json
import time

from .config import Config
from .discord import ANY, DiscordError, as_hookset
from .model import KIND_LABELS
from .state import State

MAX_TOTAL = 5800            # Discord allows 6000 characters across all embeds of a message
MAX_DESC = 4000
TITLE = "\U0001F5C2️ GAME UPDATES INDEX"
INTRO = ("Every game this channel follows. **Bold** = updated in the last {days} days; tap it to jump "
         "to the post. Search the channel for a game's name to see its history.")

# detail levels, richest first: (link recent games, show relative time, recent window factor)
LEVELS = [
    {"link": True, "time": True, "window": 1.0},
    {"link": True, "time": False, "window": 1.0},
    {"link": True, "time": False, "window": 0.5},
    {"link": True, "time": False, "window": 0.25},
    {"link": False, "time": False, "window": 1.0},
]


def _name(game) -> str:
    return (game.short or game.name).replace("[", "(").replace("]", ")").replace("*", "")


def _entry(game, latest: dict | None, level: dict, cutoff: float) -> str:
    name = _name(game)
    if not latest or float(latest.get("ts") or 0) < cutoff:
        return name
    emoji = KIND_LABELS.get(latest.get("kind") or "news", KIND_LABELS["news"])[0]
    url = str(latest.get("url") or "")
    text = f"[{name}]({url})" if level["link"] and url.startswith("http") and len(url) < 300 else name
    out = f"{emoji} **{text}**"
    if level["time"] and latest.get("ts"):
        out += f" <t:{int(latest['ts'])}:R>"
    return out


def _embeds(cfg: Config, state: State, level: dict, now: float, genres=None) -> list[dict]:
    days = float(cfg.settings.get("board", {}).get("recent_days", 7))
    cutoff = now - days * level["window"] * 86400
    embeds = []
    for gkey, genre in cfg.settings["genres"].items():
        if genres is not None and gkey not in genres:
            continue
        games = [g for g in cfg.enabled_games if g.genre == gkey]
        if not games:
            continue
        def sort_key(g):
            latest = state.latest(g.key) or {}
            recent = float(latest.get("ts") or 0) >= cutoff
            return (0 if recent else 1, -float(latest.get("ts") or 0) if recent else 0, _name(g).lower())
        games.sort(key=sort_key)
        parts = [_entry(g, state.latest(g.key), level, cutoff) for g in games]
        title = f"{genre.get('emoji', '')} {str(genre.get('plural') or genre.get('label') or gkey).upper()} · {len(games)}".strip()
        embeds.append({"title": title, "description": " · ".join(parts), "color": int(genre.get("color", 0x95A5A6))})
    return embeds


def _size(embeds: list[dict]) -> int:
    return sum(len(e.get("title", "")) + len(e.get("description", "")) + len((e.get("footer") or {}).get("text", ""))
               for e in embeds)


def _intro(cfg: Config, genres) -> dict:
    days = int(cfg.settings.get("board", {}).get("recent_days", 7))
    text = INTRO.format(days=days)
    if genres is not None and len(genres) == 1:
        role = cfg.genre_role(genres[0])
        welcome = cfg.settings.get("welcome_channel")
        if role and welcome:
            text += (f"\n\nWant a ping for patch notes, hotfixes and big updates? "
                     f"Pick <@&{role}> in <#{welcome}>.")
    return {"title": TITLE, "description": text, "color": 0xB00000}


def render(cfg: Config, state: State, now: float | None = None, genres=None) -> dict:
    """The index message; `genres` limits it to the genres of one channel."""
    now = now or time.time()
    intro = _intro(cfg, genres)
    footer = {"text": "Updated automatically • times are shown in your own time zone"}
    chosen = None
    for level in LEVELS:
        embeds = _embeds(cfg, state, level, now, genres)
        if _size(embeds) + _size([intro]) + len(footer["text"]) <= MAX_TOTAL and all(
                len(e["description"]) <= MAX_DESC for e in embeds):
            chosen = embeds
            break
    if chosen is None:                    # still too long: shorten the longest lists
        chosen = _embeds(cfg, state, LEVELS[-1], now, genres)
        while _size(chosen) + _size([intro]) + len(footer["text"]) > MAX_TOTAL:
            longest = max(chosen, key=lambda e: len(e["description"]))
            longest["description"] = longest["description"][: int(len(longest["description"]) * 0.85)].rsplit(" · ", 1)[0] + " …"
    chosen = chosen[:9]                   # Discord allows 10 embeds; the intro takes one
    if chosen:
        chosen[-1]["footer"] = footer
    return {"username": "Game Updates", "embeds": [intro] + chosen, "allowed_mentions": {"parse": []}}


def _digest(payload: dict) -> str:
    return hashlib.sha1(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def boards(state: State, hooks=None) -> dict:
    """{channel key: {"message", "hash"}}. An older single board (top level) is kept under ANY;
    when this run has exactly one webhook it becomes that channel's board, so it is still edited
    (and `board --init` can replace it). With several channels refresh() retires it."""
    b = state.board
    store = b.setdefault("channels", {})
    if "message" in b or "hash" in b:
        store[ANY] = {k: b.pop(k) for k in ("message", "hash") if k in b}
        state.touch()
    if hooks is not None and ANY in store and ANY not in hooks.hooks and len(hooks.hooks) == 1:
        only = next(iter(hooks.hooks))
        if not (store.get(only) or {}).get("message"):
            store[only] = store[ANY]
        store.pop(ANY)
        state.touch()
    return store


def init(cfg: Config, state: State, hook, log=print, keys=None, only_missing: bool = False) -> dict:
    """Post the index message of each channel. Returns {channel key: message id}; pin them in Discord."""
    hooks = as_hookset(hook, cfg)
    store = boards(state, hooks)
    out = {}
    for key, h in hooks.items():
        if keys is not None and key not in keys:
            continue
        if only_missing and (store.get(key) or {}).get("message"):
            continue
        payload = render(cfg, state, genres=hooks.genres_for(key))
        body = dict(payload)
        body["flags"] = 4096              # silent
        resp = h.send(body)
        mid = str(resp.get("id") or "")
        out[key] = mid
        if not h.dry_run:
            store[key] = {"message": mid, "hash": _digest(payload)}
            state.touch()
            state.save()
        log(f"  index posted in {key}: message {mid}")
    return out


def refresh(cfg: Config, state: State, hook, log=print) -> int:
    """Edit each channel's index message if its content changed. Returns the number of edits."""
    if not cfg.settings.get("board", {}).get("enabled", True):
        return 0
    hooks = as_hookset(hook, cfg)
    store = boards(state, hooks)
    if ANY in store and ANY not in hooks.hooks:
        # the old single-channel index, now that every channel has its own (boards() already
        # handed it to the channel of a single-webhook run)
        old = store.pop(ANY)
        state.touch()
        log(f"  the old single index (message {old.get('message')}) is retired: each channel has its own now")
    edits = 0
    for key, h in hooks.items():
        entry = store.get(key) or {}
        mid = entry.get("message")
        if not mid:
            continue
        payload = render(cfg, state, genres=hooks.genres_for(key))
        digest = _digest(payload)
        if digest == entry.get("hash"):
            continue
        try:
            h.edit(mid, payload)
        except DiscordError as exc:
            if exc.status == 404:
                log(f"  index message {mid} in {key} no longer exists: run `python -m gub board --init --missing` "
                    f"(or Run workflow > board-init) to post a new one, then pin it")
                store.pop(key, None)
                state.touch()
                continue
            raise
        entry["hash"] = digest
        store[key] = entry
        state.touch()
        edits += 1
    return edits

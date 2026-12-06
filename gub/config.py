"""Load and validate the catalog (config/games.json), settings and webhook secrets."""
from __future__ import annotations

import hashlib
import json
import os
import re

from .model import Game, SourceSpec

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEBHOOK_RE = re.compile(r"^https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+$")

DEFAULT_SETTINGS = {
    "channel": "updates",           # legacy single channel (webhook key) when a genre has no channel of its own
    "channels": {},                 # genre -> webhook key (default: the genre's own key)
    "roles": {},                    # role key -> role id, for games with their own "role"
    "genre_roles": {},              # genre -> role id, pinged for that genre's updates
    "ping_kinds": None,             # kinds that ping (None: every kind)
    "post_style": "classic",        # "classic" or "card" (reads like a post: big picture, short text)
    "welcome_channel": None,        # channel id where members pick their ping roles
    "genres": {
        "other": {"label": "Other", "plural": "Other games", "emoji": "\U0001F3B2", "color": 0x95A5A6},
    },
    "skip_kinds": ["promo"],
    "max_age_days": 10,             # never post anything older than this
    "bootstrap": {"days": 4, "max_per_game": 1},
    "limits": {
        "max_posts_per_run": 30,
        "max_items_per_source": 4,
        "fetch_items": 12,
        "workers": 20,
        "enrich": 30,
        "fetch_seconds": 25,        # time budget for reading all sources (slower ones wait for the next run)
        "enrich_seconds": 10,       # time budget for fetching full article texts
        "excerpt": {"patch": 900, "hotfix": 650, "major": 700, "maintenance": 420, "event": 420, "news": 320, "promo": 200},
    },
    "board": {"enabled": True, "recent_days": 7},
    "post_gap_seconds": 1.1,
    "default_avatar": None,
}


class ConfigError(Exception):
    pass


def _read_json(path: str):
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"missing file: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from exc


def _merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def source_id(game_key: str, src: dict) -> str:
    """Stable id for one source entry; survives reordering of the catalog."""
    kind = str(src.get("type", "")).lower()
    if src.get("source_id"):
        ident = str(src["source_id"])
    elif kind == "steam" and src.get("appid") is not None:
        ident = str(src["appid"])
    else:
        basis = str(src.get("url") or json.dumps(src, sort_keys=True))
        ident = hashlib.sha1(basis.encode("utf-8")).hexdigest()[:10]
    return f"{game_key}/{kind}/{ident}"


class Config:
    def __init__(self, settings: dict, games: list[Game]):
        self.settings = settings
        self.games = games
        self.by_key = {g.key: g for g in games}

    @property
    def enabled_games(self) -> list[Game]:
        return [g for g in self.games if g.enabled]

    def genre(self, key: str) -> dict:
        genres = self.settings["genres"]
        return genres.get(key) or genres.get("other") or {"label": key, "plural": key, "emoji": "", "color": 0x95A5A6}

    def role_id(self, game: Game) -> str | None:
        """The role pinged for this game: its own role if it has one, else its genre's role."""
        rid = ""
        if game.role:
            rid = str(self.settings.get("roles", {}).get(game.role) or "")
        if not rid:
            rid = str((self.settings.get("genre_roles") or {}).get(game.genre) or "")
        return rid if rid.isdigit() else None

    def ping_role(self, game: Game, kind: str) -> str | None:
        """The role to ping for an update of this kind, or None (settings.ping_kinds)."""
        kinds = self.settings.get("ping_kinds")
        if kinds is not None and kind not in kinds:
            return None
        return self.role_id(game)

    def genre_role(self, genre: str) -> str | None:
        rid = str((self.settings.get("genre_roles") or {}).get(genre) or "")
        return rid if rid.isdigit() else None

    def all_source_ids(self) -> list[str]:
        return [s.id for g in self.games for s in g.sources]


def load_config(root: str | None = None, known_types=None) -> Config:
    root = root or ROOT
    settings = _merge(DEFAULT_SETTINGS, _read_json(os.path.join(root, "config", "settings.json")))
    raw = _read_json(os.path.join(root, "config", "games.json"))
    entries = raw.get("games") if isinstance(raw, dict) else raw
    if not isinstance(entries, list) or not entries:
        raise ConfigError("config/games.json must contain a non-empty list of games")

    problems: list[str] = []
    games: list[Game] = []
    seen_keys: set[str] = set()
    seen_sources: set[str] = set()
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            problems.append(f"game #{i} is not an object")
            continue
        key = str(e.get("key") or "").strip()
        name = str(e.get("name") or "").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", key):
            problems.append(f"game #{i} ({name or '?'}): key must be lowercase letters, digits and dashes")
            continue
        if key in seen_keys:
            problems.append(f"duplicate game key: {key}")
            continue
        seen_keys.add(key)
        if not name:
            problems.append(f"{key}: missing name")
        genre = str(e.get("genre") or "other")
        if genre not in settings["genres"]:
            problems.append(f"{key}: unknown genre {genre!r}")
        role = e.get("role")
        if role and role not in settings.get("roles", {}):
            problems.append(f"{key}: role {role!r} is not defined in settings.roles")
        specs = []
        for j, s in enumerate(e.get("sources") or []):
            if not isinstance(s, dict) or not s.get("type"):
                problems.append(f"{key}: source #{j} needs a type")
                continue
            stype = str(s["type"]).lower()
            if known_types is not None and stype not in known_types:
                problems.append(f"{key}: unknown source type {stype!r}")
                continue
            sid = source_id(key, s)
            if sid in seen_sources:
                problems.append(f"{key}: duplicate source {sid}")
                continue
            seen_sources.add(sid)
            opts = {k: v for k, v in s.items() if k not in ("type",)}
            specs.append(SourceSpec(id=sid, game=key, type=stype, options=opts))
        if not specs and e.get("enabled", True):
            problems.append(f"{key}: no usable sources")
        icon_appid = e.get("icon_appid")
        if icon_appid is None:
            icon_appid = next((s.options.get("appid") for s in specs if s.type == "steam"), None)
        try:
            icon_appid = int(icon_appid) if icon_appid is not None else None
        except (TypeError, ValueError):
            problems.append(f"{key}: icon_appid must be a number")
            icon_appid = None
        games.append(
            Game(
                key=key,
                name=name or key,
                genre=genre,
                sources=specs,
                icon=e.get("icon") or None,
                role=role or None,
                short=e.get("short") or None,
                enabled=bool(e.get("enabled", True)),
                skip_kinds=tuple(e.get("skip_kinds", settings.get("skip_kinds", ["promo"]))),
                icon_appid=icon_appid,
            )
        )
    for genre, rid in (settings.get("genre_roles") or {}).items():
        if genre not in settings["genres"]:
            problems.append(f"genre_roles: unknown genre {genre!r}")
        if not str(rid).isdigit():
            problems.append(f"genre_roles: {genre!r} needs a numeric role id")
    for genre in (settings.get("channels") or {}):
        if genre not in settings["genres"]:
            problems.append(f"channels: unknown genre {genre!r}")
    if settings.get("post_style") not in ("classic", "card"):
        problems.append("post_style must be \"classic\" or \"card\"")
    if problems:
        raise ConfigError("catalog problems:\n  - " + "\n  - ".join(problems))
    return Config(settings, games)


def load_webhooks(root: str | None = None) -> dict:
    """Webhook URLs by channel key. Looked up in this order:

    1. env DISCORD_WEBHOOKS  (JSON object, or one bare URL meaning {"updates": url})
    2. env GUB_WEBHOOKS_FILE (path to a JSON object)
    3. ../secrets/game-updates-webhooks.json next to the project folder (local runs)
    """
    root = root or ROOT
    raw = os.environ.get("DISCORD_WEBHOOKS", "").strip()
    data = None
    if raw:
        if raw.startswith("{"):
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ConfigError("DISCORD_WEBHOOKS is not valid JSON") from exc
        else:
            data = {"updates": raw}
    else:
        path = os.environ.get("GUB_WEBHOOKS_FILE", "").strip() or os.path.join(os.path.dirname(root), "secrets", "game-updates-webhooks.json")
        if os.path.exists(path):
            data = _read_json(path)
    if not isinstance(data, dict) or not data:
        raise ConfigError("no Discord webhook configured (set DISCORD_WEBHOOKS or GUB_WEBHOOKS_FILE)")
    out = {}
    for key, url in data.items():
        url = str(url).strip()
        if not WEBHOOK_RE.match(url):
            raise ConfigError(f"webhook {key!r} is not a Discord webhook URL")
        out[str(key)] = url
    return out

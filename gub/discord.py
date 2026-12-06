"""Discord webhook client: build messages inside Discord's limits, post, edit, respect rate limits."""
from __future__ import annotations

import json
import re
import time

from .model import KIND_LABELS
from .net import FetchError, fetch
from .textfmt import ELLIPSIS, clean_title

MAX_EMBEDS = 10
MAX_TOTAL = 6000          # characters across all embeds of one message
MAX_DESC = 4096
MAX_TITLE = 256
MAX_CONTENT = 2000
MAX_NAME = 80
SUPPRESS_NOTIFICATIONS = 4096


class DiscordError(Exception):
    def __init__(self, message: str, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class WebhookGone(DiscordError):
    """The webhook was deleted or its token is wrong: nothing can be posted."""


def webhook_name(name: str) -> str:
    """Discord refuses webhook names that contain 'discord' or 'clyde'."""
    name = re.sub(r"discord", "Dіscord", name or "", flags=re.I)   # Cyrillic i
    name = re.sub(r"clyde", "Cӏyde", name, flags=re.I)
    name = re.sub(r"\s+", " ", name).strip()
    if len(name) > MAX_NAME:
        name = name[: MAX_NAME - 1].rstrip() + ELLIPSIS
    return name or "Game Updates"


def embed_size(embed: dict) -> int:
    n = len(embed.get("title") or "") + len(embed.get("description") or "")
    n += len((embed.get("footer") or {}).get("text") or "") + len((embed.get("author") or {}).get("name") or "")
    for f in embed.get("fields") or []:
        n += len(f.get("name") or "") + len(f.get("value") or "")
    return n


def _valid_url(url: str | None) -> bool:
    return bool(url) and bool(re.match(r"https?://[^\s<>\"]+$", url)) and len(url) <= 2000


READ_MORE = {"patch": "Read the full patch notes", "hotfix": "Read the full hotfix notes",
             "major": "Read the full update notes", "maintenance": "See the status page"}


def build_embed(*, game_name: str, genre: dict, kind: str, title: str, url: str, description: str,
                image: str | None, source_label: str, published=None, style: str = "classic",
                icon_url: str | None = None) -> dict:
    """One update as an embed. style "classic": label line, small picture on the side.
    style "card": reads like a post - the game as the author, a big picture under the text,
    a short summary and a link to the full notes."""
    emoji, label = KIND_LABELS.get(kind, KIND_LABELS["news"])
    genre_text = (genre.get("emoji", "") + " " + genre.get("label", "")).strip() if genre.get("label") else ""
    embed: dict = {
        "title": clean_title(title, MAX_TITLE) or "Update",
        "color": int(genre.get("color", 0x95A5A6)) & 0xFFFFFF,
    }
    if _valid_url(url):
        embed["url"] = url
    if style == "card":
        author: dict = {"name": f"{game_name} · {emoji} {label}"[:256]}
        if _valid_url(icon_url):
            author["icon_url"] = icon_url
        embed["author"] = author
        text = description or ""
        if _valid_url(url):
            link = f"[{READ_MORE.get(kind, 'Read more')} ↗]({url})"
            room = MAX_DESC - len(link) - 2
            text = (text[:room].rstrip() + "\n\n" + link) if text else link
        if text:
            embed["description"] = text[:MAX_DESC]
        if _valid_url(image):
            embed["image"] = {"url": image}
        footer = " • ".join(x for x in (genre_text, source_label) if x)
    else:
        embed["author"] = {"name": (f"{emoji} {label}" + (f" · {genre_text}" if genre_text else ""))[:256]}
        if description:
            embed["description"] = description[:MAX_DESC]
        if _valid_url(image):
            embed["thumbnail"] = {"url": image}
        footer = " • ".join(x for x in (game_name, source_label) if x)
    if footer:
        embed["footer"] = {"text": footer[:2048]}
    if published is not None:
        embed["timestamp"] = published.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    return embed


def pack_messages(*, username: str, avatar_url: str | None, embeds: list[dict], content: str = "",
                  role_id: str | None = None, silent: bool = False) -> list[dict]:
    """Split embeds over as many messages as Discord's limits require."""
    groups: list[list[dict]] = []
    cur: list[dict] = []
    size = 0
    for e in embeds:
        s = embed_size(e)
        if cur and (len(cur) >= MAX_EMBEDS or size + s > MAX_TOTAL):
            groups.append(cur)
            cur, size = [], 0
        cur.append(e)
        size += s
    if cur:
        groups.append(cur)
    out = []
    for i, group in enumerate(groups):
        payload: dict = {"username": webhook_name(username), "embeds": group, "allowed_mentions": {"parse": []}}
        if _valid_url(avatar_url):
            payload["avatar_url"] = avatar_url
        if i == 0 and content:
            payload["content"] = content[:MAX_CONTENT]
            if role_id:
                payload["allowed_mentions"] = {"parse": [], "roles": [str(role_id)]}
        if silent:
            payload["flags"] = SUPPRESS_NOTIFICATIONS
        out.append(payload)
    return out


def strip_images(payload: dict) -> dict:
    clone = json.loads(json.dumps(payload))
    clone.pop("avatar_url", None)
    for e in clone.get("embeds") or []:
        e.pop("thumbnail", None)
        e.pop("image", None)
    return clone


def minimal(payload: dict) -> dict:
    """Last resort when Discord keeps rejecting a message: titles and links only."""
    clone = strip_images(payload)
    clone.pop("username", None)
    for e in clone.get("embeds") or []:
        for k in list(e):
            if k not in ("title", "url", "color", "timestamp"):
                e.pop(k)
    return clone


class Webhook:
    def __init__(self, url: str, *, dry_run: bool = False, gap: float = 1.1, log=print, sleep=time.sleep):
        self.url = url.rstrip("/")
        self.dry_run = dry_run
        self.gap = gap
        self.log = log
        self.sleep = sleep
        self._last = 0.0
        self._info: dict | None = None
        self.sent = 0

    # ------------------------------------------------------------------ plumbing

    def _hide(self, text: str) -> str:
        return text.replace(self.url, "<webhook>")

    def _request(self, method: str, url: str, payload: dict | None = None) -> dict:
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        for _attempt in range(6):
            wait = self._last + self.gap - time.monotonic()
            if wait > 0 and method != "GET":
                self.sleep(wait)
            try:
                resp = fetch(url, data=data, method=method, headers=headers, retries=0 if method == "POST" else 2,
                             ok_statuses=(400, 401, 403, 404, 429), max_retry_wait=5)
            except FetchError as exc:
                raise DiscordError(self._hide(str(exc)), status=exc.status) from None
            self._last = time.monotonic()
            text = resp.text("utf-8") if resp.body else ""
            if resp.status == 429:
                delay = 2.0
                try:
                    delay = float(json.loads(text).get("retry_after", delay))
                except (ValueError, AttributeError, TypeError):
                    try:
                        delay = float(resp.headers.get("retry-after", delay))
                    except ValueError:
                        pass
                self.sleep(min(delay + 0.3, 60))
                continue
            if resp.status in (401, 403, 404):
                # 404 on a message route means the message is gone, not the webhook
                if resp.status == 404 and "/messages/" in url and "Unknown Webhook" not in text:
                    raise DiscordError("message not found", status=404, body=text[:300])
                raise WebhookGone(f"webhook rejected the request (HTTP {resp.status})", status=resp.status, body=text[:300])
            if resp.status == 400:
                raise DiscordError("Discord rejected the message (HTTP 400)", status=400, body=text[:600])
            if resp.headers.get("x-ratelimit-remaining") == "0":
                try:
                    self.sleep(min(float(resp.headers.get("x-ratelimit-reset-after", "1")) + 0.1, 30))
                except ValueError:
                    self.sleep(1.0)
            if not text:
                return {}
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {}
        raise DiscordError("rate limited too many times in a row", status=429)

    # ------------------------------------------------------------------ api

    def info(self) -> dict:
        if self._info is None:
            if self.dry_run and not self.url.startswith("https://"):
                self._info = {}
            else:
                data = self._request("GET", self.url)
                self._info = {k: data.get(k) for k in ("id", "name", "channel_id", "guild_id")}
        return self._info

    def jump_link(self, message_id: str) -> str | None:
        info = self.info()
        if info.get("guild_id") and info.get("channel_id") and message_id:
            return f"https://discord.com/channels/{info['guild_id']}/{info['channel_id']}/{message_id}"
        return None

    def send(self, payload: dict) -> dict:
        """Post one message. Falls back to simpler versions if Discord rejects it."""
        if self.dry_run:
            self.sent += 1
            return {"id": None, "dry_run": True}
        attempts = (payload, strip_images(payload), minimal(payload))
        last: DiscordError | None = None
        for i, body in enumerate(attempts):
            try:
                out = self._request("POST", self.url + "?wait=true", body)
                self.sent += 1
                if i:
                    self.log(f"  note: message accepted only after simplifying it (step {i})")
                return out
            except WebhookGone:
                raise
            except DiscordError as exc:
                if exc.status != 400:
                    raise
                last = exc
        raise last or DiscordError("could not send message")

    def edit(self, message_id: str, payload: dict) -> dict:
        if self.dry_run:
            return {"id": message_id, "dry_run": True}
        body = {k: v for k, v in payload.items() if k in ("content", "embeds", "allowed_mentions")}
        return self._request("PATCH", f"{self.url}/messages/{message_id}", body)

    def delete(self, message_id: str) -> None:
        if not self.dry_run:
            self._request("DELETE", f"{self.url}/messages/{message_id}")


ANY = "*"


class HookSet:
    """The webhooks of a run, one per channel key, and which channel each game goes to.

    settings["channels"] maps a genre to a channel key; by default a genre goes to the
    channel of the same name. The legacy single channel (settings["channel"]) takes a genre
    only when it is the one and only webhook, so with several channels a missing or misspelled
    key is reported instead of quietly landing in a leftover channel.
    A HookSet made from one webhook (key ANY) sends everything there."""

    def __init__(self, hooks: dict, cfg=None):
        self.hooks = dict(hooks)
        self.cfg = cfg
        self.missing: list[str] = []     # genres with games but no webhook (set by the CLI)
        self.gone: list[str] = []        # channel keys whose webhook was deleted (set by the CLI)

    @classmethod
    def single(cls, hook) -> "HookSet":
        return cls({ANY: hook})

    @property
    def dry_run(self) -> bool:
        return bool(self.hooks) and all(getattr(h, "dry_run", False) for h in self.hooks.values())

    @property
    def broken(self) -> list[str]:
        """What keeps some updates from being posted: genres without a webhook, deleted webhooks."""
        return [f"no webhook for {g}" for g in self.missing] + [f"webhook gone for {k}" for k in self.gone]

    def items(self):
        return list(self.hooks.items())

    def key_for_genre(self, genre: str) -> str | None:
        if ANY in self.hooks:
            return ANY
        settings = self.cfg.settings if self.cfg is not None else {}
        wanted = (settings.get("channels") or {}).get(genre) or genre
        if wanted in self.hooks:
            return wanted
        legacy = settings.get("channel")
        if legacy in self.hooks and len(self.hooks) == 1:
            return legacy
        return None

    def key_for(self, game) -> str | None:
        return self.key_for_genre(game.genre)

    def for_game(self, game):
        key = self.key_for(game)
        return self.hooks.get(key) if key is not None else None

    def genres_for(self, key: str) -> list[str]:
        """The genres whose games are posted to this channel, in settings order."""
        genres = list((self.cfg.settings.get("genres") or {}).keys()) if self.cfg is not None else []
        if key == ANY:
            return genres
        return [g for g in genres if self.key_for_genre(g) == key]


def as_hookset(hook_or_set, cfg=None) -> HookSet:
    if isinstance(hook_or_set, HookSet):
        if hook_or_set.cfg is None:
            hook_or_set.cfg = cfg
        return hook_or_set
    hs = HookSet.single(hook_or_set)
    hs.cfg = cfg
    return hs

"""Steam: the developer's own announcements for each app.

Main path, one request per ten apps: the store's event calendar. It is the freshest source
and carries the event type, the cover image and the full text. If that fails, each app
falls back to the documented ISteamNews API. Both paths share an id ("t<post time>"), so
switching between them never re-posts anything.

Options: appid (required), label (footer, default "Steam"), include / exclude (title regex).
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
from datetime import datetime, timezone

from ..model import Item
from ..net import FetchError, get_json, time_left
from ..textfmt import bbcode_images, bbcode_to_md, clean_title, plain, text_to_md
from .common import compile_filter

STORE = "https://store.steampowered.com"
CAL = (STORE + "/events/ajaxgetusereventcalendarrange/?minTime={min}&maxTime={max}&ascending=false"
       "&maxResults=100&populateEvents=30&appIdFilter={ids}")
ONE = STORE + "/events/ajaxgetpartnerevent?appid={appid}&event_gid={gid}&clan_accountid=0&l=english"
NEWS = ("https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid={appid}&count=10"
        "&maxlength=0&format=json&feeds=steam_community_announcements")
ICONS = "https://api.steampowered.com/ICommunityService/GetApps/v1/?"
CLAN_IMG = "https://clan.akamai.steamstatic.com/images/{clanid}/{file}"
ICON_URL = "https://avatars.akamai.steamstatic.com/{hash}_full.jpg"

CHUNK = 15                  # apps per calendar request
LOOKBACK = 4 * 86400        # calendar window: the past ...
FUTURE = 21 * 86400         # ... and events announced ahead of their start
DETAIL_FETCHES = 8          # single-event lookups per app per run ...
MAX_LOOKUPS = 24            # ... and for all apps together per run (the rest: next run)
ICON_TTL = 7 * 86400
# When the run has a time budget, the calendar may use this share of the time left, with short
# requests and no retry. Apps it has not reached by then read the news API (another host).
BATCH_SHARE = 0.4
CAL_TIMEOUT = 6

# Steam's event types -> our kind hint. Unknown types count as news.
TYPE_KIND = {
    12: "patch", 13: "patch", 14: "major", 29: "patch",
    10: "major", 15: "event", 16: "event", 32: "event", 35: "event",
    28: "news",
    9: "promo", 11: "promo", 17: "promo", 18: "promo", 19: "promo", 20: "promo", 21: "promo", 22: "promo",
    23: "promo", 24: "promo", 25: "promo", 26: "promo", 27: "promo", 31: "promo", 34: "promo",
}


def _appid(spec) -> int:
    try:
        return int(spec.options.get("appid"))
    except (TypeError, ValueError):
        raise FetchError("steam source needs a numeric appid") from None


def _ts(value) -> datetime | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    try:
        return datetime.fromtimestamp(n, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


# --------------------------------------------------------------------------- batch


def prefetch(specs, ctx, ready=None) -> None:
    """Read the event calendar for all apps, 15 per request. ready(specs), if given, is called
    as soon as a chunk is cached (or has failed), so those apps' reads can start right away."""
    apps: dict[int, list] = {}
    for s in specs:
        try:
            apps.setdefault(_appid(s), []).append(s)
        except FetchError:
            continue
    cache = ctx.cache.setdefault("steam", {})
    ctx.cache.setdefault("steam_lookups", {"left": MAX_LOOKUPS, "lock": threading.Lock()})

    def hand_over(chunk) -> None:
        if ready is not None:
            ready([s for a in chunk for s in apps[a]])

    now = int(time.time())
    lookback = int(float(getattr(ctx, "lookback_days", 0) or 0) * 86400) or LOOKBACK
    ids = sorted(apps)
    left = time_left()
    budgeted = left is not None
    stop_at = time.monotonic() + max(2.0, left * BATCH_SHARE) if budgeted else None
    give_up = ""
    failed_in_a_row = 0
    for i in range(0, len(ids), CHUNK):
        chunk = ids[i:i + CHUNK]
        if not give_up and stop_at is not None and time.monotonic() >= stop_at:
            give_up = "calendar skipped: the store was too slow this run"
            ctx.log("  steam calendar too slow, the remaining apps use the news API")
        if give_up:
            for a in chunk:
                cache[a] = {"error": give_up}
            hand_over(chunk)
            continue
        # the window reaches into the future: announcements of later events are listed by
        # their start time, while their age is taken from the real post time
        url = CAL.format(min=now - lookback, max=now + FUTURE, ids=",".join(map(str, chunk)))
        try:
            data = get_json(url, headers={"Accept": "application/json"},
                            retries=0 if budgeted else 1, timeout=CAL_TIMEOUT if budgeted else 20)
            docs = data.get("documents") if isinstance(data, dict) else None
            if docs is None and isinstance(data, dict) and data.get("success") == 1:
                docs = []                       # a quiet chunk: Steam leaves the key out
            if not isinstance(docs, list):
                raise FetchError("unexpected calendar response")
        except FetchError as exc:
            for a in chunk:
                cache[a] = {"error": str(exc)}
            failed_in_a_row += 1
            if exc.status is None or failed_in_a_row >= 2:
                # the store is not answering (or keeps failing): stop asking, every remaining
                # app falls back to the news API (another host) instead of waiting on each chunk
                give_up = f"calendar skipped after: {str(exc)[:120]}"
                ctx.log(f"  steam calendar unavailable, using the news API: {str(exc)[:120]}")
            hand_over(chunk)
            continue
        failed_in_a_row = 0
        events = {}
        for ev in data.get("events") or []:
            if isinstance(ev, dict) and ev.get("gid"):
                events[str(ev["gid"])] = ev
        per: dict[int, list] = {a: [] for a in chunk}
        for doc in docs:
            try:
                a = int(doc.get("appid"))
            except (TypeError, ValueError, AttributeError):
                continue
            if a in per:
                per[a].append(doc)
        for a in chunk:
            cache[a] = {"docs": per[a], "events": events}
        hand_over(chunk)
    _icons(ctx)


def _take_lookup(ctx) -> bool:
    """One single-event lookup from the run's shared allowance (none set: no shared limit)."""
    box = ctx.cache.get("steam_lookups")
    if box is None:
        return True
    with box["lock"]:
        if box["left"] <= 0:
            return False
        box["left"] -= 1
        return True


def _icons(ctx) -> None:
    """Square app icons for the webhook avatar, refreshed weekly and kept in the state."""
    wanted: dict[int, list] = {}
    for g in ctx.cfg.enabled_games:
        if g.icon_appid:
            wanted.setdefault(int(g.icon_appid), []).append(g.key)
    if not wanted:
        return
    store = ctx.state.data.setdefault("steam_icons", {})
    now = int(time.time())
    stale = [a for a in sorted(wanted) if int((store.get(str(a)) or {}).get("at", 0)) < now - ICON_TTL]
    for i in range(0, len(stale), 60):
        chunk = stale[i:i + 60]
        query = urllib.parse.urlencode({f"appids[{n}]": a for n, a in enumerate(chunk)})
        try:
            data = get_json(ICONS + query)
        except FetchError as exc:
            ctx.log(f"  steam icons not refreshed: {exc}")
            break
        for app in (data.get("response") or {}).get("apps") or []:
            if app.get("appid") and app.get("icon"):
                store[str(app["appid"])] = {"icon": app["icon"], "at": now}
                ctx.state.touch()
    for a, keys in wanted.items():
        h = (store.get(str(a)) or {}).get("icon")
        if h:
            for k in keys:
                ctx.icons.setdefault(k, ICON_URL.format(hash=h))


# --------------------------------------------------------------------------- items


def _loc(jd: dict, key: str):
    arr = jd.get(key)
    if isinstance(arr, list):
        if arr and arr[0]:
            return arr[0]
        return next((x for x in arr if x), None)
    return arr or None


def event_item(appid: int, ev: dict, label: str) -> Item | None:
    ab = ev.get("announcement_body") or {}
    gid = str(ev.get("gid") or "")
    title = clean_title(ev.get("event_name") or ab.get("headline") or "")
    if not gid or not title:
        return None
    posttime = int(ab.get("posttime") or ev.get("rtime32_start_time") or 0)
    try:
        jd = json.loads(ev.get("jsondata") or "{}")
        if not isinstance(jd, dict):
            jd = {}
    except (TypeError, ValueError):
        jd = {}
    raw = ab.get("body") or ""
    body = bbcode_to_md(raw)
    teaser = _loc(jd, "localized_subtitle") or _loc(jd, "localized_summary")
    if isinstance(teaser, str) and teaser.strip():
        t = text_to_md(teaser)
        if plain(t)[:60].lower() not in plain(body)[:400].lower():
            body = f"*{plain(t)}*\n\n{body}" if body else t
    capsule = _loc(jd, "localized_capsule_image")
    clanid = ab.get("clanid")
    if isinstance(capsule, str) and capsule and clanid and "/" not in capsule:
        image = CLAN_IMG.format(clanid=clanid, file=capsule)
    else:
        imgs = bbcode_images(raw)
        image = imgs[0] if imgs else None
    tags = tuple(str(t) for t in (ab.get("tags") or ()) if t)
    try:
        etype = int(ev.get("event_type") or 0)
    except (TypeError, ValueError):
        etype = 0
    hint = "patch" if "patchnotes" in tags else TYPE_KIND.get(etype, "news")
    return Item(
        uid=gid,
        alt_uids=(f"t{posttime}",) if posttime else (),
        title=title,
        url=f"{STORE}/news/app/{appid}/view/{gid}",
        published=_ts(posttime),
        body=body,
        image=image,
        kind=hint,
        tags=tags,
        source_label=label,
    )


def news_item(appid: int, n: dict, label: str) -> Item | None:
    title = clean_title(n.get("title") or "")
    gid = str(n.get("gid") or "")
    if not title or not gid:
        return None
    date = int(n.get("date") or 0)
    raw = n.get("contents") or ""
    tags = tuple(str(t) for t in (n.get("tags") or ()) if t)
    imgs = bbcode_images(raw)
    return Item(
        uid=f"n{gid}",
        alt_uids=(f"t{date}",) if date else (),
        title=title,
        url=n.get("url") or f"{STORE}/news/app/{appid}",
        published=_ts(date),
        body=bbcode_to_md(raw),
        image=imgs[0] if imgs else None,
        kind="patch" if "patchnotes" in tags else None,
        tags=tags,
        source_label=label,
    )


def _from_calendar(appid: int, entry: dict, spec, ctx, label: str) -> list[Item]:
    first = ctx.first_time(spec)
    docs = sorted(entry["docs"], key=lambda d: int(d.get("start_time") or 0), reverse=True)[:30]
    items: list[Item] = []
    lookups = 0
    for doc in docs:
        gid = str(doc.get("unique_id") or "")
        if not gid or ctx.seen(spec, gid):
            continue
        ev = entry["events"].get(gid)
        if ev is None and not first and lookups < DETAIL_FETCHES and _take_lookup(ctx):
            lookups += 1
            try:
                data = get_json(ONE.format(appid=appid, gid=gid))
                ev = data.get("event") if isinstance(data, dict) else None
            except FetchError:
                ev = None
        if ev is None:
            items.append(Item(uid=gid, title="(untitled)", url="", published=_ts(doc.get("start_time")),
                              stub=True, source_label=label))
            continue
        it = event_item(appid, ev, label)
        if it is not None:
            items.append(it)
    return items


def _from_news(appid: int, label: str) -> list[Item]:
    data = get_json(NEWS.format(appid=appid))
    out = []
    for n in (data.get("appnews") or {}).get("newsitems") or []:
        it = news_item(appid, n, label)
        if it:
            out.append(it)
    return out


def read(spec, ctx) -> list[Item]:
    appid = _appid(spec)
    opts = spec.options
    label = opts.get("label") or "Steam"
    entry = (ctx.cache.get("steam") or {}).get(appid) if ctx is not None else None
    if entry and "docs" in entry:
        items = _from_calendar(appid, entry, spec, ctx, label)
    else:
        items = _from_news(appid, label)
    include = compile_filter(opts.get("include"))
    exclude = compile_filter(opts.get("exclude"))
    for it in items:
        if not it.stub and ((include and not include.search(it.title)) or (exclude and exclude.search(it.title))):
            it.ignore = True    # remembered without posting, so it is never looked up again
    return items

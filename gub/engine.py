"""One run: fetch every source, pick what is new, post it in order, keep the pinned index fresh."""
from __future__ import annotations

import copy
import inspect
import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import timedelta

from . import net
from .classify import classify
from .config import Config
from .discord import (SUPPRESS_NOTIFICATIONS, DiscordError, HookSet, Webhook, WebhookGone, as_hookset,
                      build_embed, pack_messages)
from .model import KIND_LABELS, Game, Item, SourceSpec, utcnow
from .state import State, fingerprint
from .textfmt import clean_title, excerpt


@dataclass
class Candidate:
    game: Game
    spec: SourceSpec
    item: Item
    kind: str
    silent: bool = False        # first-run posts: no ping, no notification

    @property
    def ts(self) -> float:
        return self.item.published.timestamp() if self.item.published else 0.0


@dataclass
class RunResult:
    sources: int = 0
    failed: list = field(default_factory=list)      # (source id, error text, consecutive fails)
    slow: list = field(default_factory=list)        # (source id, reason): out of time, read again next run
    candidates: int = 0
    posted_items: int = 0
    posted_messages: int = 0
    deferred: int = 0
    skipped: dict = field(default_factory=dict)
    board_edits: int = 0
    waiting: list = field(default_factory=list)     # genres with no channel this run: not read at all
    aborted: str = ""
    elapsed: float = 0.0                            # whole run, seconds
    slowest: list = field(default_factory=list)     # (source id, seconds), slowest first

    def skip(self, reason: str, n: int = 1) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + n


class Context:
    """Shared by all adapters during one run (read-only access to the state)."""

    def __init__(self, cfg: Config, state: State, log=print):
        self.cfg = cfg
        self.state = state
        self.log = log
        self.cache: dict = {}
        self.icons: dict = {}      # game key -> avatar url
        self.timings: dict = {}    # source id -> seconds its read took this run
        self.now = utcnow()

    def seen(self, spec: SourceSpec, uid: str) -> bool:
        return self.state.seen(spec.id, uid)

    def first_time(self, spec: SourceSpec) -> bool:
        return not self.state.is_known_source(spec.id)


# --------------------------------------------------------------------------- fetch


def _valid_items(items) -> list[Item]:
    out, seen = [], set()
    for it in items or []:
        if not isinstance(it, Item):
            continue
        it.uid = str(it.uid or "").strip()
        it.title = clean_title(it.title or "") or ("(untitled)" if it.stub else "")
        if not it.uid or not it.title or it.uid in seen:
            continue
        seen.add(it.uid)
        out.append(it)
    out.sort(key=lambda i: i.sort_key(), reverse=True)
    return out


class TooSlow(Exception):
    """A source did not answer inside the run's time budget (it is simply asked again next run)."""


class _Pool:
    """Worker threads with a deadline. Requests made by the workers give up at the deadline
    (net.set_deadline), and whatever is still unfinished then is left behind: the workers are
    daemon threads, so a hanging site can never keep the run (or the process) alive."""

    def __init__(self, workers: int, deadline: float | None, grace: float = 2.0):
        self.deadline = deadline
        self.grace = grace          # how long finish() still waits after the deadline
        self._jobs: queue.Queue = queue.Queue()
        self._done: dict = {}
        self._started: dict = {}
        self._cv = threading.Condition()
        self._threads = [threading.Thread(target=self._work, name=f"gub-worker-{i}", daemon=True)
                         for i in range(max(1, workers))]
        for t in self._threads:
            t.start()

    def submit(self, key, fn, *args) -> None:
        self._jobs.put((key, fn, args))

    def _work(self) -> None:
        net.set_deadline(self.deadline)
        while True:
            job = self._jobs.get()
            if job is None:
                return
            key, fn, args = job
            t0 = time.monotonic()
            with self._cv:
                self._started[key] = t0
            # A job picked up late still runs: one that only reads cached data finishes at once, and
            # one that needs the network fails at once (net refuses requests without time left).
            # Only after finish() has stopped waiting is there no point in starting anything.
            if self.deadline is not None and t0 >= self.deadline + self.grace:
                out = (False, TooSlow("too slow: not started before the run's time limit (read again next run)"), 0.0)
            else:
                try:
                    out = (True, fn(*args), time.monotonic() - t0)
                except Exception as exc:  # noqa: BLE001 - one broken job must not stop the others
                    out = (False, exc, time.monotonic() - t0)
            with self._cv:
                self._done[key] = out
                self._cv.notify_all()

    def finish(self, keys) -> tuple[dict, dict]:
        """Wait for these jobs, at most until the deadline plus the grace, then let the
        workers go. Returns ({key: (ok, value or error, seconds)}, {key: start time})."""
        for _ in self._threads:
            self._jobs.put(None)
        with self._cv:
            while any(k not in self._done for k in keys):
                if self.deadline is None:
                    self._cv.wait()
                    continue
                left = self.deadline + self.grace - time.monotonic()
                if left <= 0:
                    break
                self._cv.wait(left)
            return dict(self._done), dict(self._started)


def fetch_all(cfg: Config, ctx: Context, registry: dict, prefetch=None, only=None,
              seconds: float | None = None) -> list[tuple]:
    """Return [(game, spec, items, error)] in catalog order.

    Adapters with a prefetch() hook (Steam) batch their requests first, while every other
    source is already being fetched in the pool; the batch hands its sources to the pool as
    soon as their data is in. (`prefetch` is kept for compatibility; the hooks are taken from
    the registry.) With `seconds`, sources that have not answered by then come back with a
    TooSlow error."""
    jobs = [(g, s) for g in cfg.enabled_games for s in g.sources if not only or g.key in only]
    batch_types = {t for t, m in registry.items() if getattr(m, "prefetch", None)}
    early = [(g, s) for g, s in jobs if s.type not in batch_types]
    late = [(g, s) for g, s in jobs if s.type in batch_types]
    workers = max(1, int(cfg.settings["limits"].get("workers", 12)))
    limit = int(cfg.settings["limits"].get("fetch_items", 12))
    deadline = time.monotonic() + float(seconds) if seconds else None

    def one(spec: SourceSpec):
        mod = registry.get(spec.type)
        if mod is None:
            raise RuntimeError(f"unknown source type {spec.type!r}")
        out, kept = [], 0
        for it in _valid_items(mod.read(spec, ctx)):       # newest first
            if it.ignore:
                out.append(it)                               # filtered out: only to be remembered
            elif kept < limit:
                out.append(it)
                kept += 1
        return out

    pool = _Pool(min(workers, max(1, len(jobs))), deadline)
    submitted: set = set()

    def submit(specs) -> None:                               # main thread only
        for s in specs:
            if s.id not in submitted:
                submitted.add(s.id)
                pool.submit(s.id, one, s)

    submit([s for _, s in early])
    net.set_deadline(deadline)          # the batch requests run here, under the same budget
    try:
        for t in sorted(batch_types):
            specs = [s for _, s in late if s.type == t]
            if not specs:
                continue
            fn = registry[t].prefetch
            t0 = time.monotonic()
            try:
                if _takes_ready(fn):
                    fn(specs, ctx, ready=submit)
                else:
                    fn(specs, ctx)
            except Exception as exc:  # noqa: BLE001 - batching is an optimisation, never fatal
                ctx.log(f"  {t} batch failed, falling back to single requests: {exc}")
            ctx.timings[f"{t} (batch)"] = time.monotonic() - t0
            submit(specs)                                    # whatever the batch did not hand over
    finally:
        net.set_deadline(None)          # posting to Discord later must never be cut short
    submit([s for _, s in late])
    done, started = pool.finish([s.id for _, s in jobs])

    now = time.monotonic()
    out = []
    for g, s in jobs:
        if s.id in done:
            ok, value, secs = done[s.id]
            ctx.timings[s.id] = secs
            out.append((g, s, value, None) if ok else (g, s, [], value))
        else:
            secs = now - started[s.id] if s.id in started else 0.0
            ctx.timings[s.id] = secs
            out.append((g, s, [], TooSlow(f"too slow: no answer within the run's {float(seconds):.0f} s "
                                          "limit (read again next run)")))
    return out


def _takes_ready(fn) -> bool:
    try:
        return "ready" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


# --------------------------------------------------------------------------- select


def _is_seen(state: State, spec: SourceSpec, item: Item) -> bool:
    return any(state.seen(spec.id, u) for u in item.all_uids())


def select(cfg: Config, state: State, fetched: list[tuple], result: RunResult, now=None) -> list[Candidate]:
    now = now or utcnow()
    settings = cfg.settings
    max_age = timedelta(days=float(settings.get("max_age_days", 10)))
    boot = settings.get("bootstrap", {})
    boot_age = timedelta(days=float(boot.get("days", 4)))
    boot_max = int(boot.get("max_per_game", 1))
    per_source = int(settings["limits"].get("max_items_per_source", 4))
    dup_window = float(settings.get("duplicate_window_days", 3)) * 86400
    margin = float(settings.get("backlog_margin_hours", 24)) * 3600
    now_ts = now.timestamp()

    picked: list[Candidate] = []
    boot_count: dict[str, int] = {}
    run_titles: dict[str, set] = {}

    for game, spec, items, err in fetched:
        result.sources += 1
        if err is not None:
            if isinstance(err, (TooSlow, net.OutOfTime)):
                # not broken, only slow today: nothing is remembered and it is read again next run
                result.slow.append((spec.id, str(err)[:160]))
                continue
            fails = state.note_fail(spec.id, str(err), now)
            result.failed.append((spec.id, str(err)[:160], fails))
            continue
        first_time = not state.is_known_source(spec.id)
        state.note_ok(spec.id)
        if first_time:
            state.register_source(spec.id, int(now_ts))
        since = state.source_since(spec.id)
        taken = 0
        for it in items:                                   # newest first
            if _is_seen(state, spec, it):
                continue
            if it.ignore:                                  # filtered out by the source's options
                state.mark_seen(spec.id, it.all_uids())
                result.skip("filtered")
                continue
            if it.stub:
                if first_time:                             # remember, never post
                    state.mark_seen(spec.id, it.all_uids())
                    result.skip("first-run backlog")
                continue                                   # otherwise: read it properly next run
            kind = classify(it.title, it.tags, it.kind)
            age = (now - it.published) if it.published else None
            fp = fingerprint(it.title)
            reason = None
            if kind in game.skip_kinds:
                reason = kind
            elif age is not None and age > max_age:
                reason = "old"
            elif state.title_seen(game.key, it.title, dup_window, now_ts) or fp in run_titles.get(game.key, set()):
                reason = "duplicate"
            elif first_time:
                if age is None or age > boot_age or boot_count.get(game.key, 0) >= boot_max:
                    reason = "first-run backlog"
            elif since and it.published and it.published.timestamp() < since - margin:
                # published well before the bot started watching this source (e.g. an item that
                # only shows up through a fallback endpoint): backlog, never a new post
                reason = "first-run backlog"
            if reason:
                state.mark_seen(spec.id, it.all_uids())
                result.skip(reason)
                continue
            if taken >= per_source:
                result.deferred += 1                       # stays unseen: a later run takes it
                continue
            taken += 1
            if first_time:
                boot_count[game.key] = boot_count.get(game.key, 0) + 1
            run_titles.setdefault(game.key, set()).add(fp)
            picked.append(Candidate(game=game, spec=spec, item=it, kind=kind, silent=first_time))

    picked.sort(key=lambda c: (c.ts or now.timestamp()))
    result.candidates = len(picked)
    return picked


def apply_cap(state: State, cands: list[Candidate], cap: int, result: RunResult) -> list[Candidate]:
    """Keep at most `cap` posts. First-run posts get their places first, newest first: one that
    does not fit is forgotten for good, so it must never lose its place to a regular post. Then
    regular posts, oldest first; the regular ones that do not fit simply wait for the next run."""
    normal = sorted((c for c in cands if not c.silent), key=lambda c: c.ts)
    silent = sorted((c for c in cands if c.silent), key=lambda c: c.ts, reverse=True)
    keep = silent[:cap]
    for c in silent[cap:]:
        state.mark_seen(c.spec.id, c.item.all_uids())
        result.skip("first-run overflow")
    room = max(0, cap - len(keep))
    keep += normal[:room]
    result.deferred += max(0, len(normal) - room)
    return sorted(keep, key=lambda c: c.ts)


# --------------------------------------------------------------------------- post


def _group_by_game(cands: list[Candidate]) -> list[list[Candidate]]:
    groups: dict[str, list[Candidate]] = {}
    order: list[str] = []
    for c in cands:
        if c.game.key not in groups:
            groups[c.game.key] = []
            order.append(c.game.key)
        groups[c.game.key].append(c)
    return [groups[k] for k in order]


def enrich_all(cands: list[Candidate], ctx: Context, registry: dict, limit: int = 30,
               seconds: float | None = None) -> None:
    """Fetch the full text for items whose list entry only carried a teaser. Each job works on
    a copy, and only copies finished in time are applied (a late one changes nothing)."""
    todo = []
    for c in cands:
        mod = registry.get(c.spec.type)
        fn = getattr(mod, "enrich", None)
        if fn and c.spec.options.get("full"):
            todo.append((fn, c))
    todo = todo[:limit]
    if not todo:
        return
    deadline = time.monotonic() + float(seconds) if seconds else None
    pool = _Pool(min(6, len(todo)), deadline)
    copies = []
    for n, (fn, c) in enumerate(todo):
        dup = copy.copy(c.item)
        copies.append((dup, c))
        pool.submit(n, fn, dup, c.spec, ctx)
    done, _ = pool.finish(list(range(len(todo))))
    for n, (dup, c) in enumerate(copies):
        if n not in done:
            ctx.log(f"  full text too slow for {c.game.name}: posting the short version")
            continue
        ok, value, _ = done[n]
        if ok:
            c.item.body, c.item.image = dup.body, dup.image
        else:  # the teaser is still good enough
            ctx.log(f"  full text unavailable for {c.game.name}: {str(value)[:120]}")


def build_group_messages(cfg: Config, group: list[Candidate], avatar: str | None = None) -> list[dict]:
    game = group[0].game
    genre = cfg.genre(game.genre)
    limits = cfg.settings["limits"].get("excerpt", {})
    style = cfg.settings.get("post_style", "classic")
    embeds = []
    for c in group:
        embeds.append(build_embed(
            game_name=game.name,
            genre=genre,
            kind=c.kind,
            title=c.item.title,
            url=c.item.url,
            description=excerpt(c.item.body, int(limits.get(c.kind, 320))),
            image=c.item.image,
            source_label=c.item.source_label,
            published=c.item.published,
            style=style,
            icon_url=avatar,
        ))
    silent = all(c.silent for c in group)
    # only some kinds ping (settings.ping_kinds); the ping line names the newest of those
    pingers = [] if silent else [c for c in group if not c.silent and cfg.ping_role(game, c.kind)]
    role_id = cfg.ping_role(game, pingers[-1].kind) if pingers else None
    content = ""
    if role_id:
        newest = pingers[-1]
        emoji = KIND_LABELS.get(newest.kind, KIND_LABELS["news"])[0]
        tail = clean_title(newest.item.title, 150) if len(group) == 1 else f"{len(group)} new updates"
        content = f"<@&{role_id}> {emoji} **{game.name}** — {tail}"
    return pack_messages(username=game.name, avatar_url=avatar, embeds=embeds, content=content,
                         role_id=role_id, silent=silent)


def avatar_for(cfg: Config, ctx: Context | None, game: Game) -> str | None:
    if game.icon:
        return game.icon
    if ctx is not None and ctx.icons.get(game.key):
        return ctx.icons[game.key]
    return cfg.settings.get("default_avatar") or None


def post_all(cfg: Config, state: State, hook, cands: list[Candidate], result: RunResult,
             ctx: Context | None = None, registry: dict | None = None, max_posts: int | None = None,
             log=print) -> None:
    """Post candidates, each game's group to its genre's channel. `hook` is one Webhook
    (everything goes there) or a HookSet."""
    hooks = as_hookset(hook, cfg)
    cap = int(max_posts if max_posts is not None else cfg.settings["limits"].get("max_posts_per_run", 30))
    missing: set[str] = set()
    waiting = [c for c in cands if hooks.key_for(c.game) is None]
    if waiting:
        # no webhook for these games' channel: keep them unseen for a run that has one, and
        # never let them take the places of updates that can be posted now
        for genre in sorted({c.game.genre for c in waiting}):
            missing.add(genre)
            log(f"  ! no channel set up for genre {genre!r}: its updates wait")
        result.deferred += len(waiting)
        cands = [c for c in cands if hooks.key_for(c.game) is not None]
    cands = apply_cap(state, cands, cap, result)
    if ctx is not None and registry:
        enrich_all(cands, ctx, registry, int(cfg.settings["limits"].get("enrich", 30)),
                   cfg.settings["limits"].get("enrich_seconds"))
    now_ts = int(utcnow().timestamp())
    groups = _group_by_game(cands)
    handled: set[int] = set()

    def record(part: list[Candidate], message_id: str | None, hook) -> None:
        """Bookkeeping for candidates that are (or may be) in the channel."""
        for c in part:
            handled.add(id(c))
            state.mark_seen(c.spec.id, c.item.all_uids())
            state.remember_title(c.game.key, c.item.title, now_ts)
        if message_id:
            newest = max(part, key=lambda c: c.ts)
            state.set_latest(newest.game.key, {
                "title": clean_title(newest.item.title, 110),
                "url": hook.jump_link(message_id) or newest.item.url,
                "ts": int(newest.ts) or now_ts,
                "kind": newest.kind,
            })
        state.save()

    try:
        for group in groups:
            game = group[0].game
            hook = hooks.for_game(game)
            if hook is None:
                # no webhook for this genre's channel: keep the items for a run that has one
                if game.genre not in missing:
                    missing.add(game.genre)
                    log(f"  ! no channel set up for genre {game.genre!r}: its updates wait")
                result.deferred += len(group)
                continue
            payloads = build_group_messages(cfg, group, avatar_for(cfg, ctx, game))
            offset = 0
            sent_titles: list[str] = []
            for p in payloads:
                part = group[offset: offset + len(p.get("embeds") or [])]
                offset += len(part)
                try:
                    resp = hook.send(p)
                except WebhookGone:
                    raise
                except DiscordError as exc:
                    if exc.status == 400:
                        # Discord refuses this content even in its simplest form: do not retry it forever
                        log(f"  ! {game.name}: message rejected for good ({exc.body[:120]!r}); skipping these items")
                        for c in part:
                            handled.add(id(c))
                            state.mark_seen(c.spec.id, c.item.all_uids())
                        result.skip("rejected by Discord", len(part))
                        continue
                    if exc.status is None and not hook.dry_run:
                        # no answer after sending: the message may well be in the channel, so
                        # never risk posting (and pinging) it a second time
                        record(part, None, hook)
                    result.aborted = f"Discord unreachable: {exc}"
                    log(f"  ! stopping: {result.aborted}")
                    return
                result.posted_messages += 1
                if hook.dry_run:
                    for c in part:
                        handled.add(id(c))
                        log(f"  [dry-run] {game.name}: {KIND_LABELS.get(c.kind, ('', c.kind))[1]} | {c.item.title[:90]}")
                    result.posted_items += len(part)
                    continue
                record(part, resp.get("id"), hook)
                result.posted_items += len(part)
                sent_titles += [c.item.title[:70] for c in part]
            if sent_titles:
                log(f"  posted {game.name}: " + " | ".join(sent_titles))
    finally:
        # first-run backlog that did not make it out (abort, crash, cancelled job) must never
        # come back later as a regular post with a ping
        left = [c for g in groups for c in g if c.silent and id(c) not in handled]
        for c in left:
            state.mark_seen(c.spec.id, c.item.all_uids())
        if left and not hooks.dry_run:
            state.save()


# --------------------------------------------------------------------------- backfill

NOTE_TITLE = "\U0001F195 SERVER UPDATE · PATCH NOTES HAVE THEIR OWN CHANNELS"


def backfill_picks(cfg: Config, fetched: list[tuple], days: float, per_channel: int, hooks: HookSet,
                   now=None, state: State | None = None, log=None) -> dict:
    """The newest real update of each game from the last `days` days, grouped by channel key,
    oldest first, at most `per_channel` per channel (the newest ones win).

    With the bot's real `state`, a game is left to the normal run when its newest update is a new
    one the bot has not handled yet (the normal run posts it with its ping) or when its source is
    new to the bot (its first run handles the backlog). An unhandled update from before the bot
    started watching the source is backlog the normal run never posts, so it can be caught up."""
    now = now or utcnow()
    cutoff = now - timedelta(days=days)
    margin = float(cfg.settings.get("backlog_margin_hours", 24)) * 3600
    best: dict[str, Candidate] = {}
    for game, spec, items, err in fetched:
        if err is not None:
            continue
        for it in items:
            if it.stub or it.ignore or not it.published or it.published < cutoff or it.published > now + timedelta(hours=1):
                continue
            kind = classify(it.title, it.tags, it.kind)
            if kind in game.skip_kinds:
                continue
            c = Candidate(game=game, spec=spec, item=it, kind=kind, silent=True)
            if game.key not in best or c.ts > best[game.key].ts:
                best[game.key] = c
    out: dict[str, list[Candidate]] = {}
    left = []
    for c in best.values():
        if state is not None:
            if not state.is_known_source(c.spec.id):
                left.append(c.game.name)
                continue
            if not _is_seen(state, c.spec, c.item):
                since = state.source_since(c.spec.id)
                if not (since and c.ts and c.ts < since - margin):     # same rule as select()'s backlog
                    left.append(c.game.name)
                    continue
        key = hooks.key_for(c.game)
        if key is not None:
            out.setdefault(key, []).append(c)
    if left and log:
        log(f"  left for the next normal run (new, it pings as usual): {', '.join(sorted(left))}")
    for key in out:
        out[key] = sorted(out[key], key=lambda c: c.ts)[-per_channel:] if per_channel > 0 else []
    return out


def note_message(cfg: Config, genres: list[str], count: int, days: float) -> dict:
    """The one-time note at the top of a new channel: what changed and why people are pinged."""
    genre = cfg.genre(genres[0]) if genres else {}
    plural = ", ".join(str(cfg.genre(g).get("plural") or cfg.genre(g).get("label") or g) for g in genres) or "games"
    role = cfg.genre_role(genres[0]) if len(genres) == 1 else None
    welcome = cfg.settings.get("welcome_channel")
    where = f"<#{welcome}>" if welcome else "the welcome channel"
    lines = [f"Patch notes now have their own channels, one per kind of game. This one is for **{plural}**."]
    if role:
        lines.append(f"You're pinged because you have <@&{role}> (picked in {where}, or given to you "
                     f"because you had a role for one of these games). It pings for patch notes, hotfixes "
                     f"and big updates only.")
    if count:
        lines.append(f"To catch you up, here are the latest updates from the past {int(days)} days, one per game.")
    else:
        lines.append("New updates will show up here as soon as they're out.")
    if role:
        emoji = str(genre.get("emoji") or "").strip()
        which = f"the {emoji} reaction" if emoji else "this channel's reaction"
        lines.append(f"Don't want these pings? Use {which} under PICK YOUR ROLES in {where}: taking your "
                     f"reaction off removes the role (if you never reacted there, react once and take it off again).")
    embed = {"title": NOTE_TITLE, "description": "\n\n".join(lines),
             "color": int(genre.get("color", 0xB00000)) & 0xFFFFFF,
             "footer": {"text": "COMMON SENSE • Patch notes, sorted by sense."}}
    payload: dict = {"username": "Game Updates", "embeds": [embed], "allowed_mentions": {"parse": []}}
    if role:
        payload["content"] = f"<@&{role}>"
        payload["allowed_mentions"] = {"parse": [], "roles": [role]}
    return payload


def _pick_id(c: Candidate) -> str:
    return f"{c.spec.id}|{c.item.uid}"


def backfill(cfg: Config, state: State, hook, fetched: list[tuple], *, ctx: Context | None = None,
             registry: dict | None = None, days: float = 7, per_channel: int = 15, note: bool = True,
             board: bool = True, keys=None, now=None, log=print) -> RunResult:
    """Fill new channels once: a note that pings the channel's role and says why, then the latest
    update of each game from the past days (silently, no pings), then the pinned game list.

    Each channel's progress is kept in state["backfill"][key], so running it again only finishes
    what an earlier attempt left undone (no second note or ping, no repeated posts). A channel
    that hits an error stops there; the other channels go on. `keys` limits it to some channels."""
    from . import board as board_mod

    hooks = as_hookset(hook, cfg)
    result = RunResult()
    picks = backfill_picks(cfg, fetched, days, per_channel, hooks, now, state=state, log=log)
    todo = [(key, h) for key, h in hooks.items() if keys is None or key in keys]
    if ctx is not None and registry:
        enrich_all([c for key, _ in todo for c in picks.get(key, [])], ctx, registry,
                   int(cfg.settings["limits"].get("enrich", 30)) * 3, cfg.settings["limits"].get("enrich_seconds"))
    # a dry run previews against a copy of the saved progress, so it shows what a real run would send
    progress = state.data.setdefault("backfill", {}) if not hooks.dry_run else copy.deepcopy(state.data.get("backfill") or {})
    now_ts = int(utcnow().timestamp())
    finished, unfinished = [], []

    def save() -> None:
        state.touch()
        state.save()

    for key, h in todo:
        prog = progress.setdefault(key, {})
        if prog.get("done"):
            log(f"  {key}: backfilled already, nothing to do")
            finished.append(key)
            continue
        posted = prog.setdefault("posted", [])
        chan = ""
        info = getattr(h, "info", None)
        if info:
            try:
                chan = str((info() or {}).get("channel_id") or "")
            except DiscordError:
                chan = ""
        cands = []
        for c in picks.get(key, []):
            if _pick_id(c) in posted:
                continue
            latest = state.latest(c.game.key) or {}
            if chan and f"/{chan}/" in str(latest.get("url") or ""):
                # this game's latest post is already in this channel (that very update, or a copy
                # of it that the bot recognised as a duplicate, an edit or backlog): never repeat it
                continue
            cands.append(c)
        sent = 0
        noted = "earlier" if prog.get("note") else "skipped"
        try:
            if note and not prog.get("note"):
                try:
                    resp = h.send(note_message(cfg, hooks.genres_for(key), len(cands) + len(posted), days))
                except DiscordError as exc:
                    if exc.status is None and not h.dry_run:
                        prog["note"] = "unconfirmed"     # it may be in the channel: never ping twice
                        save()
                    raise
                result.posted_messages += 1
                noted = "posted"
                if not h.dry_run:
                    prog["note"] = str((resp or {}).get("id") or "sent")
                    save()
            for c in cands:
                message_id, rejected = None, False
                for p in build_group_messages(cfg, [c], avatar_for(cfg, ctx, c.game)):
                    p["flags"] = SUPPRESS_NOTIFICATIONS      # the note already pinged once
                    p.pop("content", None)
                    p["allowed_mentions"] = {"parse": []}
                    try:
                        resp = h.send(p)
                    except DiscordError as exc:
                        if exc.status == 400:
                            log(f"  ! {c.game.name}: message rejected for good ({exc.body[:120]!r}); skipping it")
                            result.skip("rejected by Discord")
                            rejected = True
                            break
                        if exc.status is None and not h.dry_run:
                            posted.append(_pick_id(c))       # it may be in the channel: never post it twice
                            save()
                        raise
                    message_id = message_id or (resp or {}).get("id")
                    result.posted_messages += 1
                if not rejected:
                    result.posted_items += 1
                    sent += 1
                if not h.dry_run:
                    posted.append(_pick_id(c))
                    state.mark_seen(c.spec.id, c.item.all_uids())
                    if message_id:
                        state.set_latest(c.game.key, {"title": clean_title(c.item.title, 110),
                                                      "url": h.jump_link(message_id) or c.item.url,
                                                      "ts": int(c.ts) or now_ts, "kind": c.kind})
                    save()
        except DiscordError as exc:                       # WebhookGone included
            unfinished.append(key)
            log(f"  ! {key}: stopped after {sent} update(s): {exc}")
            continue
        if not h.dry_run:
            prog["done"] = True
            save()
        finished.append(key)
        log(f"  {key}: note {noted}, {sent} update(s) posted")
    if unfinished:
        result.aborted = f"unfinished: {', '.join(unfinished)} (run the backfill again to finish them)"
    if board and not hooks.dry_run and finished:
        try:
            board_mod.init(cfg, state, hooks, log, keys=set(finished), only_missing=True)
        except DiscordError as exc:
            log(f"  ! index not posted: {exc} (run `python -m gub board --init --missing`)")
            result.aborted = result.aborted or f"index not posted: {exc}"
    return result


# --------------------------------------------------------------------------- run


def run(cfg: Config, state: State, hook: Webhook, registry: dict, *, prefetch=None, only=None,
        max_posts: int | None = None, seed: bool = False, update_board: bool = True, log=print) -> RunResult:
    t0 = time.monotonic()
    result = RunResult()
    ctx = Context(cfg, state, log)
    try:
        return _run(cfg, state, hook, registry, ctx, result, prefetch=prefetch, only=only,
                    max_posts=max_posts, seed=seed, update_board=update_board, log=log)
    finally:
        result.elapsed = time.monotonic() - t0
        result.slowest = sorted(ctx.timings.items(), key=lambda kv: -kv[1])[:3]


def _run(cfg: Config, state: State, hook, registry: dict, ctx: Context, result: RunResult, *,
         prefetch, only, max_posts, seed, update_board, log) -> RunResult:
    from . import board as board_mod

    hook = as_hookset(hook, cfg)
    # seeding is a one-off by hand: it waits for every source (a skipped one would be bootstrapped later)
    budget = None if seed else cfg.settings["limits"].get("fetch_seconds")
    fetch_only = only
    if not seed:
        # games whose channel has no webhook this run are not read at all (like a slow source):
        # nothing is registered or marked seen, so they are picked up once the channel exists
        unrouted = [g for g in cfg.enabled_games if hook.key_for(g) is None]
        if unrouted:
            result.waiting = sorted({g.genre for g in unrouted})
            for genre in result.waiting:
                log(f"  ! no channel set up for genre {genre!r}: its sources are read once it has one")
            skip = {g.key for g in unrouted}
            fetch_only = {g.key for g in cfg.enabled_games if g.key not in skip and (not only or g.key in only)}
    fetched = fetch_all(cfg, ctx, registry, prefetch, fetch_only, budget) if fetch_only != set() else []
    if not only:
        state.prune_sources(cfg.all_source_ids())      # forget sources removed from the catalog
    if seed:
        for game, spec, items, err in fetched:
            result.sources += 1
            if err is not None:
                result.failed.append((spec.id, str(err)[:160], state.note_fail(spec.id, str(err))))
                continue
            state.register_source(spec.id)
            state.mark_seen(spec.id, [u for it in items for u in it.all_uids()])
            for it in items:
                if it.stub or it.ignore or not it.published:
                    continue
                kind = classify(it.title, it.tags, it.kind)
                if kind in game.skip_kinds:
                    continue
                state.set_latest(game.key, {"title": clean_title(it.title, 110), "url": it.url,
                                            "ts": int(it.published.timestamp()), "kind": kind})
                break
        if not hook.dry_run:
            state.save()
        return result

    cands = select(cfg, state, fetched, result, ctx.now)
    post_all(cfg, state, hook, cands, result, ctx, registry, max_posts, log)
    if update_board and not hook.dry_run and not result.aborted:
        try:
            result.board_edits = board_mod.refresh(cfg, state, hook, log)
        except WebhookGone:
            raise
        except DiscordError as exc:
            log(f"  index not updated: {exc}")
    if not hook.dry_run:
        state.save()
    return result

"""Command line: python -m gub <command>

  run        fetch everything and post what is new (the scheduled job runs this)
  check      fetch everything and print a health table; posts nothing, remembers nothing
  seed       remember everything that exists right now without posting it
  preview    print the Discord message(s) for the newest items of one game
  board      create (--init) or refresh the pinned index of each channel
  backfill   one-off for new channels: a note that pings their role, the past week's updates, the index
  validate   check the catalog and settings
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import board as board_mod
from . import engine
from .classify import classify
from .config import ROOT, ConfigError, load_config, load_webhooks
from .discord import DiscordError, HookSet, Webhook, WebhookGone
from .sources import REGISTRY, prefetch
from .state import State


def _log(msg: str = "") -> None:
    print(msg, flush=True)


def _setup_output() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _only(value: str | None):
    if not value:
        return None
    return {v.strip() for v in value.split(",") if v.strip()}


def _hooks(cfg, args, need: bool = True) -> HookSet:
    """One webhook per channel the catalog uses (settings.channels / genre keys)."""
    dry = bool(getattr(args, "dry_run", False))
    gap = float(cfg.settings.get("post_gap_seconds", 1.1))
    try:
        urls = load_webhooks(args.root)
    except ConfigError:
        if dry and not need:
            keys = {(cfg.settings.get("channels") or {}).get(g) or g for g in cfg.settings["genres"]}
            return HookSet({k: Webhook("dry-run://none", dry_run=True, log=_log) for k in sorted(keys)}, cfg)
        raise
    hs = HookSet({k: Webhook(u, dry_run=dry, gap=gap, log=_log) for k, u in urls.items()}, cfg)
    in_use = [g for g in cfg.settings["genres"] if any(x.genre == g for x in cfg.enabled_games)]
    used = {hs.key_for_genre(g) for g in in_use} - {None}
    unrouted = [g for g in in_use if hs.key_for_genre(g) is None]
    if not used:
        raise ConfigError(f"no webhook for the channels of: {', '.join(unrouted) or 'any genre'} "
                          f"(have: {', '.join(urls) or 'none'})")
    if unrouted:
        _log(f"  ! no webhook for: {', '.join(unrouted)}; their updates wait until one is set up")
    hs.hooks = {k: v for k, v in hs.hooks.items() if k in used}
    hs.missing = unrouted
    return hs


def _check_hooks(hs: HookSet) -> None:
    """Fail fast when every webhook was deleted; otherwise keep running with the ones that
    work (their genres wait, and the command ends with exit code 2 so the job turns red)."""
    if hs.dry_run:
        return
    gone = []
    for key, h in hs.items():
        try:
            h.info()
        except WebhookGone as exc:
            gone.append(key)
            _log(f"  ! the webhook for {key} no longer works: {exc}")
    for key in gone:
        hs.hooks.pop(key, None)
    hs.gone = gone
    if not hs.hooks:
        raise WebhookGone("none of the Discord webhooks work")


def _report_broken(hs: HookSet, what: str) -> int:
    """Exit code 2 (and a line in the job summary) when some channel could not be posted to."""
    if not hs.broken:
        return 0
    line = "; ".join(hs.broken) + ": those updates wait. Fix the DISCORD_WEBHOOKS secret."
    _log(f"! {line}")
    _step_summary(f"**{what}**: {line}")
    return 2


def _summary(result: engine.RunResult) -> str:
    ok = result.sources - len(result.failed) - len(result.slow)
    head = f"sources: {ok} ok, {len(result.failed)} failed"
    if result.slow:
        head += f", {len(result.slow)} too slow"
    parts = [head, f"posted: {result.posted_items} item(s) in {result.posted_messages} message(s)"]
    if result.deferred:
        parts.append(f"waiting for next run: {result.deferred}")
    if result.waiting:
        parts.append("no channel yet: " + ", ".join(result.waiting))
    if result.skipped:
        parts.append("skipped: " + ", ".join(f"{k} {v}" for k, v in sorted(result.skipped.items())))
    if result.board_edits:
        parts.append(f"index edits: {result.board_edits}")
    if result.elapsed:
        took = f"took {result.elapsed:.0f}s"
        if result.slowest:
            took += " (slowest: " + ", ".join(f"{sid} {secs:.1f}s" for sid, secs in result.slowest) + ")"
        parts.append(took)
    return " | ".join(parts)


def _step_summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except OSError:
            pass


# --------------------------------------------------------------------------- commands


def cmd_run(args) -> int:
    cfg = load_config(args.root, REGISTRY)
    state = State.load(args.state)
    hook = _hooks(cfg, args, need=not args.dry_run)
    _check_hooks(hook)                   # fails fast when every webhook is gone
    result = engine.run(cfg, state, hook, REGISTRY, prefetch=prefetch, only=_only(args.only),
                        max_posts=args.max_posts, update_board=not args.no_board, log=_log)
    line = _summary(result)
    _log(line)
    _step_summary("**Game updates run**: " + line)
    for sid, err, fails in result.failed:
        if fails in (1, 5) or fails % 50 == 0 or args.verbose:
            _log(f"  failed {sid} (x{fails}): {err}")
    for sid, err in result.slow[:10]:
        _log(f"  too slow {sid}: {err}")
    if len(result.slow) > 10:
        _log(f"  ... and {len(result.slow) - 10} more too slow")
    if result.aborted:
        return 3
    if result.sources and len(result.failed) > result.sources * 0.6:
        _log("more than 60% of the sources failed: treating this run as broken")
        return 4
    return _report_broken(hook, "Game updates run")


def cmd_seed(args) -> int:
    cfg = load_config(args.root, REGISTRY)
    state = State.load(args.state)
    hook = Webhook("dry-run://none", dry_run=bool(args.dry_run), log=_log)
    result = engine.run(cfg, state, hook, REGISTRY, prefetch=prefetch, only=_only(args.only), seed=True, log=_log)
    _log(f"seeded {result.sources - len(result.failed)} source(s); {len(result.failed)} failed")
    for sid, err, _ in result.failed:
        _log(f"  failed {sid}: {err}")
    return 0


def cmd_check(args) -> int:
    cfg = load_config(args.root, REGISTRY)
    ctx = engine.Context(cfg, State(), _log)
    fetched = engine.fetch_all(cfg, ctx, REGISTRY, prefetch, _only(args.only))
    rows, bad = [], 0
    for game, spec, items, err in fetched:
        if err is not None:
            bad += 1
            rows.append({"ok": False, "game": game.name, "source": spec.id, "items": 0, "error": str(err)[:200]})
            continue
        real = [i for i in items if not i.stub and not i.ignore]
        newest = real[0] if real else None
        rows.append({
            "ok": True, "game": game.name, "source": spec.id, "items": len(real), "stubs": sum(1 for i in items if i.stub),
            "filtered": sum(1 for i in items if i.ignore),
            "newest": newest.published.strftime("%Y-%m-%d %H:%M") if newest and newest.published else "",
            "kind": classify(newest.title, newest.tags, newest.kind) if newest else "",
            "title": newest.title[:90] if newest else "",
            "body_chars": len(newest.body) if newest else 0, "has_image": bool(newest and newest.image),
            "url": newest.url if newest else "",
        })
    for r in rows:
        r["secs"] = round(ctx.timings.get(r["source"], 0.0), 2)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False, indent=1)
    for r in rows:
        if r["ok"]:
            flag = "ok " if r["items"] else "quiet"
            _log(f"{flag:5} {r['source']:<44} {r['items']:>2} {r['secs']:5.1f}s  {r.get('newest', ''):<16} {r.get('kind', ''):<11} {r.get('title', '')}")
        else:
            _log(f"FAIL  {r['source']:<44}    {r['secs']:5.1f}s  {r['error']}")
    empty = sum(1 for r in rows if r["ok"] and not r["items"])
    _log(f"{len(rows)} source(s): {len(rows) - bad - empty} with items, {empty} quiet (nothing in the window), {bad} failed")
    return 0


def cmd_preview(args) -> int:
    cfg = load_config(args.root, REGISTRY)
    if args.game not in cfg.by_key:
        raise ConfigError(f"no game with key {args.game!r}")
    ctx = engine.Context(cfg, State(), _log)
    fetched = engine.fetch_all(cfg, ctx, REGISTRY, prefetch, {args.game})
    cands = []
    for game, spec, items, err in fetched:
        if err is not None:
            _log(f"failed {spec.id}: {err}")
            continue
        for it in [i for i in items if not i.stub and not i.ignore][: args.n]:
            cands.append(engine.Candidate(game=game, spec=spec, item=it, kind=classify(it.title, it.tags, it.kind)))
    cands.sort(key=lambda c: c.ts)
    cands = cands[-args.n:] if args.n else cands
    if args.full:
        engine.enrich_all(cands, ctx, REGISTRY)
    for group in engine._group_by_game(cands):
        for payload in engine.build_group_messages(cfg, group, engine.avatar_for(cfg, ctx, group[0].game)):
            _log(json.dumps(payload, ensure_ascii=False, indent=1))
    return 0


def _replace_indexes(cfg, state, hooks: HookSet, missing: bool) -> dict:
    """Post each channel's index and delete the one it replaces. The deletes also run when a
    later channel fails, so no channel is left with two indexes and an untracked old one."""
    store = board_mod.boards(state, hooks)
    old = {k: (store.get(k) or {}).get("message") for k, _ in hooks.items()}
    posted: dict = {}
    try:
        posted = board_mod.init(cfg, state, hooks, _log, only_missing=missing)
    finally:
        for key, was in old.items():
            now = (store.get(key) or {}).get("message")
            if was and now and now != was:
                try:
                    hooks.hooks[key].delete(was)
                except DiscordError as exc:
                    _log(f"  ! could not delete the old index {was} in {key} ({exc}): delete it by hand")
    return posted


def cmd_board(args) -> int:
    cfg = load_config(args.root, REGISTRY)
    state = State.load(args.state)
    hooks = _hooks(cfg, args)
    _check_hooks(hooks)
    if args.init:
        posted = _replace_indexes(cfg, state, hooks, args.missing)
        for key, mid in posted.items():
            _log(f"pin this message in {key}: {mid}")
        return _report_broken(hooks, "Game updates index")
    edits = board_mod.refresh(cfg, state, hooks, _log)
    if not hooks.dry_run:
        state.save()
    _log(f"index edits: {edits}")
    return _report_broken(hooks, "Game updates index")


def cmd_backfill(args) -> int:
    cfg = load_config(args.root, REGISTRY)
    state = State.load(args.state)
    hooks = _hooks(cfg, args, need=not args.dry_run)
    _check_hooks(hooks)
    keys = _only(args.channels)
    if keys and keys - set(hooks.hooks):
        raise ConfigError(f"no webhook for channel(s) {', '.join(sorted(keys - set(hooks.hooks)))} "
                          f"(have: {', '.join(hooks.hooks)})")
    games = {g.key for g in cfg.enabled_games if hooks.key_for(g) is not None and (not keys or hooks.key_for(g) in keys)}
    # read the sources as if for the first time: adapters skip what the bot already saw, but the
    # backfill wants the latest update of every game, posted before or not
    view = State()
    view.data["steam_icons"] = state.data.get("steam_icons", {})
    ctx = engine.Context(cfg, view, _log)
    ctx.lookback_days = args.days
    fetched = engine.fetch_all(cfg, ctx, REGISTRY, prefetch, games, cfg.settings["limits"].get("fetch_seconds")) if games else []
    result = engine.backfill(cfg, state, hooks, fetched, ctx=ctx, registry=REGISTRY, days=args.days,
                             per_channel=args.per_channel, note=not args.no_note, board=not args.no_board,
                             keys=keys, log=_log)
    if not hooks.dry_run:
        state.save()
    line = f"backfill: {result.posted_items} update(s) in {result.posted_messages} message(s)"
    if result.aborted:
        line += f" | {result.aborted}"
    _log(line)
    _step_summary("**Game updates backfill**: " + line)
    if result.aborted:
        return 3
    return _report_broken(hooks, "Game updates backfill")


def cmd_validate(args) -> int:
    cfg = load_config(args.root, REGISTRY)
    games = cfg.enabled_games
    by_genre: dict[str, int] = {}
    for g in games:
        by_genre[g.genre] = by_genre.get(g.genre, 0) + 1
    _log(f"catalog ok: {len(games)} game(s), {sum(len(g.sources) for g in games)} source(s)")
    _log("  by genre: " + ", ".join(f"{k} {v}" for k, v in by_genre.items()))
    channels = cfg.settings.get("channels") or {}
    for genre in cfg.settings["genres"]:
        _log(f"  {genre}: channel {channels.get(genre) or genre}, ping role {cfg.genre_role(genre) or 'none'}")
    kinds = cfg.settings.get("ping_kinds")
    _log("  pings for: " + (", ".join(kinds) if kinds is not None else "every kind of update"))
    own = [g.name for g in games if g.role and cfg.role_id(g)]
    if own:
        _log("  games with their own role: " + ", ".join(own))
    return 0


# --------------------------------------------------------------------------- entry


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gub", description="Game Updates Bot")
    p.add_argument("--root", default=ROOT, help="project folder (default: next to this package)")
    p.add_argument("--state", default=None, help="state file (default: <root>/state/state.json)")
    sub = p.add_subparsers(dest="command")

    r = sub.add_parser("run", help="fetch and post what is new")
    r.add_argument("--dry-run", action="store_true", help="show what would be posted, change nothing")
    r.add_argument("--only", help="comma separated game keys")
    r.add_argument("--max-posts", type=int, default=None)
    r.add_argument("--no-board", action="store_true", help="do not touch the pinned index")
    r.add_argument("--verbose", action="store_true")
    r.set_defaults(func=cmd_run)

    s = sub.add_parser("seed", help="remember current items without posting")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--only")
    s.set_defaults(func=cmd_seed)

    c = sub.add_parser("check", help="health table for every source")
    c.add_argument("--only")
    c.add_argument("--json", help="also write the table to this file")
    c.set_defaults(func=cmd_check)

    v = sub.add_parser("preview", help="print the message for one game's newest items")
    v.add_argument("--game", required=True)
    v.add_argument("-n", type=int, default=1)
    v.add_argument("--full", action="store_true", help="also fetch full article text")
    v.set_defaults(func=cmd_preview)

    b = sub.add_parser("board", help="create (--init) or refresh the pinned index of each channel")
    b.add_argument("--init", action="store_true")
    b.add_argument("--missing", action="store_true", help="with --init: only channels without an index")
    b.add_argument("--dry-run", action="store_true")
    b.set_defaults(func=cmd_board)

    f = sub.add_parser("backfill", help="one-off for new channels: note, past updates, index")
    f.add_argument("--days", type=float, default=7)
    f.add_argument("--per-channel", type=int, default=15)
    f.add_argument("--no-note", action="store_true")
    f.add_argument("--no-board", action="store_true")
    f.add_argument("--channels", help="comma separated channel keys (default: every channel)")
    f.add_argument("--dry-run", action="store_true")
    f.set_defaults(func=cmd_backfill)

    d = sub.add_parser("validate", help="check the catalog and settings")
    d.set_defaults(func=cmd_validate)
    return p


def main(argv=None) -> int:
    _setup_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    args.root = os.path.abspath(args.root)
    if not args.state:
        args.state = os.path.join(args.root, "state", "state.json")
    try:
        return int(args.func(args) or 0)
    except ConfigError as exc:
        _log(f"configuration problem: {exc}")
        return 1
    except WebhookGone as exc:
        _log(f"the Discord webhook no longer works: {exc}")
        return 2
    except DiscordError as exc:
        _log(f"Discord error: {exc}")
        return 3

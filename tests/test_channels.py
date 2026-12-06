"""One channel per genre: routing, which updates ping, the post-like card, per-channel index, backfill."""
import unittest
from datetime import timedelta

from gub import board, cli, engine
from gub.discord import ANY, DiscordError, HookSet, build_embed
from gub.model import Item
from gub.state import State

from test_engine import NOW, FakeHook, game, item, make_cfg

ROLES = {"shooter": "101", "other": "202"}


def cfg_for(games, **extra):
    extra.setdefault("channel", "updates")
    return make_cfg(games, roles={}, genre_roles=ROLES, ping_kinds=["patch", "hotfix", "major"],
                    post_style="card", welcome_channel="999", **extra)


class Hook(FakeHook):
    def __init__(self, channel, fail_on=None, dry_run=False):
        super().__init__()
        self.channel = channel
        self.fail_on = fail_on or {}          # n-th send (1-based) -> status of the DiscordError it raises
        self.dry_run = dry_run
        self.deleted = []

    def delete(self, mid):
        self.deleted.append(mid)

    def info(self):
        return {"channel_id": self.channel, "guild_id": "1"}

    def send(self, payload):
        n = len([p for p in self.sent if isinstance(p, dict)]) + 1
        if n in self.fail_on:
            status = self.fail_on.pop(n)
            raise DiscordError(f"HTTP {status}", status=status, body="nope")
        return super().send(payload)

    def jump_link(self, mid):
        return f"https://discord.com/channels/1/{self.channel}/{mid}"


class FakeSource:
    """A source adapter that hands out fixed items and remembers what it was asked to read."""

    def __init__(self, items):
        self.items = items
        self.read_ids = []

    def read(self, spec, ctx):
        self.read_ids.append(spec.id)
        return list(self.items.get(spec.id, []))


def hooks_for(cfg):
    return HookSet({"shooter": Hook("s"), "other": Hook("o")}, cfg)


class RoutingTests(unittest.TestCase):
    def test_each_game_goes_to_its_genre_channel(self):
        a, b = game("a", genre="shooter"), game("b", genre="other")
        cfg = cfg_for([a, b])
        hs = hooks_for(cfg)
        cands = [engine.Candidate(a, a.sources[0], item("1", "Patch notes A", 2), "patch"),
                 engine.Candidate(b, b.sources[0], item("2", "Patch notes B", 1), "patch")]
        st = State()
        engine.post_all(cfg, st, hs, cands, engine.RunResult())
        self.assertEqual(len(hs.hooks["shooter"].sent), 1)
        self.assertEqual(len(hs.hooks["other"].sent), 1)
        self.assertIn("<@&101>", hs.hooks["shooter"].sent[0]["content"])
        self.assertIn("<@&202>", hs.hooks["other"].sent[0]["content"])
        self.assertTrue(st.latest("a")["url"].startswith("https://discord.com/channels/1/s/"))
        self.assertTrue(st.latest("b")["url"].startswith("https://discord.com/channels/1/o/"))

    def test_genre_without_a_channel_waits(self):
        a = game("a", genre="shooter")
        cfg = cfg_for([a])
        hs = HookSet({"other": Hook("o")}, cfg)
        st = State()
        res = engine.RunResult()
        engine.post_all(cfg, st, hs, [engine.Candidate(a, a.sources[0], item("1", "Patch notes", 1), "patch")],
                        res, log=lambda *_: None)
        self.assertEqual(hs.hooks["other"].sent, [])
        self.assertFalse(st.seen(a.sources[0].id, "1"))          # read again once a channel exists
        self.assertEqual(res.deferred, 1)

    def test_single_webhook_still_takes_everything(self):
        a, b = game("a", genre="shooter"), game("b", genre="other")
        cfg = cfg_for([a, b])
        hook = FakeHook()
        cands = [engine.Candidate(g, g.sources[0], item(g.key, f"Patch notes {g.key}", 1), "patch") for g in (a, b)]
        engine.post_all(cfg, State(), hook, cands, engine.RunResult())
        self.assertEqual(len(hook.sent), 2)

    def test_channels_setting_can_merge_genres(self):
        cfg = cfg_for([game("a", genre="shooter")], channels={"other": "shooter"})
        hs = HookSet({"shooter": Hook("s")}, cfg)
        self.assertEqual(hs.key_for_genre("other"), "shooter")
        self.assertEqual(hs.genres_for("shooter"), [g for g in cfg.settings["genres"] if g in ("shooter", "other")])


class PingTests(unittest.TestCase):
    def test_only_patch_hotfix_and_major_ping(self):
        a = game("a", genre="shooter")
        cfg = cfg_for([a])
        for kind, pings in (("patch", True), ("hotfix", True), ("major", True), ("news", False),
                            ("event", False), ("maintenance", False)):
            msgs = engine.build_group_messages(cfg, [engine.Candidate(a, a.sources[0], item("1", "Title", 1), kind)])
            self.assertEqual("content" in msgs[0], pings, kind)
            if not pings:
                self.assertEqual(msgs[0]["allowed_mentions"], {"parse": []})

    def test_mixed_group_pings_for_the_patch(self):
        a = game("a", genre="shooter")
        cfg = cfg_for([a])
        group = [engine.Candidate(a, a.sources[0], item("1", "Big patch", 3), "patch"),
                 engine.Candidate(a, a.sources[0], item("2", "Community news", 1), "news")]
        msgs = engine.build_group_messages(cfg, group)
        self.assertIn("<@&101>", msgs[0]["content"])
        self.assertIn("2 new updates", msgs[0]["content"])

    def test_own_game_role_still_wins(self):
        a = game("a", genre="shooter", role="mine")
        cfg = cfg_for([a])
        cfg.settings["roles"] = {"mine": "555"}
        msgs = engine.build_group_messages(cfg, [engine.Candidate(a, a.sources[0], item("1", "Patch", 1), "patch")])
        self.assertIn("<@&555>", msgs[0]["content"])


class CardTests(unittest.TestCase):
    def test_card_reads_like_a_post(self):
        e = build_embed(game_name="VALORANT", genre={"label": "Shooter", "emoji": "S", "color": 1}, kind="patch",
                        title="Patch Notes 13.11", url="https://example.com/p", description="Short summary.",
                        image="https://example.com/banner.jpg", source_label="playvalorant.com",
                        published=NOW, style="card", icon_url="https://example.com/icon.png")
        self.assertTrue(e["author"]["name"].startswith("VALORANT · "))
        self.assertEqual(e["author"]["icon_url"], "https://example.com/icon.png")
        self.assertEqual(e["image"]["url"], "https://example.com/banner.jpg")
        self.assertNotIn("thumbnail", e)
        self.assertTrue(e["description"].startswith("Short summary."))
        self.assertTrue(e["description"].endswith("(https://example.com/p)"))
        self.assertIn("Read the full patch notes", e["description"])
        self.assertIn("playvalorant.com", e["footer"]["text"])

    def test_card_without_text_or_link(self):
        e = build_embed(game_name="X", genre={}, kind="news", title="T", url="", description="",
                        image=None, source_label="", style="card")
        self.assertNotIn("description", e)
        self.assertNotIn("image", e)

    def test_long_summary_keeps_the_link(self):
        e = build_embed(game_name="X", genre={}, kind="patch", title="T", url="https://e.com/x",
                        description="y" * 5000, image=None, source_label="", style="card")
        self.assertLessEqual(len(e["description"]), 4096)
        self.assertTrue(e["description"].endswith("(https://e.com/x)"))


class BoardTests(unittest.TestCase):
    def test_one_index_per_channel_with_its_own_games(self):
        a, b = game("alpha", genre="shooter"), game("beta", genre="other")
        cfg = cfg_for([a, b])
        hs = hooks_for(cfg)
        st = State()
        out = board.init(cfg, st, hs, log=lambda *_: None)
        self.assertEqual(set(out), {"shooter", "other"})
        shooter_text = str(hs.hooks["shooter"].sent[0]["embeds"])
        self.assertIn("ALPHA", shooter_text)
        self.assertNotIn("BETA", shooter_text)
        self.assertIn("<@&101>", hs.hooks["shooter"].sent[0]["embeds"][0]["description"])
        self.assertEqual(hs.hooks["shooter"].sent[0]["flags"], 4096)
        self.assertEqual(board.refresh(cfg, st, hs), 0)
        st.set_latest("alpha", {"title": "x", "kind": "patch", "ts": int(NOW.timestamp()), "url": "https://e.com"})
        self.assertEqual(board.refresh(cfg, st, hs, log=lambda *_: None), 1)      # only shooter changed

    def test_old_single_board_is_dropped_with_channels(self):
        cfg = cfg_for([game("alpha", genre="shooter")])
        st = State()
        st.board.update({"message": "42", "hash": "x"})
        board.refresh(cfg, st, hooks_for(cfg))
        self.assertNotIn(ANY, st.board.get("channels", {}))
        self.assertNotIn("message", st.board)


class BackfillTests(unittest.TestCase):
    def _fetched(self, cfg, games):
        out = []
        for g in games:
            items = [item(f"{g.key}-new", f"{g.key} Patch Notes 2", 5), item(f"{g.key}-old", f"{g.key} Patch Notes 1", 30),
                     item(f"{g.key}-ancient", f"{g.key} Patch Notes 0", 24 * 20),
                     item(f"{g.key}-sale", "Winter Sale 50% off", 1),
                     Item(uid=f"{g.key}-stub", title="(untitled)", url="", stub=True)]
            out.append((g, g.sources[0], items, None))
        return out

    def test_picks_newest_per_game_inside_the_window(self):
        games = [game(f"g{i}", genre="shooter") for i in range(5)] + [game("o", genre="other")]
        cfg = cfg_for(games)
        picks = engine.backfill_picks(cfg, self._fetched(cfg, games), 7, 3, hooks_for(cfg), NOW)
        self.assertEqual(len(picks["shooter"]), 3)                      # capped, newest games kept
        self.assertTrue(all(c.item.uid.endswith("-new") for c in picks["shooter"]))
        self.assertEqual([c.item.uid for c in picks["other"]], ["o-new"])

    def _known(self, games, seen=("new",)):
        """A real state that already handled these games' items (posted in the old channel)."""
        st = State()
        for g in games:
            st.register_source(g.sources[0].id, int(NOW.timestamp()) - 30 * 86400)
            st.mark_seen(g.sources[0].id, [f"{g.key}-{s}" for s in seen])
        return st

    def test_note_pings_once_and_backfill_posts_quietly(self):
        a, b = game("a", genre="shooter"), game("b", genre="other")
        cfg = cfg_for([a, b])
        hs = hooks_for(cfg)
        st = self._known([a, b])
        res = engine.backfill(cfg, st, hs, self._fetched(cfg, [a, b]), days=7, per_channel=15, now=NOW,
                              log=lambda *_: None)
        sent = hs.hooks["shooter"].sent
        note, post, index = sent[0], sent[1], sent[2]
        self.assertEqual(note["content"], "<@&101>")
        self.assertEqual(note["allowed_mentions"], {"parse": [], "roles": ["101"]})
        self.assertNotIn("flags", note)                                    # the note notifies
        self.assertEqual(post["flags"], 4096)                              # the catch-up does not
        self.assertNotIn("content", post)
        self.assertEqual(post["allowed_mentions"], {"parse": []})
        self.assertEqual(index["flags"], 4096)
        self.assertEqual(res.posted_items, 2)
        self.assertEqual(res.aborted, "")
        self.assertTrue(st.seen(a.sources[0].id, "a-new"))
        self.assertTrue(st.latest("a")["url"].startswith("https://discord.com/channels/1/s/"))
        self.assertEqual(set(st.board["channels"]), {"shooter", "other"})
        self.assertTrue(st.data["backfill"]["shooter"]["done"])

    def test_empty_channel_still_gets_its_note(self):
        a = game("a", genre="shooter")
        cfg = cfg_for([a])
        hs = hooks_for(cfg)
        engine.backfill(cfg, State(), hs, [(a, a.sources[0], [], None)], now=NOW, board=False, log=lambda *_: None)
        self.assertEqual(len(hs.hooks["other"].sent), 1)
        self.assertIn("as soon as they're out", hs.hooks["other"].sent[0]["embeds"][0]["description"])

    def test_new_updates_are_left_to_the_normal_run(self):
        a, b = game("a", genre="shooter"), game("b", genre="shooter")
        cfg = cfg_for([a, b])
        hs = hooks_for(cfg)
        st = self._known([a])                     # a's newest was handled; b is a source the bot never read
        st.data["sources"][a.sources[0].id]["seen"] = ["a-old"]     # ...and a has a newer one it has not seen
        res = engine.backfill(cfg, st, hs, self._fetched(cfg, [a, b]), now=NOW, board=False, log=lambda *_: None)
        self.assertEqual(res.posted_items, 0)
        self.assertEqual(len(hs.hooks["shooter"].sent), 1)            # only the note
        self.assertFalse(st.seen(a.sources[0].id, "a-new"))           # the normal run posts it, with its ping
        self.assertFalse(st.is_known_source(b.sources[0].id))         # b still gets its first-run handling
        cands = engine.select(cfg, st, self._fetched(cfg, [a]), engine.RunResult(), NOW)
        self.assertEqual([c.item.uid for c in cands], ["a-new"])
        self.assertFalse(cands[0].silent)

    def test_unhandled_backlog_is_caught_up(self):
        a = game("a", genre="shooter")
        cfg = cfg_for([a])
        st = State()
        st.register_source(a.sources[0].id, int(NOW.timestamp()))          # watched since now
        fetched = [(a, a.sources[0], [item("a-old", "Patch Notes 1", 30)], None)]   # from before that
        hs = hooks_for(cfg)
        res = engine.backfill(cfg, st, hs, fetched, now=NOW, board=False, log=lambda *_: None)
        self.assertEqual(res.posted_items, 1)                   # a normal run would never post it
        self.assertTrue(st.seen(a.sources[0].id, "a-old"))
        self.assertEqual(engine.select(cfg, st, fetched, engine.RunResult(), NOW), [])

    def test_a_second_run_finishes_without_a_second_note(self):
        games = [game(f"g{i}", genre="shooter") for i in range(3)] + [game("o", genre="other")]
        cfg = cfg_for(games)
        st = self._known(games)
        hs = HookSet({"shooter": Hook("s", fail_on={3: 500}), "other": Hook("o")}, cfg)
        res = engine.backfill(cfg, st, hs, self._fetched(cfg, games), now=NOW, log=lambda *_: None)
        self.assertIn("shooter", res.aborted)
        self.assertEqual(len(hs.hooks["shooter"].sent), 2)            # note + 1 post, then the error
        self.assertEqual(len(hs.hooks["other"].sent), 3)              # other finished: note, post, index
        self.assertNotIn("shooter", st.board["channels"])             # no index for the unfinished channel
        again = HookSet({"shooter": Hook("s"), "other": Hook("o")}, cfg)
        res2 = engine.backfill(cfg, st, again, self._fetched(cfg, games), now=NOW, log=lambda *_: None)
        self.assertEqual(res2.aborted, "")
        shooter = again.hooks["shooter"].sent
        self.assertEqual(len(shooter), 3)                             # the 2 missing posts + the index
        self.assertTrue(all("content" not in p for p in shooter))     # no second ping
        self.assertEqual(again.hooks["other"].sent, [])               # done already
        self.assertIn("shooter", st.board["channels"])

    def test_rejected_update_is_skipped_and_the_rest_goes_on(self):
        games = [game("a", genre="shooter"), game("b", genre="shooter")]
        cfg = cfg_for(games)
        st = self._known(games)
        hs = HookSet({"shooter": Hook("s", fail_on={2: 400})}, cfg)
        res = engine.backfill(cfg, st, hs, self._fetched(cfg, games), now=NOW, board=False, log=lambda *_: None)
        self.assertEqual(res.aborted, "")
        self.assertEqual(res.posted_items, 1)
        self.assertEqual(res.skipped, {"rejected by Discord": 1})
        self.assertTrue(st.data["backfill"]["shooter"]["done"])

    def test_update_a_normal_run_already_posted_here_is_not_repeated(self):
        a = game("a", genre="shooter")
        cfg = cfg_for([a])
        st = self._known([a])
        new = self._fetched(cfg, [a])[0][2][0]
        st.set_latest("a", {"title": new.title, "url": "https://discord.com/channels/1/s/77",
                            "ts": int(new.published.timestamp()), "kind": "patch"})
        hs = hooks_for(cfg)
        res = engine.backfill(cfg, st, hs, self._fetched(cfg, [a]), now=NOW, board=False, log=lambda *_: None)
        self.assertEqual(res.posted_items, 0)
        self.assertEqual(len(hs.hooks["shooter"].sent), 1)            # just the note

    def test_post_already_here_is_recognised_whatever_its_time(self):
        a = game("a", genre="shooter")
        cfg = cfg_for([a])
        st = self._known([a])
        fetched = self._fetched(cfg, [a])
        new = fetched[0][2][0]
        new.published = new.published.replace(microsecond=532000)      # a site with fractions of a second
        st.set_latest("a", {"title": new.title, "url": "https://discord.com/channels/1/s/77",
                            "ts": int(new.published.timestamp()) - 3600, "kind": "patch"})   # even an older copy
        hs = hooks_for(cfg)
        res = engine.backfill(cfg, st, hs, fetched, now=NOW, board=False, log=lambda *_: None)
        self.assertEqual(res.posted_items, 0)

    def test_zero_per_channel_posts_no_updates(self):
        a = game("a", genre="shooter")
        cfg = cfg_for([a])
        picks = engine.backfill_picks(cfg, self._fetched(cfg, [a]), 7, 0, hooks_for(cfg), NOW)
        self.assertEqual(picks, {"shooter": []})

    def test_dry_run_previews_what_a_real_run_would_send(self):
        games = [game("a", genre="shooter"), game("o", genre="other")]
        cfg = cfg_for(games)
        st = self._known(games)
        engine.backfill(cfg, st, hooks_for(cfg), self._fetched(cfg, games), now=NOW, log=lambda *_: None)
        saved = repr(st.data["backfill"])
        dry = HookSet({"shooter": Hook("s", dry_run=True), "other": Hook("o", dry_run=True)}, cfg)
        res = engine.backfill(cfg, st, dry, self._fetched(cfg, games), now=NOW, log=lambda *_: None)
        self.assertEqual(res.posted_messages, 0)                      # both channels are done already
        self.assertEqual(repr(st.data["backfill"]), saved)            # and a dry run changes nothing

    def test_note_without_an_answer_is_never_sent_twice(self):
        a = game("a", genre="shooter")
        cfg = cfg_for([a])
        st = self._known([a])
        hs = HookSet({"shooter": Hook("s", fail_on={1: None})}, cfg)
        res = engine.backfill(cfg, st, hs, self._fetched(cfg, [a]), now=NOW, board=False, log=lambda *_: None)
        self.assertIn("shooter", res.aborted)
        again = HookSet({"shooter": Hook("s")}, cfg)
        engine.backfill(cfg, st, again, self._fetched(cfg, [a]), now=NOW, board=False, log=lambda *_: None)
        self.assertTrue(all("content" not in p for p in again.hooks["shooter"].sent))   # no second ping
        self.assertEqual(len(again.hooks["shooter"].sent), 1)        # only the catch-up post


class BrokenChannelTests(unittest.TestCase):
    def test_first_run_post_is_not_pushed_out_by_waiting_updates(self):
        a, n = game("a", genre="shooter"), game("n", genre="other")
        cfg = cfg_for([a, n])
        hs = hooks_for(cfg)
        st = State()
        res = engine.RunResult()
        cands = [engine.Candidate(a, a.sources[0], item(f"a{i}", f"Patch {i}", 90 - i), "patch") for i in range(5)]
        cands.append(engine.Candidate(n, n.sources[0], item("n1", "New game patch", 2), "patch", silent=True))
        engine.post_all(cfg, st, hs, cands, res, max_posts=3, log=lambda *_: None)
        self.assertTrue(st.seen(n.sources[0].id, "n1"))
        self.assertEqual(len(hs.hooks["other"].sent), 1)              # the new game's quiet post went out
        self.assertNotIn("first-run overflow", res.skipped)
        self.assertEqual(res.deferred, 3)                             # 3 of a's 5 wait for the next run

    def test_leftover_single_channel_key_does_not_hide_a_missing_genre(self):
        cfg = cfg_for([game("a", genre="shooter"), game("o", genre="other")])
        hs = HookSet({"updates": Hook("u"), "other": Hook("o")}, cfg)
        self.assertIsNone(hs.key_for_genre("shooter"))
        self.assertEqual(HookSet({"updates": Hook("u")}, cfg).key_for_genre("shooter"), "updates")

    def test_replacing_indexes_cleans_up_even_when_a_later_channel_fails(self):
        a, b = game("alpha", genre="shooter"), game("beta", genre="other")
        cfg = cfg_for([a, b])
        st = State()
        st.board["channels"] = {"shooter": {"message": "11", "hash": "x"}, "other": {"message": "22", "hash": "y"}}
        hs = HookSet({"shooter": Hook("s"), "other": Hook("o", fail_on={1: 500})}, cfg)
        with self.assertRaises(DiscordError):
            cli._replace_indexes(cfg, st, hs, missing=False)
        self.assertEqual(hs.hooks["shooter"].deleted, ["11"])         # replaced, and the old one is gone
        self.assertEqual(hs.hooks["other"].deleted, [])               # not replaced: its old index stays
        self.assertEqual(st.board["channels"]["other"]["message"], "22")
        self.assertNotEqual(st.board["channels"]["shooter"]["message"], "11")
    def test_waiting_genre_does_not_take_the_places_of_others(self):
        a, b = game("a", genre="shooter"), game("b", genre="other")
        cfg = cfg_for([a, b])
        hs = HookSet({"other": Hook("o")}, cfg)
        st = State()
        res = engine.RunResult()
        cands = [engine.Candidate(a, a.sources[0], item(f"a{i}", f"Patch {i}", 50 - i), "patch") for i in range(5)]
        cands.append(engine.Candidate(b, b.sources[0], item("b1", "Hotfix", 1), "hotfix"))
        engine.post_all(cfg, st, hs, cands, res, max_posts=2, log=lambda *_: None)
        self.assertEqual(len(hs.hooks["other"].sent), 1)              # b is posted although a's 5 are older
        self.assertTrue(st.seen(b.sources[0].id, "b1"))
        self.assertFalse(any(st.seen(a.sources[0].id, f"a{i}") for i in range(5)))
        self.assertEqual(res.deferred, 5)

    def test_run_does_not_read_games_without_a_channel(self):
        a, b = game("a", genre="shooter"), game("b", genre="other")
        cfg = cfg_for([a, b])
        src = FakeSource({a.sources[0].id: [item("a1", "Patch", 1)], b.sources[0].id: [item("b1", "Patch", 1)]})
        hs = HookSet({"other": Hook("o")}, cfg)
        st = State()
        res = engine.run(cfg, st, hs, {"test": src}, log=lambda *_: None)
        self.assertEqual(src.read_ids, [b.sources[0].id])
        self.assertEqual(res.waiting, ["shooter"])
        self.assertFalse(st.is_known_source(a.sources[0].id))         # first-run handling once it has a channel
        self.assertTrue(st.is_known_source(b.sources[0].id))

    def test_empty_hookset_is_not_a_dry_run(self):
        self.assertFalse(HookSet({}).dry_run)

    def test_missing_or_gone_webhook_makes_the_command_fail(self):
        hs = HookSet({"other": Hook("o")})
        self.assertEqual(cli._report_broken(hs, "test"), 0)
        hs.missing = ["shooter"]
        self.assertEqual(cli._report_broken(hs, "test"), 2)
        hs.missing, hs.gone = [], ["other"]
        self.assertEqual(cli._report_broken(hs, "test"), 2)

    def test_single_webhook_keeps_the_old_index(self):
        cfg = cfg_for([game("alpha", genre="shooter"), game("beta", genre="other")])
        hs = HookSet({"updates": Hook("u")}, cfg)                     # what the CLI builds from one bare URL
        st = State()
        st.board.update({"message": "42", "hash": "x"})
        self.assertEqual(board.refresh(cfg, st, hs, log=lambda *_: None), 1)
        self.assertEqual(hs.hooks["updates"].sent[0][:2], ("edit", "42"))
        self.assertEqual(st.board["channels"]["updates"]["message"], "42")
        self.assertNotIn(ANY, st.board["channels"])


if __name__ == "__main__":
    unittest.main()

import json
import unittest
from datetime import datetime, timedelta, timezone

from gub import board, engine
from gub.config import Config, DEFAULT_SETTINGS, _merge
from gub.discord import MAX_TOTAL, embed_size, pack_messages, webhook_name
from gub.model import Game, Item, SourceSpec
from gub.sources.common import dig
from gub.sources.feed import parse_feed
from gub.sources.jsonapi import extract
from gub.sources.steam import event_item
from gub.state import State

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def make_cfg(games, **settings):
    s = _merge(DEFAULT_SETTINGS, {
        "roles": {"cs2": "111"},
        "genres": {"shooter": {"label": "Shooter", "plural": "Shooters", "emoji": "S", "color": 1},
                   "other": {"label": "Other", "plural": "Other", "emoji": "O", "color": 2}},
        "bootstrap": {"days": 2, "max_per_game": 1},
    })
    s = _merge(s, settings)
    return Config(s, games)


def game(key, role=None, genre="shooter", **kw):
    g = Game(key=key, name=key.upper(), genre=genre, role=role, **kw)
    g.sources = [SourceSpec(id=f"{key}/test/1", game=key, type="test", options={})]
    return g


def item(uid, title, hours_ago, **kw):
    return Item(uid=uid, title=title, url=f"https://example.com/{uid}", published=NOW - timedelta(hours=hours_ago),
                body="Body text for " + title, **kw)


class FakeHook:
    dry_run = False

    def __init__(self):
        self.sent = []
        self.n = 1000

    def send(self, payload):
        self.sent.append(payload)
        self.n += 1
        return {"id": str(self.n)}

    def jump_link(self, mid):
        return f"https://discord.com/channels/1/2/{mid}"

    def edit(self, mid, payload):
        self.sent.append(("edit", mid, payload))
        return {}


class SelectTests(unittest.TestCase):
    def test_first_run_posts_only_newest_recent_item_silently(self):
        g = game("cs2", role="cs2")
        cfg = make_cfg([g])
        st = State()
        items = [item("a", "Patch notes 1", 1), item("b", "Patch notes 2", 30), item("c", "Old news", 24 * 5),
                 Item(uid="s", title="(untitled)", url="", stub=True)]
        res = engine.RunResult()
        cands = engine.select(cfg, st, [(g, g.sources[0], items, None)], res, NOW)
        self.assertEqual([c.item.uid for c in cands], ["a"])
        self.assertTrue(cands[0].silent)
        for uid in ("b", "c", "s"):
            self.assertTrue(st.seen(g.sources[0].id, uid), uid)
        self.assertFalse(st.seen(g.sources[0].id, "a"))       # only marked once posted

    def test_later_runs_post_new_items_with_rules(self):
        g = game("cs2", role="cs2")
        cfg = make_cfg([g])
        st = State()
        st.register_source(g.sources[0].id)
        st.mark_seen(g.sources[0].id, ["old-seen"])
        st.remember_title("cs2", "Already posted elsewhere")
        items = [item("n1", "Counter-Strike 2 Update", 2), item("n2", "Winter Sale 50% off", 1),
                 item("n3", "Already posted elsewhere", 1), item("n4", "Ancient patch notes", 24 * 30),
                 item("old-seen", "Seen", 1), Item(uid="stub", title="(untitled)", url="", stub=True)]
        res = engine.RunResult()
        cands = engine.select(cfg, st, [(g, g.sources[0], items, None)], res, NOW)
        self.assertEqual([c.item.uid for c in cands], ["n1"])
        self.assertFalse(cands[0].silent)
        self.assertEqual(cands[0].kind, "patch")
        self.assertTrue(st.seen(g.sources[0].id, "n2"))      # promo skipped for good
        self.assertTrue(st.seen(g.sources[0].id, "n3"))      # duplicate title
        self.assertTrue(st.seen(g.sources[0].id, "n4"))      # too old
        self.assertFalse(st.seen(g.sources[0].id, "stub"))   # unread stub: retried next run

    def test_alt_uids_bridge_id_spaces(self):
        g = game("x")
        cfg = make_cfg([g])
        st = State()
        st.register_source(g.sources[0].id)
        st.mark_seen(g.sources[0].id, ["n123", "t1700000000"])
        it = item("999", "Same post via the other endpoint", 1, alt_uids=("t1700000000",))
        cands = engine.select(cfg, st, [(g, g.sources[0], [it], None)], engine.RunResult(), NOW)
        self.assertEqual(cands, [])

    def test_per_source_limit_defers(self):
        g = game("x")
        cfg = make_cfg([g], limits={"max_items_per_source": 2})
        st = State()
        st.register_source(g.sources[0].id)
        items = [item(str(i), f"Patch notes {i}", i + 1) for i in range(5)]
        res = engine.RunResult()
        cands = engine.select(cfg, st, [(g, g.sources[0], items, None)], res, NOW)
        self.assertEqual(len(cands), 2)
        self.assertEqual(res.deferred, 3)

    def test_failures_are_counted(self):
        g = game("x")
        cfg = make_cfg([g])
        st = State()
        res = engine.RunResult()
        engine.select(cfg, st, [(g, g.sources[0], [], RuntimeError("boom"))], res, NOW)
        self.assertEqual(res.failed[0][2], 1)


class CapAndPostTests(unittest.TestCase):
    def test_cap_keeps_newest_first_run_then_oldest_regular(self):
        st = State()
        g = game("x")
        normal = [engine.Candidate(g, g.sources[0], item(f"n{i}", f"P{i}", 10 - i), "patch") for i in range(3)]
        silent = [engine.Candidate(g, g.sources[0], item(f"s{i}", f"S{i}", 20 - i), "patch", silent=True) for i in range(2)]
        res = engine.RunResult()
        kept = engine.apply_cap(st, normal + silent, 4, res)
        self.assertEqual({c.item.uid for c in kept}, {"s0", "s1", "n0", "n1"})
        self.assertEqual(res.deferred, 1)                       # n2 waits for the next run
        self.assertNotIn("first-run overflow", res.skipped)
        more = [engine.Candidate(g, g.sources[0], item(f"t{i}", f"T{i}", 30 - i), "patch", silent=True) for i in range(6)]
        res2 = engine.RunResult()
        kept2 = engine.apply_cap(st, normal + more, 4, res2)
        self.assertEqual({c.item.uid for c in kept2}, {"t2", "t3", "t4", "t5"})   # the newest first-run posts
        self.assertEqual(res2.skipped.get("first-run overflow"), 2)
        self.assertTrue(st.seen(g.sources[0].id, "t0"))
        self.assertEqual(res2.deferred, 3)                      # regular posts only wait
        kept3 = engine.apply_cap(State(), normal, 2, engine.RunResult())
        self.assertEqual([c.item.uid for c in kept3], ["n0", "n1"])

    def test_post_all_pings_role_and_records_latest(self):
        g = game("cs2", role="cs2")
        cfg = make_cfg([g])
        st = State()
        hook = FakeHook()
        cands = [engine.Candidate(g, g.sources[0], item("a", "Counter-Strike 2 Update", 1), "patch")]
        res = engine.RunResult()
        engine.post_all(cfg, st, hook, cands, res)
        self.assertEqual(res.posted_items, 1)
        msg = hook.sent[0]
        self.assertIn("<@&111>", msg["content"])
        self.assertEqual(msg["allowed_mentions"], {"parse": [], "roles": ["111"]})
        self.assertNotIn("flags", msg)
        self.assertTrue(st.seen(g.sources[0].id, "a"))
        self.assertTrue(st.latest("cs2")["url"].startswith("https://discord.com/channels/"))

    def test_first_run_posts_are_silent_and_do_not_ping(self):
        g = game("cs2", role="cs2")
        cfg = make_cfg([g])
        hook = FakeHook()
        cands = [engine.Candidate(g, g.sources[0], item("a", "Counter-Strike 2 Update", 1), "patch", silent=True)]
        engine.post_all(cfg, State(), hook, cands, engine.RunResult())
        msg = hook.sent[0]
        self.assertNotIn("content", msg)
        self.assertEqual(msg["flags"], 4096)

    def test_same_game_items_share_one_message(self):
        g = game("x")
        cfg = make_cfg([g])
        hook = FakeHook()
        cands = [engine.Candidate(g, g.sources[0], item(str(i), f"Patch notes {i}", 5 - i), "patch") for i in range(3)]
        engine.post_all(cfg, State(), hook, cands, engine.RunResult())
        self.assertEqual(len(hook.sent), 1)
        self.assertEqual(len(hook.sent[0]["embeds"]), 3)


class DiscordLimitTests(unittest.TestCase):
    def test_pack_respects_embed_count_and_size(self):
        embeds = [{"title": "t" * 200, "description": "d" * 3000} for _ in range(12)]
        msgs = pack_messages(username="Game", avatar_url=None, embeds=embeds, content="hi <@&5>", role_id="5")
        self.assertGreater(len(msgs), 1)
        for m in msgs:
            self.assertLessEqual(len(m["embeds"]), 10)
            self.assertLessEqual(sum(embed_size(e) for e in m["embeds"]), MAX_TOTAL)
        self.assertIn("content", msgs[0])
        self.assertNotIn("content", msgs[1])
        self.assertEqual(msgs[1]["allowed_mentions"], {"parse": []})

    def test_webhook_name_rules(self):
        self.assertNotIn("discord", webhook_name("Discord Updates").lower())
        self.assertLessEqual(len(webhook_name("x" * 200)), 80)
        self.assertEqual(webhook_name(""), "Game Updates")


class BoardTests(unittest.TestCase):
    def test_index_fits_one_message_with_many_games(self):
        games = [game(f"game-number-{i:03d}", genre="shooter" if i % 2 else "other") for i in range(180)]
        cfg = make_cfg(games)
        st = State()
        for i, g in enumerate(games):
            if i % 3 == 0:
                st.set_latest(g.key, {"title": "x" * 100, "kind": "patch", "ts": int(NOW.timestamp()) - 3600,
                                      "url": "https://discord.com/channels/" + "9" * 19 + "/" + "9" * 19 + "/" + "9" * 19})
        payload = board.render(cfg, st, now=NOW.timestamp())
        self.assertLessEqual(len(payload["embeds"]), 10)
        self.assertLessEqual(sum(embed_size(e) for e in payload["embeds"]), 6000)
        for e in payload["embeds"]:
            self.assertLessEqual(len(e.get("description", "")), 4096)

    def test_refresh_only_edits_when_changed(self):
        g = game("x")
        cfg = make_cfg([g])
        st = State()
        st.board.update({"message": "42", "hash": ""})
        hook = FakeHook()
        self.assertEqual(board.refresh(cfg, st, hook), 1)
        self.assertEqual(board.refresh(cfg, st, hook), 0)


class ParserTests(unittest.TestCase):
    def test_dig_with_filter(self):
        doc = {"page": {"blades": [{"type": "a", "items": [1]}, {"type": "grid", "items": [2, 3]}]}}
        self.assertEqual(dig(doc, "page.blades[type=grid].items"), [2, 3])
        self.assertIsNone(dig(doc, "page.blades[type=none].items"))
        self.assertEqual(dig(doc, "page.blades.0.type"), "a")

    def test_extract_after_marker(self):
        page = '<script id="model">model = {"blogs": [{"id": 1}]};</script>'
        self.assertEqual(extract(page, {"after": '<script id="model">model'}, "u"), {"blogs": [{"id": 1}]})
        page2 = '<script id="__NEXT_DATA__" type="application/json">{"a": 1}</script>'
        self.assertEqual(extract(page2, "next", "u"), {"a": 1})

    def test_feed_rss_and_atom(self):
        rss = ('<?xml version="1.0"?><rss><channel><item><title>Patch 1</title><link>https://e.com/1</link>'
               '<guid>g1</guid><pubDate>Tue, 01 Dec 2026 10:00:00 GMT</pubDate>'
               '<description><![CDATA[<p>Hello <b>there</b></p>]]></description>'
               '<enclosure url="https://e.com/i.png" type="image/png"/></item></channel></rss>')
        e = parse_feed(rss)[0]
        self.assertEqual((e["uid"], e["title"], e["link"], e["image"]), ("g1", "Patch 1", "https://e.com/1", "https://e.com/i.png"))
        atom = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>News</title><id>urn:1</id>'
                '<link rel="alternate" href="/a/1"/><updated>2026-12-01T10:00:00Z</updated>'
                '<content type="html">&lt;p&gt;Text&lt;/p&gt;</content></entry></feed>')
        a = parse_feed(atom, base_url="https://site.com/feed")[0]
        self.assertEqual((a["uid"], a["link"]), ("urn:1", "https://site.com/a/1"))

    def test_steam_event_item(self):
        ev = {
            "gid": "694278269818635488", "event_name": "Counter-Strike 2 Update", "event_type": 12,
            "jsondata": json.dumps({"localized_capsule_image": ["abc.png"], "localized_subtitle": [None]}),
            "announcement_body": {"posttime": 1795000000, "clanid": 3381077, "tags": ["patchnotes"],
                                  "body": "[p][b]MAPS[/b][/p][list][*][p]Fixed a bug[/p][/*][/list]"},
        }
        it = event_item(730, ev, "Steam")
        self.assertEqual(it.url, "https://store.steampowered.com/news/app/730/view/694278269818635488")
        self.assertEqual(it.alt_uids, ("t1795000000",))
        self.assertEqual(it.image, "https://clan.akamai.steamstatic.com/images/3381077/abc.png")
        self.assertEqual(it.kind, "patch")
        self.assertIn("**MAPS**", it.body)
        self.assertIn("• Fixed a bug", it.body)


if __name__ == "__main__":
    unittest.main()

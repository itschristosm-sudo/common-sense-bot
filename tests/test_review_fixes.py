"""Regression tests for the problems found in the code review."""
import http.server
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from gub import engine
from gub.discord import DiscordError, Webhook
from gub.model import Item, SourceSpec
from gub.net import FetchError, fetch
from gub.sources import scrape, steam
from gub.state import State
from gub.textfmt import bbcode_to_md, excerpt

from test_engine import FakeHook, NOW, game, item, make_cfg


class _Handler(http.server.BaseHTTPRequestHandler):
    hits = 0
    mode = "502"

    def log_message(self, *a):
        pass

    def do_POST(self):
        type(self).hits += 1
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.mode == "drop":
            self.close_connection = True
            self.wfile.flush()
            self.connection.shutdown(2)
            return
        self.send_response(502)
        self.end_headers()

    do_GET = do_POST


class NoDoublePostTests(unittest.TestCase):
    def setUp(self):
        _Handler.hits = 0
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/hook"

    def tearDown(self):
        self.srv.shutdown()

    def test_post_is_sent_once_on_5xx_and_on_dropped_connection(self):
        for mode in ("502", "drop"):
            _Handler.mode = mode
            _Handler.hits = 0
            with self.assertRaises(FetchError):
                fetch(self.url, data=b"{}", method="POST", retries=2, timeout=3)
            self.assertEqual(_Handler.hits, 1, mode)

    def test_get_is_still_retried(self):
        _Handler.mode = "502"
        with self.assertRaises(FetchError):
            fetch(self.url, retries=1, timeout=3)
        self.assertEqual(_Handler.hits, 2)


class RecurringTitleTests(unittest.TestCase):
    def test_same_title_is_only_a_duplicate_for_a_few_days(self):
        st = State()
        st.remember_title("rl", "Rocket League Scheduled Maintenance", now=NOW.timestamp() - 30 * 86400)
        self.assertFalse(st.title_seen("rl", "Rocket League Scheduled Maintenance", 3 * 86400, NOW.timestamp()))
        st.remember_title("rl", "Rocket League Scheduled Maintenance", now=NOW.timestamp() - 3600)
        self.assertTrue(st.title_seen("rl", "Rocket League Scheduled Maintenance", 3 * 86400, NOW.timestamp()))
        self.assertEqual(len(st.data["games"]["rl"]["titles"]), 1)      # refreshed, not duplicated

    def test_old_style_entries_never_block(self):
        st = State(data={"sources": {}, "games": {"x": {"titles": ["update"]}}, "board": {}})
        self.assertFalse(st.title_seen("x", "Update", 3 * 86400, NOW.timestamp()))


class BacklogSinceTests(unittest.TestCase):
    def test_items_older_than_watch_start_are_backlog(self):
        g = game("cod", role="cs2")
        cfg = make_cfg([g])
        st = State()
        st.register_source(g.sources[0].id, int(NOW.timestamp()) - 3600)
        old = item("old", "Season patch notes", 24 * 5)       # 5 days old, never seen (fallback endpoint)
        new = item("new", "Hotfix notes", 1)
        cands = engine.select(cfg, st, [(g, g.sources[0], [old, new], None)], engine.RunResult(), NOW)
        self.assertEqual([c.item.uid for c in cands], ["new"])
        self.assertTrue(st.seen(g.sources[0].id, "old"))

    def test_older_state_files_get_a_start_time(self):
        import json, os, tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            with open(p, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "sources": {"a": {"seen": ["1"]}}, "games": {}, "board": {}}, fh)
            st = State.load(p)
            self.assertIsNotNone(st.source_since("a"))
            self.assertTrue(st.dirty)


class FlakyHook(FakeHook):
    def __init__(self, fail_at, status):
        super().__init__()
        self.fail_at, self.status, self.calls = fail_at, status, 0

    def send(self, payload):
        self.calls += 1
        if self.calls == self.fail_at:
            if self.status == "boom":
                raise KeyboardInterrupt()
            raise DiscordError("down", status=self.status)
        return super().send(payload)


class PartialFailureTests(unittest.TestCase):
    def _cands(self, g, n, silent=False):
        return [engine.Candidate(g, g.sources[0], Item(uid=str(i), title=f"Patch notes {i}", url="https://e.com",
                                                    published=NOW - timedelta(hours=n - i), body="x" * 3500),
                                 "patch", silent=silent) for i in range(n)]

    def test_delivered_part_of_a_split_group_is_not_reposted(self):
        g = game("x")
        cfg = make_cfg([g], limits={"max_posts_per_run": 50})
        st = State()
        hook = FlakyHook(fail_at=2, status=502)
        res = engine.RunResult()
        engine.post_all(cfg, st, hook, self._cands(g, 9), res)     # 9 long items need two messages
        self.assertTrue(res.aborted)
        sent_embeds = sum(len(p["embeds"]) for p in hook.sent)
        seen = [c for c in map(str, range(9)) if st.seen(g.sources[0].id, c)]
        self.assertEqual(len(seen), sent_embeds)          # exactly what reached Discord
        self.assertTrue(0 < sent_embeds < 9)

    def test_no_answer_counts_as_delivered(self):
        g = game("x")
        cfg = make_cfg([g])
        st = State()
        hook = FlakyHook(fail_at=1, status=None)
        engine.post_all(cfg, st, hook, self._cands(g, 1), engine.RunResult())
        self.assertTrue(st.seen(g.sources[0].id, "0"))

    def test_crash_mid_run_keeps_first_run_backlog_quiet(self):
        a, b = game("a"), game("b")
        cfg = make_cfg([a, b])
        st = State()
        hook = FlakyHook(fail_at=2, status="boom")
        cands = [engine.Candidate(a, a.sources[0], item("1", "Patch notes A", 2), "patch", silent=True),
                 engine.Candidate(b, b.sources[0], item("2", "Patch notes B", 1), "patch", silent=True)]
        with self.assertRaises(KeyboardInterrupt):
            engine.post_all(cfg, st, hook, cands, engine.RunResult())
        self.assertTrue(st.seen(b.sources[0].id, "2"))


class TextFixTests(unittest.TestCase):
    def test_spoiler_cut_stays_hidden(self):
        out = excerpt("||" + "secret " * 60 + "||", 80)
        self.assertEqual(out.count("||") % 2, 0)
        self.assertTrue(out.startswith("||secret"))
        self.assertTrue(out.endswith("||…"))

    def test_spoiler_at_line_end_survives_table_cleanup(self):
        self.assertIn("||boss||", bbcode_to_md("The final [spoiler]boss[/spoiler]"))


class ScrapeSplitTests(unittest.TestCase):
    def test_broken_layout_does_not_hang(self):
        page = '<td class="thread"><a href="/forum/view-thread/1">Patch 1</a>' + ("<div>x</div>" * 4000)
        page = page * 40
        spec = SourceSpec(id="t", game="t", type="scrape", options={
            "url": "https://example.com", "split": '<td class="thread">',
            "patterns": r'<td class="thread">.*?<a href="(?P<link>/forum/view-thread/(?P<id>\d+))"[^>]*>\s*(?P<title>[^<]+?)\s*</a>.*?<span class="post_date">,?\s*(?P<date>[^<]+)</span>'})

        class R:
            def text(self):
                return page
        start = time.time()
        with mock.patch("gub.sources.scrape.fetch", return_value=R()):
            with self.assertRaises(FetchError):            # nothing matches, but quickly
                scrape.read(spec)
        self.assertLess(time.time() - start, 5)


class SteamCalendarTests(unittest.TestCase):
    def test_quiet_chunk_is_not_an_error(self):
        cfg = make_cfg([])
        ctx = engine.Context(cfg, State(), lambda *_: None)
        spec = SourceSpec(id="g/steam/730", game="g", type="steam", options={"appid": 730})
        with mock.patch("gub.sources.steam.get_json", return_value={"success": 1, "backwardComplete": True}):
            steam.prefetch([spec], ctx)
        self.assertEqual(ctx.cache["steam"][730]["docs"], [])

    def test_unreachable_store_falls_back_at_once(self):
        cfg = make_cfg([])
        ctx = engine.Context(cfg, State(), lambda *_: None)
        specs = [SourceSpec(id=f"g{i}/steam/{i}", game=f"g{i}", type="steam", options={"appid": 1000 + i}) for i in range(40)]
        calls = []

        def boom(url, **kw):
            calls.append(url)
            raise FetchError("timed out", status=None)
        with mock.patch("gub.sources.steam.get_json", side_effect=boom):
            steam.prefetch(specs, ctx)
        calendar_calls = [u for u in calls if "calendar" in u]
        self.assertEqual(len(calendar_calls), 1)
        self.assertTrue(all("error" in ctx.cache["steam"][1000 + i] for i in range(40)))


if __name__ == "__main__":
    unittest.main()

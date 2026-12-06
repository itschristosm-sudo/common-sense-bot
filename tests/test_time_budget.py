"""A run stays inside its time budget: slow sites are skipped, posting is never cut short."""
import http.server
import re
import threading
import time
import types
import unittest
from unittest import mock

from gub import engine, net
from gub.model import SourceSpec
from gub.net import FetchError
from gub.sources import steam
from gub.state import State

from test_engine import FakeHook, game, item, make_cfg


class _Slow(http.server.BaseHTTPRequestHandler):
    delay = 5.0
    hits = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        type(self).hits += 1
        time.sleep(self.delay)
        try:
            self.send_response(200)
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"late")
        except OSError:
            pass


class NetDeadlineTests(unittest.TestCase):
    def setUp(self):
        _Slow.hits, _Slow.delay = 0, 5.0
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Slow)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/slow"

    def tearDown(self):
        net.set_deadline(None)
        self.srv.shutdown()
        self.srv.server_close()

    def test_request_gives_up_at_the_deadline_without_retrying(self):
        net.set_deadline(time.monotonic() + 2.0)
        start = time.monotonic()
        with self.assertRaises(net.OutOfTime):
            net.fetch(self.url, retries=2, timeout=20)
        self.assertLess(time.monotonic() - start, 3.0)
        self.assertEqual(_Slow.hits, 1)

    def test_no_request_starts_after_the_deadline(self):
        net.set_deadline(time.monotonic() + 0.5)
        with self.assertRaises(net.OutOfTime):
            net.fetch(self.url)
        self.assertEqual(_Slow.hits, 0)

    def test_deadline_is_per_thread(self):
        _Slow.delay = 0.0
        net.set_deadline(time.monotonic() - 1)          # this thread is out of time ...
        got = {}

        def other():                                     # ... another thread is not
            got["body"] = net.fetch(self.url).body
        t = threading.Thread(target=other)
        t.start()
        t.join(10)
        self.assertEqual(got.get("body"), b"late")
        net.set_deadline(None)
        self.assertEqual(net.fetch(self.url).body, b"late")
        self.assertIsNone(net.time_left())


class _Scripted(http.server.BaseHTTPRequestHandler):
    mode = "429"
    hits = 0
    gap = 0.4

    def log_message(self, *a):
        pass

    def do_GET(self):
        type(self).hits += 1
        if self.mode == "429" and type(self).hits == 1:
            self.send_response(429)
            self.send_header("Retry-After", "1")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.mode == "trickle":                  # 200 bytes, 10 at a time
            self.send_response(200)
            self.send_header("Content-Length", "200")
            self.end_headers()
            try:
                for _ in range(20):
                    self.wfile.write(b"x" * 10)
                    self.wfile.flush()
                    time.sleep(type(self).gap)
            except OSError:
                pass
            return
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


class NetRetryAndTrickleTests(unittest.TestCase):
    def setUp(self):
        _Scripted.hits, _Scripted.gap = 0, 0.4
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Scripted)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/x"

    def tearDown(self):
        net.set_deadline(None)
        self.srv.shutdown()
        self.srv.server_close()

    def test_retry_after_is_honoured_without_an_extra_pause(self):
        _Scripted.mode = "429"
        net.set_deadline(time.monotonic() + 3.0)          # room for the 1 s wait, not for 1 s + 1.5 s
        self.assertEqual(net.fetch(self.url, retries=2).body, b"ok")
        self.assertEqual(_Scripted.hits, 2)

    def test_slow_trickle_stops_at_the_deadline(self):
        _Scripted.mode = "trickle"
        net.set_deadline(time.monotonic() + 2.0)
        start = time.monotonic()
        with self.assertRaises(net.OutOfTime):
            net.fetch(self.url, retries=2, timeout=20)
        self.assertLess(time.monotonic() - start, 3.0)

    def test_trickle_without_deadline_is_read_whole(self):
        _Scripted.mode, _Scripted.gap = "trickle", 0.02
        self.assertEqual(len(net.fetch(self.url, timeout=20).body), 200)
        net.set_deadline(time.monotonic() + 10)            # and with plenty of time left too
        self.assertEqual(len(net.fetch(self.url, timeout=20).body), 200)


def _registry(delays, prefetch=None):
    def read(spec, ctx):
        time.sleep(delays[spec.game])
        return [item(f"{spec.game}-1", f"Patch notes {spec.game}", 1)]
    mod = types.SimpleNamespace(read=read)
    if prefetch:
        mod.prefetch = prefetch
    return {"test": mod}


class FetchBudgetTests(unittest.TestCase):
    def _ctx(self, games):
        cfg = make_cfg(games)
        return cfg, engine.Context(cfg, State(), lambda *_: None)

    def test_slow_source_is_skipped_and_the_rest_arrive(self):
        cfg, ctx = self._ctx([game("fast"), game("slow")])
        start = time.monotonic()
        out = engine.fetch_all(cfg, ctx, _registry({"fast": 0.0, "slow": 8.0}), seconds=1.5)
        self.assertLess(time.monotonic() - start, 1.5 + 2.0 + 1.0)      # budget + grace
        by = {g.key: (items, err) for g, s, items, err in out}
        self.assertEqual([i.uid for i in by["fast"][0]], ["fast-1"])
        self.assertIsNone(by["fast"][1])
        self.assertEqual(by["slow"][0], [])
        self.assertIsInstance(by["slow"][1], engine.TooSlow)
        self.assertTrue(str(by["slow"][1]).startswith("too slow"))
        self.assertGreater(ctx.timings["slow/test/1"], 1.0)

    def test_too_slow_is_not_a_failure_and_changes_nothing(self):
        slow = game("slow")
        cfg, ctx = self._ctx([slow])
        st = State()
        st.register_source(slow.sources[0].id)
        st._dirty = False
        out = engine.fetch_all(cfg, ctx, _registry({"slow": 8.0}), seconds=1.5)
        res = engine.RunResult()
        self.assertEqual(engine.select(cfg, st, out, res), [])
        self.assertEqual(res.failed, [])
        self.assertEqual([sid for sid, _ in res.slow], [slow.sources[0].id])
        self.assertFalse(st.seen(slow.sources[0].id, "slow-1"))       # read again next run
        self.assertFalse(st.dirty)                                      # no commit for a slow site
        self.assertNotIn("fails", st.data["sources"][slow.sources[0].id])

    def test_cache_only_job_picked_up_late_still_finishes(self):
        games = [game("busy"), game("quick")]
        cfg, ctx = self._ctx(games)
        cfg.settings["limits"]["workers"] = 1
        out = engine.fetch_all(cfg, ctx, _registry({"busy": 2.3, "quick": 0.0}), seconds=2.0)
        by = {g.key: err for g, s, items, err in out}
        self.assertIsNone(by["busy"])        # finished inside the grace
        self.assertIsNone(by["quick"])       # picked up after the deadline, needed no network

    def test_jobs_queued_past_the_deadline_never_start(self):
        games = [game(f"g{i}") for i in range(4)]
        cfg, ctx = self._ctx(games)
        cfg.settings["limits"]["workers"] = 1
        started = []

        def read(spec, ctx):
            started.append(spec.game)
            time.sleep(5.0)
            return []
        out = engine.fetch_all(cfg, ctx, {"test": types.SimpleNamespace(read=read)}, seconds=2.0)
        self.assertEqual(started, ["g0"])                # the others never got a worker in time
        self.assertTrue(all(isinstance(err, engine.TooSlow) for _, _, _, err in out))
        self.assertTrue(all(str(err).startswith("too slow") for _, _, _, err in out))

    def test_a_request_after_the_deadline_fails_at_once(self):
        def read(spec, ctx):
            time.sleep(1.2)                  # the budget is gone by now ...
            return [net.fetch("http://127.0.0.1:9/never")]     # ... so this must not even connect
        cfg, ctx = self._ctx([game("a")])
        start = time.monotonic()
        out = engine.fetch_all(cfg, ctx, {"test": types.SimpleNamespace(read=read)}, seconds=1.0)
        self.assertIsInstance(out[0][3], net.OutOfTime)
        self.assertLess(time.monotonic() - start, 2.5)

    def test_workers_and_batch_requests_carry_the_budget_but_the_main_thread_drops_it(self):
        seen = {}

        def prefetch(specs, ctx):
            seen["batch"] = net.time_left()

        def read(spec, ctx):
            seen["read"] = net.time_left()
            return []
        cfg, ctx = self._ctx([game("a")])
        reg = {"test": types.SimpleNamespace(read=read, prefetch=prefetch)}
        engine.fetch_all(cfg, ctx, reg, seconds=10)
        self.assertTrue(0 < seen["batch"] <= 10)
        self.assertTrue(0 < seen["read"] <= 10)
        self.assertIsNone(net.time_left())               # posting to Discord is never cut short
        self.assertIn("test (batch)", ctx.timings)

    def test_without_budget_everything_is_awaited(self):
        cfg, ctx = self._ctx([game("a")])
        out = engine.fetch_all(cfg, ctx, _registry({"a": 0.3}), seconds=None)
        self.assertIsNone(out[0][3])
        self.assertEqual(len(out[0][2]), 1)

    def test_workers_never_keep_the_process_alive(self):
        pool = engine._Pool(3, time.monotonic() + 1)
        self.assertTrue(all(t.daemon for t in pool._threads))
        pool.finish([])


def _steam_specs(n, base=1000):
    return [SourceSpec(id=f"g{i}/steam/{base + i}", game=f"g{i}", type="steam", options={"appid": base + i})
            for i in range(n)]


class SteamBatchTests(unittest.TestCase):
    def setUp(self):
        self.ctx = engine.Context(make_cfg([]), State(), lambda *_: None)

    def tearDown(self):
        net.set_deadline(None)

    def test_each_chunk_is_handed_over_as_soon_as_it_is_in(self):
        events, handed = [], []

        def fake(url, **kw):
            events.append(("request", kw.get("retries"), kw.get("timeout")))
            return {"success": 1, "documents": []}

        def ready(specs):
            events.append(("ready", len(specs)))
            handed.extend(specs)
        net.set_deadline(time.monotonic() + 25)
        with mock.patch("gub.sources.steam.get_json", side_effect=fake):
            steam.prefetch(_steam_specs(40), self.ctx, ready=ready)
        self.assertEqual([e[0] for e in events], ["request", "ready"] * 3)
        self.assertEqual(len(handed), 40)
        # with a budget: short calendar requests and no retry
        self.assertTrue(all(e[1:] == (0, steam.CAL_TIMEOUT) for e in events if e[0] == "request"))

    def test_two_failed_chunks_in_a_row_stop_the_calendar(self):
        calls, handed = [], []

        def fake(url, **kw):
            calls.append(url)
            raise FetchError("HTTP 503", status=503)
        with mock.patch("gub.sources.steam.get_json", side_effect=fake):
            steam.prefetch(_steam_specs(75), self.ctx, ready=handed.extend)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(handed), 75)
        self.assertTrue(all("error" in self.ctx.cache["steam"][1000 + i] for i in range(75)))

    def test_calendar_keeps_time_for_the_news_api(self):
        calls, handed = [], []

        def fake(url, **kw):
            calls.append(url)
            time.sleep(0.8)
            return {"success": 1, "documents": []}
        net.set_deadline(time.monotonic() + 5)            # the calendar gets 40%: 2 s
        with mock.patch("gub.sources.steam.get_json", side_effect=fake):
            steam.prefetch(_steam_specs(75), self.ctx, ready=handed.extend)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(handed), 75)
        self.assertIn("error", self.ctx.cache["steam"][1000 + 74])

    def test_hanging_calendar_still_leaves_time_for_the_news_api(self):
        games = []
        for i, spec in enumerate(_steam_specs(40, base=2000)):
            g = game(spec.game)
            g.sources = [spec]
            games.append(g)
        cfg = make_cfg(games)
        ctx = engine.Context(cfg, State(), lambda *_: None)

        def fake(url, **kw):
            if "calendar" in url:
                time.sleep(min(kw.get("timeout", 20), net.time_left() or 20))      # no answer
                raise FetchError("timed out", status=None)
            if "GetNewsForApp" in url:
                appid = int(re.search(r"appid=(\d+)", url).group(1))
                return {"appnews": {"newsitems": [{"gid": str(appid), "title": f"Patch notes {appid}",
                                                   "date": int(time.time()) - 600, "contents": "x",
                                                   "url": "https://example.com"}]}}
            return {"response": {"apps": []}}
        start = time.monotonic()
        with mock.patch("gub.sources.steam.get_json", side_effect=fake):
            out = engine.fetch_all(cfg, ctx, {"steam": steam}, seconds=12)
        self.assertLess(time.monotonic() - start, 12 + 2.5)
        self.assertEqual([str(err) for *_, err in out if err], [])
        self.assertTrue(all(len(items) == 1 for _, _, items, _ in out))

    def test_single_event_lookups_share_one_allowance_per_run(self):
        spec = _steam_specs(1, base=5)[0]
        st = State()
        st.register_source(spec.id)
        ctx = engine.Context(make_cfg([]), st, lambda *_: None)
        ctx.cache["steam"] = {5: {"docs": [{"unique_id": str(100 + n), "start_time": 1000 + n} for n in range(10)],
                                  "events": {}}}
        ctx.cache["steam_lookups"] = {"left": 3, "lock": threading.Lock()}
        calls = []

        def fake(url, **kw):
            calls.append(url)
            return {"event": None}
        with mock.patch("gub.sources.steam.get_json", side_effect=fake):
            items = steam.read(spec, ctx)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(items), 10)                  # the rest stay stubs: a later run reads them
        self.assertTrue(all(i.stub for i in items))

    def test_filtered_items_are_remembered_not_posted(self):
        spec = SourceSpec(id="df/steam/7", game="df", type="steam", options={"appid": 7, "exclude": "bundle"})
        g = game("df")
        g.sources = [spec]
        cfg = make_cfg([g])
        st = State()
        st.register_source(spec.id)
        ctx = engine.Context(cfg, st, lambda *_: None)
        now = int(time.time())

        def ev(gid, name):                   # posted at different times (the post time is an id too)
            return {"gid": gid, "event_name": name, "event_type": 12,
                    "announcement_body": {"posttime": now - 3600 - int(gid), "body": "Details"}}
        ctx.cache["steam"] = {7: {"docs": [{"unique_id": "1", "start_time": now}, {"unique_id": "2", "start_time": now - 10}],
                                  "events": {"1": ev("1", "Holiday Bundle"), "2": ev("2", "Patch notes 1.2")}}}
        items = steam.read(spec, ctx)
        self.assertEqual({i.uid: i.ignore for i in items}, {"1": True, "2": False})
        res = engine.RunResult()
        cands = engine.select(cfg, st, [(g, spec, items, None)], res)
        self.assertEqual([c.item.uid for c in cands], ["2"])
        self.assertTrue(st.seen(spec.id, "1"))            # never looked up or offered again
        self.assertEqual(res.skipped.get("filtered"), 1)


class RunTests(unittest.TestCase):
    def test_seed_waits_for_every_source(self):
        a = game("a")
        cfg = make_cfg([a], limits={"fetch_seconds": 1})
        st = State()
        res = engine.run(cfg, st, FakeHook(), _registry({"a": 2.2}), seed=True, log=lambda *_: None)
        self.assertEqual((res.failed, res.slow), ([], []))
        self.assertTrue(st.is_known_source(a.sources[0].id))

    def test_full_run_forgets_removed_sources_and_reports_its_time(self):
        from test_engine import FakeHook
        a = game("a")
        cfg = make_cfg([a])
        st = State()
        st.register_source(a.sources[0].id)
        st.register_source("gone/feed/123")
        res = engine.run(cfg, st, FakeHook(), _registry({"a": 0.0}), update_board=False, log=lambda *_: None)
        self.assertNotIn("gone/feed/123", st.data["sources"])
        self.assertIn(a.sources[0].id, st.data["sources"])
        self.assertGreater(res.elapsed, 0)
        self.assertEqual(res.slowest[0][0], a.sources[0].id)

    def test_partial_run_keeps_other_sources(self):
        from test_engine import FakeHook
        a = game("a")
        cfg = make_cfg([a])
        st = State()
        st.register_source("other/feed/1")
        engine.run(cfg, st, FakeHook(), _registry({"a": 0.0}), only={"a"}, update_board=False, log=lambda *_: None)
        self.assertIn("other/feed/1", st.data["sources"])


class EnrichBudgetTests(unittest.TestCase):
    def test_late_full_text_is_never_applied(self):
        g = game("x")
        g.sources[0].options["full"] = {"mode": "section"}
        cfg = make_cfg([g])
        ctx = engine.Context(cfg, State(), lambda *_: None)

        def enrich(it, spec, ctx):
            time.sleep(4.0 if it.uid == "slow" else 0.0)
            it.body = "FULL " + it.uid
        reg = {"test": types.SimpleNamespace(read=lambda s, c: [], enrich=enrich)}
        fast = engine.Candidate(g, g.sources[0], item("fast", "Patch notes fast", 2), "patch")
        slow = engine.Candidate(g, g.sources[0], item("slow", "Patch notes slow", 1), "patch")
        start = time.monotonic()
        engine.enrich_all([fast, slow], ctx, reg, seconds=1.5)
        self.assertLess(time.monotonic() - start, 1.5 + 2.0 + 0.4)      # budget + grace
        self.assertEqual(fast.item.body, "FULL fast")
        self.assertTrue(slow.item.body.startswith("Body text"))
        time.sleep(1.0)                                  # the late job finishes now ...
        self.assertTrue(slow.item.body.startswith("Body text"))   # ... and still changes nothing


if __name__ == "__main__":
    unittest.main()

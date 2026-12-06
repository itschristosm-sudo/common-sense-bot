import json
import os
import tempfile
import unittest

from gub.classify import classify
from gub.state import MAX_SEEN, State, fingerprint


class ClassifyTests(unittest.TestCase):
    def test_patch_titles(self):
        for t in ["Patch Notes 13.11", "Release Notes for 12/3/2026", "Update 1.5.2 is here", "Title Update 3",
                  "Balance Changes - December", "Version 2.0.1", "v1.42.0 Changelog", "Known Issues list",
                  "Bug fixes and improvements", "Counter-Strike 2 Update"]:
            self.assertEqual(classify(t), "patch", t)

    def test_hotfix_beats_patch(self):
        self.assertEqual(classify("Hotfix 1.2.3 patch notes"), "hotfix")
        self.assertEqual(classify("Hot Fix - December 4"), "hotfix")

    def test_maintenance_beats_everything(self):
        self.assertEqual(classify("Scheduled maintenance for patch 2.0"), "maintenance")
        self.assertEqual(classify("Server downtime tonight"), "maintenance")

    def test_event_and_news_and_promo(self):
        self.assertEqual(classify("Season 16 is now live"), "event")
        self.assertEqual(classify("Double XP weekend"), "event")
        self.assertEqual(classify("A letter from the team"), "news")
        self.assertEqual(classify("Winter Sale: 50% off"), "promo")
        self.assertEqual(classify("Community Spotlight: fan art"), "promo")

    def test_ban_and_penalty_notices_are_noise(self):
        for t in ["PUBG: BATTLEGROUNDS Weekly Bans Notice (11/23~11/29)",
                  "G.T.I. Security | Notice of penalties for violations",
                  "Ban Announcement - November", "Penalty list for cheating"]:
            self.assertEqual(classify(t, hint="news"), "promo", t)
        self.assertEqual(classify("Forza Horizon 6 Anti-Cheat Update"), "patch")   # a real update stays one

    def test_hints_and_tags(self):
        self.assertEqual(classify("Something vague", tags=["patchnotes"]), "patch")
        self.assertEqual(classify("Something vague", hint="patch"), "patch")
        self.assertEqual(classify("Something vague", hint="event"), "event")
        self.assertEqual(classify("Hotfix today", hint="news"), "hotfix")
        self.assertEqual(classify("Something vague", hint="nonsense"), "news")


class StateTests(unittest.TestCase):
    def test_roundtrip_and_dirty_flag(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sub", "state.json")
            s = State.load(path)
            self.assertFalse(s.dirty)
            self.assertFalse(s.save())                 # nothing to write
            s.register_source("a/steam/1")
            s.mark_seen("a/steam/1", ["x", "y"])
            self.assertTrue(s.dirty)
            self.assertTrue(s.save())
            self.assertFalse(s.dirty)
            again = State.load(path)
            self.assertTrue(again.seen("a/steam/1", "x"))
            self.assertFalse(again.seen("a/steam/1", "z"))
            self.assertTrue(again.is_known_source("a/steam/1"))
            again.mark_seen("a/steam/1", ["x"])        # already known: not dirty
            self.assertFalse(again.dirty)
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["version"], 1)

    def test_seen_list_is_capped(self):
        s = State()
        s.mark_seen("k", [str(i) for i in range(MAX_SEEN + 50)])
        self.assertEqual(len(s.data["sources"]["k"]["seen"]), MAX_SEEN)
        self.assertTrue(s.seen("k", str(MAX_SEEN + 49)))
        self.assertFalse(s.seen("k", "0"))

    def test_failures_only_dirty_at_thresholds(self):
        s = State()
        self.assertEqual(s.note_fail("k", "boom"), 1)
        self.assertTrue(s.dirty)
        s._dirty = False
        for _ in range(3):
            s.note_fail("k", "boom")
        self.assertFalse(s.dirty)                      # 2,3,4: quiet
        self.assertEqual(s.note_fail("k", "boom"), 5)
        self.assertTrue(s.dirty)
        s._dirty = False
        s.note_ok("k")
        self.assertTrue(s.dirty)
        self.assertNotIn("fails", s.data["sources"]["k"])

    def test_title_fingerprints(self):
        self.assertEqual(fingerprint("Patch Notes: 13.11!"), fingerprint("patch notes 13 11"))
        s = State()
        s.remember_title("g", "Patch Notes 13.11")
        self.assertTrue(s.title_seen("g", "PATCH NOTES - 13.11"))
        self.assertFalse(s.title_seen("g", "Patch Notes 13.12"))
        self.assertFalse(s.title_seen("other", "Patch Notes 13.11"))

    def test_latest_only_moves_forward(self):
        s = State()
        s.set_latest("g", {"title": "new", "ts": 200})
        s.set_latest("g", {"title": "old", "ts": 100})
        self.assertEqual(s.latest("g")["title"], "new")

    def test_prune(self):
        s = State()
        s.mark_seen("keep", ["1"])
        s.mark_seen("drop", ["1"])
        self.assertEqual(s.prune_sources(["keep"]), 1)
        self.assertFalse(s.is_known_source("drop"))


if __name__ == "__main__":
    unittest.main()

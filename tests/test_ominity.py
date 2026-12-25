import importlib.util
import json
import tempfile
import threading
import time
import unittest
from datetime import date, timedelta
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import living_store
import experience


MODULE_PATH = Path(__file__).resolve().parents[1] / "ominity.py"
spec = importlib.util.spec_from_file_location("ominity", MODULE_PATH)
ominity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ominity)


class DrawTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        patches = [patch.object(ominity, "STATE_ROOT", root), patch.object(ominity, "STATE_FILE", root / "reading.json")]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_daily_draw_is_stable_until_explicit_redraw(self):
        with patch.object(ominity, "capacity_signature", return_value={"cpu": "C3", "memory": "M4", "storage": "D4"}) as signature, patch.object(ominity, "weather_buckets", return_value={"cpu": 2, "memory": 1, "disk": 3}) as weather:
            first = ominity.run("today")
            again = ominity.run("today")
            redraw = ominity.run("redraw")
        self.assertEqual(signature.call_count, 1)
        self.assertEqual(weather.call_count, 1)
        self.assertEqual(first["reading"], again["reading"])
        self.assertEqual(again["historyCount"], 1)
        self.assertNotEqual(first["reading"]["id"], redraw["reading"]["id"])
        self.assertEqual(redraw["historyCount"], 2)
        self.assertTrue(redraw["reading"]["redraw"])
        self.assertEqual(ominity.run("today")["reading"], redraw["reading"])
        self.assertEqual(first["reading"]["experience"]["weather"], redraw["reading"]["experience"]["weather"])
        self.assertEqual(first["reading"]["experience"]["machineSignature"], redraw["reading"]["experience"]["machineSignature"])
        self.assertEqual(first["reading"]["machine"]["eraId"], redraw["reading"]["machine"]["eraId"])
        stored = ominity.history_path(ominity.STATE_ROOT, first["day"]).read_text()
        self.assertNotIn("MemTotal", stored)
        self.assertNotIn(json.loads((ominity.STATE_ROOT / "identity.json").read_text())["record"]["payload"]["seed"], stored)
        self.assertEqual(first["reading"]["time"]["localDate"], first["day"])

    def test_widget_toggle_does_not_draw(self):
        self.assertIsNone(ominity.run("state")["reading"])
        self.assertTrue(ominity.run("widget-toggle")["widget"])
        self.assertIsNone(ominity.run("state")["reading"])
        self.assertFalse(ominity.run("widget-toggle")["widget"])
        self.assertFalse((ominity.STATE_ROOT / "identity.json").exists())

    def test_legacy_current_reading_is_not_rewritten(self):
        ominity.run("widget-show")
        day = ominity.run("state")["day"]
        legacy = {"day": day, "id": "major-17-the-star", "reversed": False, "drawnAt": "old", "redraw": False}
        ominity.save_state({"widget": True, "reading": legacy, "history": [legacy]})
        result = ominity.run("today")
        self.assertEqual(result["reading"]["id"], legacy["id"])
        self.assertNotIn("experience", result["reading"])
        self.assertFalse((ominity.STATE_ROOT / "identity.json").exists())

    def test_redraw_of_legacy_day_keeps_canonical_and_creates_own_era(self):
        day = ominity.run("state")["day"]
        old = {"day": day, "id": "major-17-the-star", "reversed": False,
               "drawnAt": "old", "redraw": False}
        ominity.save_state({"widget": True, "reading": old, "history": [old]})
        redraw = ominity.run("redraw")["reading"]
        canonical = ominity.load_daily(ominity.STATE_ROOT, day)
        self.assertEqual(canonical["id"], old["id"])
        self.assertEqual(canonical["archiveOrigin"], "legacy-reading")
        self.assertTrue(redraw["redraw"])
        self.assertTrue(redraw["artworkPath"])
        self.assertEqual(redraw["machine"]["eraId"], ominity.load_era_state(ominity.STATE_ROOT)["activeId"])

    def test_concurrent_today_rechecks_after_day_lock(self):
        workers = 8
        start = threading.Barrier(workers)

        def weather():
            time.sleep(0.06)  # Make the pre-lock read race observable.
            return {"cpu": 2, "memory": 1, "disk": 3}

        def call_today(_):
            start.wait()
            return ominity.run("today")

        with patch.object(ominity, "capacity_signature", return_value={"cpu": "C3", "memory": "M4", "storage": "D4"}), patch.object(ominity, "weather_buckets", side_effect=weather) as sampled:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(call_today, range(workers)))
        self.assertEqual(sampled.call_count, 1)
        self.assertEqual(len({json.dumps(result["reading"], sort_keys=True) for result in results}), 1)
        self.assertEqual({result["historyCount"] for result in results}, {1})
        self.assertEqual(len(ominity.list_daily(ominity.STATE_ROOT)), 1)
        lock_file = ominity.STATE_ROOT / "locks" / (results[0]["day"] + ".lock")
        self.assertEqual(lock_file.stat().st_mode & 0o777, 0o600)

    def test_prior_day_in_history_is_found_after_clock_rollback(self):
        cards = ominity.deck()
        older = {"day": "2026-09-20", "id": "major-17-the-star"}
        newer = {"day": "2026-09-21", "id": "major-18-the-moon"}
        self.assertEqual(ominity.reading_for_day({"reading": newer, "history": [older, newer]}, older["day"], cards), older)

    def test_corrupt_state_is_recovered_without_external_effects(self):
        ominity.STATE_FILE.write_text("broken", encoding="utf-8")
        result = ominity.run("today")
        self.assertTrue(result["ok"])
        self.assertEqual(ominity.STATE_FILE.stat().st_mode & 0o777, 0o600)

    def test_daily_record_is_immutable_and_visual_witness_is_verified(self):
        first = ominity.run("today")
        day = first["day"]
        reading = first["reading"]
        self.assertEqual(reading["archiveStatus"], "verified-original")
        self.assertTrue(Path(reading["artworkPath"]).is_file())
        self.assertEqual((ominity.STATE_ROOT / "machine-eras" / (reading["machine"]["eraId"] + ".json")).is_file(), True)
        original = ominity.history_path(ominity.STATE_ROOT, day).read_bytes()
        with patch.object(ominity, "_daypart", return_value="evening"):
            again = ominity.run("today")
        self.assertEqual(first["reading"]["experience"]["prompt"], again["reading"]["experience"]["prompt"])
        self.assertEqual(original, ominity.history_path(ominity.STATE_ROOT, day).read_bytes())
        witness = Path(reading["artworkPath"])
        witness.write_bytes(witness.read_bytes() + b"tamper")
        damaged = ominity.run("state")["reading"]
        self.assertIsNone(damaged["artworkPath"])
        self.assertEqual(damaged["artworkStatus"]["visualWitness"], "modified")
        self.assertEqual(ominity.run("stats")["days"], 1)

    def test_artifact_failure_never_publishes_daily_or_advances_era(self):
        with patch.object(living_store, "_publish_object", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                ominity.run("today")
        day = ominity.run("state")["day"]
        self.assertIsNone(ominity.load_daily(ominity.STATE_ROOT, day))
        self.assertIsNone(ominity.load_era_state(ominity.STATE_ROOT))
        self.assertEqual(list((ominity.STATE_ROOT / "staging").iterdir()), [])
        self.assertEqual(ominity.run("today")["historyCount"], 1)

    def test_failed_daily_json_commit_discards_pending_era(self):
        real_link = living_store.os.link

        def fail_history(source, target, *args, **kwargs):
            if "/history/" in str(target) and str(target).endswith(".json"):
                raise OSError("history unavailable")
            return real_link(source, target, *args, **kwargs)

        with patch.object(living_store.os, "link", side_effect=fail_history):
            with self.assertRaisesRegex(OSError, "history unavailable"):
                ominity.run("today")
        self.assertIsNone(ominity.load_era_state(ominity.STATE_ROOT))
        self.assertEqual(ominity.run("state")["historyCount"], 0)
        self.assertEqual(list((ominity.STATE_ROOT / "pending-eras").iterdir()), [])
        self.assertEqual(ominity.list_era_records(ominity.STATE_ROOT), [])

    def test_recovery_finishes_era_after_daily_json_commit(self):
        with patch.object(living_store, "commit_machine_era", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                ominity.run("today")
        self.assertIsNone(ominity.load_era_state(ominity.STATE_ROOT))
        self.assertEqual(len(ominity.list_daily(ominity.STATE_ROOT)), 1)
        day = ominity.run("state")["day"]
        self.assertIsNotNone(ominity.load_daily(ominity.STATE_ROOT, day))
        self.assertEqual(ominity.run("stats")["eras"][0]["days"], 1)
        self.assertEqual(list((ominity.STATE_ROOT / "pending-eras").iterdir()), [])
        self.assertIsNotNone(ominity.load_era_state(ominity.STATE_ROOT))

    def test_stats_count_canonical_days_separately_from_redraws(self):
        first = ominity.run("today")
        ominity.run("redraw")
        stats = ominity.run("stats")
        history = ominity.run("history")
        self.assertEqual(stats["days"], 1)
        self.assertEqual(stats["redrawCount"], 1)
        self.assertEqual(stats["windows"]["7"]["days"], 1)
        self.assertEqual(len(stats["perCard"]), 78)
        self.assertEqual(sum(item["count"] for item in stats["perCard"]), 1)
        self.assertEqual(stats["eras"][0]["days"], 1)
        self.assertEqual(len(history["days"]), 1)
        self.assertEqual(history["days"][0]["id"], first["reading"]["id"])
        self.assertTrue(history["days"][0]["artworkPath"])

    def test_stats_include_imported_eras_without_reassigning_local_history(self):
        ominity.run("today")
        imported = {"id": experience._era_id(), "ordinal": 1,
                    "displayLabel": "Machine Era 01", "started": "2020-01-01",
                    "ended": "2021-01-01",
                    "classes": {"cpu": "C2", "memory": "M2", "storage": "D2"}}
        living_store.sync_era_records(ominity.STATE_ROOT, [imported])
        eras = ominity.run("stats")["eras"]
        self.assertEqual(len(eras), 2)
        self.assertEqual(eras[0]["id"], imported["id"])
        self.assertEqual(eras[0]["days"], 0)
        self.assertEqual(eras[1]["days"], 1)

    def test_legacy_history_migrates_without_a_ninety_day_cap(self):
        start = date(2025, 1, 1)
        events = [{"day": (start + timedelta(days=index)).isoformat(),
                   "id": "major-17-the-star", "reversed": False,
                   "drawnAt": "old", "redraw": False} for index in range(95)]
        ominity.save_state({"widget": True, "reading": events[-1], "history": events})
        stats = ominity.run("stats")
        self.assertEqual(stats["days"], 95)
        self.assertEqual(stats["topCards"][0]["count"], 95)
        self.assertEqual(len(ominity.run("history")["days"]), 95)
        self.assertEqual(ominity.run("stats")["days"], 95)


class ThreadTest(unittest.TestCase):
    def _entry(self, day: str, card_id: str, *, title: str, arcana: str,
               suit: str | None = None) -> dict:
        return {
            "day": day, "id": card_id, "reversed": False,
            "canonicalSnapshot": {
                "title": title, "arcana": arcana, "suit": suit, "id": card_id,
            },
        }

    def test_return_uses_card_title_and_singular_day(self):
        history = [self._entry("2026-12-24", "major-17-the-star",
                               title="The Star", arcana="major")]
        card = {"id": "major-17-the-star", "title": "The Star", "arcana": "major",
                "suit": None}
        thread = ominity._thread(history, card["id"], "2026-12-25", card, 0)
        self.assertEqual(thread["type"], "return")
        self.assertEqual(thread["text"], "The Star returns after 1 day.")
        self.assertEqual(thread["evidence"]["days"], 1)
        self.assertEqual(thread["evidence"]["previousDay"], "2026-12-24")

    def test_suit_and_arcana_windows_are_factual_and_choice_stable(self):
        history = [
            self._entry("2026-12-19", "minor-wands-02", title="Two of Wands",
                        arcana="minor", suit="Wands"),
            self._entry("2026-12-20", "major-01-the-magician", title="The Magician",
                        arcana="major"),
            self._entry("2026-12-21", "minor-swords-03", title="Three of Swords",
                        arcana="minor", suit="Swords"),
            self._entry("2026-12-22", "major-09-the-hermit", title="The Hermit",
                        arcana="major"),
            self._entry("2026-12-23", "minor-swords-07", title="Seven of Swords",
                        arcana="minor", suit="Swords"),
            self._entry("2026-12-24", "major-17-the-star", title="The Star",
                        arcana="major"),
        ]
        sword = {"id": "minor-swords-04", "title": "Four of Swords",
                 "arcana": "minor", "suit": "Swords"}
        first = ominity._thread(history, sword["id"], "2026-12-25", sword, 0)
        again = ominity._thread(history, sword["id"], "2026-12-25", sword, 0)
        self.assertEqual(first, again)
        self.assertEqual(first["type"], "suit-window")
        self.assertEqual(first["text"],
                         "This is the third Sword in your last seven daily cards.")
        self.assertEqual(first["evidence"]["count"], 3)
        self.assertEqual(first["evidence"]["window"], 7)

        major = {"id": "major-02-the-high-priestess", "title": "The High Priestess",
                 "arcana": "major", "suit": None}
        arcana = ominity._thread(history[-4:], major["id"], "2026-12-25", major, 0)
        self.assertEqual(arcana["type"], "arcana-window")
        self.assertEqual(arcana["text"],
                         "Three of your last five cards have been Major Arcana.")
        self.assertEqual(arcana["evidence"]["count"], 3)
        self.assertEqual(arcana["evidence"]["days"][-1], "2026-12-25")

    def test_thread_choice_selects_among_candidates_without_using_today(self):
        history = [
            self._entry("2026-12-18", "minor-swords-02", title="Two of Swords",
                        arcana="minor", suit="Swords"),
            self._entry("2026-12-19", "major-00-the-fool", title="The Fool",
                        arcana="major"),
            self._entry("2026-12-20", "minor-swords-05", title="Five of Swords",
                        arcana="minor", suit="Swords"),
            self._entry("2026-12-21", "major-08-strength", title="Strength",
                        arcana="major"),
            self._entry("2026-12-22", "minor-cups-01", title="Ace of Cups",
                        arcana="minor", suit="Cups"),
            self._entry("2026-12-23", "major-10-wheel-of-fortune", title="Wheel of Fortune",
                        arcana="major"),
            self._entry("2026-12-24", "minor-swords-08", title="Eight of Swords",
                        arcana="minor", suit="Swords"),
            # Same-day prior must not feed Thread candidates.
            self._entry("2026-12-25", "minor-swords-08", title="Eight of Swords",
                        arcana="minor", suit="Swords"),
        ]
        card = {"id": "minor-swords-08", "title": "Eight of Swords",
                "arcana": "minor", "suit": "Swords"}
        types = {
            ominity._thread(history, card["id"], "2026-12-25", card, index)["type"]
            for index in range(3)
        }
        self.assertEqual(types, {"return", "suit-window"})
        returning = ominity._thread(history, card["id"], "2026-12-25", card, 0)
        self.assertEqual(returning["type"], "return")
        self.assertEqual(returning["text"], "Eight of Swords returns after 1 day.")
        self.assertEqual(returning["evidence"]["previousDay"], "2026-12-24")
        suit = ominity._thread(history, card["id"], "2026-12-25", card, 1)
        self.assertEqual(suit["type"], "suit-window")
        self.assertNotIn("2026-12-25", suit["evidence"]["days"][:-1])
        redraw_only = ominity._thread(history, card["id"], "2026-12-25", card, 1,
                                      windowed=False)
        self.assertEqual(redraw_only["type"], "return")


class ThreadDrawTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        for item in (patch.object(ominity, "STATE_ROOT", root),
                     patch.object(ominity, "STATE_FILE", root / "reading.json")):
            item.start()
            self.addCleanup(item.stop)

    def test_draw_persists_return_thread_from_prior_history(self):
        cards = ominity.deck()
        card = cards["major-17-the-star"]
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        living_store.commit_legacy(
            ominity.STATE_ROOT,
            {"day": yesterday, "id": card["id"], "reversed": False},
            card,
        )
        with patch.object(ominity, "choose", return_value=card["id"]), \
             patch.object(ominity, "capacity_signature",
                          return_value={"cpu": "C3", "memory": "M4", "storage": "D4"}), \
             patch.object(ominity, "weather_buckets",
                          return_value={"cpu": 2, "memory": 1, "disk": 3}):
            reading = ominity.run("today")["reading"]
        thread = reading["experience"]["thread"]
        self.assertEqual(thread["type"], "return")
        self.assertEqual(thread["text"], "The Star returns after 1 day.")
        self.assertEqual(thread["evidence"]["previousDay"], yesterday)
        stored = ominity.load_daily(ominity.STATE_ROOT, reading["day"])
        self.assertEqual(stored["experience"]["thread"], thread)
        self.assertEqual(ominity.run("today")["reading"]["experience"]["thread"], thread)

    def test_redraw_does_not_restat_canonical_window_counts(self):
        cards = ominity.deck()
        today = date.today()
        prior = [
            (cards["major-00-the-fool"], 4),
            (cards["major-01-the-magician"], 3),
            (cards["major-09-the-hermit"], 2),
            (cards["cups-02-two"], 1),
        ]
        for card, offset in prior:
            day = (today - timedelta(days=offset)).isoformat()
            living_store.commit_legacy(
                ominity.STATE_ROOT,
                {"day": day, "id": card["id"], "reversed": False},
                card,
            )
        canonical = cards["swords-03-three"]
        redraw_card = cards["major-17-the-star"]
        with patch.object(ominity, "choose", return_value=canonical["id"]), \
             patch.object(ominity, "capacity_signature",
                          return_value={"cpu": "C3", "memory": "M4", "storage": "D4"}), \
             patch.object(ominity, "weather_buckets",
                          return_value={"cpu": 2, "memory": 1, "disk": 3}):
            first = ominity.run("today")["reading"]
        self.assertEqual(first["id"], canonical["id"])
        self.assertEqual(first["experience"]["thread"]["type"], "arcana-window")
        self.assertEqual(first["experience"]["thread"]["evidence"]["count"], 3)
        self.assertEqual(first["experience"]["thread"]["text"],
                         "Three of your last five cards have been Major Arcana.")
        with patch.object(ominity, "choose", return_value=redraw_card["id"]):
            redraw = ominity.run("redraw")["reading"]
        self.assertEqual(redraw["id"], redraw_card["id"])
        self.assertTrue(redraw["redraw"])
        thread = redraw["experience"]["thread"]
        self.assertTrue(thread is None or thread["type"] == "return")
        stored = ominity.load_daily(ominity.STATE_ROOT, first["day"])
        self.assertEqual(stored["experience"]["thread"]["evidence"]["count"], 3)
        self.assertEqual(ominity.run("stats")["arcana"]["major"], 0.6)


if __name__ == "__main__":
    unittest.main()

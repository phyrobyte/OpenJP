import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import animepi_learning as learning


class LearningV2Tests(unittest.TestCase):
    def test_srs_metrics_expose_workload_and_survival_signals(self):
        now = 2_000_000_000
        profile = {}
        learning.ensure_profile(profile)
        profile["anki_reviews"] = {
            "1:1": {"timestamp": now - 100, "rating": 3, "duration_ms": 1200, "previous_interval": 10, "review_type": 1},
            "2:2": {"timestamp": now - 200, "rating": 1, "duration_ms": 2400, "previous_interval": 0, "review_type": 0},
        }
        metrics = learning.srs_metrics(profile, now=now)
        self.assertEqual(metrics["reviews_today"], 2)
        self.assertEqual(metrics["retention_30d"], 0.5)
        self.assertEqual(metrics["interval_survival"], 1.0)
        self.assertEqual(metrics["new_card_survival"], 0.0)

    def test_legacy_stages_migrate_without_claiming_retrieval(self):
        profile = {"word_stats": {"x": {"lemma": "見る", "status": "learning", "exposures": 4}}}
        learning.ensure_profile(profile)
        self.assertEqual(profile["learning_version"], 2)
        self.assertEqual(profile["word_stats"]["x"]["status"], "grounded")
        self.assertEqual(profile["word_stats"]["x"]["possible_encounters"], 4)

    def test_echo_and_anki_reviews_advance_distinct_stages(self):
        profile = {}
        word = {"lemma": "見る", "reading": "みる", "pos": "動詞"}
        learning.merge_word_events(profile, [{**word, "kind": "ground"}, {**word, "kind": "echo", "answer": "knew"}])
        item = profile["word_stats"][learning.word_key(**word)]
        self.assertEqual(item["status"], "retrievable")
        learning.merge_word_events(profile, [{**word, "kind": "anki_review", "rating": 3}] * 2)
        self.assertEqual(item["status"], "maintained")

    def test_episode_plan_is_bounded_and_requires_context(self):
        profile = {}
        for index in range(8):
            learning.merge_word_events(profile, [{
                "lemma": f"語{index}", "kind": "notice", "sentence": f"文{index}",
                "video": "episode.mp4", "title": "Show",
            }])
        plan = learning.episode_plan(profile, "Show", "episode.mp4", 99)
        self.assertEqual(len(plan["primers"]), 3)
        self.assertTrue(all(item["context"]["sentence"] for item in plan["primers"]))

    def test_learning_media_bounds_are_short_and_nonnegative(self):
        self.assertEqual(learning.clip_bounds(-4, 100), (0.0, 8.0))
        self.assertEqual(learning.clip_bounds(12, 11), (12.0, 12.1))

    def test_high_srs_burden_pauses_new_cards(self):
        profile = {}
        learning.ensure_profile(profile)
        learning.record_snapshot(profile, {"due": 120})
        self.assertEqual(learning.adaptive_card_limit(profile), 0)
        with self.assertRaises(ValueError):
            learning.queue_note(profile, {"lemma": "見る", "fields": {"Front": "見る"}})

    def test_outbox_is_idempotent_after_success(self):
        profile = {}
        item = learning.queue_note(profile, {"lemma": "見る", "fields": {"Front": "見る"}}, now=100)
        self.assertIn(f"animepi::id::{item['id']}", item["note"]["tags"])
        learning.record_export_result(profile, item["id"], {"ok": True, "note_id": 2, "card_ids": [3]})
        self.assertEqual(learning.pending_notes(profile), [])

    def test_review_dedup_and_rating_semantics(self):
        profile = {}
        row = {"revlog_id": 1000, "card_id": 2, "timestamp": 100, "rating": 2, "duration_ms": 900}
        first = learning.ingest_reviews(profile, [row])
        second = learning.ingest_reviews(profile, [row])
        self.assertEqual(first["accepted"], 1)
        self.assertEqual(len(first["accepted_reviews"]), 1)
        self.assertEqual(second["duplicates"], 1)
        self.assertEqual(second["accepted_reviews"], [])
        self.assertEqual(first["metrics"]["again_30d"], 0)
        self.assertEqual(first["metrics"]["hard_30d"], 0)  # historical timestamp is outside the window

    def test_pairing_requires_private_http_and_token_is_scoped(self):
        profile = {}
        learning.ensure_profile(profile)
        with self.assertRaises(ValueError):
            learning.create_pairing(profile, "http://example.com", now=100)
        pair = learning.create_pairing(profile, "http://192.168.0.238:8090", now=100)
        device = learning.exchange_pairing(profile, pair["code"], "Test", now=101)
        self.assertIsNotNone(learning.authenticate_device(profile, device["token"]))
        self.assertIsNone(learning.authenticate_device(profile, "wrong"))

    def test_append_events_batches_jsonl(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"library_dir": tmp}
            learning.append_events(cfg, "p", [{"kind": "one", "created": 100}, {"kind": "two", "created": 100}])
            paths = list((Path(tmp) / ".animepi_learning" / "p").glob("*.jsonl"))
            self.assertEqual(len(paths), 1)
            self.assertEqual(len(paths[0].read_text().splitlines()), 2)

    def test_assignments_are_stable_and_causal_gate_is_conservative(self):
        self.assertEqual(
            learning.deterministic_assignment("p", "e", "w"),
            learning.deterministic_assignment("p", "e", "w"),
        )
        self.assertFalse(learning.causal_gate(18, 19, 10, 20)["supported"])
        self.assertTrue(learning.causal_gate(38, 40, 20, 40)["supported"])


if __name__ == "__main__":
    unittest.main()

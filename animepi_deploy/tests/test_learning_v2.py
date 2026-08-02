import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import animepi_learning as learning
from animepi_app import srs


class LearningV2Tests(unittest.TestCase):
    def test_srs_metrics_expose_workload_and_survival_signals(self):
        now = 2_000_000_000
        profile = {}
        learning.ensure_profile(profile)
        profile["review_log"] = [
            {"review_time": now - 100, "rating": 3, "duration_ms": 1200,
             "scheduled_days": 10, "state": srs.REVIEW},
            {"review_time": now - 200, "rating": 1, "duration_ms": 2400,
             "scheduled_days": 0, "state": srs.NEW},
        ]
        metrics = learning.srs_metrics(profile, now=now)
        self.assertEqual(metrics["reviews_today"], 2)
        self.assertEqual(metrics["retention_30d"], 0.5)
        self.assertEqual(metrics["interval_survival"], 1.0)
        self.assertEqual(metrics["new_card_survival"], 0.0)

    def test_srs_metrics_count_due_from_live_card_state(self):
        """Due/new/learning come from our own cards, not a client snapshot."""
        now = 2_000_000_000
        profile = {}
        learning.ensure_profile(profile)
        due_card, _ = srs.review(srs.new_card(now=now - 40 * 86400), srs.GOOD, now=now - 40 * 86400)
        fresh_card, _ = srs.review(srs.new_card(now=now), srs.EASY, now=now)
        profile["srs_cards"] = {
            "due": due_card,
            "fresh": fresh_card,
            "untouched": srs.new_card(now=now),
        }
        metrics = learning.srs_metrics(profile, now=now)
        self.assertEqual(metrics["due"], 1)
        self.assertEqual(metrics["new"], 1)

    def test_legacy_stages_migrate_without_claiming_retrieval(self):
        profile = {
            "word_stats": {"x": {"lemma": "見る", "status": "learning", "exposures": 4}},
            "experiments": {"old": {}},
            "learning_flags": {"interventions": True, "aci_shadow": True},
        }
        learning.ensure_profile(profile)
        self.assertEqual(profile["learning_version"], 2)
        self.assertEqual(profile["word_stats"]["x"]["status"], "grounded")
        self.assertEqual(profile["word_stats"]["x"]["possible_encounters"], 4)
        self.assertNotIn("experiments", profile)
        self.assertEqual(profile["learning_flags"], {})
        self.assertEqual(profile["srs_cards"], {})
        self.assertEqual(profile["review_log"], [])

    def test_echo_and_srs_reviews_advance_distinct_stages(self):
        profile = {}
        word = {"lemma": "見る", "reading": "みる", "pos": "動詞"}
        learning.merge_word_events(profile, [{**word, "kind": "ground"}, {**word, "kind": "echo", "answer": "knew"}])
        item = profile["word_stats"][learning.word_key(**word)]
        self.assertEqual(item["status"], "retrievable")
        learning.merge_word_events(profile, [{**word, "kind": "srs_review", "rating": 3}] * 2)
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
        now = 2_000_000_000
        profile = {}
        learning.ensure_profile(profile)
        # 120 cards all overdue -> intake must stop.
        for i in range(120):
            card, _ = srs.review(srs.new_card(now=now - 400 * 86400), srs.GOOD, now=now - 400 * 86400)
            profile["srs_cards"][f"w{i}"] = card
        self.assertEqual(learning.srs_metrics(profile, now=now)["due"], 120)
        self.assertEqual(learning.adaptive_card_limit(profile, now=now), 0)

    def test_append_events_batches_jsonl(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"library_dir": tmp}
            learning.append_events(cfg, "p", [{"kind": "one", "created": 100}, {"kind": "two", "created": 100}])
            paths = list((Path(tmp) / ".animepi_learning" / "p").glob("*.jsonl"))
            self.assertEqual(len(paths), 1)
            self.assertEqual(len(paths[0].read_text().splitlines()), 2)

if __name__ == "__main__":
    unittest.main()

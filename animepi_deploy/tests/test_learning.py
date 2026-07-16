import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import animepi_web


class LearningStateTests(unittest.TestCase):
    def test_exposures_are_merged_without_claiming_mastery(self):
        profile = {}
        animepi_web.merge_word_events(profile, [
            {"lemma": "食べる", "reading": "たべる", "pos": "動詞", "kind": "exposure", "mode": "en_primary_jp_secondary", "title": "Test"},
            {"lemma": "食べる", "reading": "たべる", "pos": "動詞", "kind": "exposure", "mode": "en_primary_jp_secondary", "title": "Test"},
        ], now=100)
        item = next(iter(profile["word_stats"].values()))
        self.assertEqual(item["exposures"], 2)
        self.assertEqual(item["status"], "encountered")
        self.assertEqual(item["modes"]["en_primary_jp_secondary"], 2)

    def test_lookup_card_and_manual_status_remain_distinct(self):
        profile = {}
        base = {"lemma": "見る", "reading": "みる", "pos": "動詞"}
        animepi_web.merge_word_events(profile, [{**base, "kind": "lookup"}], now=100)
        item = next(iter(profile["word_stats"].values()))
        self.assertEqual(item["status"], "noticed")
        animepi_web.merge_word_events(profile, [{**base, "kind": "card"}], now=101)
        self.assertEqual(item["status"], "noticed")
        animepi_web.set_word_status(profile, **base, status="known", now=102)
        self.assertEqual(item["status"], "declared_known")
        self.assertEqual(item["lookups"], 1)
        self.assertEqual(item["cards"], 1)

    def test_homophones_with_different_lemmas_do_not_collapse(self):
        profile = {}
        animepi_web.merge_word_events(profile, [
            {"lemma": "会う", "reading": "あう", "pos": "動詞"},
            {"lemma": "合う", "reading": "あう", "pos": "動詞"},
        ], now=100)
        self.assertEqual(len(profile["word_stats"]), 2)


if __name__ == "__main__":
    unittest.main()

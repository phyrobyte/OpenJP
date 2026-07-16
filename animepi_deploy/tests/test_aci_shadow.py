import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import animepi_aci
import animepi_learning


class ACIShadowTests(unittest.TestCase):
    def test_assignments_and_echoes_are_joined_without_using_observational_reviews(self):
        events = [
            {"kind": "episode_plan", "experiment": "primer_exposure_v1", "profile_id": "p", "video": "e",
             "assignments": [{"word_key": "w", "assignment": "primer"}]},
            {"kind": "echo", "experiment": "primer_exposure_v1", "profile_id": "p", "video": "e",
             "word_key": "w", "answer": "knew", "id": "1"},
            {"kind": "anki_review", "rating": 4, "id": "2"},
        ]
        counts, episodes = animepi_aci.experiment_counts(events)
        self.assertEqual(counts["primer"], {"successes": 1, "total": 1})
        self.assertEqual(len(episodes), 1)

    def test_guard_checks_converter_before_load(self):
        with mock.patch.object(animepi_aci, "converter_active", return_value=True):
            self.assertEqual(animepi_aci.guard_reason(), "converter_active")

    def test_insufficient_data_never_reaches_aci(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = animepi_aci.analyze(tmp)
        self.assertFalse(report["gate"]["supported"])
        self.assertEqual(report["concepts"], [])


if __name__ == "__main__":
    unittest.main()

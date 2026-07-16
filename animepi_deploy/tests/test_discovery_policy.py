import importlib.util
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("animepi", Path(__file__).parents[1] / "animepi.py")
animepi = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(animepi)


class DiscoveryPolicyTests(unittest.TestCase):
    def test_nsfw_tags_are_rejected_without_using_age_rating(self):
        media = {"isAdult": False, "genres": ["Drama"], "tags": [{"name": "Nudity", "category": "Sexual Content", "rank": 40}]}
        self.assertEqual(animepi.discovery_rejection(media, {"exclude_nsfw": True}), "nsfw_metadata")

    def test_mature_non_nsfw_series_is_not_rejected(self):
        media = {"isAdult": False, "genres": ["Drama", "Thriller"], "tags": [{"name": "War", "category": "Theme-Narrative", "rank": 90}]}
        self.assertIsNone(animepi.discovery_rejection(media, {"exclude_nsfw": True}))

    def test_genre_and_age_filters(self):
        self.assertEqual(animepi.discovery_rejection({"seasonYear": 1980}, {"min_year": 1990}), "too_old")
        self.assertEqual(animepi.discovery_rejection({"genres": ["Ecchi"]}, {"excluded_genres": ["Ecchi"]}), "excluded_genre")

    def test_preferred_genre_improves_recommendation(self):
        policy = {"preferred_genres": ["Mystery"], "priority_mode": "balanced"}
        base = {"averageScore": 80, "popularity": 10000, "status": "FINISHED"}
        self.assertGreater(animepi.recommendation_score({**base, "genres": ["Mystery"]}, policy), animepi.recommendation_score({**base, "genres": ["Comedy"]}, policy))


if __name__ == "__main__":
    unittest.main()

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import animepi_learning as learning
from animepi_app import srs

DAY = 86400
NOW = 2_000_000_000


def word(**over):
    base = {"lemma": "食べる", "reading": "たべる", "pos": "動詞"}
    base.update(over)
    return base


KEY = learning.word_key("食べる", "たべる", "動詞")


class CardCreationTests(unittest.TestCase):
    def test_no_card_before_grounded(self):
        profile = {}
        learning.merge_word_events(profile, [
            {**word(), "kind": "exposure"},
            {**word(), "kind": "lookup"},
        ], now=NOW)
        self.assertEqual(profile["word_stats"][KEY]["status"], "noticed")
        self.assertEqual(profile["srs_cards"], {})

    def test_card_created_at_grounded(self):
        profile = {}
        learning.merge_word_events(profile, [{**word(), "kind": "ground"}], now=NOW)
        self.assertIn(KEY, profile["srs_cards"])
        self.assertEqual(profile["srs_cards"][KEY]["state"], srs.NEW)

    def test_mining_promotes_directly_without_grounding(self):
        profile = {}
        result = learning.mine_word(profile, {
            "lemma": "食べる", "reading": "たべる", "pos": "動詞",
            "glossary": "to eat", "title": "Attack on Titan", "sentence": "魚を食べる",
        }, now=NOW)
        self.assertEqual(result["key"], KEY)
        self.assertIn(KEY, profile["srs_cards"])
        self.assertEqual(profile["word_stats"][KEY]["status"], "grounded")
        self.assertEqual(profile["word_stats"][KEY]["glossary"], "to eat")

    def test_mining_requires_a_word(self):
        with self.assertRaises(ValueError):
            learning.mine_word({}, {"lemma": "  "}, now=NOW)


class PassiveExposureWiringTests(unittest.TestCase):
    def _grounded(self):
        profile = {}
        learning.mine_word(profile, word(), now=NOW)
        profile["srs_cards"][KEY], _ = srs.review(profile["srs_cards"][KEY], srs.GOOD, now=NOW)
        return profile

    def test_watching_strengthens_the_card(self):
        profile = self._grounded()
        before = profile["srs_cards"][KEY]["stability"]
        learning.merge_word_events(profile, [
            {**word(), "kind": "exposure", "mode": "watch", "title": "Bleach",
             "created": NOW + 5 * DAY},
        ], now=NOW + 5 * DAY)
        self.assertGreater(profile["srs_cards"][KEY]["stability"], before)
        self.assertEqual(profile["srs_cards"][KEY]["passive_since_review"], 1)

    def test_new_show_counts_as_novel_context(self):
        profile = self._grounded()
        learning.merge_word_events(profile, [
            {**word(), "kind": "exposure", "mode": "watch", "title": "Bleach",
             "created": NOW + 5 * DAY},
        ], now=NOW + 5 * DAY)
        first = profile["srs_cards"][KEY]["distinct_contexts"]
        learning.merge_word_events(profile, [
            {**word(), "kind": "exposure", "mode": "watch", "title": "Naruto",
             "created": NOW + 6 * DAY},
        ], now=NOW + 6 * DAY)
        self.assertGreater(profile["srs_cards"][KEY]["distinct_contexts"], first)

    def test_repeat_show_is_not_novel(self):
        profile = self._grounded()
        for day in (5, 6):
            learning.merge_word_events(profile, [
                {**word(), "kind": "exposure", "mode": "watch", "title": "Bleach",
                 "created": NOW + day * DAY},
            ], now=NOW + day * DAY)
        self.assertEqual(profile["srs_cards"][KEY]["distinct_contexts"], 1)

    def test_watching_is_bimodal_and_beats_reading(self):
        watched = self._grounded()
        read = self._grounded()
        event = {**word(), "kind": "exposure", "created": NOW + 5 * DAY}
        learning.merge_word_events(watched, [{**event, "mode": "watch"}], now=NOW + 5 * DAY)
        learning.merge_word_events(read, [{**event, "mode": "unknown"}], now=NOW + 5 * DAY)
        self.assertGreater(
            watched["srs_cards"][KEY]["stability"], read["srs_cards"][KEY]["stability"]
        )

    def test_repeats_within_one_batch_have_diminishing_returns(self):
        once = self._grounded()
        many = self._grounded()
        event = {**word(), "kind": "exposure", "mode": "watch", "created": NOW + 5 * DAY}
        learning.merge_word_events(once, [event], now=NOW + 5 * DAY)
        learning.merge_word_events(many, [event] * 8, now=NOW + 5 * DAY)
        gain_once = once["srs_cards"][KEY]["stability"]
        gain_many = many["srs_cards"][KEY]["stability"]
        # More exposure still helps, but nowhere near 8x.
        self.assertGreater(gain_many, gain_once)
        base = self._grounded()["srs_cards"][KEY]["stability"]
        self.assertLess(gain_many - base, 8 * (gain_once - base))

    def test_lookup_raises_difficulty(self):
        profile = self._grounded()
        before = profile["srs_cards"][KEY]["difficulty"]
        learning.merge_word_events(profile, [
            {**word(), "kind": "lookup", "created": NOW + DAY},
        ], now=NOW + DAY)
        self.assertGreater(profile["srs_cards"][KEY]["difficulty"], before)


class ReviewSubmissionTests(unittest.TestCase):
    def _carded(self):
        profile = {}
        learning.mine_word(profile, word(), now=NOW)
        return profile

    def test_review_schedules_and_logs(self):
        profile = self._carded()
        result = learning.submit_review(profile, KEY, srs.GOOD, now=NOW, duration_ms=1500)
        self.assertEqual(result["card"]["state"], srs.REVIEW)
        self.assertGreater(result["card"]["due"], NOW)
        self.assertEqual(len(profile["review_log"]), 1)
        self.assertEqual(profile["review_log"][0]["word_key"], KEY)
        self.assertEqual(profile["review_log"][0]["duration_ms"], 1500)

    def test_unknown_card_raises(self):
        with self.assertRaises(KeyError):
            learning.submit_review(self._carded(), "nope", srs.GOOD, now=NOW)

    def test_repeated_passes_advance_to_maintained(self):
        profile = self._carded()
        learning.submit_review(profile, KEY, srs.GOOD, now=NOW)
        profile["word_stats"][KEY]["status"] = "retrievable"
        learning.submit_review(profile, KEY, srs.GOOD, now=NOW + 10 * DAY)
        learning.submit_review(profile, KEY, srs.GOOD, now=NOW + 40 * DAY)
        self.assertEqual(profile["word_stats"][KEY]["status"], "maintained")

    def test_review_log_is_bounded(self):
        profile = self._carded()
        profile["review_log"] = [{"review_time": 0}] * learning.MAX_REVIEW_LOG
        learning.submit_review(profile, KEY, srs.GOOD, now=NOW)
        self.assertEqual(len(profile["review_log"]), learning.MAX_REVIEW_LOG)


class DueQueueTests(unittest.TestCase):
    def _due_profile(self):
        profile = {}
        for lemma in ("食べる", "飲む", "走る"):
            learning.mine_word(profile, {"lemma": lemma}, now=NOW)
            key = learning.word_key(lemma)
            learning.submit_review(profile, key, srs.GOOD, now=NOW)
        return profile

    def test_due_cards_are_returned_after_the_interval(self):
        profile = self._due_profile()
        self.assertEqual(learning.due_queue(profile, now=NOW)["total_due"], 0)
        later = learning.due_queue(profile, now=NOW + 90 * DAY)
        self.assertEqual(later["total_due"], 3)

    def test_upcoming_episode_words_are_deferred_not_tested(self):
        profile = self._due_profile()
        result = learning.due_queue(
            profile, now=NOW + 90 * DAY,
            upcoming_words={learning.word_key("食べる")},
        )
        self.assertEqual(result["total_due"], 2)
        self.assertEqual(len(result["deferred_to_immersion"]), 1)
        self.assertEqual(result["deferred_to_immersion"][0]["lemma"], "食べる")

    def test_recently_seen_words_are_suppressed_as_massed_practice(self):
        profile = self._due_profile()
        key = learning.word_key("食べる")
        profile["srs_cards"][key] = srs.passive_exposure(
            profile["srs_cards"][key], now=NOW + 90 * DAY
        )
        result = learning.due_queue(profile, now=NOW + 90 * DAY)
        self.assertEqual(result["suppressed_recent"], 1)
        self.assertNotIn("食べる", [row["lemma"] for row in result["due"]])

    def test_most_forgotten_sorts_first(self):
        profile = self._due_profile()
        # Give one card a much longer interval so it is comparatively fresher.
        strong = learning.word_key("走る")
        profile["srs_cards"][strong]["stability"] = 500.0
        rows = learning.due_queue(profile, now=NOW + 200 * DAY)["due"]
        self.assertEqual(rows[-1]["lemma"], "走る")

    def test_manually_known_words_never_appear(self):
        profile = self._due_profile()
        profile["word_stats"][learning.word_key("食べる")]["status"] = "declared_known"
        rows = learning.due_queue(profile, now=NOW + 90 * DAY)["due"]
        self.assertNotIn("食べる", [row["lemma"] for row in rows])


class FunnelTests(unittest.TestCase):
    def test_funnel_counts_each_stage(self):
        profile = {}
        learning.merge_word_events(profile, [
            {"lemma": "A", "kind": "exposure"},
            {"lemma": "B", "kind": "lookup"},
            {"lemma": "C", "kind": "ground"},
        ], now=NOW)
        funnel = learning.acquisition_funnel(profile)
        self.assertEqual(funnel["encountered"], 1)
        self.assertEqual(funnel["noticed"], 1)
        self.assertEqual(funnel["grounded"], 1)


if __name__ == "__main__":
    unittest.main()


class NewCardIntroductionTests(unittest.TestCase):
    def _mined(self, count):
        profile = {}
        for i in range(count):
            learning.mine_word(profile, {"lemma": f"語{i}"}, now=NOW)
        return profile

    def test_new_cards_are_offered_for_a_first_review(self):
        """Regression: NEW cards are never `is_due`, so without an explicit
        introduction path a freshly mined word would never be shown."""
        profile = self._mined(2)
        queue = learning.due_queue(profile, now=NOW)
        self.assertEqual(len(queue["due"]), 2)
        self.assertEqual(queue["new_available"], 2)

    def test_new_card_intake_is_throttled_by_the_daily_limit(self):
        profile = self._mined(10)
        queue = learning.due_queue(profile, now=NOW)
        self.assertEqual(len(queue["due"]), learning.MAX_DAILY_CARDS)

    def test_cards_introduced_today_reduce_the_remaining_allowance(self):
        profile = self._mined(10)
        first = learning.due_queue(profile, now=NOW)["due"][0]
        learning.submit_review(profile, first["key"], srs.GOOD, now=NOW)
        queue = learning.due_queue(profile, now=NOW)
        self.assertEqual(queue["new_available"], learning.MAX_DAILY_CARDS - 1)

    def test_reviews_come_before_new_cards(self):
        profile = self._mined(5)
        key = learning.word_key("語0")
        learning.submit_review(profile, key, srs.GOOD, now=NOW)
        rows = learning.due_queue(profile, now=NOW + 90 * DAY)["due"]
        self.assertEqual(rows[0]["lemma"], "語0")

    def test_new_words_covered_by_the_next_episode_are_not_introduced(self):
        profile = self._mined(3)
        queue = learning.due_queue(profile, now=NOW, upcoming_words={learning.word_key("語0")})
        self.assertNotIn("語0", [row["lemma"] for row in queue["due"]])


class ModalityWiringTests(unittest.TestCase):
    """The client must be able to tell the scheduler which channels were used.

    Regression: the client sent a compound analytics label
    ("watch_jp_primary_en_secondary") while the server compared it against a
    bare "watch". It never matched, so every word met while watching was
    scored text_only and the bimodal weighting -- the extension that makes
    watching worth more than reading -- never ran at all.
    """

    def _exposure(self, **over):
        event = {**word(), "kind": "exposure", "created": NOW + 5 * DAY}
        event.update(over)
        return event

    def test_explicit_modality_is_honoured(self):
        for modality in learning.MODALITIES:
            profile = {}
            learning.mine_word(profile, word(), now=NOW)
            profile["srs_cards"][KEY], _ = srs.review(
                profile["srs_cards"][KEY], srs.GOOD, now=NOW)
            learning.merge_word_events(
                profile, [self._exposure(modality=modality)], now=NOW + 5 * DAY)
            self.assertEqual(
                list(profile["srs_cards"][KEY]["modalities"]), [modality],
                f"explicit modality {modality} was not recorded",
            )

    def test_compound_playback_label_still_means_bimodal(self):
        """The exact string the player produces must not be read as text-only."""
        profile = {}
        learning.mine_word(profile, word(), now=NOW)
        profile["srs_cards"][KEY], _ = srs.review(profile["srs_cards"][KEY], srs.GOOD, now=NOW)
        learning.merge_word_events(
            profile,
            [self._exposure(mode="watch_jp_primary_en_secondary")],
            now=NOW + 5 * DAY,
        )
        self.assertEqual(list(profile["srs_cards"][KEY]["modalities"]), ["audio_text"])

    def test_dictionary_browsing_stays_text_only(self):
        profile = {}
        learning.mine_word(profile, word(), now=NOW)
        profile["srs_cards"][KEY], _ = srs.review(profile["srs_cards"][KEY], srs.GOOD, now=NOW)
        learning.merge_word_events(
            profile, [self._exposure(mode="unknown")], now=NOW + 5 * DAY)
        self.assertEqual(list(profile["srs_cards"][KEY]["modalities"]), ["text_only"])

    def test_watching_beats_reading_end_to_end(self):
        """The whole point of the signal: the same word met while watching
        must gain more stability than met while reading."""
        def stability(modality):
            profile = {}
            learning.mine_word(profile, word(), now=NOW)
            profile["srs_cards"][KEY], _ = srs.review(
                profile["srs_cards"][KEY], srs.GOOD, now=NOW)
            learning.merge_word_events(
                profile, [self._exposure(modality=modality)], now=NOW + 5 * DAY)
            return profile["srs_cards"][KEY]["stability"]

        self.assertGreater(stability("audio_text"), stability("text_only"))
        self.assertGreater(stability("text_only"), stability("audio_only"))


class EchoGradingTests(unittest.TestCase):
    """End-of-episode recall must feed the scheduler, not just the ladder.

    This is the immersion-to-FSRS link: an episode teaches words, the viewer
    is asked about them while the context is fresh, and the schedule moves.
    """

    def _carded(self):
        profile = {}
        learning.mine_word(profile, word(), now=NOW)
        learning.submit_review(profile, KEY, srs.GOOD, now=NOW)
        return profile

    def test_knowing_a_word_extends_its_interval(self):
        profile = self._carded()
        before = profile["srs_cards"][KEY]["due"]
        card = learning.grade_echo(profile, "食べる", "たべる", "動詞", "knew", now=NOW + 30 * DAY)
        self.assertIsNotNone(card)
        self.assertGreater(card["due"], before)
        self.assertEqual(card["reps"], 2)

    def test_missing_a_word_counts_as_a_lapse(self):
        profile = self._carded()
        card = learning.grade_echo(profile, "食べる", "たべる", "動詞", "missed", now=NOW + 30 * DAY)
        self.assertEqual(card["lapses"], 1)
        self.assertEqual(card["state"], srs.RELEARNING)

    def test_almost_is_hard_not_a_failure(self):
        """Partial recall still strengthens the trace; treating it as a lapse
        would collapse intervals for words the viewer nearly has."""
        profile = self._carded()
        card = learning.grade_echo(profile, "食べる", "たべる", "動詞", "almost", now=NOW + 30 * DAY)
        self.assertEqual(card["lapses"], 0)
        self.assertEqual(card["state"], srs.REVIEW)

    def test_answers_are_written_to_the_review_log(self):
        profile = self._carded()
        learning.grade_echo(profile, "食べる", "たべる", "動詞", "knew", now=NOW + 30 * DAY)
        self.assertEqual(len(profile["review_log"]), 2)
        self.assertEqual(profile["review_log"][-1]["rating"], srs.EASY)

    def test_a_word_with_no_card_is_left_alone(self):
        profile = {}
        learning.merge_word_events(profile, [{**word(), "kind": "exposure"}], now=NOW)
        self.assertIsNone(learning.grade_echo(profile, "食べる", "たべる", "動詞", "knew", now=NOW))

    def test_a_word_just_reviewed_is_not_graded_again(self):
        """Back-to-back episodes must not test the same word twice in an
        evening -- that is the massed practice avoided everywhere else."""
        profile = self._carded()
        profile["srs_cards"][KEY] = srs.passive_exposure(
            profile["srs_cards"][KEY], now=NOW + 30 * DAY)
        self.assertIsNone(
            learning.grade_echo(profile, "食べる", "たべる", "動詞", "knew", now=NOW + 30 * DAY))

    def test_unknown_answers_are_treated_as_missed(self):
        profile = self._carded()
        card = learning.grade_echo(profile, "食べる", "たべる", "動詞", "garbage", now=NOW + 30 * DAY)
        self.assertEqual(card["lapses"], 1)

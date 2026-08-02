import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from animepi_app import srs


DAY = 86400


class RetrievabilityTests(unittest.TestCase):
    def test_r_is_90_percent_at_t_equals_stability(self):
        # The defining property of the FSRS curve across all versions.
        for stability in (1.0, 7.5, 100.0):
            self.assertAlmostEqual(srs.retrievability(stability, stability), 0.9, places=6)

    def test_r_decays_monotonically(self):
        values = [srs.retrievability(t, 10.0) for t in range(0, 100, 5)]
        self.assertEqual(values, sorted(values, reverse=True))
        self.assertAlmostEqual(values[0], 1.0, places=6)

    def test_interval_inverts_retrievability(self):
        interval = srs.interval_for(10.0, 0.9)
        self.assertAlmostEqual(interval, 10.0, places=6)
        self.assertAlmostEqual(srs.retrievability(interval, 10.0), 0.9, places=6)

    def test_lower_desired_retention_gives_longer_interval(self):
        self.assertGreater(srs.interval_for(10.0, 0.8), srs.interval_for(10.0, 0.9))


class ReviewTests(unittest.TestCase):
    def test_first_review_uses_initial_parameters(self):
        card = srs.new_card(now=0)
        updated, log = srs.review(card, srs.GOOD, now=0)
        self.assertEqual(updated["state"], srs.REVIEW)
        self.assertEqual(updated["reps"], 1)
        self.assertAlmostEqual(updated["stability"], srs.DEFAULT_PARAMS[2], places=6)
        self.assertEqual(log["state"], srs.NEW)

    def test_easy_beats_good_beats_hard_on_initial_stability(self):
        card = srs.new_card(now=0)
        stabilities = [
            srs.review(card, rating, now=0)[0]["stability"]
            for rating in (srs.HARD, srs.GOOD, srs.EASY)
        ]
        self.assertEqual(stabilities, sorted(stabilities))

    def test_again_creates_lapse_and_shrinks_stability(self):
        card = srs.new_card(now=0)
        card, _ = srs.review(card, srs.GOOD, now=0)
        before = card["stability"]
        card, _ = srs.review(card, srs.AGAIN, now=30 * DAY)
        self.assertEqual(card["lapses"], 1)
        self.assertEqual(card["state"], srs.RELEARNING)
        self.assertLess(card["stability"], before)

    def test_stability_grows_more_when_retrievability_is_low(self):
        """The core FSRS property our passive model also relies on."""
        base = srs.new_card(now=0)
        base, _ = srs.review(base, srs.GOOD, now=0)

        soon, _ = srs.review(dict(base), srs.GOOD, now=int(0.5 * DAY))
        late, _ = srs.review(dict(base), srs.GOOD, now=int(20 * DAY))
        soon_gain = soon["stability"] / base["stability"]
        late_gain = late["stability"] / base["stability"]
        self.assertGreater(late_gain, soon_gain)

    def test_difficulty_stays_in_range(self):
        card = srs.new_card(now=0)
        card, _ = srs.review(card, srs.GOOD, now=0)
        now = DAY
        for rating in (srs.AGAIN,) * 20:
            card, _ = srs.review(card, rating, now=now)
            now += DAY
            self.assertGreaterEqual(card["difficulty"], 1.0)
            self.assertLessEqual(card["difficulty"], 10.0)

    def test_review_resets_passive_counter(self):
        card = srs.new_card(now=0)
        card, _ = srs.review(card, srs.GOOD, now=0)
        card = srs.passive_exposure(card, now=DAY)
        self.assertEqual(card["passive_since_review"], 1)
        card, _ = srs.review(card, srs.GOOD, now=2 * DAY)
        self.assertEqual(card["passive_since_review"], 0)

    def test_rejects_invalid_rating(self):
        with self.assertRaises(ValueError):
            srs.review(srs.new_card(now=0), 7, now=0)


class ContextVariabilityTests(unittest.TestCase):
    def test_varied_contexts_increase_stability_gain(self):
        base = srs.new_card(now=0)
        base, _ = srs.review(base, srs.GOOD, now=0)

        narrow = dict(base, distinct_contexts=1)
        wide = dict(base, distinct_contexts=8)
        narrow, _ = srs.review(narrow, srs.GOOD, now=10 * DAY)
        wide, _ = srs.review(wide, srs.GOOD, now=10 * DAY)
        self.assertGreater(wide["stability"], narrow["stability"])

    def test_context_bonus_does_not_apply_to_lapses(self):
        base = srs.new_card(now=0)
        base, _ = srs.review(base, srs.GOOD, now=0)
        narrow = dict(base, distinct_contexts=1)
        wide = dict(base, distinct_contexts=8)
        narrow, _ = srs.review(narrow, srs.AGAIN, now=10 * DAY)
        wide, _ = srs.review(wide, srs.AGAIN, now=10 * DAY)
        self.assertAlmostEqual(narrow["stability"], wide["stability"], places=9)


class PassiveExposureTests(unittest.TestCase):
    def _reviewed_card(self):
        card = srs.new_card(now=0)
        card, _ = srs.review(card, srs.GOOD, now=0)
        return card

    def test_passive_exposure_increases_stability_and_defers_due(self):
        card = self._reviewed_card()
        before_stability, before_due = card["stability"], card["due"]
        card = srs.passive_exposure(card, now=2 * DAY)
        self.assertGreater(card["stability"], before_stability)
        self.assertGreater(card["due"], before_due)

    def test_passive_gain_is_much_weaker_than_a_review(self):
        card = self._reviewed_card()
        passive = srs.passive_exposure(dict(card), now=10 * DAY)
        active, _ = srs.review(dict(card), srs.GOOD, now=10 * DAY)
        self.assertLess(
            passive["stability"] - card["stability"],
            active["stability"] - card["stability"],
        )

    def test_bimodal_beats_text_only(self):
        card = self._reviewed_card()
        both = srs.passive_exposure(dict(card), now=10 * DAY, modality="audio_text")
        text = srs.passive_exposure(dict(card), now=10 * DAY, modality="text_only")
        self.assertGreater(both["stability"], text["stability"])

    def test_novel_context_beats_repeat_and_counts(self):
        card = self._reviewed_card()
        novel = srs.passive_exposure(dict(card), now=10 * DAY, novel_context=True)
        repeat = srs.passive_exposure(dict(card), now=10 * DAY, novel_context=False)
        self.assertGreater(novel["stability"], repeat["stability"])
        self.assertEqual(novel["distinct_contexts"], 1)
        self.assertEqual(repeat["distinct_contexts"], 0)

    def test_within_session_repeats_have_diminishing_returns(self):
        card = self._reviewed_card()
        first = srs.passive_exposure(dict(card), now=10 * DAY, session_index=0)
        tenth = srs.passive_exposure(dict(card), now=10 * DAY, session_index=10)
        self.assertGreater(
            first["stability"] - card["stability"],
            tenth["stability"] - card["stability"],
        )

    def test_passive_gain_larger_when_nearly_forgotten(self):
        card = self._reviewed_card()
        fresh = srs.passive_exposure(dict(card), now=1 * DAY)
        stale = srs.passive_exposure(dict(card), now=60 * DAY)
        self.assertGreater(
            stale["stability"] / card["stability"],
            fresh["stability"] / card["stability"],
        )

    def test_new_card_only_accumulates_exposure_without_fsrs_state(self):
        card = srs.new_card(now=0)
        card = srs.passive_exposure(card, now=DAY)
        self.assertEqual(card["state"], srs.NEW)
        self.assertEqual(card["stability"], 0.0)
        self.assertEqual(card["passive_since_review"], 1)

    def test_passive_cannot_defer_due_indefinitely(self):
        """Due is anchored to the last real review, not the last exposure."""
        card = self._reviewed_card()
        for day in range(1, 40):
            card = srs.passive_exposure(card, now=day * DAY)
        # Anchored to last_review (t=0), so due stays bounded by the interval.
        self.assertEqual(card["last_review"], 0)
        self.assertLess(card["due"], 0 + srs.MAX_INTERVAL_DAYS * DAY)


class SchedulingTests(unittest.TestCase):
    def test_massed_guard_suppresses_recent_encounters(self):
        card = srs.new_card(now=0)
        card, _ = srs.review(card, srs.GOOD, now=0)
        card = srs.passive_exposure(card, now=100 * DAY)
        self.assertTrue(srs.suppressed_as_massed(card, now=100 * DAY + 3600))
        self.assertFalse(srs.suppressed_as_massed(card, now=100 * DAY + 20 * 3600))

    def test_priority_prefers_most_forgotten(self):
        card = srs.new_card(now=0)
        card, _ = srs.review(card, srs.GOOD, now=0)
        fresh = srs.review_priority(dict(card), now=1 * DAY)
        stale = srs.review_priority(dict(card), now=60 * DAY)
        self.assertLess(stale, fresh)

    def test_upcoming_words_are_deprioritised(self):
        card = srs.new_card(now=0)
        card, _ = srs.review(card, srs.GOOD, now=0)
        card["word_key"] = "taberu"
        plain = srs.review_priority(dict(card), now=30 * DAY)
        upcoming = srs.review_priority(dict(card), now=30 * DAY, upcoming_words={"taberu"})
        self.assertGreater(upcoming, plain)

    def test_new_cards_are_not_due(self):
        self.assertFalse(srs.is_due(srs.new_card(now=0), now=10 * DAY))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""FSRS scheduler with immersion extensions.

Pure stdlib on purpose: this runs on the Pi, which has no numpy/scipy/torch.
Every formula here is plain arithmetic, so that costs us nothing for scheduling
(parameter *optimization* is the part that wants a numeric stack, and it lives
in a separate offline job).

The FSRS core (DSR model, MIT licensed, see docs/SRS_DESIGN.md) is reproduced
faithfully — do not "simplify" it, the constants are fitted. The immersion
extensions are additive and clearly marked; they are the part that is a
hypothesis and expected to be retuned against measured retention.
"""

from __future__ import annotations

import math
import time

# --- Ratings -------------------------------------------------------------

AGAIN, HARD, GOOD, EASY = 1, 2, 3, 4
RATINGS = (AGAIN, HARD, GOOD, EASY)

# --- Card states ---------------------------------------------------------

NEW, LEARNING, REVIEW, RELEARNING = "new", "learning", "review", "relearning"

# --- FSRS-5 constants ----------------------------------------------------

DECAY = -0.5
FACTOR = 0.9 ** (1 / DECAY) - 1  # 19/81

# FSRS-5 published defaults. w[0..3] are initial stability per rating;
# the rest govern difficulty dynamics and stability growth/decay.
DEFAULT_PARAMS = (
    0.40255, 1.18385, 3.173, 15.69105,   # 0-3  initial stability: again/hard/good/easy
    7.1949, 0.5345, 1.4604,              # 4-6  initial difficulty, its curve, D delta
    0.0046, 1.54575, 0.1192, 1.01925,    # 7-10 mean reversion, S growth terms
    1.9395, 0.11, 0.29605, 2.2698,       # 11-14 post-lapse stability
    0.2315, 2.9898,                      # 15-16 hard penalty, easy bonus
    0.51655, 0.6621,                     # 17-18 short-term stability clamp
)

MIN_STABILITY = 0.01
MAX_INTERVAL_DAYS = 365 * 10
DESIRED_RETENTION = 0.9

# --- Immersion extension parameters --------------------------------------
# These are NOT from FSRS. Priors are literature-informed but the functional
# forms are ours; see docs/SRS_DESIGN.md §6 for the honest caveat.

DEFAULT_IMMERSION = {
    # Weight of one passive subtitle encounter relative to a real review.
    # A tenth of a review is deliberate: incidental acquisition is real and
    # dose-dependent, but far weaker per-encounter than active retrieval.
    "passive_weight": 0.10,
    # Bimodal input beats either channel alone.
    "modality_audio_text": 1.0,
    "modality_text_only": 0.7,
    "modality_audio_only": 0.5,
    # Encountering a word in a *new* show/context is worth more than a repeat.
    "novel_context_bonus": 0.5,
    # Within one episode, the 12th hit is not 12 reviews.
    "session_decay": 0.45,
    # Stability bonus from having met the word across varied contexts.
    "context_weight": 0.12,
    # A lookup is an explicit "I don't know this" signal.
    "lookup_difficulty": 0.35,
    # Hours after a passive encounter during which an explicit test is
    # suppressed as massed practice.
    "massed_guard_hours": 12.0,
}


def _clamp(value, low, high):
    return max(low, min(high, value))


def _now(now):
    """Resolve a timestamp argument.

    Explicitly checks for None rather than using `now or time.time()`: epoch 0
    is falsy but is a perfectly valid instant, and the `or` form silently
    swaps in the wall clock for it — which makes every elapsed-time
    computation wrong in exactly the cases tests like to use.
    """
    return int(time.time()) if now is None else int(now)


# --- Core FSRS -----------------------------------------------------------


def retrievability(elapsed_days, stability):
    """Probability of recall after `elapsed_days`. Power law (FSRS-5)."""
    if stability <= 0:
        return 0.0
    return (1 + FACTOR * max(0.0, elapsed_days) / stability) ** DECAY


def interval_for(stability, desired_retention=DESIRED_RETENTION):
    """Days until retrievability decays to `desired_retention`."""
    if stability <= 0:
        return 0.0
    raw = stability / FACTOR * (desired_retention ** (1 / DECAY) - 1)
    return _clamp(raw, 0.0, MAX_INTERVAL_DAYS)


def _initial_stability(rating, params):
    return max(MIN_STABILITY, params[rating - 1])


def _initial_difficulty(rating, params):
    return _clamp(params[4] - math.exp(params[5] * (rating - 1)) + 1, 1.0, 10.0)


def _next_difficulty(difficulty, rating, params):
    delta = -params[6] * (rating - 3)
    # Linear damping keeps D from saturating at exactly 10.
    damped = difficulty + delta * (10.0 - difficulty) / 9.0
    # Mean reversion pulls D back toward the "easy" anchor over time.
    reverted = params[7] * _initial_difficulty(EASY, params) + (1 - params[7]) * damped
    return _clamp(reverted, 1.0, 10.0)


def _stability_after_recall(stability, difficulty, retr, rating, params):
    hard_penalty = params[15] if rating == HARD else 1.0
    easy_bonus = params[16] if rating == EASY else 1.0
    growth = (
        math.exp(params[8])
        * (11 - difficulty)
        * (stability ** -params[9])
        * (math.exp((1 - retr) * params[10]) - 1)
        * hard_penalty
        * easy_bonus
    )
    return max(MIN_STABILITY, stability * (1 + growth))


def _stability_after_lapse(stability, difficulty, retr, params):
    long_term = (
        params[11]
        * (difficulty ** -params[12])
        * (((stability + 1) ** params[13]) - 1)
        * math.exp((1 - retr) * params[14])
    )
    short_term = stability / math.exp(params[17] * params[18])
    return max(MIN_STABILITY, min(long_term, short_term, stability))


# --- Card lifecycle ------------------------------------------------------


def new_card(now=None):
    now = _now(now)
    return {
        "stability": 0.0,
        "difficulty": 0.0,
        "due": now,
        # None, not 0: epoch 0 is a real instant, and `or 0` style fallbacks
        # would silently treat a card reviewed at t=0 as never reviewed.
        "last_review": None,
        "state": NEW,
        "reps": 0,
        "lapses": 0,
        # immersion extensions
        "passive_since_review": 0,
        "distinct_contexts": 0,
        "modalities": {},
        "last_passive": None,
        "last_event": now,
    }


def _elapsed_days(card, now):
    anchor = card.get("last_review")
    if anchor is None:
        return 0.0
    return max(0.0, (now - int(anchor)) / 86400.0)


def current_retrievability(card, now=None):
    now = _now(now)
    if card.get("state") == NEW or not card.get("stability"):
        return 0.0
    return retrievability(_elapsed_days(card, now), card["stability"])


def review(card, rating, now=None, params=DEFAULT_PARAMS, immersion=None,
           desired_retention=DESIRED_RETENTION, duration_ms=None):
    """Apply an explicit review. Returns (updated_card, log_row)."""
    if rating not in RATINGS:
        raise ValueError(f"rating must be one of {RATINGS}")
    immersion = {**DEFAULT_IMMERSION, **(immersion or {})}
    now = _now(now)
    card = dict(card)

    elapsed = _elapsed_days(card, now)
    retr = current_retrievability(card, now)
    prior_stability = card.get("stability") or 0.0
    prior_difficulty = card.get("difficulty") or 0.0
    prior_state = card.get("state", NEW)

    if prior_state == NEW:
        stability = _initial_stability(rating, params)
        difficulty = _initial_difficulty(rating, params)
    else:
        difficulty = _next_difficulty(prior_difficulty, rating, params)
        if rating == AGAIN:
            stability = _stability_after_lapse(prior_stability, difficulty, retr, params)
        else:
            stability = _stability_after_recall(
                prior_stability, difficulty, retr, rating, params
            )
            # --- immersion extension: context variability -----------------
            # Varied contexts beat identical repetitions, and the benefit is
            # larger when spaced. Applied only on success: failing in many
            # contexts is not evidence of a stronger trace.
            contexts = int(card.get("distinct_contexts") or 0)
            if contexts > 1:
                stability *= 1 + immersion["context_weight"] * math.log(1 + contexts)

    if rating == AGAIN:
        card["lapses"] = int(card.get("lapses", 0)) + 1
        state = RELEARNING if prior_state == REVIEW else LEARNING
    else:
        state = REVIEW

    scheduled = interval_for(stability, desired_retention)
    card.update({
        "stability": stability,
        "difficulty": difficulty,
        "state": state,
        "due": now + int(scheduled * 86400),
        "last_review": now,
        "last_event": now,
        "reps": int(card.get("reps", 0)) + 1,
        "passive_since_review": 0,
    })

    log = {
        "rating": rating,
        "state": prior_state,
        "stability": round(prior_stability, 6),
        "difficulty": round(prior_difficulty, 6),
        "retrievability": round(retr, 6),
        "elapsed_days": round(elapsed, 6),
        "scheduled_days": round(scheduled, 6),
        "review_time": now,
        "duration_ms": int(duration_ms) if duration_ms is not None else None,
    }
    return card, log


def passive_exposure(card, now=None, modality="audio_text", novel_context=False,
                     session_index=0, params=DEFAULT_PARAMS, immersion=None,
                     desired_retention=DESIRED_RETENTION):
    """Apply a subtitle encounter — a sub-threshold review.

    Shaped like the FSRS recall term so it inherits the property that matters:
    meeting a word you had nearly forgotten is worth much more than meeting one
    that is already fresh. Unlike a review this never resets the schedule; it
    extends it, because seeing a word in the wild is real evidence you need
    testing less urgently.
    """
    immersion = {**DEFAULT_IMMERSION, **(immersion or {})}
    now = _now(now)
    card = dict(card)

    card["last_event"] = now
    card["last_passive"] = now
    modalities = dict(card.get("modalities") or {})
    modalities[modality] = int(modalities.get(modality, 0)) + 1
    card["modalities"] = modalities
    if novel_context:
        card["distinct_contexts"] = int(card.get("distinct_contexts") or 0) + 1

    # Below `grounded` a word has no FSRS state yet; we only accumulate
    # exposure counts. Carding everything on first sight is the mistake
    # Anki-first workflows make.
    if card.get("state") == NEW or not card.get("stability"):
        card["passive_since_review"] = int(card.get("passive_since_review", 0)) + 1
        return card

    retr = current_retrievability(card, now)
    modality_weight = immersion.get(f"modality_{modality}", immersion["modality_text_only"])
    novelty = 1.0 + (immersion["novel_context_bonus"] if novel_context else 0.0)
    # Diminishing returns within a single viewing session.
    session_factor = math.exp(-immersion["session_decay"] * max(0, session_index))

    gain = (
        immersion["passive_weight"]
        * (1 - retr)
        * modality_weight
        * novelty
        * session_factor
    )
    stability = max(MIN_STABILITY, card["stability"] * (1 + gain))
    card["stability"] = stability
    card["passive_since_review"] = int(card.get("passive_since_review", 0)) + 1
    # Recompute the due date from the strengthened trace, anchored to the
    # last real review so passive hits cannot indefinitely defer testing.
    anchor = card.get("last_review")
    anchor = now if anchor is None else int(anchor)
    card["due"] = anchor + int(interval_for(stability, desired_retention) * 86400)
    return card


def record_lookup(card, now=None, params=DEFAULT_PARAMS, immersion=None):
    """A mid-episode dictionary lookup: explicit evidence of not knowing."""
    immersion = {**DEFAULT_IMMERSION, **(immersion or {})}
    now = _now(now)
    card = dict(card)
    card["last_event"] = now
    if card.get("difficulty"):
        card["difficulty"] = _clamp(
            card["difficulty"] + immersion["lookup_difficulty"], 1.0, 10.0
        )
    return card


# --- Scheduling ----------------------------------------------------------


def is_due(card, now=None):
    now = _now(now)
    return card.get("state") != NEW and int(card.get("due", 0)) <= now


def suppressed_as_massed(card, now=None, immersion=None):
    """True if the word was met so recently that testing it now is cramming."""
    immersion = {**DEFAULT_IMMERSION, **(immersion or {})}
    now = _now(now)
    last_passive = card.get("last_passive")
    if last_passive is None:
        return False
    return (now - int(last_passive)) < immersion["massed_guard_hours"] * 3600


def review_priority(card, now=None, upcoming_words=None, immersion=None):
    """Rank due cards. Lower sorts first.

    The watch-aware part: a word that is about to appear in the next queued
    episode is deprioritised, because the episode itself will serve as the
    review. Explicit tests are reserved for words immersion will not cover.
    """
    now = _now(now)
    if suppressed_as_massed(card, now, immersion):
        return None
    retr = current_retrievability(card, now)
    # Most-forgotten first: that is where review yields the largest gain.
    priority = retr
    if upcoming_words and card.get("word_key") in upcoming_words:
        priority += 1.0
    return priority

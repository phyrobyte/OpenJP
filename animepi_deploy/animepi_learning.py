#!/usr/bin/env python3
"""Context-first learning, episode review, and native SRS bookkeeping."""

from __future__ import annotations

import json
import math
import os
import re
import statistics
import time
import uuid
from collections import defaultdict
from pathlib import Path

from animepi_app import srs


WORD_STATES = ("encountered", "noticed", "grounded", "retrievable", "maintained")
MANUAL_STATES = ("declared_known", "ignored")
# Stages at which a word has earned a scheduled card. Below `grounded` a word
# is still accumulating passive exposure and is not worth testing yet.
CARD_STATES = ("grounded", "retrievable", "maintained")
PAIRING_TTL = 10 * 60
MAX_DAILY_CARDS = 3
MAX_EPISODE_ITEMS = 3
MAX_REVIEW_BATCH = 2000


def _resolve_now(now):
    """Resolve a timestamp argument.

    Checks for None rather than using `now or time.time()`: epoch 0 is falsy
    but is a valid instant, and the `or` form silently substitutes the wall
    clock for it, which makes every elapsed-time calculation wrong in exactly
    the cases tests use. Same reasoning as `srs._now`.
    """
    return int(time.time()) if now is None else int(now)


def word_key(lemma, reading="", pos=""):
    return "\u241f".join((str(lemma).strip(), str(reading).strip(), str(pos).strip()))


def clip_bounds(start, end, max_duration=8.0):
    start = max(0.0, float(start or 0))
    end = max(start + 0.1, float(end or start + 0.1))
    end = min(end, start + max(0.1, float(max_duration)))
    return round(start, 3), round(end, 3)


def ensure_profile(profile):
    profile.setdefault("learning_version", 2)
    profile.setdefault("word_stats", {})
    profile.setdefault("immersion_days", {})
    profile.setdefault("immersion_modes", {})
    profile.setdefault("learning_events", 0)
    profile.setdefault("episode_summaries", {})
    # Native FSRS scheduling state. `srs_cards` is keyed by word_key and holds
    # the card dicts from animepi_app.srs; `review_log` is the append-only
    # history the parameter optimizer trains on.
    profile.setdefault("srs_cards", {})
    profile.setdefault("review_log", [])
    profile.setdefault("srs_params", {})
    profile.pop("experiments", None)
    # Anki bridge removed in favour of the native scheduler; drop its state so
    # old profiles do not carry dead keys forward.
    for legacy in (
        "anki_outbox", "anki_reviews", "anki_review_order", "anki_devices",
        "anki_pairings", "anki_snapshots", "anki_capabilities",
    ):
        profile.pop(legacy, None)
    flags = profile.setdefault("learning_flags", {})
    flags.pop("interventions", None)
    flags.pop("aci_shadow", None)
    flags.pop("anki_telemetry", None)
    flags.pop("anki_outbox", None)
    for item in profile["word_stats"].values():
        old = item.get("status", "encountered")
        item["status"] = {
            "studying": "noticed",
            "learning": "grounded",
            "known": "declared_known",
        }.get(old, old if old in WORD_STATES + MANUAL_STATES else "encountered")
        item.setdefault("possible_encounters", int(item.get("exposures", 0)))
        item.setdefault("noticed", int(item.get("lookups", 0)))
        item.setdefault("grounding_events", 0)
        item.setdefault("retrievals", 0)
        item.setdefault("maintenance_successes", 0)
        item.setdefault("echoes", {"knew": 0, "almost": 0, "missed": 0})
        item.setdefault("contexts", [])
    profile["learning_version"] = 2
    return profile


def event_root(cfg):
    return Path(cfg["library_dir"]) / ".animepi_learning"


def append_event(cfg, profile_id, event, now=None):
    now = int(now or time.time())
    record = dict(event)
    record.setdefault("id", uuid.uuid4().hex)
    record.setdefault("created", now)
    record["profile_id"] = profile_id
    month = time.strftime("%Y-%m", time.localtime(now))
    path = event_root(cfg) / profile_id / f"{month}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    return record


def append_events(cfg, profile_id, events, now=None):
    now = int(now or time.time())
    records = []
    grouped = defaultdict(list)
    for event in events[:500]:
        record = dict(event)
        record.setdefault("id", uuid.uuid4().hex)
        record.setdefault("created", now)
        record["profile_id"] = profile_id
        month = time.strftime("%Y-%m", time.localtime(int(record["created"])))
        grouped[month].append(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        records.append(record)
    for month, lines in grouped.items():
        path = event_root(cfg) / profile_id / f"{month}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.write(fd, "".join(lines).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
    return records


def delete_review_history(cfg, profile_id):
    """Purge recorded review events from the on-disk event log.

    Kept (renamed) after the Anki bridge removal: the scheduler still records
    per-review telemetry, so the ability to erase it stays a first-class
    operation rather than something you have to edit files to achieve.
    """
    root = event_root(cfg) / profile_id
    removed = 0
    for path in root.glob("*.jsonl") if root.exists() else []:
        kept = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                kept.append(line)
                continue
            if str(event.get("kind") or "") in ("srs_review", "anki_review", "anki_queued"):
                removed += 1
            else:
                kept.append(line)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(("\n".join(kept) + "\n") if kept else "", encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(path)
    return removed


def _bounded_context(event):
    sentence = str(event.get("sentence") or "").strip()[:500]
    if not sentence:
        return None
    return {
        "sentence": sentence,
        "video": str(event.get("video") or "")[:500],
        "title": str(event.get("title") or "")[:160],
        "cue_start": max(0.0, float(event.get("cue_start") or 0)),
        "cue_end": max(0.0, float(event.get("cue_end") or 0)),
        "created": int(event.get("created") or time.time()),
    }


def merge_word_events(profile, events, now=None):
    ensure_profile(profile)
    now = int(now or time.time())
    # Repeat hits on one word inside a single batch are one viewing session;
    # the scheduler discounts them so 12 hits in an episode are not 12 reviews.
    session_counts = {}
    for event in events[:500]:
        lemma = str(event.get("lemma") or "").strip()[:120]
        if not lemma:
            continue
        reading = str(event.get("reading") or "").strip()[:120]
        pos = str(event.get("pos") or "").strip()[:80]
        key = word_key(lemma, reading, pos)
        item = profile["word_stats"].setdefault(key, {
            "lemma": lemma, "reading": reading, "pos": pos,
            "first_seen": now, "last_seen": now, "exposures": 0,
            "lookups": 0, "cards": 0, "status": "encountered",
            "modes": {}, "titles": {}, "possible_encounters": 0,
            "noticed": 0, "grounding_events": 0, "retrievals": 0,
            "maintenance_successes": 0,
            "echoes": {"knew": 0, "almost": 0, "missed": 0},
            "contexts": [],
        })
        created = int(event.get("created") or now)
        item["last_seen"] = max(int(item.get("last_seen", 0)), created)
        kind = str(event.get("kind") or "possible_encounter")
        count = max(1, min(20, int(event.get("count") or 1)))
        if kind in ("exposure", "possible_encounter"):
            item["exposures"] = int(item.get("exposures", 0)) + count
            item["possible_encounters"] = int(item.get("possible_encounters", 0)) + count
        elif kind in ("lookup", "notice"):
            item["lookups"] = int(item.get("lookups", 0)) + count
            item["noticed"] = int(item.get("noticed", 0)) + count
            if item["status"] == "encountered":
                item["status"] = "noticed"
        elif kind in ("ground", "primer_complete"):
            item["grounding_events"] = int(item.get("grounding_events", 0)) + count
            if item["status"] not in MANUAL_STATES:
                item["status"] = "grounded"
        elif kind == "echo":
            answer = str(event.get("answer") or "missed")
            bucket = {"knew_it": "knew", "knew": "knew", "almost": "almost"}.get(answer, "missed")
            item["echoes"][bucket] = int(item["echoes"].get(bucket, 0)) + count
            if bucket == "knew":
                item["retrievals"] = int(item.get("retrievals", 0)) + count
                if item["status"] not in MANUAL_STATES:
                    item["status"] = "retrievable"
            elif bucket == "almost" and item["status"] in ("encountered", "noticed"):
                item["status"] = "grounded"
        elif kind in ("card", "card_approved"):
            item["cards"] = int(item.get("cards", 0)) + count
        elif kind == "srs_review":
            if int(event.get("rating") or 0) > 1:
                item["maintenance_successes"] = int(item.get("maintenance_successes", 0)) + count
                if item["status"] == "retrievable" and item["maintenance_successes"] >= 2:
                    item["status"] = "maintained"
            elif item["status"] == "maintained":
                item["status"] = "retrievable"
        mode = re.sub(r"[^a-z0-9_-]", "", str(event.get("mode") or "unknown").lower())[:60] or "unknown"
        item["modes"][mode] = int(item["modes"].get(mode, 0)) + count
        title = str(event.get("title") or "").strip()[:160]
        # A title we have not recorded for this word yet is a genuinely new
        # context, which the scheduler rewards (see srs.passive_exposure).
        novel_context = bool(title) and title not in item["titles"]
        if title:
            item["titles"][title] = int(item["titles"].get(title, 0)) + count
        context = _bounded_context(event)
        if context:
            contexts = item.setdefault("contexts", [])
            if not contexts or contexts[-1].get("sentence") != context["sentence"]:
                contexts.append(context)
                del contexts[:-5]

        # --- feed the scheduler -----------------------------------------
        # A word only becomes a card once it is grounded; below that it is
        # still accumulating exposure and testing it would be premature.
        if item["status"] in CARD_STATES:
            _ensure_card(profile, key, created)
        card = profile.get("srs_cards", {}).get(key)
        if card is not None:
            if kind in ("exposure", "possible_encounter"):
                session_index = session_counts.get(key, 0)
                session_counts[key] = session_index + count
                profile["srs_cards"][key] = srs.passive_exposure(
                    card, now=created,
                    modality=_modality_for(event, mode),
                    novel_context=novel_context,
                    session_index=session_index,
                )
            elif kind in ("lookup", "notice"):
                profile["srs_cards"][key] = srs.record_lookup(card, now=created)
    return profile["word_stats"]


MODALITIES = ("audio_text", "text_only", "audio_only")

# `mode` is a descriptive analytics label the client builds from the active
# subtitle tracks, e.g. "watch_jp_primary_en_secondary". Matching it exactly
# against a bare experience name silently classified every word met while
# watching as text-only, which disabled the bimodal weighting entirely -- so
# fall back on the leading experience token, not the whole string.
_PLAYBACK_EXPERIENCES = ("watch", "study", "focus")


def _modality_for(event, mode):
    """Which channels carried the word during this encounter.

    Bimodal input (hearing it while reading the subtitle) encodes better than
    either channel alone, so the scheduler weights them differently. Clients
    send this explicitly; the `mode` fallback exists only for older payloads.
    """
    explicit = str(event.get("modality") or "").strip()
    if explicit in MODALITIES:
        return explicit
    if str(mode or "").split("_", 1)[0] in _PLAYBACK_EXPERIENCES:
        return "audio_text"
    if str(mode or "") == "audio_only":
        return "audio_only"
    # Dictionary browsing, manual entry, anything not tied to playback.
    return "text_only"


def _ensure_card(profile, key, now):
    cards = profile.setdefault("srs_cards", {})
    if key not in cards:
        cards[key] = srs.new_card(now=now)
    return cards[key]


def set_word_status(profile, lemma, reading="", pos="", status="declared_known", now=None):
    merge_word_events(profile, [{"lemma": lemma, "reading": reading, "pos": pos}], now)
    item = profile["word_stats"][word_key(lemma, reading, pos)]
    normalized = {"known": "declared_known", "learning": "grounded", "studying": "noticed"}.get(status, status)
    item["status"] = normalized if normalized in WORD_STATES + MANUAL_STATES else "declared_known"
    item["status_updated"] = int(now or time.time())
    return item


def srs_metrics(profile, now=None):
    """Workload and calibration signals, read from the native review log.

    `due`/`new`/`learning` are now counted directly off our own card state
    rather than waiting for a client to report a snapshot, so they are always
    current instead of as-of-last-sync.
    """
    ensure_profile(profile)
    now = int(now or time.time())
    log = profile.get("review_log", [])
    recent = [r for r in log if now - int(r.get("review_time", 0)) <= 30 * 86400]
    week = [r for r in recent if now - int(r.get("review_time", 0)) <= 7 * 86400]
    today = [r for r in recent if now - int(r.get("review_time", 0)) <= 86400]
    passing = [r for r in recent if int(r.get("rating", 0)) > 1]
    durations = [
        min(60000, max(0, int(r["duration_ms"])))
        for r in recent if r.get("duration_ms") is not None
    ]
    # "Mature" = the card had already earned a week-long interval.
    mature = [r for r in recent if float(r.get("scheduled_days", 0)) >= 7]
    first_learning = [r for r in recent if r.get("state") == srs.NEW]

    cards = profile.get("srs_cards", {})
    due = sum(1 for c in cards.values() if srs.is_due(c, now))
    learning = sum(
        1 for c in cards.values() if c.get("state") in (srs.LEARNING, srs.RELEARNING)
    )
    # "New" here means eligible for a first review but never reviewed.
    new = sum(1 for c in cards.values() if c.get("state") == srs.NEW)

    return {
        "reviews_7d": len(week),
        "reviews_30d": len(recent),
        "reviews_today": len(today),
        "workload_daily_7d": round(len(week) / 7, 1),
        "retention_30d": round(len(passing) / len(recent), 4) if recent else None,
        "lapse_rate_30d": round((len(recent) - len(passing)) / len(recent), 4) if recent else None,
        "interval_survival": round(sum(int(r.get("rating", 0)) > 1 for r in mature) / len(mature), 4) if mature else None,
        "new_card_survival": round(sum(int(r.get("rating", 0)) > 1 for r in first_learning) / len(first_learning), 4) if first_learning else None,
        "again_30d": len(recent) - len(passing),
        "hard_30d": sum(int(r.get("rating", 0)) == 2 for r in recent),
        "median_response_ms": int(statistics.median(durations)) if durations else None,
        "due": due,
        "new": new,
        "learning": learning,
    }


def adaptive_card_limit(profile, now=None):
    """How many *new* words may become cards today.

    Throttles intake when the existing backlog or retention says you are
    already saturated — adding cards you cannot service is how SRS decks die.

    Takes `now` and forwards it: the due count it reads is time-dependent, so
    without this the answer silently depends on the wall clock.
    """
    metrics = srs_metrics(profile, now=now)
    if metrics["due"] >= 100 or (metrics["retention_30d"] is not None and metrics["retention_30d"] < 0.75):
        return 0
    if metrics["due"] >= 50 or metrics["again_30d"] >= 20:
        return 1
    if metrics["due"] >= 20:
        return 2
    return MAX_DAILY_CARDS


def _candidate_score(item, title="", video=""):
    if item.get("status") in ("declared_known", "maintained", "ignored"):
        return -1
    contexts = item.get("contexts", [])
    matching = [c for c in contexts if (not title or c.get("title") == title) and (not video or c.get("video") == video)]
    contextual = 2.5 if matching else (1.0 if contexts else 0.0)
    repeats = min(3.0, math.log2(1 + int(item.get("possible_encounters", 0))))
    noticed = min(2.0, int(item.get("noticed", 0)) * 0.75)
    retrieval_penalty = int(item.get("retrievals", 0)) * 1.5
    return contextual + repeats + noticed - retrieval_penalty


def episode_plan(profile, title="", video="", limit=MAX_EPISODE_ITEMS):
    ensure_profile(profile)
    limit = max(0, min(MAX_EPISODE_ITEMS, int(limit)))
    ranked = sorted(profile["word_stats"].values(), key=lambda item: _candidate_score(item, title, video), reverse=True)
    candidates = []
    for item in ranked:
        score = _candidate_score(item, title, video)
        if score <= 0:
            continue
        contexts = [c for c in reversed(item.get("contexts", [])) if not video or c.get("video") == video]
        if not contexts:
            continue
        candidates.append({
            "key": word_key(item["lemma"], item.get("reading", ""), item.get("pos", "")),
            "lemma": item["lemma"], "reading": item.get("reading", ""), "pos": item.get("pos", ""),
            "status": item.get("status", "encountered"), "score": round(score, 3),
            "context": contexts[0],
        })
        if len(candidates) >= limit:
            break
    return {"primers": candidates, "echoes": candidates[:MAX_EPISODE_ITEMS], "max_items": MAX_EPISODE_ITEMS}


# --- native SRS operations ------------------------------------------------


MAX_REVIEW_LOG = 20000


def mine_word(profile, payload, now=None):
    """Promote a word to a scheduled card on explicit user action.

    Mining bypasses the usual `grounded` gate: asking for a word is itself
    strong evidence you want to learn it.
    """
    ensure_profile(profile)
    now = int(now or time.time())
    lemma = str(payload.get("lemma") or "").strip()[:120]
    if not lemma:
        raise ValueError("A word is required.")
    reading = str(payload.get("reading") or "").strip()[:120]
    pos = str(payload.get("pos") or "").strip()[:80]
    key = word_key(lemma, reading, pos)

    merge_word_events(profile, [{
        "lemma": lemma, "reading": reading, "pos": pos, "kind": "card_approved",
        "title": payload.get("title", ""), "video": payload.get("video", ""),
        "sentence": payload.get("sentence", ""),
        "cue_start": payload.get("cue_start", 0), "cue_end": payload.get("cue_end", 0),
        "created": now,
    }], now=now)

    item = profile["word_stats"][key]
    if item["status"] not in MANUAL_STATES and item["status"] not in CARD_STATES:
        item["status"] = "grounded"
    card = _ensure_card(profile, key, now)
    card["distinct_contexts"] = max(int(card.get("distinct_contexts") or 0), len(item.get("titles") or {}))
    glossary = str(payload.get("glossary") or "")[:1000]
    if glossary:
        item["glossary"] = glossary
    pitch = str(payload.get("pitch") or "")[:120]
    if pitch:
        item["pitch"] = pitch
    return {"key": key, "card": card, "word": item}


def due_queue(profile, now=None, upcoming_words=None, limit=20):
    """Cards to review now, most-forgotten first.

    Two things are deliberately withheld: words met so recently that testing
    them would be massed practice, and words the next episode will cover
    anyway. The second is the whole point of owning the scheduler — immersion
    does the work, and reviews are spent on what immersion will miss.
    """
    ensure_profile(profile)
    now = int(now or time.time())
    upcoming = set(upcoming_words or ())
    ranked, deferred, suppressed, fresh = [], [], [], []
    for key, card in profile.get("srs_cards", {}).items():
        item = profile.get("word_stats", {}).get(key) or {}
        if item.get("status") in MANUAL_STATES:
            continue
        # A never-reviewed card is never "due" in the FSRS sense — it has no
        # interval yet. It still has to be introduced, or a mined word would
        # sit in the deck forever and never be shown.
        if card.get("state") == srs.NEW:
            fresh.append(key)
            continue
        if not srs.is_due(card, now):
            continue
        if srs.suppressed_as_massed(card, now):
            suppressed.append(key)
            continue
        if key in upcoming:
            deferred.append(key)
            continue
        ranked.append((srs.current_retrievability(card, now), key))
    ranked.sort()

    # Introduce new cards only up to today's adaptive allowance, and only
    # after existing reviews — clearing the backlog matters more than adding
    # to it.
    introduced_today = sum(
        1 for row in profile.get("review_log", [])
        if row.get("state") == srs.NEW and now - int(row.get("review_time", 0)) < 86400
    )
    allowance = max(0, adaptive_card_limit(profile, now=now) - introduced_today)
    new_keys = [k for k in fresh if k not in upcoming][:allowance]

    rows = [_review_row(profile, key, now) for _, key in ranked[:limit]]
    rows += [_review_row(profile, key, now) for key in new_keys[: max(0, limit - len(rows))]]
    return {
        "due": rows,
        "deferred_to_immersion": [_review_row(profile, key, now) for key in deferred],
        "suppressed_recent": len(suppressed),
        "total_due": len(ranked),
        "new_available": len(new_keys),
    }


def _review_row(profile, key, now):
    item = profile.get("word_stats", {}).get(key) or {}
    card = profile.get("srs_cards", {}).get(key) or {}
    contexts = item.get("contexts") or []
    return {
        "key": key,
        "lemma": item.get("lemma", ""),
        "reading": item.get("reading", ""),
        "pos": item.get("pos", ""),
        "glossary": item.get("glossary", ""),
        "pitch": item.get("pitch", ""),
        "status": item.get("status", "encountered"),
        "context": contexts[-1] if contexts else None,
        "distinct_contexts": int(card.get("distinct_contexts") or 0),
        "passive_since_review": int(card.get("passive_since_review") or 0),
        "retrievability": round(srs.current_retrievability(card, now), 4),
        "due": int(card.get("due") or 0),
        "reps": int(card.get("reps") or 0),
        "lapses": int(card.get("lapses") or 0),
    }


def submit_review(profile, key, rating, now=None, duration_ms=None):
    """Record a review outcome and reschedule the card."""
    ensure_profile(profile)
    now = int(now or time.time())
    card = profile.get("srs_cards", {}).get(key)
    if card is None:
        raise KeyError(key)
    params = profile.get("srs_params", {}).get("weights") or srs.DEFAULT_PARAMS
    immersion = profile.get("srs_params", {}).get("immersion") or None
    updated, log = srs.review(
        card, int(rating), now=now, params=tuple(params),
        immersion=immersion, duration_ms=duration_ms,
    )
    profile["srs_cards"][key] = updated
    log["word_key"] = key
    review_log = profile.setdefault("review_log", [])
    review_log.append(log)
    del review_log[:-MAX_REVIEW_LOG]

    item = profile.get("word_stats", {}).get(key)
    if item:
        merge_word_events(profile, [{
            "lemma": item.get("lemma", ""), "reading": item.get("reading", ""),
            "pos": item.get("pos", ""), "kind": "srs_review", "rating": int(rating),
            "created": now,
        }], now=now)
    return {"card": updated, "log": log}


# How an end-of-episode recall answer maps onto a scheduler rating. "almost"
# is Hard rather than Again: partial recall still strengthens the trace, and
# treating it as a failure would collapse intervals for words the viewer very
# nearly has.
ECHO_RATINGS = {
    "knew": srs.EASY,
    "knew_it": srs.EASY,
    "almost": srs.HARD,
    "missed": srs.AGAIN,
}


def grade_echo(profile, lemma, reading="", pos="", answer="missed", now=None):
    """Record an end-of-episode recall answer as a real review.

    This is the link between watching and scheduling: the words an episode
    just taught are recalled while their context is still available, and the
    scheduler learns from the outcome instead of only from a separate desk
    session. Words that have not earned a card yet advance the acquisition
    ladder only -- testing them properly comes later.

    Returns the updated card, or None when the word has no card.
    """
    ensure_profile(profile)
    now = _resolve_now(now)
    key = word_key(lemma, reading, pos)
    card = profile.get("srs_cards", {}).get(key)
    if card is None:
        return None
    # Do not re-test something reviewed minutes ago. Watching two episodes back
    # to back should not grade the same word twice; that is massed practice,
    # which the scheduler avoids everywhere else.
    if srs.suppressed_as_massed(card, now):
        return None
    rating = ECHO_RATINGS.get(str(answer or "missed"), srs.AGAIN)
    return submit_review(profile, key, rating, now=now)["card"]


def acquisition_funnel(profile):
    """Counts across the five-stage ladder, for the learning page."""
    ensure_profile(profile)
    funnel = {state: 0 for state in WORD_STATES}
    for item in profile.get("word_stats", {}).values():
        if item.get("status") in funnel:
            funnel[item["status"]] += 1
    return funnel

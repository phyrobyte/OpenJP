#!/usr/bin/env python3
"""Context-first learning, Anki bridge, and shadow experiment primitives."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import random
import secrets
import statistics
import time
import uuid
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse


WORD_STATES = ("encountered", "noticed", "grounded", "retrievable", "maintained")
MANUAL_STATES = ("declared_known", "ignored")
PAIRING_TTL = 10 * 60
MAX_DAILY_CARDS = 3
MAX_EPISODE_ITEMS = 3
MAX_REVIEW_BATCH = 2000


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
    profile.setdefault("anki_outbox", [])
    profile.setdefault("anki_reviews", {})
    profile.setdefault("anki_review_order", [])
    profile.setdefault("anki_devices", {})
    profile.setdefault("anki_pairings", {})
    profile.setdefault("anki_snapshots", [])
    profile.setdefault("anki_capabilities", {})
    profile.setdefault("experiments", {})
    profile.setdefault("learning_flags", {
        "interventions": False,
        "anki_telemetry": False,
        "anki_outbox": False,
        "aci_shadow": False,
    })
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


def delete_anki_event_history(cfg, profile_id):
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
            if str(event.get("kind") or "").startswith("anki_"):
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
        elif kind == "anki_review":
            if int(event.get("rating") or 0) > 1:
                item["maintenance_successes"] = int(item.get("maintenance_successes", 0)) + count
                if item["status"] == "retrievable" and item["maintenance_successes"] >= 2:
                    item["status"] = "maintained"
            elif item["status"] == "maintained":
                item["status"] = "retrievable"
        mode = re.sub(r"[^a-z0-9_-]", "", str(event.get("mode") or "unknown").lower())[:60] or "unknown"
        item["modes"][mode] = int(item["modes"].get(mode, 0)) + count
        title = str(event.get("title") or "").strip()[:160]
        if title:
            item["titles"][title] = int(item["titles"].get(title, 0)) + count
        context = _bounded_context(event)
        if context:
            contexts = item.setdefault("contexts", [])
            if not contexts or contexts[-1].get("sentence") != context["sentence"]:
                contexts.append(context)
                del contexts[:-5]
    return profile["word_stats"]


def set_word_status(profile, lemma, reading="", pos="", status="declared_known", now=None):
    merge_word_events(profile, [{"lemma": lemma, "reading": reading, "pos": pos}], now)
    item = profile["word_stats"][word_key(lemma, reading, pos)]
    normalized = {"known": "declared_known", "learning": "grounded", "studying": "noticed"}.get(status, status)
    item["status"] = normalized if normalized in WORD_STATES + MANUAL_STATES else "declared_known"
    item["status_updated"] = int(now or time.time())
    return item


def srs_metrics(profile, now=None):
    ensure_profile(profile)
    now = int(now or time.time())
    recent = [r for r in profile["anki_reviews"].values() if now - int(r.get("timestamp", 0)) <= 30 * 86400]
    week = [r for r in recent if now - int(r.get("timestamp", 0)) <= 7 * 86400]
    today = [r for r in recent if now - int(r.get("timestamp", 0)) <= 86400]
    passing = [r for r in recent if int(r.get("rating", 0)) > 1]
    durations = [min(60000, max(0, int(r.get("duration_ms", 0)))) for r in recent if r.get("duration_ms") is not None]
    mature = [r for r in recent if abs(int(r.get("previous_interval", 0))) >= 7]
    first_learning = [r for r in recent if int(r.get("review_type", 0)) == 0 and int(r.get("previous_interval", 0)) == 0]
    latest_snapshot = profile.get("anki_snapshots", [])[-1] if profile.get("anki_snapshots") else {}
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
        "due": int(latest_snapshot.get("due", 0)),
        "new": int(latest_snapshot.get("new", 0)),
        "learning": int(latest_snapshot.get("learning", 0)),
    }


def adaptive_card_limit(profile):
    metrics = srs_metrics(profile)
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


def create_pairing(profile, base_url, now=None):
    now = int(now or time.time())
    parsed = urlparse(str(base_url).strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("A valid AnimePi URL is required.")
    if parsed.scheme == "http":
        try:
            host = ipaddress.ip_address(parsed.hostname)
            allowed = host.is_private or host.is_loopback
        except ValueError:
            allowed = parsed.hostname in ("localhost",) or parsed.hostname.endswith(".local")
        if not allowed:
            raise ValueError("Plain HTTP pairing is restricted to private LAN addresses.")
    profile["anki_pairings"] = {
        key: value for key, value in profile.get("anki_pairings", {}).items()
        if int(value.get("expires", 0)) >= now
    }
    code = f"{secrets.randbelow(1000000):06d}"
    profile["anki_pairings"][hashlib.sha256(code.encode()).hexdigest()] = {
        "created": now, "expires": now + PAIRING_TTL, "base_url": str(base_url).rstrip("/")
    }
    return {"code": code, "expires": now + PAIRING_TTL}


def exchange_pairing(profile, code, device_name, now=None):
    now = int(now or time.time())
    digest = hashlib.sha256(str(code).encode()).hexdigest()
    pairing = profile["anki_pairings"].pop(digest, None)
    if not pairing or int(pairing.get("expires", 0)) < now:
        raise PermissionError("Pairing code is invalid or expired.")
    token = secrets.token_urlsafe(32)
    device_id = uuid.uuid4().hex
    profile["anki_devices"][device_id] = {
        "id": device_id, "name": str(device_name or "Anki Desktop")[:100],
        "token_hash": hashlib.sha256(token.encode()).hexdigest(), "created": now,
        "last_seen": now, "revoked": False, "telemetry_scope": "japanese",
    }
    return {"device_id": device_id, "token": token, "base_url": pairing["base_url"]}


def authenticate_device(profile, token):
    digest = hashlib.sha256(str(token or "").encode()).hexdigest()
    for device in profile.get("anki_devices", {}).values():
        if not device.get("revoked") and hmac.compare_digest(device.get("token_hash", ""), digest):
            device["last_seen"] = int(time.time())
            return device
    return None


def queue_note(profile, payload, now=None):
    ensure_profile(profile)
    now = int(now or time.time())
    day_start = now - (now % 86400)
    today = [x for x in profile["anki_outbox"] if int(x.get("created", 0)) >= day_start and x.get("status") != "failed"]
    limit = adaptive_card_limit(profile)
    if len(today) >= limit:
        raise ValueError(f"Today’s adaptive Anki limit is {limit}.")
    lemma = str(payload.get("lemma") or payload.get("expression") or "").strip()[:120]
    if not lemma:
        raise ValueError("A card expression is required.")
    idempotency_key = str(payload.get("idempotency_key") or "").strip()[:200]
    if not idempotency_key:
        idempotency_key = hashlib.sha256(
            f"{lemma}\0{payload.get('video', '')}\0{payload.get('cue_start', '')}\0{payload.get('sentence', '')}".encode()
        ).hexdigest()
    existing = next((item for item in profile["anki_outbox"]
                     if item.get("idempotency_key") == idempotency_key and item.get("status") not in ("failed",)), None)
    if existing:
        return existing
    item_id = uuid.uuid4().hex
    media = []
    for raw in list(payload.get("media") or [])[:2]:
        filename = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(raw.get("filename") or ""))[:180]
        path = str(raw.get("path") or "")[:300]
        if filename and path.startswith(".animepi_learning_media/"):
            media.append({"filename": filename, "path": path, "mime": str(raw.get("mime") or "")[:80]})
    raw_fields = {str(k)[:100]: str(v)[:10000] for k, v in (payload.get("fields") or {}).items() if k and v}
    model = str(payload.get("model") or "AnimePi Immersion")[:200]
    if model == "AnimePi Immersion":
        raw_fields = {
            "Sentence": raw_fields.get("Sentence") or raw_fields.get("Front") or str(payload.get("sentence") or lemma),
            "Expression": raw_fields.get("Expression") or lemma,
            "Reading": raw_fields.get("Reading") or str(payload.get("reading") or ""),
            "Meaning": raw_fields.get("Meaning") or raw_fields.get("Back") or "",
            "Audio": raw_fields.get("Audio") or "",
            "Image": raw_fields.get("Image") or "",
            "Source": raw_fields.get("Source") or str(payload.get("title") or ""),
            "Episode": raw_fields.get("Episode") or str(payload.get("episode") or ""),
            "Timestamp": raw_fields.get("Timestamp") or str(payload.get("cue_start") or ""),
            "AnimePiID": item_id,
        }
    item = {
        "id": item_id, "status": "pending", "created": now, "attempts": 0,
        "idempotency_key": idempotency_key,
        "note": {
            "deck": str(payload.get("deck") or "AnimePi Immersion")[:200],
            "model": model,
            "fields": raw_fields,
            "tags": ["animepi", "mining", f"animepi::id::{item_id}"],
            "media": media,
        },
        "word": {"lemma": lemma, "reading": str(payload.get("reading") or "")[:120], "pos": str(payload.get("pos") or "")[:80]},
        "source": {"video": str(payload.get("video") or "")[:500], "title": str(payload.get("title") or "")[:160]},
    }
    profile["anki_outbox"].append(item)
    merge_word_events(profile, [{**item["word"], **item["source"], "kind": "card_approved", "created": now}], now)
    return item


def pending_notes(profile, limit=3, device_id=None, now=None):
    limit = max(1, min(10, int(limit)))
    now = int(now or time.time())
    notes = []
    for item in profile.get("anki_outbox", []):
        if item.get("status") == "leased" and int(item.get("lease_expires", 0)) <= now:
            item.update({"status": "retry", "leased_to": "", "lease_expires": 0})
        if item.get("status") not in ("pending", "retry"):
            continue
        if device_id:
            item.update({"status": "leased", "leased_to": device_id, "lease_expires": now + 300})
        notes.append(item)
        if len(notes) >= limit:
            break
    return notes


def record_export_result(profile, item_id, result):
    item = next((x for x in profile.get("anki_outbox", []) if x.get("id") == item_id), None)
    if not item:
        raise KeyError("Unknown outbox item.")
    item["attempts"] = int(item.get("attempts", 0)) + 1
    if result.get("ok"):
        item.update({"status": "created", "anki_note_id": int(result.get("note_id") or 0),
                     "anki_card_ids": [int(x) for x in result.get("card_ids", [])[:20]], "completed": int(time.time())})
    else:
        error = str(result.get("error") or "Unknown Anki error")[:500]
        permanent = any(marker in error.casefold() for marker in (
            "note type not found", "configured animepi fields", "field mapping", "payload failed validation"
        ))
        item.update({"status": "blocked" if permanent else ("retry" if item["attempts"] < 5 else "failed"),
                     "error": error, "lease_expires": 0, "leased_to": ""})
    return item


def record_capabilities(profile, device_id, payload, now=None):
    ensure_profile(profile)
    now = int(now or time.time())
    models = payload.get("models") if isinstance(payload.get("models"), list) else []
    decks = payload.get("decks") if isinstance(payload.get("decks"), list) else []
    managed = next((model for model in models if model.get("name") == "AnimePi Immersion"), None)
    required = {"Sentence", "Expression", "Meaning", "AnimePiID"}
    schema_valid = bool(managed and required.issubset(set(managed.get("fields") or [])))
    value = {
        "protocol_version": max(1, int(payload.get("protocol_version") or 1)),
        "addon_version": str(payload.get("addon_version") or "")[:40],
        "anki_version": str(payload.get("anki_version") or "")[:40],
        "models": models[:200], "decks": decks[:500],
        "searches": (payload.get("searches") or [])[:50],
        "managed_schema_valid": schema_valid, "updated": now,
    }
    profile["anki_capabilities"][device_id] = value
    return value


def anki_target_status(profile, model="AnimePi Immersion", deck="AnimePi Immersion", fields=None):
    ensure_profile(profile)
    active = [
        (device_id, value) for device_id, value in profile.get("anki_capabilities", {}).items()
        if device_id in profile.get("anki_devices", {}) and not profile["anki_devices"][device_id].get("revoked")
    ]
    if not active:
        return {"valid": False, "error": "Pair and sync the AnimePi desktop add-on before creating cards."}
    active.sort(key=lambda item: int(item[1].get("updated", 0)), reverse=True)
    device_id, capability = active[0]
    target = next((item for item in capability.get("models", []) if item.get("name") == model), None)
    if not target:
        return {"valid": False, "error": f"Anki note type is unavailable: {model}", "device_id": device_id}
    available = set(target.get("fields") or [])
    requested = set((fields or {}).keys())
    if not requested.intersection(available):
        return {"valid": False, "error": "No queued fields map to the selected Anki note type.", "device_id": device_id}
    deck_names = {item.get("name") for item in capability.get("decks", [])}
    if deck not in deck_names:
        return {"valid": False, "error": f"Anki deck is unavailable: {deck}", "device_id": device_id}
    return {"valid": True, "device_id": device_id, "model": model, "deck": deck}


def ingest_reviews(profile, reviews):
    ensure_profile(profile)
    accepted = duplicates = 0
    accepted_reviews = []
    for raw in reviews[:MAX_REVIEW_BATCH]:
        try:
            revlog_id = int(raw["revlog_id"])
            card_id = int(raw["card_id"])
            rating = int(raw["rating"])
            if rating not in (0, 1, 2, 3, 4):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            continue
        key = f"{card_id}:{revlog_id}"
        if key in profile["anki_reviews"]:
            duplicates += 1
            continue
        review = {
            "revlog_id": revlog_id, "card_id": card_id,
            "timestamp": max(0, int(raw.get("timestamp") or revlog_id // 1000)),
            "rating": rating, "review_type": max(0, min(5, int(raw.get("review_type") or 0))),
            "interval": int(raw.get("interval") or 0), "previous_interval": int(raw.get("previous_interval") or 0),
            "duration_ms": max(0, min(60000, int(raw.get("duration_ms") or 0))),
            "animepi_id": re.sub(r"[^a-zA-Z0-9_-]", "", str(raw.get("animepi_id") or ""))[:64],
            "scope": "animepi" if raw.get("animepi_id") else "japanese",
        }
        profile["anki_reviews"][key] = review
        profile["anki_review_order"].append(key)
        accepted_reviews.append(review)
        accepted += 1
        if review["animepi_id"]:
            outbox = next((x for x in profile["anki_outbox"] if x.get("id") == review["animepi_id"]), None)
            if outbox:
                merge_word_events(profile, [{**outbox["word"], "kind": "anki_review", "rating": rating}])
    # Bound the fast summary while the monthly event log remains the long-term record.
    overflow = len(profile["anki_review_order"]) - 50000
    for key in profile["anki_review_order"][:max(0, overflow)]:
        profile["anki_reviews"].pop(key, None)
    if overflow > 0:
        del profile["anki_review_order"][:overflow]
    return {
        "accepted": accepted,
        "duplicates": duplicates,
        "accepted_reviews": accepted_reviews,
        "metrics": srs_metrics(profile),
    }


def record_snapshot(profile, snapshot):
    clean = {
        "created": int(snapshot.get("created") or time.time()),
        "due": max(0, min(100000, int(snapshot.get("due") or 0))),
        "new": max(0, min(100000, int(snapshot.get("new") or 0))),
        "learning": max(0, min(100000, int(snapshot.get("learning") or 0))),
        "scope": str(snapshot.get("scope") or "japanese")[:30],
    }
    profile.setdefault("anki_snapshots", []).append(clean)
    del profile["anki_snapshots"][:-365]
    return clean


def deterministic_assignment(profile_id, episode, word, experiment="primer_exposure_v1"):
    digest = hashlib.sha256(f"{experiment}|{profile_id}|{episode}|{word}".encode()).digest()
    return "primer" if digest[0] < 128 else "control"


def causal_gate(treatment_successes, treatment_total, control_successes, control_total):
    if min(treatment_total, control_total) < 20:
        return {"supported": False, "reason": "insufficient_outcomes"}
    tp = treatment_successes / treatment_total
    cp = control_successes / control_total
    effect = tp - cp
    rng = random.Random(
        (treatment_successes << 24) ^ (treatment_total << 16) ^
        (control_successes << 8) ^ control_total
    )
    draws = 20000
    treatment_wins = sum(
        rng.betavariate(treatment_successes + 1, treatment_total - treatment_successes + 1) >
        rng.betavariate(control_successes + 1, control_total - control_successes + 1)
        for _ in range(draws)
    )
    directional = treatment_wins / draws
    confidence = directional if effect >= 0 else 1 - directional
    return {
        "supported": abs(effect) >= 0.10 and confidence >= 0.95,
        "effect": round(effect, 4), "confidence": round(confidence, 4),
        "reason": "supported" if abs(effect) >= 0.10 and confidence >= 0.95 else "below_gate",
    }

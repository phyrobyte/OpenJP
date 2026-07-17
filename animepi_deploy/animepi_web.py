#!/usr/bin/env python3
"""AnimePi web UI, media server, and local app API."""

import argparse
import base64
import csv
import fcntl
import gzip
import hashlib
import hmac
import io
import json
import mimetypes
import os
import posixpath
import re
import shutil
import subprocess
import threading
import time
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests

import animepi as acquisition
import animepi_learning as learning
import animepi_social as social
from animepi_app.jobs import JobRepository
from animepi_app.media import MediaRepository
from animepi_app.storage import repositories
from animepi_app.subtitles import SubtitleRepository, parse_subtitle, render_vtt, transform_from_record

DEFAULT_CONFIG = os.environ.get("ANIMEPI_CONFIG", "/home/pi/animepi/animepi.config.json")
APP_DIR = Path(os.environ.get("ANIMEPI_APP_DIR") or (Path(__file__).resolve().parent / "web"))
CHUNK_SIZE = 1024 * 1024
SUB_EXTS = (".vtt", ".srt", ".ass", ".ssa")
ANILIST_API = "https://graphql.anilist.co"
STATE_LOCK = threading.RLock()
MANIFEST_CACHE = {
    "path": None, "mtime_ns": None, "value": None, "created": 0.0,
    "encoded": None, "etag": None,
}
MEDIA_PROBE_CACHE = {}
MEDIA_INDEX_CACHE = {"path": None, "mtime_ns": None, "value": {}}
SUBTITLE_LANGUAGE_CACHE = {}
DIRECT_STREAM_JOBS = {}
DIRECT_STREAM_LOCK = threading.RLock()
DIRECT_STREAM_SEMAPHORE = threading.Semaphore(1)
ON_DEMAND_LOCK = threading.RLock()
PAIR_FAILURES = {}
AUTH_FAILURES = {}
WATCH_ROOMS = social.WatchRoomStore()
SESSION_COOKIE = "animepi_session"
SESSION_TTL = 30 * 24 * 60 * 60
PASSWORD_MIN_LENGTH = 8
CUSTOM_DICTIONARY_LIMIT = 20000
MAX_JSON_BODY = 10 * 1024 * 1024
AUTH_ATTEMPT_LIMIT = 10
AUTH_ATTEMPT_WINDOW = 10 * 60


def _dir_size(path):
    try:
        result = subprocess.run(
            ["du", "-sb", str(path)], capture_output=True, text=True, timeout=8, check=True
        )
        return int(result.stdout.split()[0])
    except Exception:
        return None


def system_telemetry(cfg):
    root = Path(cfg.get("library_dir", "/mnt/hdd/anime"))
    drop = Path(cfg.get("drop_dir", "/mnt/hdd/downloads"))
    disk_path = root if root.exists() else Path("/")
    disk = shutil.disk_usage(disk_path)
    mem = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            mem[key] = int(value.strip().split()[0]) * 1024
    except Exception:
        pass
    temperature = None
    try:
        temperature = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
    except Exception:
        pass
    services = {}
    for name in ("animepi", "animepi-web", "transmission-daemon"):
        try:
            proc = subprocess.run(
                ["systemctl", "is-active", name], capture_output=True, text=True, timeout=2
            )
            services[name] = proc.stdout.strip() or "unknown"
        except Exception:
            services[name] = "unknown"
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except Exception:
        uptime = 0
    return {
        "timestamp": int(time.time()),
        "temperature_c": temperature,
        "load": list(os.getloadavg()),
        "uptime_seconds": uptime,
        "memory": {
            "total": mem.get("MemTotal"),
            "available": mem.get("MemAvailable"),
        },
        "disk": {"path": str(disk_path), "total": disk.total, "used": disk.used, "free": disk.free},
        "library_bytes": _dir_size(root),
        "downloads_bytes": _dir_size(drop),
        "services": services,
    }


def load_json(path, fallback):
    p = Path(path)
    if not p.exists():
        return fallback
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return fallback


def save_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def load_config(path):
    return load_json(path, {})


def save_config(path, cfg):
    save_json(path, cfg)
    Path(path).chmod(0o600)


def public_config(cfg):
    """Return operational configuration without credentials or bearer secrets."""
    secret_markers = ("password", "token", "secret", "api_key", "apikey")

    def clean(value):
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                lowered = str(key).casefold()
                if any(marker in lowered for marker in secret_markers):
                    result[f"has_{key}"] = bool(item)
                else:
                    result[key] = clean(item)
            return result
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    return clean(cfg)


def ensure_learning_profile(prof):
    return learning.ensure_profile(prof)


ONBOARDING_STEPS = ("learning", "playback", "subtitles", "dictionary", "anki", "ready")


def default_onboarding(status="available"):
    return {
        "version": 1,
        "status": status,
        "current_step": "learning",
        "completed_steps": [],
        "skipped_steps": [],
        "started_at": None,
        "updated_at": None,
        "completed_at": None,
    }


def ensure_onboarding_profile(prof):
    record = prof.setdefault("onboarding", default_onboarding())
    record.setdefault("version", 1)
    record.setdefault("status", "available")
    record.setdefault("current_step", "learning")
    record.setdefault("completed_steps", [])
    record.setdefault("skipped_steps", [])
    record.setdefault("started_at", None)
    record.setdefault("updated_at", None)
    record.setdefault("completed_at", None)
    if record["current_step"] not in ONBOARDING_STEPS:
        record["current_step"] = "learning"
    record["completed_steps"] = [step for step in record["completed_steps"] if step in ONBOARDING_STEPS]
    record["skipped_steps"] = [step for step in record["skipped_steps"] if step in ONBOARDING_STEPS]
    return record


def new_profile(pid, name, onboarding_status="available"):
    return {
        "id": pid,
        "name": name,
        "created": int(time.time()),
        "progress": {},
        "subtitle_offsets": {},
        "cards": [],
        "known_words": [],
        "immersion_seconds": 0,
        "word_stats": {},
        "immersion_days": {},
        "immersion_modes": {},
        "settings": {},
        "onboarding": default_onboarding(onboarding_status),
    }


def normalize_username(value):
    return re.sub(r"[^a-z0-9_-]", "", str(value or "").strip().casefold())[:32]


def password_record(password, salt=None, algorithm=None):
    if len(password or "") < PASSWORD_MIN_LENGTH:
        raise ValueError(f"Password must be at least {PASSWORD_MIN_LENGTH} characters.")
    salt_bytes = bytes.fromhex(salt) if salt else os.urandom(16)
    algorithm = algorithm or ("scrypt-16384-8-1" if hasattr(hashlib, "scrypt") else "pbkdf2-sha256-310000")
    if algorithm == "scrypt-16384-8-1" and hasattr(hashlib, "scrypt"):
        digest = hashlib.scrypt(
            password.encode("utf-8"), salt=salt_bytes, n=2**14, r=8, p=1, dklen=32
        )
    elif algorithm == "pbkdf2-sha256-310000":
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_bytes, 310000, dklen=32)
    else:
        raise ValueError("Unsupported password hash algorithm.")
    return {"salt": salt_bytes.hex(), "hash": digest.hex(), "algorithm": algorithm}


def verify_password(password, record):
    try:
        candidate = password_record(password, record["salt"], record.get("algorithm"))["hash"]
        return hmac.compare_digest(candidate, record["hash"])
    except (KeyError, TypeError, ValueError):
        return False


def session_hash(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def public_state(data, pid):
    """Return only the signed-in user's profile and non-secret app state."""
    profile = json.loads(json.dumps(profile_for(data, pid)))
    profile.pop("anki_reviews", None)
    profile.pop("anki_review_order", None)
    profile.pop("anki_pairings", None)
    # The dashboard receives its 50 useful rows from /api/learning/summary.
    # Shipping the full evidence map here duplicated more than a megabyte on
    # established profiles and blocked every initial view behind that transfer.
    profile.pop("word_stats", None)
    for device in profile.get("anki_devices", {}).values():
        device.pop("token_hash", None)
    for item in profile.get("anki_outbox", []):
        for media in item.get("note", {}).get("media", []):
            media.pop("data", None)
    return {
        "version": data.get("version", 3),
        "settings": data.get("settings", {}),
        "profiles": {pid: profile},
        "metadata": data.get("metadata", {}),
        "automation_runs": data.get("automation_runs", []),
    }


def public_user(account):
    if not account:
        return None
    version = int(account.get("avatar_version") or 0)
    profile_id = account.get("profile_id", "")
    return {
        "id": account["id"], "username": account["username"],
        "display_name": account.get("display_name") or account["username"],
        "profile_id": profile_id, "created": account.get("created"),
        "role": account.get("role", "learner"), "avatar_version": version,
        "avatar_url": f"/api/profile/avatar/{quote(str(profile_id))}?v={version}" if version else "",
    }


def word_key(lemma, reading="", pos=""):
    return learning.word_key(lemma, reading, pos)


def merge_word_events(prof, events, now=None):
    return learning.merge_word_events(prof, events, now)


def set_word_status(prof, lemma, reading="", pos="", status="known", now=None):
    return learning.set_word_status(prof, lemma, reading, pos, status, now)


def load_acquisition_state(cfg):
    data = acquisition.load_state(cfg)
    return {
        "candidates": data.get("candidates", []),
        "candidate_scan": data.get("candidate_scan", {}),
    }


def on_demand_state_path(cfg):
    return Path(cfg["library_dir"]) / ".animepi_on_demand.json"


def on_demand_source(body):
    title = str(body.get("title") or "").strip()[:160]
    if not title:
        raise ValueError("Select a series first.")
    values = lambda key: [
        str(item).strip()[:100] for item in (body.get(key) or [])[:20] if str(item).strip()
    ]
    return {
        "title": title,
        "query": str(body.get("query") or title).strip()[:200],
        "anilist_id": int(body["anilist_id"]) if body.get("anilist_id") else None,
        "subcategory": str(body.get("subcategory") or "eng").strip()[:20],
        "quality": str(body.get("quality") or "1080p").strip()[:30],
        "group": str(body.get("group") or "").strip()[:100],
        "aliases": values("aliases"),
        "required_terms": values("required_terms"),
        "exclude_terms": values("exclude_terms"),
        "expected_season": min(99, max(0, int(body.get("expected_season") or 0))),
    }


def public_on_demand_candidate(candidate):
    allowed = (
        "id", "series", "name", "torrent_id", "status", "reason", "group",
        "playback_preference", "created", "size", "seeders", "leechers", "downloads",
    )
    return {key: candidate.get(key) for key in allowed if candidate.get(key) not in (None, "")}


def on_demand_metric(value):
    try:
        return max(0, int(str(value or "0").replace(",", "")))
    except ValueError:
        return 0


def preview_on_demand(cfg, body, session=None):
    source = on_demand_source(body)
    effective = json.loads(json.dumps(cfg))
    policy = effective.setdefault("acquisition", {})
    policy["allow_batches"] = bool(body.get("allow_batches", True))
    policy["allow_movies"] = bool(body.get("allow_movies", False))
    policy["allow_ovas"] = bool(body.get("allow_ovas", False))
    policy["browser_native_only"] = bool(body.get("browser_native_only", True))
    results = acquisition.nyaa_search(
        source["query"], subcategory=source["subcategory"], session=session or requests.Session(),
        attempts=2, timeout=20,
    )
    records = acquisition.select_torrents(results, source, effective)
    transmission = acquisition.transmission_items()
    if transmission is None:
        raise RuntimeError("Transmission queue could not be verified.")
    existing = acquisition.existing_episode_keys(effective, source, transmission)
    stored = []
    for record in records[:100]:
        torrent = record.pop("_torrent", {})
        key = acquisition.episode_key(record.get("name", ""))
        if key and key in existing and record.get("status") != "rejected":
            record.update({"status": "rejected", "reason": "duplicate_episode"})
        record.update({
            "size": acquisition.torrent_field(torrent, "size", "filesize") or "",
            "seeders": on_demand_metric(acquisition.torrent_field(torrent, "seeders", "seed")),
            "leechers": on_demand_metric(acquisition.torrent_field(torrent, "leechers", "leech")),
            "downloads": on_demand_metric(acquisition.torrent_field(torrent, "downloads", "completed")),
            "source": source,
            "allow_batches": policy["allow_batches"],
            "allow_movies": policy["allow_movies"],
            "allow_ovas": policy["allow_ovas"],
            "browser_native_only": policy["browser_native_only"],
        })
        stored.append(record)
    preview_id = uuid.uuid4().hex
    now = int(time.time())
    with ON_DEMAND_LOCK:
        _db, documents = repositories(cfg)
        data = documents.load("on_demand_state", {"previews": {}})
        previews = {
            key: value for key, value in data.get("previews", {}).items()
            if int(value.get("expires", 0)) > now
        }
        previews[preview_id] = {
            "created": now, "expires": now + 3600, "source": source, "candidates": stored,
        }
        documents.save("on_demand_state", {"previews": dict(list(previews.items())[-20:])})
        if not cfg.get("state_file"):
            save_json(on_demand_state_path(cfg), {"previews": dict(list(previews.items())[-20:])})
    return {
        "preview_id": preview_id, "source": source,
        "candidates": [public_on_demand_candidate(item) for item in stored],
        "counts": {
            status: sum(1 for item in stored if item.get("status") == status)
            for status in ("accepted", "needs_review", "rejected")
        },
    }


def queue_on_demand(cfg, preview_id, candidate_id, session=None):
    now = int(time.time())
    with ON_DEMAND_LOCK:
        _db, documents = repositories(cfg)
        data = documents.load("on_demand_state", {"previews": {}})
        preview = data.get("previews", {}).get(str(preview_id or ""))
        if not preview or int(preview.get("expires", 0)) <= now:
            raise ValueError("This release preview expired. Search again.")
        candidate = next(
            (item for item in preview.get("candidates", []) if item.get("id") == candidate_id), None
        )
        if not candidate:
            raise ValueError("Release candidate was not found.")
        if candidate.get("action") == "queued":
            return public_on_demand_candidate(candidate) | {"action": "queued"}
        if candidate.get("status") == "rejected":
            raise ValueError(f"Rejected release cannot be queued: {candidate.get('reason', 'policy check')}.")
        effective = json.loads(json.dumps(cfg))
        policy = effective.setdefault("acquisition", {})
        policy.update({
            "allow_batches": bool(candidate.get("allow_batches")),
            "allow_movies": bool(candidate.get("allow_movies")),
            "allow_ovas": bool(candidate.get("allow_ovas")),
            "browser_native_only": bool(candidate.get("browser_native_only", True)),
        })
        source = candidate.get("source") or preview.get("source") or {}
        torrent = {
            "name": candidate.get("name", ""), "id": candidate.get("torrent_id", ""),
            "magnet": candidate.get("magnet", ""), "_subcategory_verified": True,
        }
        status, reason = acquisition.classify_candidate(torrent, source, effective, manual=True)
        if status != "accepted":
            raise ValueError(f"Release cannot be queued: {reason}.")
        if not candidate.get("magnet"):
            raise ValueError("Release has no magnet link.")
        transmission = acquisition.transmission_items()
        if transmission is None:
            raise RuntimeError("Transmission queue could not be verified.")
        pending = sum(1 for item in transmission if item.get("percent", 0) < 100)
        limit = max(1, int(policy.get("max_pending_global", 8) or 8))
        if pending >= limit:
            raise ValueError(f"Global pending queue limit ({limit}) reached.")
        key = acquisition.episode_key(candidate.get("name", ""))
        if key and key in acquisition.existing_episode_keys(effective, source, transmission):
            raise ValueError("That episode is already in the library or download queue.")
        client = acquisition.torrent_client(effective, session or requests.Session())
        if client is None:
            raise RuntimeError("Torrent client is disabled.")
        client.add_magnet(candidate["magnet"])
        candidate.update({"status": "accepted", "reason": reason, "action": "queued", "queued": now})
        documents.save("on_demand_state", data)
        if not cfg.get("state_file"):
            save_json(on_demand_state_path(cfg), data)
        return public_on_demand_candidate(candidate) | {"action": "queued"}


def remove_tracked_source(cfg, index, expected_title=""):
    series = cfg.setdefault("series", [])
    if not 0 <= int(index) < len(series):
        raise ValueError("invalid source index")
    item = series[int(index)]
    if expected_title and item.get("title") != expected_title:
        raise ValueError("Tracked source changed; refresh and try again.")
    return series.pop(int(index))


def prune_source_candidates(cfg, title):
    state = acquisition.load_state(cfg)
    candidates = state.get("candidates", [])
    kept = [item for item in candidates if item.get("series") != title]
    removed = len(candidates) - len(kept)
    if removed:
        state["candidates"] = kept
        acquisition.save_state(cfg, state)
    return removed


def default_state():
    return {
        "version": 3,
        "settings": {
            "subtitle_mode": "sidecar",
            "default_subtitle": "ja",
            "subtitle_scale": 1,
            "global_subtitle_offset_ms": 0,
            "show_transcript": True,
            "remember_progress": True,
            "show_library_extras": False,
            "hidden_series": [],
            "daily_goal_minutes": 60,
            "allow_anilist": True,
            "open_registration": False,
            "dictionary_sources": ["local"],
            "dictionary_links": ["jisho", "weblio", "kotobank", "jpdb"],
            "dictionaries": [],
            "storage": {
                "archive_dir": "",
                "cold_after_days": 30,
                "complete_percent": 90,
                "high_water_percent": 80,
                "target_percent": 70,
            },
            "automation": {
                "auto_extract": True,
                "auto_jimaku": False,
                "auto_artwork": True,
            },
            "anki": {
                "deck": "AnimePi Immersion",
                "model": "AnimePi Immersion",
                "front_field": "Sentence",
                "back_field": "Meaning",
                "auto_cards": False,
            },
        },
        "profiles": {"default": new_profile("default", "Default")},
        "accounts": {},
        "auth_sessions": {},
        "metadata": {},
        "automation_runs": [],
    }


def state_path(cfg):
    return Path(cfg["library_dir"]) / ".animepi_web_state.json"


def load_state(cfg):
    _db, documents = repositories(cfg)
    data = documents.load("web_state")
    if data is None:
        documents.import_json("web_state", state_path(cfg), default_state())
        data = documents.load("web_state", default_state())
    base = default_state()
    data.setdefault("settings", {}).update({k: data.get("settings", {}).get(k, v) for k, v in base["settings"].items()})
    data.setdefault("profiles", base["profiles"])
    data.setdefault("accounts", {})
    data.setdefault("auth_sessions", {})
    data.setdefault("metadata", {})
    data.setdefault("automation_runs", [])
    if "default" not in data["profiles"]:
        data["profiles"]["default"] = base["profiles"]["default"]
    # Pre-role installations had one implicitly privileged account. Preserve
    # that behavior for the oldest account while making every later account a
    # learner unless an administrator explicitly promotes it in the future.
    accounts = sorted(data["accounts"].values(), key=lambda item: int(item.get("created", 0)))
    if accounts and not any(item.get("role") == "admin" for item in accounts):
        accounts[0]["role"] = "admin"
    for account in accounts:
        account.setdefault("role", "learner")
    for prof in data["profiles"].values():
        ensure_learning_profile(prof)
        ensure_onboarding_profile(prof)
    now = int(time.time())
    data["auth_sessions"] = {
        key: value for key, value in data["auth_sessions"].items()
        if int(value.get("expires", 0)) > now and value.get("user_id") in data["accounts"]
    }
    return data


def save_state(cfg, data):
    _db, documents = repositories(cfg)
    documents.save("web_state", data)


def profile_for(data, pid):
    if pid not in data["profiles"]:
        data["profiles"][pid] = new_profile(pid, pid)
    prof = ensure_learning_profile(data["profiles"][pid])
    ensure_onboarding_profile(prof)
    return prof


def safe_join(base, requested):
    clean = posixpath.normpath(unquote(requested)).lstrip("/")
    target = (base / clean).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


def is_app_route(path):
    if path in ("/library", "/watch", "/learn", "/sources", "/settings", "/onboarding"):
        return True
    return any(path.startswith(prefix) for prefix in (
        "/watch/", "/learn/", "/sources/", "/settings/",
    ))


def subtitle_content_language(path):
    """Return a conservative language hint from subtitle text content."""
    try:
        stat = path.stat()
        identity = (str(path), stat.st_size, stat.st_mtime_ns)
        cached = SUBTITLE_LANGUAGE_CACHE.get(identity)
        if cached is not None:
            return cached
        sample = path.read_text(encoding="utf-8", errors="ignore")[:131072]
    except OSError:
        return ""
    if path.suffix.lower() in (".ass", ".ssa"):
        sample = "\n".join(
            line.split(",", 9)[-1]
            for line in sample.splitlines()
            if line.casefold().startswith("dialogue:")
        )
        sample = re.sub(r"\{[^}]*\}", "", sample)
    japanese = len(re.findall(r"[\u3040-\u30ff\u3400-\u9fff]", sample))
    latin = len(re.findall(r"[A-Za-z]", sample))
    if japanese >= 20 and japanese >= latin * 0.5:
        result = "ja"
    elif latin >= 40 and japanese < latin * 0.1:
        result = "en"
    else:
        result = ""
    SUBTITLE_LANGUAGE_CACHE[identity] = result
    return result


def sidecar_subs(lib, video_rel):
    video = lib / video_rel
    subs = {}
    grouped = {}
    for cand in sorted(video.parent.glob(video.stem + ".*")):
        if cand.suffix.lower() not in SUB_EXTS:
            continue
        marker = cand.name[len(video.stem):].split(".")
        if len(marker) < 3:
            continue
        generated = marker[1] == "web" and len(marker) >= 4
        key = marker[2] if generated else marker[1]
        grouped.setdefault(key, []).append((cand, generated))
    def rank(path):
        # Keep rich source metadata for sync-v2 classification; the subtitle
        # endpoint still renders a browser-safe VTT revision on demand.
        order = {".ass": 0, ".ssa": 1, ".srt": 2, ".vtt": 3}
        candidate, generated = path
        return (generated, order.get(candidate.suffix.lower(), 9), -candidate.stat().st_mtime_ns)
    selected = {}
    mislabeled_japanese = []
    for key, paths in grouped.items():
        best = sorted(paths, key=rank)[0][0]
        if key.startswith("en") and subtitle_content_language(best) == "ja":
            mislabeled_japanese.append(best)
        else:
            selected[key] = best
    for key, best in selected.items():
        subs[key] = str(best.relative_to(lib))
    for best in mislabeled_japanese:
        key = "ja"
        suffix = 2
        while key in subs:
            key = f"ja{suffix}"
            suffix += 1
        subs[key] = str(best.relative_to(lib))
    return subs


def verified_media_index(cfg):
    path = Path(cfg["library_dir"]) / ".animepi_media_index.json"
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return {}
    with STATE_LOCK:
        if MEDIA_INDEX_CACHE["path"] == str(path) and MEDIA_INDEX_CACHE["mtime_ns"] == mtime_ns:
            return MEDIA_INDEX_CACHE["value"]
    value = load_json(path, {})
    items = value.get("items", {}) if value.get("version") == 1 else {}
    with STATE_LOCK:
        MEDIA_INDEX_CACHE.update({"path": str(path), "mtime_ns": mtime_ns, "value": items})
    return items


def indexed_media_status(cfg, path, stat):
    if not cfg:
        return None
    lib = Path(cfg["library_dir"]).resolve()
    try:
        relative = str(Path(path).resolve().relative_to(lib))
    except ValueError:
        return None
    entry = verified_media_index(cfg).get(relative)
    if not isinstance(entry, dict):
        return None
    if int(entry.get("size", -1)) != stat.st_size or int(entry.get("mtime_ns", -1)) != stat.st_mtime_ns:
        return None
    return {key: value for key, value in entry.items() if key not in {"size", "mtime_ns", "verified_at"}}


def browser_media_status(path, probe=True, cfg=None):
    """Return browser compatibility without probing unless explicitly allowed."""
    try:
        stat = path.stat()
    except OSError:
        return {"playable": False, "reason": "missing"}
    identity = (str(path), stat.st_size, stat.st_mtime_ns)
    cached = MEDIA_PROBE_CACHE.get(identity)
    if cached is not None:
        return dict(cached)
    indexed = indexed_media_status(cfg, path, stat)
    if indexed is not None:
        MEDIA_PROBE_CACHE[identity] = indexed
        return dict(indexed)
    mp4_container = path.suffix.lower() in (".mp4", ".m4v")
    if not mp4_container and not probe:
        result = {"playable": False, "reason": "container"}
    elif mp4_container and not probe:
        return {"playable": False, "reason": "unchecked"}
    else:
        try:
            output = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-print_format", "json",
                    "-show_streams", "-show_format", str(path),
                ],
                capture_output=True, text=True, timeout=12, check=True,
            )
            probe_data = json.loads(output.stdout)
            streams = probe_data.get("streams", [])
            video = next((item for item in streams if item.get("codec_type") == "video"), {})
            audio_streams = [item for item in streams if item.get("codec_type") == "audio"]
            audio = next(
                (
                    item for item in audio_streams
                    if str(item.get("tags", {}).get("language") or "").lower() in ("ja", "jpn", "japanese")
                ),
                next(
                    (item for item in audio_streams if item.get("disposition", {}).get("default")),
                    audio_streams[0] if audio_streams else {},
                ),
            )
            video_codec = str(video.get("codec_name") or "")
            audio_codec = str(audio.get("codec_name") or "")
            pixel_format = str(video.get("pix_fmt") or "")
            codec_tag = str(video.get("codec_tag_string") or "")
            playable = (
                mp4_container and video_codec == "h264"
                and audio_codec in ("", "aac") and pixel_format == "yuv420p"
            )
            reason = "ready" if playable else ("container" if not mp4_container else "codec")
            profile = str(video.get("profile") or "")
            level = int(video.get("level") or 0)
            codec_string = hevc_codec_string(profile, level) if video_codec == "hevc" else ""
            result = {
                "playable": playable, "reason": reason, "video_codec": video_codec,
                "audio_codec": audio_codec, "pixel_format": pixel_format,
                "codec_tag": codec_tag,
                "width": int(video.get("width") or 0), "height": int(video.get("height") or 0),
                "profile": profile, "level": level, "codec_string": codec_string,
                "audio_index": audio.get("index"),
                "audio_language": str(audio.get("tags", {}).get("language") or ""),
                "duration": float(probe_data.get("format", {}).get("duration") or 0),
                "bit_rate": int(probe_data.get("format", {}).get("bit_rate") or 0),
            }
        except Exception:
            result = {"playable": False, "reason": "probe_failed"}
    if len(MEDIA_PROBE_CACHE) > 5000:
        MEDIA_PROBE_CACHE.clear()
    MEDIA_PROBE_CACHE[identity] = result
    return dict(result)


def hevc_codec_string(profile, level):
    """Return the common RFC 6381 HEVC strings used by our Main/Main10 files."""
    profile_id = "2.4" if "10" in str(profile) else "1.6"
    return f"hvc1.{profile_id}.L{max(0, int(level or 0))}.B0"


def direct_stream_cache_dir(cfg):
    configured = cfg.get("media", {}).get("direct_stream_cache_dir")
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path(cfg["library_dir"]).resolve().parent / ".animepi_stream_cache").resolve()


def direct_stream_identity(cfg, video_rel):
    lib = Path(cfg["library_dir"]).resolve()
    source = (lib / str(video_rel or "")).resolve()
    try:
        source.relative_to(lib)
    except ValueError as exc:
        raise ValueError("Media path is outside the library.") from exc
    if not source.is_file():
        raise FileNotFoundError("Episode source was not found.")
    stat = source.stat()
    digest = hashlib.sha256(
        f"{source.relative_to(lib)}\0{stat.st_size}\0{stat.st_mtime_ns}".encode("utf-8")
    ).hexdigest()
    return source, digest, direct_stream_cache_dir(cfg) / f"{digest}.mp4"


def direct_stream_status(cfg, video_rel, source_status=None):
    status = source_status or browser_media_status(
        Path(cfg["library_dir"]) / video_rel, probe=True, cfg=cfg
    )
    if not cfg.get("state_file"):
        eligible = status.get("video_codec") == "hevc" and status.get("pixel_format") in ("yuv420p", "yuv420p10le")
        return {"eligible": eligible, "ready": False, "state": "idle", **status}
    db, _documents = repositories(cfg)
    media = MediaRepository(db, cfg["library_dir"], cfg.get("media", {}).get("rendition_cache_dir"))
    rendition = media.status(video_rel, allow_hevc=True)
    status = status or rendition.get("playback", {})
    return {
        **rendition,
        "eligible": rendition.get("mode") != "direct",
        "codec_string": status.get("codec_string", ""),
        "profile": status.get("profile", ""),
        "level": status.get("level", 0),
        "pixel_format": status.get("pixel_format", ""),
        "width": status.get("width", 0),
        "height": status.get("height", 0),
        "bit_rate": status.get("bit_rate", 0),
        "reason": "managed_rendition",
        "media_version": rendition.get("id", ""),
    }


def evict_direct_stream_cache(cfg, keep=None):
    cache = direct_stream_cache_dir(cfg)
    if not cache.exists():
        return
    limit = max(256, int(cfg.get("media", {}).get("direct_stream_cache_mb", 2048))) * 1024 * 1024
    files = sorted(
        (path for path in cache.glob("*.mp4") if path.is_file() and path != keep),
        key=lambda path: path.stat().st_mtime,
    )
    total = sum(path.stat().st_size for path in files) + (keep.stat().st_size if keep and keep.exists() else 0)
    for path in files:
        if total <= limit:
            break
        size = path.stat().st_size
        path.unlink(missing_ok=True)
        total -= size


def build_direct_stream(cfg, video_rel, key, source, output):
    tmp = output.with_suffix(".part.mp4")
    DIRECT_STREAM_SEMAPHORE.acquire()
    try:
        cache = output.parent
        cache.mkdir(parents=True, exist_ok=True)
        source_status = browser_media_status(source, probe=True, cfg=cfg)
        if source_status.get("video_codec") != "hevc":
            raise RuntimeError("Direct streaming currently supports HEVC sources only.")
        audio_index = source_status.get("audio_index")
        audio_map = f"0:{audio_index}?" if audio_index is not None else "0:a:0?"
        command = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning", "-i", str(source),
            "-map", "0:v:0", "-map", audio_map, "-c:v", "copy", "-tag:v", "hvc1",
        ]
        if source_status.get("audio_codec") in ("", "aac"):
            command += ["-c:a", "copy"]
        else:
            command += ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
        command += ["-sn", "-dn", "-map_metadata", "-1", "-movflags", "+faststart", str(tmp)]
        subprocess.run(command, capture_output=True, text=True, timeout=30 * 60, check=True)
        result = browser_media_status(tmp, probe=True, cfg=None)
        if (
            result.get("video_codec") != "hevc" or result.get("audio_codec") not in ("", "aac")
            or result.get("codec_tag") != "hvc1"
        ):
            raise RuntimeError("Direct stream verification failed.")
        tolerance = max(2.0, float(source_status.get("duration") or 0) * 0.015)
        if abs(float(source_status.get("duration") or 0) - float(result.get("duration") or 0)) > tolerance:
            raise RuntimeError("Direct stream duration verification failed.")
        tmp.replace(output)
        evict_direct_stream_cache(cfg, keep=output)
        with DIRECT_STREAM_LOCK:
            DIRECT_STREAM_JOBS[key] = {"state": "ready", "updated": int(time.time())}
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        with DIRECT_STREAM_LOCK:
            DIRECT_STREAM_JOBS[key] = {
                "state": "failed", "error": str(exc)[:300], "updated": int(time.time()),
            }
    finally:
        DIRECT_STREAM_SEMAPHORE.release()


def request_direct_stream(cfg, video_rel):
    db, _documents = repositories(cfg)
    media = MediaRepository(db, cfg["library_dir"], cfg.get("media", {}).get("rendition_cache_dir"))
    rendition = media.request(video_rel, allow_hevc=True)
    if not rendition.get("ready") and rendition.get("id"):
        job = JobRepository(db).enqueue(
            "media-rendition", {"rendition_id": rendition["id"]}, priority=100,
            dedupe_key=rendition["id"],
        )
        rendition.update({"job_id": job["id"]})
    return {**rendition, "eligible": True, "media_version": rendition.get("id", "")}


def device_playback_candidate(status):
    return (
        status.get("video_codec") == "hevc"
        and status.get("codec_tag") == "hvc1"
        and status.get("audio_codec") in ("", "aac")
        and status.get("pixel_format") in ("yuv420p", "yuv420p10le")
    )


def enriched_manifest(cfg, copy_result=True):
    lib = Path(cfg["library_dir"]).resolve()
    manifest_path = Path(cfg.get("manifest") or (lib / "manifest.json")).resolve()
    try:
        mtime_ns = manifest_path.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    with STATE_LOCK:
        if (
            MANIFEST_CACHE["path"] == str(manifest_path)
            and MANIFEST_CACHE["mtime_ns"] == mtime_ns
            and MANIFEST_CACHE.get("value") is not None
            and time.monotonic() - MANIFEST_CACHE.get("created", 0) < 3
        ):
            value = MANIFEST_CACHE["value"]
            return json.loads(json.dumps(value)) if copy_result else value
    manifest = load_json(manifest_path, {"generated": 0, "series": []})
    subtitle_state = {}
    try:
        db, _documents = repositories(cfg)
        with db.connect() as conn:
            rows = conn.execute(
                """SELECT t.*,s.status AS sync_state,s.confidence,s.revision,s.mismatch_reason
                   FROM subtitle_tracks t LEFT JOIN subtitle_sync s ON s.id=(
                       SELECT x.id FROM subtitle_sync x WHERE x.track_id=t.id ORDER BY x.updated_at DESC LIMIT 1
                   )"""
            ).fetchall()
        subtitle_state = {row["relative_path"]: dict(row) for row in rows}
    except Exception:
        subtitle_state = {}
    for series in manifest.get("series", []):
        for season in series.get("seasons", []):
            visible_episodes = []
            for ep in season.get("episodes", []):
                video_rel = ep.get("video", "")
                if video_rel.endswith((".web.mp4", ".part.mp4")):
                    continue
                ep["subs"] = sidecar_subs(lib, ep.get("video", ""))
                ep["subtitle_tracks"] = []
                for key, path in ep["subs"].items():
                    known = subtitle_state.get(path, {})
                    ep["subtitle_tracks"].append({
                        "id": known.get("id"), "key": key, "path": path,
                        "language": known.get("language") or ("ja" if key.startswith("ja") else "en" if key.startswith("en") else "und"),
                        "dialogue_count": known.get("dialogue_count"),
                        "excluded_count": known.get("excluded_count"),
                        "classification": json.loads(known.get("classification") or "{}"),
                        "sync_state": known.get("sync_state") or "raw",
                        "confidence": known.get("confidence") or 0,
                        "active_revision": known.get("revision") or 0,
                        "rejection_reason": known.get("mismatch_reason"),
                    })
                video = lib / video_rel
                web = video.with_suffix(".web.mp4")
                # A manifest request can cover hundreds of episodes. Only use
                # cached codec facts here; the selected-episode endpoint probes
                # at most the source and its generated copy.
                web_status = browser_media_status(web, probe=False, cfg=cfg)
                source_status = browser_media_status(video, probe=False, cfg=cfg)
                if web.exists():
                    ep["generated_web_video"] = str(web.relative_to(lib))
                else:
                    ep.pop("generated_web_video", None)
                if web_status["playable"]:
                    ep["web_video"] = str(web.relative_to(lib))
                    ep["browser_video"] = ep["web_video"]
                    ep["playback"] = web_status
                    ep["media_version"] = media_version(web)
                elif source_status["playable"]:
                    ep.pop("web_video", None)
                    ep["browser_video"] = video_rel
                    ep["playback"] = source_status
                    ep["media_version"] = media_version(video)
                else:
                    ep.pop("web_video", None)
                    ep.pop("browser_video", None)
                    ep["playback"] = source_status
                    ep.pop("media_version", None)
                    if web.exists():
                        ep["playback"]["invalid_web_copy"] = True
                visible_episodes.append(ep)
            season["episodes"] = visible_episodes
    with STATE_LOCK:
        MANIFEST_CACHE.update({
            "path": str(manifest_path), "mtime_ns": mtime_ns, "value": manifest,
            "created": time.monotonic(), "encoded": None, "etag": None,
        })
    return json.loads(json.dumps(manifest)) if copy_result else manifest


def manifest_payload(cfg):
    manifest = enriched_manifest(cfg, copy_result=False)
    with STATE_LOCK:
        if MANIFEST_CACHE.get("value") is manifest and MANIFEST_CACHE.get("encoded") is not None:
            return MANIFEST_CACHE["encoded"], MANIFEST_CACHE["etag"]
    encoded = json.dumps(manifest, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    etag = f'"manifest-{hashlib.sha256(encoded).hexdigest()[:24]}"'
    with STATE_LOCK:
        if MANIFEST_CACHE.get("value") is manifest:
            MANIFEST_CACHE.update({"encoded": encoded, "etag": etag})
    return encoded, etag


def file_etag(path, variant=""):
    stat = Path(path).stat()
    suffix = hashlib.sha256(str(variant).encode()).hexdigest()[:8] if variant else "0"
    return f'"{stat.st_size:x}-{stat.st_mtime_ns:x}-{suffix}"'


def media_version(path):
    stat = Path(path).stat()
    return f"{stat.st_size:x}-{stat.st_mtime_ns:x}"


def resolve_browser_media(cfg, video_rel):
    lib = Path(cfg["library_dir"]).resolve()
    video = (lib / str(video_rel or "")).resolve()
    try:
        video.relative_to(lib)
    except ValueError as exc:
        raise ValueError("Media path is outside the library.") from exc
    if not video.is_file():
        raise FileNotFoundError("Episode source was not found.")
    web = video.with_suffix(".web.mp4")
    web_status = browser_media_status(web, probe=True, cfg=cfg)
    if web_status["playable"]:
        result = {
            "browser_video": str(web.relative_to(lib)), "playback": web_status,
            "media_version": media_version(web),
        }
    elif device_playback_candidate(web_status):
        result = {
            "browser_video": None, "playback": web_status,
            "candidate_video": str(web.relative_to(lib)),
            "candidate_playback": web_status,
            "media_version": media_version(web),
        }
    else:
        source_status = browser_media_status(video, probe=True, cfg=cfg)
        if source_status["playable"]:
            result = {
                "browser_video": str(video.relative_to(lib)), "playback": source_status,
                "media_version": media_version(video),
            }
        else:
            result = {"browser_video": None, "playback": source_status}
            if web.exists():
                result["playback"]["invalid_web_copy"] = True
            try:
                result["direct_play"] = direct_stream_status(cfg, video_rel, source_status)
            except (FileNotFoundError, ValueError):
                pass
    with STATE_LOCK:
        MANIFEST_CACHE.update({"mtime_ns": None, "encoded": None, "etag": None})
    return result


def library_health(cfg):
    """Filesystem-derived per-episode diagnostics (no ffprobe, so it's fast):
    which episodes are browser-playable and which subtitle tracks exist."""
    manifest = enriched_manifest(cfg)
    summary = {
        "episodes": 0, "playable": 0, "web_copies": 0, "need_web_copy": 0,
        "has_ja": 0, "has_en": 0, "no_subs": 0,
    }
    rows = []
    for series in manifest.get("series", []):
        for season in series.get("seasons", []):
            for ep in season.get("episodes", []):
                video_rel = ep.get("video", "")
                ext = os.path.splitext(video_rel)[1].lower().lstrip(".")
                subs = ep.get("subs", {}) or {}
                keys = [k for k in subs if subs[k]]
                has_ja = any(k.startswith("ja") for k in keys)
                has_en = any(k.startswith("en") for k in keys)
                web = bool(ep.get("web_video"))
                playable = bool(ep.get("browser_video"))
                need_web = not playable
                summary["episodes"] += 1
                summary["playable"] += int(playable)
                summary["web_copies"] += int(web)
                summary["need_web_copy"] += int(need_web)
                summary["has_ja"] += int(has_ja)
                summary["has_en"] += int(has_en)
                summary["no_subs"] += int(not keys)
                rows.append({
                    "title": series.get("title"),
                    "label": "S%02dE%02d" % (int(season.get("season", 1) or 1), int(ep.get("episode", 0) or 0)),
                    "video": video_rel,
                    "ext": ext,
                    "playable": playable,
                    "web_video": web,
                    "playback": ep.get("playback", {}),
                    "need_web_copy": need_web,
                    "subs": keys,
                    "has_ja": has_ja,
                    "has_en": has_en,
                })
    rows.sort(key=lambda r: (not r["need_web_copy"], r["title"], r["label"]))
    return {"summary": summary, "episodes": rows}


def shift_timestamp(value, offset_ms):
    m = re.match(r"(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})", value.strip())
    if not m:
        return value
    total = (
        int(m.group(1) or 0) * 3600000
        + int(m.group(2)) * 60000
        + int(m.group(3)) * 1000
        + int(m.group(4))
        + int(offset_ms)
    )
    total = max(0, total)
    h, rem = divmod(total, 3600000)
    minute, rem = divmod(rem, 60000)
    sec, ms = divmod(rem, 1000)
    return f"{h:02d}:{minute:02d}:{sec:02d}.{ms:03d}"


def shift_vtt(text, offset_ms):
    def repl(match):
        return f"{shift_timestamp(match.group(1), offset_ms)} --> {shift_timestamp(match.group(2), offset_ms)}"
    return re.sub(
        r"(\d{2}:\d{2}:\d{2}\.\d{3})\s+-->\s+(\d{2}:\d{2}:\d{2}\.\d{3})",
        repl,
        text,
    )


def subtitle_as_vtt(path):
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    suffix = path.suffix.lower()
    if suffix == ".vtt":
        return text if text.lstrip().startswith("WEBVTT") else "WEBVTT\n\n" + text.lstrip()
    if suffix == ".srt":
        body = text.replace("\r\n", "\n").replace("\r", "\n")
        body = re.sub(
            r"(\d{2}:\d{2}:\d{2}),(\d{3})\s+-->\s+(\d{2}:\d{2}:\d{2}),(\d{3})",
            r"\1.\2 --> \3.\4", body,
        )
        return "WEBVTT\n\n" + body.lstrip()
    events = False
    fields = []
    cues = []
    for line in text.splitlines():
        raw = line.strip()
        if raw.casefold() == "[events]":
            events = True
            continue
        if not events:
            continue
        if raw.casefold().startswith("format:"):
            fields = [item.strip().casefold() for item in raw.split(":", 1)[1].split(",")]
            continue
        if not raw.casefold().startswith("dialogue:") or not fields:
            continue
        values = raw.split(":", 1)[1].lstrip().split(",", len(fields) - 1)
        if len(values) != len(fields):
            continue
        item = dict(zip(fields, values))
        cue_text = re.sub(r"\{[^}]*\}", "", item.get("text", ""))
        cue_text = cue_text.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", " ").strip()
        def ass_time(value):
            match = re.fullmatch(r"(\d+):(\d{1,2}):(\d{1,2})(?:\.(\d+))?", value.strip())
            if not match:
                return "00:00:00.000"
            millis = ((match.group(4) or "0") + "000")[:3]
            return f"{int(match.group(1)):02d}:{int(match.group(2)):02d}:{int(match.group(3)):02d}.{millis}"
        if cue_text:
            cues.extend((f"{ass_time(item.get('start', ''))} --> {ass_time(item.get('end', ''))}", cue_text, ""))
    return "WEBVTT\n\n" + "\n".join(cues)


def run_command(args, timeout=1800):
    env = os.environ.copy()
    env["ANIMEPI_CONFIG"] = DEFAULT_CONFIG
    result = subprocess.run(
        args,
        cwd="/home/pi/animepi",
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stdout.strip() or f"task failed: {' '.join(args)}")
    return result.stdout


def parse_transmission_list(text):
    rows = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith(("ID", "Sum:")):
            continue
        columns = re.split(r"\s{2,}", line.strip(), maxsplit=8)
        if len(columns) != 9:
            continue
        torrent_id, done, have, eta, up, down, ratio, status, name = columns
        torrent_id = torrent_id.rstrip("*")
        if not torrent_id.isdigit():
            continue
        rows.append({
            "id": int(torrent_id),
            "done": done,
            "have": have,
            "eta": eta,
            "up": up,
            "down": down,
            "ratio": ratio,
            "status": status,
            "name": name,
        })
    return rows


def transmission_torrents():
    try:
        out = run_command(["transmission-remote", "127.0.0.1:9091", "-l"], timeout=30)
        return parse_transmission_list(out)
    except Exception as exc:
        return [{"name": f"Transmission unavailable: {exc}", "done": "", "status": "error"}]


def remove_completed_torrents():
    removed = []
    for item in transmission_torrents():
        if item.get("done") == "100%":
            run_command(["transmission-remote", "127.0.0.1:9091", "-t", str(item["id"]), "--remove"], timeout=30)
            removed.append(item["name"])
    return removed


def dictionary_dir(cfg):
    return Path(cfg["library_dir"]) / ".animepi_dictionaries"


def normalize_dictionary_entries(payload, fmt="json"):
    if fmt == "csv":
        rows = list(csv.DictReader(io.StringIO(payload)))
    else:
        parsed = json.loads(payload)
        rows = parsed.get("entries", []) if isinstance(parsed, dict) else parsed
    if not isinstance(rows, list):
        raise ValueError("Dictionary must contain an array of entries.")
    entries = []
    for row in rows[:CUSTOM_DICTIONARY_LIMIT]:
        if not isinstance(row, dict):
            continue
        term = str(row.get("term") or row.get("expression") or row.get("kanji") or "").strip()[:120]
        reading = str(row.get("reading") or row.get("kana") or "").strip()[:120]
        raw_gloss = row.get("definitions", row.get("definition", row.get("gloss", row.get("meaning", ""))))
        if isinstance(raw_gloss, list):
            glosses = [str(item).strip()[:500] for item in raw_gloss if str(item).strip()]
        else:
            glosses = [part.strip()[:500] for part in re.split(r"[;|]", str(raw_gloss)) if part.strip()]
        if not (term or reading) or not glosses:
            continue
        entries.append({
            "kanji": [term] if term else [],
            "kana": [reading or term],
            "senses": [{"pos": [], "gloss": glosses}],
        })
    if not entries:
        raise ValueError("No usable dictionary entries were found.")
    return entries


def custom_dictionary_lookup(cfg, dictionary_id, query):
    path = dictionary_dir(cfg) / f"{dictionary_id}.json"
    entries = load_json(path, [])
    exact, reading, prefix = [], [], []
    query_folded = query.casefold()
    for entry in entries:
        terms = [str(item) for item in entry.get("kanji", [])]
        readings = [str(item) for item in entry.get("kana", [])]
        if query in terms:
            exact.append(entry)
        elif query in readings:
            reading.append(entry)
        elif any(item.casefold().startswith(query_folded) for item in terms + readings):
            prefix.append(entry)
        if len(exact) + len(reading) + len(prefix) >= 12:
            break
    return exact + reading + prefix


def storage_plan(cfg, app_state, pid):
    lib = Path(cfg["library_dir"]).resolve()
    policy = app_state.get("settings", {}).get("storage", {})
    complete = max(1, min(100, int(policy.get("complete_percent", 90)))) / 100
    cold_before = int(time.time()) - max(0, int(policy.get("cold_after_days", 30))) * 86400
    progress = profile_for(app_state, pid).get("progress", {})
    manifest = enriched_manifest(cfg)
    candidates = []
    for series in manifest.get("series", []):
        episodes = [ep for season in series.get("seasons", []) for ep in season.get("episodes", [])]
        if not episodes:
            continue
        watched = []
        updated = []
        for ep in episodes:
            item = progress.get(ep.get("video", ""), {})
            duration = float(item.get("duration") or 0)
            watched.append(bool(duration and float(item.get("time") or 0) / duration >= complete))
            updated.append(int(item.get("updated") or 0))
            web_rel = ep.get("generated_web_video") or ep.get("web_video")
            if web_rel:
                web_path = safe_join(lib, web_rel)
                if web_path and web_path.exists():
                    episode_progress = progress.get(ep.get("video", ""), {})
                    duration = float(episode_progress.get("duration") or 0)
                    ratio = float(episode_progress.get("time") or 0) / duration if duration else 0
                    last_used = int(episode_progress.get("updated") or 0)
                    usage = "completed" if ratio >= complete else "in_progress" if last_used else "unstarted"
                    candidates.append({
                        "id": f"web:{web_rel}", "kind": "web_copy", "title": series.get("title"),
                        "label": f"Generated browser copy: episode {ep.get('episode', '?')} ({usage.replace('_', ' ')})",
                        "bytes": web_path.stat().st_size, "path": web_rel,
                        "usage": usage, "last_used": last_used,
                    })
        last_watched = max(updated or [0])
        if all(watched) and last_watched and last_watched <= cold_before:
            series_path = (lib / str(series.get("title", ""))).resolve()
            try:
                series_path.relative_to(lib)
            except ValueError:
                continue
            if series_path.is_dir():
                candidates.append({
                    "id": f"series:{series.get('title')}", "kind": "series", "title": series.get("title"),
                    "label": f"Fully watched; inactive {max(0, (int(time.time()) - last_watched) // 86400)} days",
                    "bytes": _dir_size(series_path) or 0, "path": series.get("title"),
                })
    usage_rank = {"completed": 0, "unstarted": 1, "in_progress": 2}
    candidates.sort(key=lambda item: (
        item["kind"] != "web_copy", usage_rank.get(item.get("usage"), 0),
        item.get("last_used", 0), -item["bytes"],
    ))
    disk = shutil.disk_usage(lib)
    high_water = max(50, min(99, int(policy.get("high_water_percent", 80)))) / 100
    target = max(20, min(95, int(policy.get("target_percent", 70)))) / 100
    needed = max(0, int(disk.used - disk.total * target)) if disk.used / disk.total >= high_water else 0
    recommended_bytes = 0
    for item in candidates:
        item["recommended"] = bool(needed and recommended_bytes < needed)
        if item["recommended"]:
            recommended_bytes += item["bytes"]
    return {
        "disk": {"total": disk.total, "used": disk.used, "free": disk.free},
        "policy": policy,
        "archive_ready": bool(str(policy.get("archive_dir") or "").strip()),
        "candidates": candidates,
        "reclaimable_bytes": sum(item["bytes"] for item in candidates),
        "recommended_bytes": recommended_bytes,
        "cleanup_recommended": bool(needed),
    }


def queue_media_conversion(cfg, video_rel):
    lib = Path(cfg["library_dir"]).resolve()
    source = safe_join(lib, video_rel)
    if source is None or not source.is_file() or source.suffix.lower() not in (".mkv", ".mp4", ".m4v"):
        raise ValueError("Episode source was not found.")
    if source.name.endswith((".web.mp4", ".part.mp4")):
        raise ValueError("Generated media cannot be queued as a source.")
    path = lib / ".animepi_media_queue.json"
    with Path("/tmp/animepi-media-queue.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        queue = load_json(path, [])
        queue = [item for item in queue if isinstance(item, dict) and item.get("video") != video_rel]
        queue.insert(0, {"video": video_rel, "created": int(time.time())})
        save_json(path, queue[:100])
    return queue[0]


def apply_storage_actions(cfg, app_state, pid, selected):
    plan = storage_plan(cfg, app_state, pid)
    available = {item["id"]: item for item in plan["candidates"]}
    lib = Path(cfg["library_dir"]).resolve()
    archive_value = str(plan["policy"].get("archive_dir") or "").strip()
    archive = Path(archive_value).expanduser().resolve() if archive_value else None
    completed = []
    for item_id in selected[:500]:
        item = available.get(str(item_id))
        if not item:
            continue
        source = safe_join(lib, item["path"])
        if not source or not source.exists():
            continue
        if item["kind"] == "web_copy":
            if not source.name.endswith(".web.mp4"):
                continue
            source.unlink()
            completed.append({"id": item_id, "action": "deleted_generated_copy"})
        elif item["kind"] == "series":
            if not archive:
                raise ValueError("Configure an archive destination before offloading series.")
            try:
                archive.relative_to(lib)
                raise ValueError("Archive destination must be outside the active library.")
            except ValueError as exc:
                if str(exc).startswith("Archive destination"):
                    raise
            archive.mkdir(parents=True, exist_ok=True)
            destination = archive / source.name
            if destination.exists():
                raise ValueError(f"Archive already contains {source.name}.")
            shutil.move(str(source), str(destination))
            completed.append({"id": item_id, "action": "moved_to_archive", "destination": str(destination)})
    with STATE_LOCK:
        MANIFEST_CACHE.update({"path": None, "mtime_ns": None, "value": None})
    return completed


def strip_html(text):
    return re.sub(r"<[^>]+>", "", text or "").strip()


def media_to_metadata(title, media):
    cover = media.get("coverImage") or {}
    titles = media.get("title") or {}
    return {
        "id": media.get("id"),
        "title": titles.get("english") or titles.get("romaji") or title,
        "romaji": titles.get("romaji"),
        "native": titles.get("native"),
        "coverImage": cover.get("extraLarge") or cover.get("large"),
        "color": cover.get("color"),
        "bannerImage": media.get("bannerImage"),
        "description": strip_html(media.get("description")),
        "averageScore": media.get("averageScore"),
        "seasonYear": media.get("seasonYear"),
        "episodes": media.get("episodes"),
        "duration": media.get("duration"),
        "genres": media.get("genres") or [],
        "startDate": media.get("startDate"),
        "updated": int(time.time()),
    }


def anilist_lookup(title, anilist_id=None):
    fields = """
        id
        title { romaji english native }
        coverImage { extraLarge large color }
        bannerImage
        description(asHtml: false)
        averageScore
        seasonYear
        episodes
        duration
        genres
        startDate { year month day }
    """
    query = f"""query ($id: Int, $search: String) {{
      Media(id: $id, search: $search, type: ANIME) {{
        {fields}
      }}
    }}"""
    variables = {"id": anilist_id, "search": None if anilist_id else title}
    try:
        r = requests.post(ANILIST_API, json={"query": query, "variables": variables}, timeout=30)
        r.raise_for_status()
        media = r.json().get("data", {}).get("Media")
        if media:
            return media_to_metadata(title, media)
    except Exception:
        if anilist_id:
            raise
    page_query = f"""query ($search: String) {{
      Page(page: 1, perPage: 1) {{
        media(search: $search, type: ANIME) {{
          {fields}
        }}
      }}
    }}"""
    r = requests.post(ANILIST_API, json={"query": page_query, "variables": {"search": title}}, timeout=30)
    r.raise_for_status()
    media = (r.json().get("data", {}).get("Page", {}).get("media") or [{}])[0]
    if not media:
        raise RuntimeError(f"No AniList result for {title}")
    return media_to_metadata(title, media)


def anilist_search(query, limit=8):
    query = str(query or "").strip()[:100]
    if len(query) < 2:
        raise ValueError("Enter at least 2 characters to search.")
    limit = min(12, max(1, int(limit or 8)))
    graph = """query ($search: String!, $perPage: Int!) {
      Page(page: 1, perPage: $perPage) {
        media(search: $search, type: ANIME, sort: [SEARCH_MATCH, POPULARITY_DESC]) {
          id
          title { romaji english native }
          coverImage { medium color }
          averageScore
          seasonYear
          episodes
          format
          status
        }
      }
    }"""
    response = requests.post(
        ANILIST_API,
        json={"query": graph, "variables": {"search": query, "perPage": limit}},
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("errors"):
        raise RuntimeError(payload["errors"][0].get("message", "AniList search failed."))
    results = []
    for media in payload.get("data", {}).get("Page", {}).get("media", []) or []:
        titles = media.get("title") or {}
        results.append({
            "id": media.get("id"),
            "title": titles.get("english") or titles.get("romaji") or titles.get("native"),
            "romaji": titles.get("romaji"),
            "english": titles.get("english"),
            "native": titles.get("native"),
            "cover": (media.get("coverImage") or {}).get("medium"),
            "color": (media.get("coverImage") or {}).get("color"),
            "score": media.get("averageScore"),
            "year": media.get("seasonYear"),
            "episodes": media.get("episodes"),
            "format": media.get("format"),
            "status": media.get("status"),
        })
    return results


def refresh_artwork(cfg, app_state, only_missing=False):
    manifest = enriched_manifest(cfg)
    by_title = {s.get("title"): s for s in cfg.get("series", [])}
    metadata_updates = {}
    count = 0
    for series in manifest.get("series", []):
        title = series["title"]
        if only_missing:
            have = app_state.get("metadata", {}).get(title)
            if have and have.get("coverImage") and not have.get("error"):
                continue
        tracked = by_title.get(title) or next(
            (
                s for s in cfg.get("series", [])
                if s.get("title", "").lower() == title.lower()
                or title.lower() in s.get("title", "").lower()
            ),
            {},
        )
        identity_id = None
        identity_path = Path(cfg["library_dir"]) / title / ".animepi_identity.json"
        try:
            identities = load_json(identity_path, {}).get("entries") or []
            local_seasons = {season.get("season") for season in series.get("seasons", [])}
            matching = [item for item in identities if item.get("target_season") in local_seasons]
            if matching:
                identity_id = sorted(
                    matching, key=lambda item: (item.get("target_season", 999), item.get("entry_id", 999999))
                )[0].get("anilist_id")
        except Exception:
            identity_id = None
        if not identity_id:
            target_norm = re.sub(r"[^a-z0-9]+", " ", title.casefold().replace("×", "x")).strip()
            inherited = []
            for sibling_identity in Path(cfg["library_dir"]).glob("*/.animepi_identity.json"):
                sibling_title = sibling_identity.parent.name
                sibling_norm = re.sub(
                    r"[^a-z0-9]+", " ", sibling_title.casefold().replace("×", "x")
                ).strip()
                if sibling_norm and target_norm.startswith(sibling_norm):
                    entries = load_json(sibling_identity, {}).get("entries") or []
                    ids = [item.get("anilist_id") for item in entries if item.get("anilist_id")]
                    if ids:
                        inherited.append((len(sibling_norm), ids[0]))
            if inherited:
                identity_id = max(inherited)[1]
        try:
            metadata_updates[title] = anilist_lookup(
                title, identity_id or tracked.get("anilist_id")
            )
            count += 1
        except Exception as exc:
            metadata_updates[title] = {**app_state.get("metadata", {}).get(title, {}), "error": str(exc)}
    with STATE_LOCK:
        latest = load_state(cfg)
        latest.setdefault("metadata", {}).update(metadata_updates)
        save_state(cfg, latest)
    return count


class AnimePiHandler(BaseHTTPRequestHandler):
    server_version = "AnimePiWeb/3.0"

    @property
    def cfg(self):
        return load_config(self.server.config_path)

    @property
    def library_dir(self):
        return Path(self.cfg["library_dir"]).resolve()

    def log_message(self, fmt, *args):
        print("%s - - [%s] %s" % (self.address_string(), self.log_date_time_string(), fmt % args), flush=True)

    def session_token(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            return cookie[SESSION_COOKIE].value if SESSION_COOKIE in cookie else ""
        except Exception:
            return ""

    def authenticated_account(self, app_state=None):
        app_state = app_state or load_state(self.cfg)
        token = self.session_token()
        session = app_state.get("auth_sessions", {}).get(session_hash(token)) if token else None
        if not session or int(session.get("expires", 0)) <= int(time.time()):
            return None
        return app_state.get("accounts", {}).get(session.get("user_id"))

    def require_auth(self):
        account = self.authenticated_account()
        if account:
            return True
        self.send_json({"error": "Authentication required.", "auth_required": True}, status=401)
        return False

    def require_admin(self):
        account = self.authenticated_account()
        if account and account.get("role") == "admin":
            return True
        self.send_json({"error": "Administrator access is required."}, status=403)
        return False

    def auth_attempts(self):
        now = int(time.time())
        key = self.client_address[0]
        attempts = [stamp for stamp in AUTH_FAILURES.get(key, []) if now - stamp < AUTH_ATTEMPT_WINDOW]
        AUTH_FAILURES[key] = attempts
        return key, attempts

    def reject_excessive_auth_attempts(self):
        _key, attempts = self.auth_attempts()
        if len(attempts) < AUTH_ATTEMPT_LIMIT:
            return False
        self.send_json({"error": "Too many authentication attempts. Try again later."}, status=429)
        return True

    def bearer_token(self):
        value = self.headers.get("Authorization", "")
        return value[7:].strip() if value.lower().startswith("bearer ") else ""

    def bridge_context(self):
        token = self.bearer_token()
        if not token:
            return None
        app_state = load_state(self.cfg)
        for pid, prof in app_state.get("profiles", {}).items():
            device = learning.authenticate_device(prof, token)
            if device:
                return app_state, pid, prof, device
        return None

    def require_bridge(self):
        context = self.bridge_context()
        if context:
            return context
        self.send_json({"error": "Invalid or revoked AnimePi bridge token."}, status=401)
        return None

    def profile_id(self, app_state=None):
        account = self.authenticated_account(app_state)
        if not account:
            raise PermissionError("Authentication required.")
        return account["profile_id"]

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/anki-bridge/outbox":
                self.bridge_outbox(parsed)
            elif path in ("/", "/index.html") or is_app_route(path):
                self.send_static(APP_DIR / "index.html")
            elif path.startswith("/static/"):
                self.send_static(APP_DIR / path[len("/static/"):])
            elif path == "/api/auth/status":
                self.auth_status()
            elif path.startswith(("/api/", "/media/", "/stream/", "/hls/")) and not self.require_auth():
                return
            elif path.startswith("/api/profile/avatar/"):
                self.send_avatar(path[len("/api/profile/avatar/"):])
            elif path.startswith("/api/watch/rooms/"):
                self.watch_room_get(path)
            elif path == "/api/manifest":
                self.send_manifest()
            elif path == "/api/media/status":
                qs = parse_qs(parsed.query)
                self.send_json(resolve_browser_media(self.cfg, qs.get("video", [""])[0]))
            elif path == "/api/media/direct":
                qs = parse_qs(parsed.query)
                self.send_json(direct_stream_status(self.cfg, qs.get("video", [""])[0]))
            elif path.startswith("/api/media/renditions/"):
                rendition_id = path.rsplit("/", 1)[-1]
                db, _documents = repositories(self.cfg)
                result = MediaRepository(
                    db, self.cfg["library_dir"], self.cfg.get("media", {}).get("rendition_cache_dir")
                ).get(rendition_id)
                self.send_json(result or {"error": "Rendition not found."}, status=200 if result else 404)
            elif path.startswith("/api/jobs/"):
                job_id = path.rsplit("/", 1)[-1]
                db, _documents = repositories(self.cfg)
                result = JobRepository(db).get(job_id)
                self.send_json(result or {"error": "Job not found."}, status=200 if result else 404)
            elif path == "/api/state":
                app_state = load_state(self.cfg)
                self.send_json(public_state(app_state, self.profile_id(app_state)))
            elif path == "/api/onboarding":
                app_state = load_state(self.cfg)
                prof = profile_for(app_state, self.profile_id(app_state))
                self.send_json({"onboarding": ensure_onboarding_profile(prof), "steps": list(ONBOARDING_STEPS)})
            elif path == "/api/system":
                self.send_json(system_telemetry(self.cfg))
            elif path == "/api/learning/summary":
                app_state = load_state(self.cfg)
                prof = profile_for(app_state, self.profile_id(app_state))
                version = parse_qs(parsed.query).get("version", ["3"])[0]
                self.send_json(self.learning_summary_v2(prof) if version == "2" else self.learning_summary(prof))
            elif path == "/api/anki-bridge/status":
                app_state = load_state(self.cfg)
                prof = profile_for(app_state, self.profile_id(app_state))
                self.send_json(self.bridge_status(prof))
            elif path == "/api/anki-bridge/export":
                app_state = load_state(self.cfg)
                prof = profile_for(app_state, self.profile_id(app_state))
                self.send_json({"reviews": list(prof.get("anki_reviews", {}).values()), "metrics": learning.srs_metrics(prof)})
            elif path == "/api/config":
                self.send_json(public_config(self.cfg))
            elif path == "/api/anilist/search":
                if not self.require_admin():
                    return
                qs = parse_qs(parsed.query)
                self.send_json({"results": anilist_search(qs.get("q", [""])[0])})
            elif path == "/api/sources":
                if not self.require_admin():
                    return
                acquisition = load_acquisition_state(self.cfg)
                self.send_json({
                    "series": self.cfg.get("series", []),
                    "candidate_scan": acquisition.get("candidate_scan", {}),
                })
            elif path == "/api/torrents":
                if not self.require_admin():
                    return
                self.send_json({"torrents": transmission_torrents()})
            elif path == "/api/candidates":
                if not self.require_admin():
                    return
                self.send_json(load_acquisition_state(self.cfg))
            elif path == "/api/library/health":
                if not self.require_admin():
                    return
                self.send_json(library_health(self.cfg))
            elif path == "/api/jp/lookup":
                qs = parse_qs(parsed.query)
                self.jp_lookup(qs.get("q", [""])[0], qs.get("sources", [""])[0])
            elif path == "/api/dictionaries":
                self.list_dictionaries()
            elif path == "/api/storage/plan":
                if not self.require_admin():
                    return
                app_state = load_state(self.cfg)
                self.send_json(storage_plan(self.cfg, app_state, self.profile_id(app_state)))
            elif path == "/api/subtitle":
                qs = parse_qs(parsed.query)
                if qs.get("video"):
                    self.send_synced_subtitle(
                        qs.get("video", [""])[0], qs.get("path", [""])[0],
                        qs.get("language", [""])[0], int(qs.get("offset_ms", ["0"])[0] or 0),
                    )
                else:
                    self.send_shifted_subtitle(qs.get("path", [""])[0], int(qs.get("offset_ms", ["0"])[0] or 0))
            elif path == "/api/subtitle-sync/status":
                qs = parse_qs(parsed.query)
                db, _documents = repositories(self.cfg)
                syncs = SubtitleRepository(db)
                video = qs.get("video", [""])[0]
                if video:
                    media = MediaRepository(
                        db, self.cfg["library_dir"], self.cfg.get("media", {}).get("rendition_cache_dir")
                    )
                    result = syncs.episode_status(media.register_source(video)["id"])
                    app_state = load_state(self.cfg)
                    profile_id = self.profile_id(app_state)
                    for track in result["tracks"]:
                        track["adjustment"] = syncs.adjustment(profile_id, result["source_id"], track["id"])
                        track["transformed_timing_active"] = track.get("sync_status") == "ready"
                else:
                    result = syncs.sync(qs.get("sync_id", [""])[0])
                self.send_json(result or {"error": "Subtitle synchronization not found."}, status=200 if result else 404)
            elif path.startswith("/media/"):
                self.send_media(path[len("/media/"):])
            elif path.startswith("/stream/"):
                self.send_stream(path[len("/stream/"):])
            elif path.startswith("/hls/"):
                self.send_hls(path[len("/hls/"):])
            else:
                self.send_error(404, "Not found")
        except (BrokenPipeError, ConnectionResetError):
            return
        except KeyError as exc:
            self.send_json({"error": str(exc.args[0] if exc.args else exc)}, status=404)
        except PermissionError as exc:
            self.send_json({"error": str(exc)}, status=403)
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_json({"error": str(exc)}, status=400)
        except Exception as exc:
            self.send_json({"error": str(exc)}, status=500)

    def do_HEAD(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html") or is_app_route(path):
            self.send_static(APP_DIR / "index.html", send_body=False)
        elif path.startswith("/static/"):
            self.send_static(APP_DIR / path[len("/static/"):], send_body=False)
        elif path.startswith("/media/"):
            if not self.require_auth():
                return
            admin_paths = {
                "/api/accounts", "/api/dictionaries/import", "/api/dictionaries/delete",
                "/api/storage/apply", "/api/sources", "/api/sources/reorder",
                "/api/sources/update", "/api/sources/remove", "/api/on-demand/preview",
                "/api/on-demand/queue", "/api/discover", "/api/candidates/approve",
                "/api/tasks/poll", "/api/tasks/poll-preview", "/api/tasks/watch",
                "/api/tasks/extract-subs", "/api/tasks/jimaku", "/api/tasks/artwork",
                "/api/tasks/postprocess", "/api/tasks/web-media", "/api/tasks/full-automation",
                "/api/tasks/remove-done",
            }
            if path in admin_paths and not self.require_admin():
                return
            self.send_media(path[len("/media/"):], send_body=False)
        elif path.startswith("/stream/"):
            if not self.require_auth():
                return
            self.send_stream(path[len("/stream/"):], send_body=False)
        elif path.startswith("/hls/"):
            if not self.require_auth():
                return
            self.send_hls(path[len("/hls/"):], send_body=False)
        else:
            self.send_error(404, "Not found")

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/auth/register":
                self.register_account()
                return
            elif path == "/api/auth/login":
                self.login_account()
                return
            elif path == "/api/auth/logout":
                self.logout_account()
                return
            elif path == "/api/anki-bridge/pair":
                self.bridge_pair()
                return
            elif path in ("/api/anki-bridge/reviews", "/api/anki-bridge/snapshot", "/api/anki-bridge/heartbeat", "/api/anki-bridge/capabilities", "/api/anki-bridge/unpair") or (path.startswith("/api/anki-bridge/outbox/") and path.endswith("/result")):
                self.bridge_device_post(path)
                return
            if not self.require_auth():
                return
            admin_paths = {
                "/api/accounts", "/api/dictionaries/import", "/api/dictionaries/delete",
                "/api/storage/apply", "/api/sources", "/api/sources/reorder",
                "/api/sources/update", "/api/sources/remove", "/api/on-demand/preview",
                "/api/on-demand/queue", "/api/discover", "/api/candidates/approve",
                "/api/tasks/poll", "/api/tasks/poll-preview", "/api/tasks/watch",
                "/api/tasks/extract-subs", "/api/tasks/jimaku", "/api/tasks/artwork",
                "/api/tasks/postprocess", "/api/tasks/web-media", "/api/tasks/full-automation",
                "/api/tasks/remove-done",
            }
            if path in admin_paths and not self.require_admin():
                return
            if path == "/api/settings":
                self.update_settings()
            elif path.startswith("/api/onboarding/"):
                self.update_onboarding(path.rsplit("/", 1)[-1])
            elif path == "/api/media/direct":
                body = self.read_json_body()
                self.send_json(request_direct_stream(self.cfg, body.get("video", "")), status=202)
            elif path == "/api/media/renditions":
                body = self.read_json_body()
                db, _documents = repositories(self.cfg)
                media = MediaRepository(
                    db, self.cfg["library_dir"], self.cfg.get("media", {}).get("rendition_cache_dir")
                )
                rendition = media.request(
                    str(body.get("video") or ""), profile=body.get("profile"),
                    allow_hevc=bool(body.get("allow_hevc")),
                )
                if rendition.get("ready"):
                    self.send_json(rendition)
                else:
                    job = JobRepository(db).enqueue(
                        "media-rendition", {"rendition_id": rendition["id"]}, priority=100,
                        dedupe_key=rendition["id"],
                    )
                    self.send_json({**rendition, "job_id": job["id"]}, status=202)
            elif path == "/api/profile/avatar":
                self.update_avatar()
            elif path == "/api/watch/rooms" or path == "/api/watch/rooms/join" or path.startswith("/api/watch/rooms/"):
                self.watch_room_post(path)
            elif path == "/api/accounts":
                self.register_account(require_existing=True)
            elif path == "/api/dictionaries/import":
                self.import_dictionary()
            elif path == "/api/dictionaries/toggle":
                self.toggle_dictionary()
            elif path == "/api/dictionaries/delete":
                self.delete_dictionary()
            elif path == "/api/storage/apply":
                self.apply_storage()
            elif path == "/api/progress":
                self.save_progress()
            elif path == "/api/subtitle-offset":
                self.save_subtitle_offset()
            elif path == "/api/subtitle-sync/jobs":
                self.queue_subtitle_sync()
            elif path == "/api/subtitle-sync/adjustment":
                self.save_subtitle_adjustment()
            elif path == "/api/subtitle-sync/anchor":
                self.save_subtitle_anchor()
            elif path == "/api/subtitle-sync/reset":
                self.mutate_subtitle_adjustment("reset")
            elif path == "/api/subtitle-sync/undo":
                self.mutate_subtitle_adjustment("undo")
            elif path == "/api/subtitle-sync/recompute":
                self.recompute_subtitle_sync()
            elif path == "/api/cards":
                self.save_card()
            elif path == "/api/known-words":
                self.save_known_word()
            elif path == "/api/word-events":
                self.save_word_events()
            elif path == "/api/word-status":
                self.save_word_status()
            elif path == "/api/learning/episode-plan":
                self.create_episode_plan()
            elif path == "/api/learning/events":
                self.save_learning_events()
            elif path == "/api/learning/episode-summary":
                self.save_episode_summary()
            elif path == "/api/learning/anki-queue":
                self.queue_anki_note()
            elif path == "/api/learning/media":
                self.create_learning_media()
            elif path == "/api/anki-bridge/pairing-code":
                self.bridge_pairing_code()
            elif path == "/api/anki-bridge/revoke":
                self.bridge_revoke()
            elif path == "/api/anki-bridge/delete-telemetry":
                self.bridge_delete_telemetry()
            elif path == "/api/immersion":
                self.save_immersion()
            elif path == "/api/sources":
                self.add_source()
            elif path == "/api/sources/reorder":
                self.reorder_source()
            elif path == "/api/sources/update":
                self.update_source()
            elif path == "/api/sources/remove":
                self.remove_source()
            elif path == "/api/on-demand/preview":
                self.preview_on_demand()
            elif path == "/api/on-demand/queue":
                self.queue_on_demand()
            elif path == "/api/discover":
                self.save_discover()
            elif path == "/api/tasks/poll":
                self.queue_task("poll")
            elif path == "/api/tasks/poll-preview":
                self.queue_task("poll-preview")
            elif path == "/api/candidates/approve":
                self.approve_candidate()
            elif path == "/api/tasks/watch":
                self.queue_task("watch")
            elif path == "/api/tasks/extract-subs":
                self.queue_task("extract-subs")
            elif path == "/api/tasks/jimaku":
                self.queue_task("jimaku")
            elif path == "/api/tasks/artwork":
                self.queue_task("artwork")
            elif path == "/api/tasks/postprocess":
                self.queue_task("postprocess")
            elif path == "/api/tasks/web-media":
                body = self.read_json_body()
                self.queue_library_renditions(max(1, min(20, int(body.get("limit", 5)))))
            elif path == "/api/tasks/web-copy":
                self.web_copy_one()
            elif path == "/api/jp/tokenize":
                self.jp_tokenize()
            elif path == "/api/tasks/full-automation":
                self.queue_task("full-automation")
            elif path == "/api/tasks/remove-done":
                self.queue_task("remove-done")
            else:
                self.send_error(404, "Not found")
        except ConnectionAbortedError:
            return
        except KeyError as exc:
            self.send_json({"error": str(exc.args[0] if exc.args else exc)}, status=404)
        except PermissionError as exc:
            self.send_json({"error": str(exc)}, status=403)
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            self.send_json({"error": str(exc)}, status=400)
        except Exception as exc:
            self.send_json({"error": str(exc)}, status=500)

    def read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError as exc:
            raise ValueError("Invalid Content-Length.") from exc
        if length < 0 or length > MAX_JSON_BODY:
            self.send_json({"error": "Request body is too large."}, status=413)
            raise ConnectionAbortedError("request body rejected")
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def auth_status(self):
        app_state = load_state(self.cfg)
        account = self.authenticated_account(app_state)
        self.send_json({
            "authenticated": bool(account),
            "setup_required": not bool(app_state.get("accounts")),
            "registration_open": bool(app_state.get("settings", {}).get("open_registration", False)),
            "user": public_user(account),
        })

    def send_avatar(self, profile_id):
        app_state = load_state(self.cfg)
        profile_id = unquote(profile_id)
        if profile_id not in app_state.get("profiles", {}):
            self.send_error(404, "Avatar not found")
            return
        path, mime = social.find_avatar(self.cfg, profile_id)
        if not path:
            self.send_error(404, "Avatar not found")
            return
        self.send_cached_bytes(
            path.read_bytes(), mime, file_etag(path), "private, max-age=86400, immutable"
        )

    def update_avatar(self):
        body = self.read_json_body()
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            account = self.authenticated_account(app_state)
            if not account:
                raise PermissionError("Authentication required.")
            if body.get("data_url"):
                social.save_avatar(cfg, account["profile_id"], body["data_url"])
                account["avatar_version"] = int(time.time() * 1000)
            else:
                social.delete_avatar(cfg, account["profile_id"])
                account["avatar_version"] = 0
            save_state(cfg, app_state)
            user = public_user(account)
        self.send_json({"ok": True, "user": user})

    def room_account(self):
        app_state = load_state(self.cfg)
        account = self.authenticated_account(app_state)
        if not account:
            raise PermissionError("Authentication required.")
        return account

    def watch_room_get(self, path):
        code = path[len("/api/watch/rooms/"):].split("/", 1)[0]
        self.send_json({"room": WATCH_ROOMS.get(code, self.room_account())})

    def watch_room_post(self, path):
        body = self.read_json_body()
        account = self.room_account()
        if path == "/api/watch/rooms":
            room = WATCH_ROOMS.create(account, body.get("media"), body.get("playback"))
            self.send_json({"room": room}, status=201)
            return
        if path == "/api/watch/rooms/join":
            room = WATCH_ROOMS.join(
                body.get("code"), account, body.get("ready", False), body.get("media_available", False)
            )
            self.send_json({"room": room})
            return
        remainder = path[len("/api/watch/rooms/"):]
        code, _, action = remainder.partition("/")
        if action == "state":
            room = WATCH_ROOMS.update(code, account, body.get("playback"), body.get("media"))
            self.send_json({"room": room})
        elif action == "heartbeat":
            room = WATCH_ROOMS.heartbeat(
                code, account, body.get("ready"), body.get("media_available")
            )
            self.send_json({"room": room})
        elif action == "chat":
            self.send_json({"room": WATCH_ROOMS.chat(code, account, body.get("text"))})
        elif action == "leave":
            self.send_json(WATCH_ROOMS.leave(code, account))
        else:
            self.send_error(404, "Watch room action not found")

    def register_account(self, require_existing=False):
        if self.reject_excessive_auth_attempts():
            return
        body = self.read_json_body()
        username = normalize_username(body.get("username"))
        display_name = str(body.get("display_name") or username).strip()[:60]
        password = str(body.get("password") or "")
        if len(username) < 3:
            raise ValueError("Username must be at least 3 characters using letters, numbers, _ or -.")
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            existing_account = self.authenticated_account(app_state)
            if require_existing and (not existing_account or existing_account.get("role") != "admin"):
                raise PermissionError("Administrator access is required.")
            if app_state.get("accounts") and not app_state.get("settings", {}).get("open_registration", False) and not existing_account:
                raise PermissionError("Account registration is closed.")
            if username in app_state["accounts"]:
                raise ValueError("That username is already in use.")
            first = not app_state["accounts"]
            pid = "default" if first else f"user-{username}-{uuid.uuid4().hex[:4]}"
            if not first:
                app_state["profiles"][pid] = new_profile(pid, display_name, "pending")
            else:
                app_state["profiles"][pid]["name"] = display_name
                app_state["profiles"][pid]["onboarding"] = default_onboarding("pending")
            account = {
                "id": username, "username": username, "display_name": display_name,
                "profile_id": pid, "created": int(time.time()),
                "password": password_record(password), "role": "admin" if first else "learner",
            }
            app_state["accounts"][username] = account
            token = ""
            if not require_existing:
                token = uuid.uuid4().hex + uuid.uuid4().hex
                app_state["auth_sessions"][session_hash(token)] = {
                    "user_id": username, "created": int(time.time()),
                    "expires": int(time.time()) + SESSION_TTL,
                }
            save_state(cfg, app_state)
        headers = {"Set-Cookie": self.session_cookie(token)} if token else None
        self.send_json({"ok": True, "user": {"id": username, "username": username, "display_name": display_name}}, headers=headers)

    def login_account(self):
        if self.reject_excessive_auth_attempts():
            return
        body = self.read_json_body()
        username = normalize_username(body.get("username"))
        password = str(body.get("password") or "")
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            account = app_state.get("accounts", {}).get(username)
            if not account or not verify_password(password, account.get("password", {})):
                key, attempts = self.auth_attempts()
                attempts.append(int(time.time()))
                AUTH_FAILURES[key] = attempts
                self.send_json({"error": "Invalid username or password."}, status=401)
                return
            AUTH_FAILURES.pop(self.client_address[0], None)
            token = uuid.uuid4().hex + uuid.uuid4().hex
            app_state["auth_sessions"][session_hash(token)] = {
                "user_id": username, "created": int(time.time()),
                "expires": int(time.time()) + SESSION_TTL,
            }
            save_state(cfg, app_state)
        self.send_json(
            {"ok": True, "user": {"id": username, "username": username, "display_name": account.get("display_name"), "role": account.get("role", "learner")}},
            headers={"Set-Cookie": self.session_cookie(token)},
        )

    def logout_account(self):
        cfg = self.cfg
        token = self.session_token()
        with STATE_LOCK:
            app_state = load_state(cfg)
            if token:
                app_state.get("auth_sessions", {}).pop(session_hash(token), None)
            save_state(cfg, app_state)
        self.send_json({"ok": True}, headers={"Set-Cookie": self.session_cookie("", max_age=0)})

    def session_cookie(self, token, max_age=SESSION_TTL):
        secure = self.headers.get("X-Forwarded-Proto", "").lower() == "https"
        return f"{SESSION_COOKIE}={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax" + ("; Secure" if secure else "")

    def update_onboarding(self, action):
        if action not in ("start", "progress", "complete", "dismiss"):
            raise ValueError("Unknown onboarding operation.")
        body = self.read_json_body()
        now = int(time.time())
        with STATE_LOCK:
            app_state = load_state(self.cfg)
            prof = profile_for(app_state, self.profile_id(app_state))
            record = ensure_onboarding_profile(prof)
            if action == "start":
                restart = bool(body.get("restart"))
                if restart or record.get("status") != "in_progress":
                    record = default_onboarding("in_progress")
                    record["started_at"] = now
                    prof["onboarding"] = record
                record["status"] = "in_progress"
                record["updated_at"] = now
            elif action == "progress":
                step = str(body.get("step") or "")
                current_step = str(body.get("current_step") or step or record.get("current_step"))
                if step and step not in ONBOARDING_STEPS:
                    raise ValueError("Unknown onboarding step.")
                if current_step not in ONBOARDING_STEPS:
                    raise ValueError("Unknown current onboarding step.")
                completed = set(record.get("completed_steps", []))
                skipped = set(record.get("skipped_steps", []))
                if step and body.get("completed"):
                    completed.add(step)
                    skipped.discard(step)
                if step and body.get("skipped"):
                    skipped.add(step)
                    completed.discard(step)
                record["completed_steps"] = [item for item in ONBOARDING_STEPS if item in completed]
                record["skipped_steps"] = [item for item in ONBOARDING_STEPS if item in skipped]
                record["current_step"] = current_step
                record["status"] = "in_progress"
                record["started_at"] = record.get("started_at") or now
                record["updated_at"] = now
            elif action == "complete":
                completed = set(record.get("completed_steps", []))
                completed.add("ready")
                record["completed_steps"] = [item for item in ONBOARDING_STEPS if item in completed]
                record["current_step"] = "ready"
                record["status"] = "completed"
                record["started_at"] = record.get("started_at") or now
                record["updated_at"] = now
                record["completed_at"] = now
            else:
                record["status"] = "dismissed"
                record["updated_at"] = now
            save_state(self.cfg, app_state)
        self.send_json({"ok": True, "onboarding": record, "steps": list(ONBOARDING_STEPS)})

    def update_settings(self):
        body = self.read_json_body()
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            account = self.authenticated_account(app_state)
            is_admin = bool(account and account.get("role") == "admin")
            settings = app_state.setdefault("settings", {})
            prof = profile_for(app_state, self.profile_id(app_state))
            prof_settings = prof.setdefault("settings", {})
            personal_keys = {
                "subtitle_mode", "default_subtitle", "subtitle_scale", "global_subtitle_offset_ms",
                "show_transcript", "pause_on_cue", "remember_progress", "auto_next",
                "prefer_external_player", "daily_goal_minutes", "furigana", "pitch_color",
                "word_lookup", "dict_css", "anki", "show_library_extras", "hidden_series",
                "dictionary_sources", "dictionary_links", "learning_flags", "learning_mode",
            }
            for key, value in body.items():
                if not is_admin and key not in personal_keys:
                    raise PermissionError(f"Administrator access is required to change {key}.")
                if key == "learning_flags" and isinstance(value, dict):
                    flags = prof.setdefault("learning_flags", {})
                    for flag in ("interventions", "anki_telemetry", "anki_outbox", "aci_shadow"):
                        if flag in value:
                            flags[flag] = bool(value[flag])
                    continue
                if key == "jimaku_token":
                    if value:
                        cfg["jimaku_token"] = value
                    continue
                if key in ("poll_interval", "watch_interval"):
                    cfg[key] = int(value)
                    continue
                if key == "media" and isinstance(value, dict):
                    media = cfg.setdefault("media", {})
                    media.update({
                        "replace_original": True,
                        "max_height": max(480, min(1080, int(value.get("max_height", media.get("max_height", 720))))),
                        "crf": max(20, min(30, int(value.get("crf", media.get("crf", 24))))),
                        "max_episode_minutes": max(20, min(180, int(value.get("max_episode_minutes", media.get("max_episode_minutes", 50))))),
                        "cpu_cores": str(media.get("cpu_cores", "0,1")),
                    })
                    continue
                target = prof_settings if key in personal_keys else settings
                if isinstance(value, dict) and isinstance(target.get(key), dict):
                    target[key].update(value)
                else:
                    target[key] = value
            save_config(self.server.config_path, cfg)
            save_state(cfg, app_state)
        self.send_json({"ok": True})

    def save_progress(self):
        body = self.read_json_body()
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            prof = profile_for(app_state, self.profile_id(app_state))
            video = body["video"]
            now = int(time.time())
            prof.setdefault("progress", {})[video] = {
                "title": body.get("title"),
                "season": body.get("season"),
                "episode": body.get("episode"),
                "time": float(body.get("time", 0)),
                "duration": float(body.get("duration", 0)),
                "updated": now,
            }
            delta = max(0, min(15, int(body.get("seconds_delta", 0))))
            prof["immersion_seconds"] = int(prof.get("immersion_seconds", 0) + delta)
            if delta:
                day = time.strftime("%Y-%m-%d", time.localtime(now))
                mode = re.sub(r"[^a-z0-9_-]", "", str(body.get("mode") or "unknown").lower())[:60] or "unknown"
                prof["immersion_days"][day] = int(prof["immersion_days"].get(day, 0)) + delta
                prof["immersion_modes"][mode] = int(prof["immersion_modes"].get(mode, 0)) + delta
            save_state(cfg, app_state)
        self.send_json({"ok": True})

    def save_subtitle_offset(self):
        body = self.read_json_body()
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            prof = profile_for(app_state, self.profile_id(app_state))
            prof.setdefault("subtitle_offsets", {})[body["video"]] = int(body.get("offset_ms", 0))
            save_state(cfg, app_state)
        self.send_json({"ok": True})

    def save_card(self):
        body = self.read_json_body()
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            prof = profile_for(app_state, self.profile_id(app_state))
            body["created"] = int(time.time())
            prof.setdefault("cards", []).append(body)
            save_state(cfg, app_state)
        self.send_json({"ok": True})

    def save_known_word(self):
        body = self.read_json_body()
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            prof = profile_for(app_state, self.profile_id(app_state))
            text = str(body.get("text") or "").strip()
            prof.setdefault("known_words", []).append({"text": text, "created": int(time.time())})
            if text:
                set_word_status(prof, text, status="known")
            save_state(cfg, app_state)
        self.send_json({"ok": True})

    def queue_subtitle_sync(self):
        body = self.read_json_body()
        video = str(body.get("video") or "")
        requested = body.get("tracks") if isinstance(body.get("tracks"), list) else [body]
        if not video or not requested:
            raise ValueError("video and at least one subtitle track are required")
        db, _documents = repositories(self.cfg)
        media = MediaRepository(db, self.cfg["library_dir"], self.cfg.get("media", {}).get("rendition_cache_dir"))
        source = media.register_source(video)
        syncs = SubtitleRepository(db)
        audio_fingerprint = hashlib.sha256(
            f"{source['fingerprint']}\0{source['probe'].get('audio_index')}\0"
            f"{source['probe'].get('audio_language')}\0{source['timeline_origin_ms']}".encode()
        ).hexdigest()
        results = []
        jobs = []
        for item in requested[:8]:
            subtitle = str(item.get("path") or "")
            language = str(item.get("language") or "").lower()[:12]
            if not subtitle:
                continue
            subtitle_path = media.resolve(subtitle)
            if subtitle_path.suffix.lower() not in SUB_EXTS:
                raise ValueError("Unsupported subtitle format")
            if not language:
                name = subtitle_path.name.lower()
                language = "ja" if ".ja." in name else "en" if ".en." in name else "und"
            track = syncs.register_track(source["id"], subtitle, language, subtitle_path)
            sync = syncs.enqueue_sync(source["id"], track["id"], audio_fingerprint)
            results.append(syncs.sync(sync["id"]))
            if sync["status"] not in ("ready", "review"):
                jobs.append(JobRepository(db).enqueue(
                    "subtitle-sync", {"sync_id": sync["id"]}, priority=50,
                    dedupe_key=sync["id"],
                ))
        if not results:
            raise ValueError("No valid subtitle tracks were supplied")
        self.send_json(
            {"ok": True, "sync": results[0], "syncs": results, "job": jobs[0] if jobs else None,
             "jobs": jobs, "status": syncs.episode_status(source["id"])},
            status=202 if jobs else 200,
        )

    def save_subtitle_adjustment(self):
        body = self.read_json_body()
        video = str(body.get("video") or "")
        if not video:
            raise ValueError("video is required")
        db, _documents = repositories(self.cfg)
        media = MediaRepository(db, self.cfg["library_dir"], self.cfg.get("media", {}).get("rendition_cache_dir"))
        source = media.register_source(video)
        app_state = load_state(self.cfg)
        profile_id = self.profile_id(app_state)
        syncs = SubtitleRepository(db)
        track_id = str(body.get("track_id") or "")
        current = syncs.adjustment(profile_id, source["id"], track_id)
        if "nudge_ms" in body:
            delta = int(current.get("delta_ms") or 0) + int(body.get("nudge_ms") or 0)
        else:
            delta = int(body.get("delta_ms") or 0)
        result = syncs.save_adjustment(
            profile_id, source["id"], track_id,
            max(-120000, min(120000, delta)),
            list(body.get("anchors", current.get("anchors") or []))[:20],
        )
        self.send_json(self.subtitle_mutation_response(source, track_id, result))

    def subtitle_mutation_response(self, source, track_id, adjustment):
        syncs = SubtitleRepository(repositories(self.cfg)[0])
        result = syncs.result(source["id"], track_id) if track_id else None
        revision = int(adjustment.get("revision") or 0) + int((result or {}).get("revision") or 0)
        return {
            "ok": True, "adjustment": adjustment, "revision": revision,
            "subtitle_url_revision": f"{source['id']}-{track_id}-{revision}",
        }

    def _subtitle_mutation_context(self, body):
        video = str(body.get("video") or "")
        if not video:
            raise ValueError("video is required")
        db, _documents = repositories(self.cfg)
        media = MediaRepository(db, self.cfg["library_dir"], self.cfg.get("media", {}).get("rendition_cache_dir"))
        source = media.register_source(video)
        app_state = load_state(self.cfg)
        return db, source, self.profile_id(app_state), str(body.get("track_id") or "")

    def save_subtitle_anchor(self):
        body = self.read_json_body()
        db, source, profile_id, track_id = self._subtitle_mutation_context(body)
        if not track_id:
            raise ValueError("track_id is required")
        syncs = SubtitleRepository(db)
        current = syncs.adjustment(profile_id, source["id"], track_id)
        anchor = {
            "subtitle_ms": max(0, float(body.get("subtitle_ms") or 0)),
            "video_ms": max(0, float(body.get("video_ms") or 0)),
            "cue_id": str(body.get("cue_id") or "")[:100],
        }
        anchors = [item for item in current.get("anchors") or [] if item.get("cue_id") != anchor["cue_id"]]
        anchors.append(anchor)
        anchors = sorted(anchors, key=lambda item: item["subtitle_ms"])[-20:]
        result = syncs.save_adjustment(
            profile_id, source["id"], track_id, current.get("delta_ms", 0), anchors,
        )
        self.send_json(self.subtitle_mutation_response(source, track_id, result))

    def mutate_subtitle_adjustment(self, action):
        body = self.read_json_body()
        db, source, profile_id, track_id = self._subtitle_mutation_context(body)
        syncs = SubtitleRepository(db)
        if action == "undo":
            result = syncs.undo_adjustment(profile_id, source["id"], track_id)
        else:
            result = syncs.save_adjustment(profile_id, source["id"], track_id, 0, [])
        self.send_json(self.subtitle_mutation_response(source, track_id, result))

    def recompute_subtitle_sync(self):
        body = self.read_json_body()
        sync_id = str(body.get("sync_id") or "")
        if not sync_id:
            raise ValueError("sync_id is required")
        db, _documents = repositories(self.cfg)
        syncs = SubtitleRepository(db)
        sync = syncs.recompute(sync_id)
        if not sync:
            raise KeyError("Subtitle synchronization not found")
        job = JobRepository(db).enqueue(
            "subtitle-sync", {"sync_id": sync_id}, priority=55, dedupe_key=sync_id,
        )
        self.send_json({"ok": True, "sync": sync, "job": job}, status=202)

    def save_word_events(self):
        body = self.read_json_body()
        events = body.get("events") if isinstance(body.get("events"), list) else []
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            prof = profile_for(app_state, self.profile_id(app_state))
            merge_word_events(prof, events)
            learning.append_events(cfg, self.profile_id(app_state), events)
            prof["learning_events"] = int(prof.get("learning_events", 0)) + min(len(events), 500)
            save_state(cfg, app_state)
        self.send_json({"ok": True, "merged": min(len(events), 500)})

    def save_word_status(self):
        body = self.read_json_body()
        lemma = str(body.get("lemma") or "").strip()
        if not lemma:
            raise ValueError("lemma is required")
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            prof = profile_for(app_state, self.profile_id(app_state))
            item = set_word_status(
                prof,
                lemma,
                body.get("reading") or "",
                body.get("pos") or "",
                body.get("status") or "known",
            )
            save_state(cfg, app_state)
        self.send_json({"ok": True, "word": item})

    def save_immersion(self):
        body = self.read_json_body()
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            prof = profile_for(app_state, self.profile_id(app_state))
            delta = max(0, min(86400, int(body.get("seconds_delta", 0))))
            prof["immersion_seconds"] = int(prof.get("immersion_seconds", 0) + delta)
            day = time.strftime("%Y-%m-%d")
            prof["immersion_days"][day] = int(prof["immersion_days"].get(day, 0)) + delta
            prof["immersion_modes"]["manual"] = int(prof["immersion_modes"].get("manual", 0)) + delta
            save_state(cfg, app_state)
        self.send_json({"ok": True})

    def learning_summary_v2(self, prof):
        stages = {name: 0 for name in learning.WORD_STATES + learning.MANUAL_STATES}
        for item in prof.get("word_stats", {}).values():
            stage = item.get("status", "encountered")
            stages[stage] = stages.get(stage, 0) + 1
        evidence = {
            "possible_encounters": sum(int(item.get("possible_encounters", 0)) for item in prof.get("word_stats", {}).values()),
            "notices": sum(int(item.get("noticed", 0)) for item in prof.get("word_stats", {}).values()),
            "grounding_events": sum(int(item.get("grounding_events", 0)) for item in prof.get("word_stats", {}).values()),
            "retrievals": sum(int(item.get("retrievals", 0)) for item in prof.get("word_stats", {}).values()),
            "maintenance_successes": sum(int(item.get("maintenance_successes", 0)) for item in prof.get("word_stats", {}).values()),
        }
        srs = learning.srs_metrics(prof)
        limit = learning.adaptive_card_limit(prof)
        outbox = prof.get("anki_outbox", [])
        devices = [item for item in prof.get("anki_devices", {}).values() if not item.get("revoked")]
        return {
            "version": 2, "stages": stages, "evidence": evidence, "srs": srs,
            "adaptive_card_limit": limit,
            "adaptive_decision": f"Up to {limit} contextual cards available today" if limit else "New cards paused",
            "outbox": {
                "pending": sum(item.get("status") in ("pending", "retry", "leased") for item in outbox),
                "created": sum(item.get("status") == "created" for item in outbox),
                "failed": sum(item.get("status") in ("failed", "blocked") for item in outbox),
            },
            "bridge": {"devices": len(devices), "last_seen": max([int(item.get("last_seen", 0)) for item in devices] or [0])},
            "causal": {}, "flags": prof.get("learning_flags", {}),
        }

    def learning_summary(self, prof):
        now = int(time.time())
        today_key = time.strftime("%Y-%m-%d", time.localtime(now))
        srs = learning.srs_metrics(prof)
        devices = [item for item in prof.get("anki_devices", {}).values() if not item.get("revoked")]
        outbox = prof.get("anki_outbox", [])
        outbox_counts = {
            state: sum(item.get("status") == state for item in outbox)
            for state in ("pending", "leased", "created", "blocked", "retry", "failed")
        }
        progress = sorted(
            ({"video": video, **item} for video, item in prof.get("progress", {}).items()),
            key=lambda item: int(item.get("updated", 0)), reverse=True,
        )
        vocabulary = []
        for item in sorted(
            prof.get("word_stats", {}).values(), key=lambda value: int(value.get("last_seen", 0)), reverse=True,
        )[:50]:
            status = item.get("status")
            if status == "ignored":
                category = "Ignored"
            elif status == "declared_known":
                category = "Known"
            elif int(item.get("retrievals", 0)) or int(item.get("maintenance_successes", 0)):
                category = "Reviewed"
            elif int(item.get("cards", 0)):
                category = "Mined"
            elif int(item.get("noticed", 0)):
                category = "Looked up"
            else:
                category = "Seen"
            context = (item.get("contexts") or [{}])[-1]
            vocabulary.append({
                "lemma": item.get("lemma", ""), "reading": item.get("reading", ""),
                "category": category, "last_seen": item.get("last_seen", 0),
                "title": context.get("title", ""), "video": context.get("video", ""),
                "sentence": context.get("sentence", ""), "status": status or "encountered",
            })
        weekly = []
        for offset in range(6, -1, -1):
            stamp = now - offset * 86400
            key = time.strftime("%Y-%m-%d", time.localtime(stamp))
            weekly.append({"date": key, "seconds": int(prof.get("immersion_days", {}).get(key, 0))})
        telemetry_query = str((prof.get("settings") or {}).get("anki", {}).get("telemetry_query") or "tag:AnimePi")
        return {
            "version": 3,
            "today": {
                "immersion_seconds": int(prof.get("immersion_days", {}).get(today_key, 0)),
                "goal_minutes": int((prof.get("settings") or {}).get("daily_goal_minutes", 60)),
                "reviews_due": srs.get("due", 0),
                "pending_cards": outbox_counts["pending"] + outbox_counts["retry"] + outbox_counts["leased"],
                "blocked_cards": outbox_counts["blocked"] + outbox_counts["failed"],
                "continue": progress[0] if progress else None,
            },
            "weekly_immersion": weekly,
            "recent_vocabulary": vocabulary,
            "recent_episodes": progress[:10],
            "anki": {
                "connected": bool(devices), "devices": len(devices),
                "last_sync": max([int(item.get("last_seen", 0)) for item in devices] or [0]),
                "due": srs.get("due", 0), "reviews_7d": srs.get("reviews_7d", 0),
                "outbox": outbox_counts, "telemetry_query": telemetry_query,
                "query_matches": srs.get("reviews_30d", 0),
                "configuration_error": "" if devices else "Pair the AnimePi Anki add-on to import mined cards.",
            },
            # Compatibility fields remain for clients from the previous release.
            "srs": srs,
            "outbox": {"pending": outbox_counts["pending"] + outbox_counts["retry"],
                       "created": outbox_counts["created"], "failed": outbox_counts["failed"]},
        }

    def create_episode_plan(self):
        body = self.read_json_body()
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            pid = self.profile_id(app_state)
            prof = profile_for(app_state, pid)
            if not prof.get("learning_flags", {}).get("interventions"):
                self.send_json({"primers": [], "echoes": [], "max_items": 3, "disabled": True})
                return
            plan = learning.episode_plan(prof, str(body.get("title") or "")[:160], str(body.get("video") or "")[:500])
            episode = str(body.get("video") or body.get("title") or "")
            shadow = prof.get("learning_flags", {}).get("aci_shadow")
            for item in plan["primers"]:
                item["assignment"] = learning.deterministic_assignment(pid, episode, item["key"])
            assignments = [{"word_key": item["key"], "assignment": item["assignment"]} for item in plan["primers"]]
            if shadow:
                plan["primers"] = [item for item in plan["primers"] if item["assignment"] == "primer"][:3]
            learning.append_event(cfg, pid, {
                "kind": "episode_plan", "experiment": "primer_exposure_v1", "video": episode,
                "assignments": assignments,
            })
            save_state(cfg, app_state)
        self.send_json(plan)

    def save_learning_events(self):
        body = self.read_json_body()
        raw = body.get("events") if isinstance(body.get("events"), list) else []
        events = []
        echo_count = 0
        for event in raw[:50]:
            item = dict(event)
            if item.get("kind") == "echo":
                echo_count += 1
                if echo_count > 3:
                    continue
                item["answer"] = item.get("answer") if item.get("answer") in ("knew", "knew_it", "almost", "missed") else "missed"
            events.append(item)
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            pid = self.profile_id(app_state)
            prof = profile_for(app_state, pid)
            merge_word_events(prof, events)
            learning.append_events(cfg, pid, events)
            prof["learning_events"] = int(prof.get("learning_events", 0)) + len(events)
            save_state(cfg, app_state)
        self.send_json({"ok": True, "accepted": len(events)})

    def save_episode_summary(self):
        body = self.read_json_body()
        video = str(body.get("video") or "")[:500]
        if not video:
            raise ValueError("video is required")
        summary = {
            "video": video, "title": str(body.get("title") or "")[:160],
            "completed": bool(body.get("completed")), "watched_seconds": max(0, int(body.get("watched_seconds") or 0)),
            "echoes": max(0, min(3, int(body.get("echoes") or 0))), "created": int(time.time()),
        }
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            pid = self.profile_id(app_state)
            prof = profile_for(app_state, pid)
            prof["episode_summaries"][video] = summary
            learning.append_event(cfg, pid, {"kind": "episode_summary", **summary})
            save_state(cfg, app_state)
        self.send_json({"ok": True, "summary": summary})

    def queue_anki_note(self):
        body = self.read_json_body()
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            pid = self.profile_id(app_state)
            prof = profile_for(app_state, pid)
            if not prof.get("learning_flags", {}).get("anki_outbox"):
                raise ValueError("The Anki bridge outbox is disabled for this profile.")
            settings = app_state.get("settings", {}).get("anki", {})
            body.setdefault("deck", settings.get("deck") or "AnimePi Immersion")
            body.setdefault("model", settings.get("model") or "AnimePi Immersion")
            requested_fields = body.get("fields") or {}
            if body["model"] == "AnimePi Immersion":
                requested_fields = {
                    "Sentence": requested_fields.get("Sentence") or requested_fields.get("Front") or body.get("sentence") or body.get("lemma"),
                    "Expression": body.get("lemma") or body.get("expression"),
                    "Meaning": requested_fields.get("Meaning") or requested_fields.get("Back") or "",
                    "AnimePiID": "pending",
                }
            target = learning.anki_target_status(
                prof, body["model"], body["deck"], requested_fields,
            )
            if not target["valid"]:
                self.send_json({"error": target["error"], "anki_schema_required": True}, status=409)
                return
            item = learning.queue_note(prof, body)
            learning.append_event(cfg, pid, {"kind": "anki_queued", "outbox_id": item["id"], **item["word"], **item["source"]})
            save_state(cfg, app_state)
        self.send_json({"ok": True, "item": item, "message": "Queued for Anki Desktop."})

    def create_learning_media(self):
        body = self.read_json_body()
        video = str(body.get("video") or "")
        source = safe_join(self.library_dir, video)
        if source is None or not source.is_file():
            raise FileNotFoundError("Episode media was not found.")
        kind = str(body.get("kind") or "audio")
        if kind not in ("audio", "screenshot"):
            raise ValueError("kind must be audio or screenshot")
        start, end = learning.clip_bounds(body.get("start"), body.get("end"))
        digest = hashlib.sha256(f"{video}|{start}|{end}|{kind}".encode()).hexdigest()[:24]
        out_dir = self.library_dir / ".animepi_learning_media"
        out_dir.mkdir(parents=True, exist_ok=True)
        extension = ".mp3" if kind == "audio" else ".jpg"
        filename = f"animepi_{digest}{extension}"
        output = out_dir / filename
        if not output.exists():
            temp = out_dir / f".{filename}.{os.getpid()}.tmp{extension}"
            if kind == "audio":
                command = [
                    "nice", "-n", "15", "ffmpeg", "-nostdin", "-loglevel", "error",
                    "-ss", str(start), "-t", str(end - start), "-i", str(source),
                    "-vn", "-ac", "1", "-ar", "22050", "-c:a", "libmp3lame", "-b:a", "64k",
                    "-threads", "1", "-y", str(temp),
                ]
            else:
                midpoint = start + ((end - start) / 2)
                command = [
                    "nice", "-n", "15", "ffmpeg", "-nostdin", "-loglevel", "error",
                    "-ss", str(midpoint), "-i", str(source), "-frames:v", "1",
                    "-vf", "scale='min(960,iw)':-2", "-q:v", "4", "-threads", "1", "-y", str(temp),
                ]
            try:
                subprocess.run(command, check=True, timeout=15, capture_output=True)
                if not temp.is_file() or temp.stat().st_size > 2 * 1024 * 1024:
                    raise ValueError("Generated learning media failed size verification.")
                temp.replace(output)
            finally:
                temp.unlink(missing_ok=True)
        self.send_json({
            "filename": filename, "path": str(output.relative_to(self.library_dir)),
            "mime": "audio/mpeg" if kind == "audio" else "image/jpeg",
            "start": start, "end": end,
        })

    def bridge_pairing_code(self):
        body = self.read_json_body()
        proto = "https" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else "http"
        base_url = str(body.get("base_url") or f"{proto}://{self.headers.get('Host', '')}")
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            prof = profile_for(app_state, self.profile_id(app_state))
            result = learning.create_pairing(prof, base_url)
            save_state(cfg, app_state)
        self.send_json(result)

    def bridge_pair(self):
        body = self.read_json_body()
        code = str(body.get("code") or "")
        now = int(time.time())
        client = self.client_address[0]
        attempts = [stamp for stamp in PAIR_FAILURES.get(client, []) if now - stamp < 600]
        if len(attempts) >= 10:
            self.send_json({"error": "Too many pairing attempts. Try again later."}, status=429)
            return
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            result = None
            for prof in app_state.get("profiles", {}).values():
                digest = hashlib.sha256(code.encode()).hexdigest()
                pairing = prof.get("anki_pairings", {}).get(digest)
                if pairing and int(pairing.get("expires", 0)) >= int(time.time()):
                    result = learning.exchange_pairing(prof, code, body.get("device_name") or "Anki Desktop")
                    break
            if not result:
                attempts.append(now)
                PAIR_FAILURES[client] = attempts
                self.send_json({"error": "Pairing code is invalid or expired."}, status=401)
                return
            PAIR_FAILURES.pop(client, None)
            save_state(cfg, app_state)
        self.send_json(result)

    def bridge_outbox(self, parsed):
        with STATE_LOCK:
            context = self.require_bridge()
            if not context:
                return
            app_state, _pid, prof, device = context
            limit = parse_qs(parsed.query).get("limit", ["3"])[0]
            notes = json.loads(json.dumps(
                learning.pending_notes(prof, limit, device_id=device.get("id"))
            )) if prof.get("learning_flags", {}).get("anki_outbox") else []
            for item in notes:
                for media in item.get("note", {}).get("media", []):
                    target = safe_join(self.library_dir, media.get("path") or "")
                    if target and target.is_file() and target.stat().st_size <= 2 * 1024 * 1024:
                        media["data"] = base64.b64encode(target.read_bytes()).decode("ascii")
            save_state(self.cfg, app_state)
        self.send_json({"items": notes})

    def bridge_device_post(self, path):
        body = self.read_json_body()
        cfg = self.cfg
        with STATE_LOCK:
            context = self.require_bridge()
            if not context:
                return
            app_state, pid, prof, device = context
            if path == "/api/anki-bridge/reviews":
                if not prof.get("learning_flags", {}).get("anki_telemetry"):
                    self.send_json({"error": "Anki telemetry is disabled."}, status=403)
                    return
                reviews = body.get("reviews") if isinstance(body.get("reviews"), list) else []
                result = learning.ingest_reviews(prof, reviews)
                accepted = result.pop("accepted_reviews", [])
                learning.append_events(cfg, pid, [{"kind": "anki_review", **review} for review in accepted])
            elif path == "/api/anki-bridge/snapshot":
                result = {"snapshot": learning.record_snapshot(prof, body), "metrics": learning.srs_metrics(prof)}
                learning.append_event(cfg, pid, {"kind": "anki_snapshot", **result["snapshot"]})
            elif path == "/api/anki-bridge/heartbeat":
                device["version"] = str(body.get("version") or "")[:40]
                device["anki_version"] = str(body.get("anki_version") or "")[:40]
                result = {"ok": True, "server_time": int(time.time())}
            elif path == "/api/anki-bridge/capabilities":
                result = learning.record_capabilities(prof, device.get("id"), body)
                db, _documents = repositories(cfg)
                with db.transaction(immediate=True) as conn:
                    conn.execute(
                        """INSERT INTO anki_capabilities(profile_id,device_id,protocol_version,payload,schema_valid,updated_at)
                           VALUES(?,?,?,?,?,?) ON CONFLICT(profile_id,device_id) DO UPDATE SET
                           protocol_version=excluded.protocol_version,payload=excluded.payload,
                           schema_valid=excluded.schema_valid,updated_at=excluded.updated_at""",
                        (pid, device.get("id"), result["protocol_version"], json.dumps(result),
                         int(result["managed_schema_valid"]), result["updated"]),
                    )
            elif path == "/api/anki-bridge/unpair":
                device["revoked"] = True
                result = {"ok": True, "device_id": device.get("id")}
            else:
                match = re.fullmatch(r"/api/anki-bridge/outbox/([a-f0-9]{32})/result", path)
                if not match:
                    self.send_error(404, "Not found")
                    return
                item = learning.record_export_result(prof, match.group(1), body)
                learning.append_event(cfg, pid, {"kind": "anki_export_result", "outbox_id": item["id"], "status": item["status"]})
                result = {"ok": True, "item": item}
            save_state(cfg, app_state)
        self.send_json(result)

    def bridge_status(self, prof):
        devices = []
        for device in prof.get("anki_devices", {}).values():
            devices.append({k: v for k, v in device.items() if k != "token_hash"})
        return {"devices": devices, "capabilities": prof.get("anki_capabilities", {}),
                "summary": self.learning_summary(prof)}

    def bridge_revoke(self):
        body = self.read_json_body()
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            prof = profile_for(app_state, self.profile_id(app_state))
            device = prof.get("anki_devices", {}).get(str(body.get("device_id") or ""))
            if not device:
                raise KeyError("Unknown bridge device.")
            device["revoked"] = True
            save_state(cfg, app_state)
        self.send_json({"ok": True})

    def bridge_delete_telemetry(self):
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            prof = profile_for(app_state, self.profile_id(app_state))
            prof["anki_reviews"] = {}
            prof["anki_review_order"] = []
            prof["anki_snapshots"] = []
            removed = learning.delete_anki_event_history(cfg, self.profile_id(app_state))
            save_state(cfg, app_state)
        self.send_json({"ok": True, "removed_events": removed})

    def add_source(self):
        body = self.read_json_body()
        title = (body.get("title") or "").strip()
        if not title:
            raise ValueError("Title is required.")
        item = {
            "title": title,
            "query": (body.get("query") or title).strip(),
            "anilist_id": body.get("anilist_id"),
            "subcategory": body.get("subcategory") or "eng",
            "quality": body.get("quality") or "1080p",
            "group": body.get("group") or "",
            "aliases": body.get("aliases") or [],
            "required_terms": body.get("required_terms") or [],
            "exclude_terms": body.get("exclude_terms") or [],
            "expected_season": max(0, int(body.get("expected_season") or 0)),
            "enabled": body.get("enabled") is not False,
        }
        with STATE_LOCK:
            cfg = self.cfg
            cfg.setdefault("series", [])
            if body.get("first"):
                cfg["series"].insert(0, item)
            else:
                cfg["series"].append(item)
            save_config(self.server.config_path, cfg)
        self.send_json({"ok": True})

    def update_source(self):
        body = self.read_json_body()
        with STATE_LOCK:
            cfg = self.cfg
            series = cfg.setdefault("series", [])
            index = int(body.get("index", -1))
            if not 0 <= index < len(series):
                raise ValueError("invalid source index")
            item = series[index]
            scalar = ("title", "query", "group", "quality", "subcategory")
            lists = ("aliases", "required_terms", "exclude_terms")
            for key in scalar:
                if key in body:
                    item[key] = str(body[key] or "").strip()
            for key in lists:
                if key in body:
                    item[key] = [str(value).strip() for value in (body[key] or []) if str(value).strip()]
            if "anilist_id" in body:
                item["anilist_id"] = int(body["anilist_id"]) if body["anilist_id"] else None
            if "expected_season" in body:
                item["expected_season"] = max(0, int(body["expected_season"] or 0))
            if "enabled" in body:
                item["enabled"] = bool(body["enabled"])
            if not item.get("title"):
                raise ValueError("Title is required.")
            if not item.get("query"):
                item["query"] = item["title"]
            save_config(self.server.config_path, cfg)
        self.send_json({"ok": True, "source": item})

    def remove_source(self):
        body = self.read_json_body()
        with STATE_LOCK:
            cfg = self.cfg
            removed = remove_tracked_source(
                cfg, int(body.get("index", -1)), str(body.get("title") or ""),
            )
            save_config(self.server.config_path, cfg)
            cleared = prune_source_candidates(cfg, removed.get("title", ""))
        self.send_json({
            "ok": True, "removed": removed.get("title", ""),
            "cleared_candidates": cleared,
        })

    def preview_on_demand(self):
        result = preview_on_demand(self.cfg, self.read_json_body())
        self.send_json(result)

    def queue_on_demand(self):
        body = self.read_json_body()
        result = queue_on_demand(
            self.cfg, str(body.get("preview_id") or ""), str(body.get("candidate_id") or ""),
        )
        self.send_json({"ok": True, "candidate": result})

    def save_discover(self):
        body = self.read_json_body()
        with STATE_LOCK:
            cfg = self.cfg
            disc = cfg.setdefault("discover", {})
            for k in (
                "enabled", "sort", "count", "min_score", "finished_only", "quality", "group",
                "exclude_nsfw", "min_year", "max_year", "preferred_genres", "excluded_genres",
                "priority_mode", "max_episodes",
            ):
                if k in body:
                    disc[k] = body[k]
            acquisition = cfg.setdefault("acquisition", {})
            for k in (
                "audio_policy", "subtitle_policy", "trusted_groups", "allow_movies",
                "allow_ovas", "allow_batches", "browser_native_only", "max_per_series", "max_pending_global",
                "max_new_series_per_day",
            ):
                if k in body:
                    acquisition[k] = body[k]
            if "max_new_series_per_day" in acquisition:
                acquisition["max_new_series_per_day"] = min(3, max(1, int(acquisition["max_new_series_per_day"] or 2)))
            save_config(self.server.config_path, cfg)
        self.send_json({"ok": True, "discover": disc, "acquisition": acquisition})

    def approve_candidate(self):
        body = self.read_json_body()
        candidate_id = (body.get("id") or "").strip()
        if not re.fullmatch(r"[a-f0-9]{20}", candidate_id):
            raise ValueError("invalid candidate id")
        output = run_command([
            "/usr/bin/python3", "/home/pi/animepi/animepi.py", "approve", candidate_id,
        ])
        self.log_run("Candidate approved.", output)
        self.send_json({"ok": True, "message": "Candidate queued.", "output": output[-2000:]})

    def reorder_source(self):
        body = self.read_json_body()
        with STATE_LOCK:
            cfg = self.cfg
            series = cfg.setdefault("series", [])
            i = int(body.get("index", 0))
            j = max(0, min(len(series) - 1, i + int(body.get("delta", 0))))
            if 0 <= i < len(series) and i != j:
                series[i], series[j] = series[j], series[i]
                save_config(self.server.config_path, cfg)
        self.send_json({"ok": True})

    def queue_task(self, task, payload=None):
        db, _documents = repositories(self.cfg)
        job = JobRepository(db).enqueue(
            "command", {"task": task, **(payload or {})}, priority=20,
            dedupe_key=task,
        )
        self.send_json({"ok": True, "message": f"{task} queued.", "job": job}, status=202)

    def task(self, args, message):
        task = Path(args[1]).stem.replace("animepi_", "") if len(args) > 1 else "task"
        self.queue_task(task, {"legacy_message": message})

    def queue_library_renditions(self, limit):
        manifest = enriched_manifest(self.cfg)
        db, _documents = repositories(self.cfg)
        media = MediaRepository(db, self.cfg["library_dir"], self.cfg.get("media", {}).get("rendition_cache_dir"))
        jobs = JobRepository(db)
        queued = []
        for series in manifest.get("series", []):
            for season in series.get("seasons", []):
                for episode in season.get("episodes", []):
                    if len(queued) >= limit:
                        break
                    video = episode.get("video")
                    if not video or episode.get("browser_video"):
                        continue
                    rendition = media.request(video, allow_hevc=False)
                    if rendition.get("ready") or not rendition.get("id"):
                        continue
                    queued.append(jobs.enqueue(
                        "media-rendition", {"rendition_id": rendition["id"]}, priority=5,
                        dedupe_key=rendition["id"],
                    ))
        self.send_json({"ok": True, "message": f"Queued {len(queued)} browser rendition(s).", "jobs": queued}, status=202)

    def jp_tokenize(self):
        body = self.read_json_body()
        try:
            from animepi_app import japanese
            if isinstance(body.get("texts"), list):
                results = [japanese.tokenize(t or "") for t in body["texts"]]
                self.send_json({"results": results})
            else:
                self.send_json({"tokens": japanese.tokenize(body.get("text", "") or "")})
        except Exception as exc:
            self.send_json(
                {"error": f"JP layer unavailable: {exc}", "tokens": [], "results": []},
                status=503,
            )

    def jp_lookup(self, query, sources=""):
        query = (query or "").strip()
        if not query:
            self.send_json({"entries": []})
            return
        cfg = self.cfg
        app_state = load_state(cfg)
        enabled = [item for item in sources.split(",") if item] or profile_for(
            app_state, self.profile_id(app_state)
        ).get("settings", {}).get("dictionary_sources", ["local"])
        if not enabled:
            enabled = ["local"]
        entries = []
        errors = []
        registry = {item.get("id"): item for item in app_state.get("settings", {}).get("dictionaries", [])}
        if "local" in enabled:
            try:
                from animepi_app import japanese
                for entry in japanese.lookup(query):
                    entry["source"] = "AnimePi JMdict"
                    entries.append(entry)
            except Exception as exc:
                errors.append(f"Local dictionary: {exc}")
        for dictionary_id in enabled:
            if dictionary_id == "local" or dictionary_id not in registry:
                continue
            for entry in custom_dictionary_lookup(cfg, dictionary_id, query):
                entry["source"] = registry[dictionary_id].get("name") or dictionary_id
                entries.append(entry)
        self.send_json({"entries": entries[:24], "errors": errors})

    def list_dictionaries(self):
        app_state = load_state(self.cfg)
        active = profile_for(app_state, self.profile_id(app_state)).get("settings", {}).get(
            "dictionary_sources", ["local"]
        )
        if not active:
            active = ["local"]
        dictionaries = [{"id": "local", "name": "AnimePi JMdict", "kind": "built_in", "entries": None}]
        dictionaries.extend(app_state.get("settings", {}).get("dictionaries", []))
        self.send_json({"dictionaries": dictionaries, "active": active})

    def import_dictionary(self):
        body = self.read_json_body()
        content = str(body.get("content") or "")
        if len(content.encode("utf-8")) > 8 * 1024 * 1024:
            raise ValueError("Dictionary import is limited to 8 MB.")
        name = str(body.get("name") or "Custom dictionary").strip()[:80]
        fmt = str(body.get("format") or "json").lower()
        if fmt not in ("json", "csv"):
            raise ValueError("Dictionary format must be JSON or CSV.")
        entries = normalize_dictionary_entries(content, fmt)
        dictionary_id = f"custom-{uuid.uuid4().hex[:12]}"
        directory = dictionary_dir(self.cfg)
        directory.mkdir(parents=True, exist_ok=True)
        save_json(directory / f"{dictionary_id}.json", entries)
        item = {
            "id": dictionary_id, "name": name, "kind": "custom", "entries": len(entries),
            "created": int(time.time()),
        }
        with STATE_LOCK:
            app_state = load_state(self.cfg)
            app_state.setdefault("settings", {}).setdefault("dictionaries", []).append(item)
            prof = profile_for(app_state, self.profile_id(app_state))
            prof.setdefault("settings", {}).setdefault("dictionary_sources", ["local"]).append(dictionary_id)
            save_state(self.cfg, app_state)
        self.send_json({"ok": True, "dictionary": item})

    def toggle_dictionary(self):
        body = self.read_json_body()
        dictionary_id = str(body.get("id") or "")
        enabled = bool(body.get("enabled"))
        with STATE_LOCK:
            app_state = load_state(self.cfg)
            valid = {"local"} | {item.get("id") for item in app_state.get("settings", {}).get("dictionaries", [])}
            if dictionary_id not in valid:
                raise ValueError("Unknown dictionary.")
            prof = profile_for(app_state, self.profile_id(app_state))
            active = prof.setdefault("settings", {}).setdefault("dictionary_sources", ["local"])
            if enabled and dictionary_id not in active:
                active.append(dictionary_id)
            elif not enabled and dictionary_id in active:
                if len(active) == 1:
                    raise ValueError("Keep at least one dictionary active.")
                active.remove(dictionary_id)
            save_state(self.cfg, app_state)
        self.send_json({"ok": True, "active": active})

    def delete_dictionary(self):
        dictionary_id = str(self.read_json_body().get("id") or "")
        if not dictionary_id.startswith("custom-"):
            raise ValueError("Built-in dictionaries cannot be deleted.")
        with STATE_LOCK:
            app_state = load_state(self.cfg)
            app_state.setdefault("settings", {})["dictionaries"] = [
                item for item in app_state.get("settings", {}).get("dictionaries", [])
                if item.get("id") != dictionary_id
            ]
            for prof in app_state.get("profiles", {}).values():
                active = prof.setdefault("settings", {}).setdefault("dictionary_sources", ["local"])
                if dictionary_id in active:
                    active.remove(dictionary_id)
            (dictionary_dir(self.cfg) / f"{dictionary_id}.json").unlink(missing_ok=True)
            save_state(self.cfg, app_state)
        self.send_json({"ok": True})

    def apply_storage(self):
        body = self.read_json_body()
        if body.get("confirmation") != "OFFLOAD":
            raise ValueError("Storage changes require OFFLOAD confirmation.")
        app_state = load_state(self.cfg)
        completed = apply_storage_actions(
            self.cfg, app_state, self.profile_id(app_state), body.get("selected") or []
        )
        self.send_json({"ok": True, "completed": completed})

    def web_copy_one(self):
        body = self.read_json_body()
        video = (body.get("video") or "").strip()
        if not video:
            raise ValueError("video path is required.")
        # Guard against path traversal: the target must resolve inside the library.
        if safe_join(self.library_dir, video) is None:
            raise ValueError("invalid video path.")
        db, _documents = repositories(self.cfg)
        media = MediaRepository(db, self.cfg["library_dir"], self.cfg.get("media", {}).get("rendition_cache_dir"))
        rendition = media.request(video, allow_hevc=False)
        if rendition.get("ready"):
            self.send_json({"ok": True, "message": "Episode is browser ready.", "rendition": rendition})
            return
        job = JobRepository(db).enqueue(
            "media-rendition", {"rendition_id": rendition["id"]}, priority=100,
            dedupe_key=rendition["id"],
        )
        self.log_run(f"Queued browser rendition: {video}", f"Job {job['id']}")
        self.send_json({"ok": True, "message": "Episode queued for browser rendition.",
                        "rendition": rendition, "job": job}, status=202)

    def artwork_task(self):
        cfg = self.cfg
        app_state = load_state(cfg)
        count = refresh_artwork(cfg, app_state)
        self.log_run("Artwork refreshed.", f"{count} series")
        self.send_json({"ok": True, "message": f"Artwork refreshed for {count} series."})

    def postprocess_task(self):
        output = []
        output.append(run_command(["/usr/bin/python3", "/home/pi/animepi/animepi.py", "watch"]))
        output.append(run_command(["/usr/bin/python3", "/home/pi/animepi/animepi_subs.py", "extract"]))
        cfg = self.cfg
        app_state = load_state(cfg)
        if app_state.get("settings", {}).get("automation", {}).get("auto_jimaku") and cfg.get("jimaku_token"):
            output.append(run_command(["/usr/bin/python3", "/home/pi/animepi/animepi_subs.py", "jimaku"]))
        if app_state.get("settings", {}).get("automation", {}).get("auto_artwork", True):
            count = refresh_artwork(cfg, app_state)
            output.append(f"artwork refreshed for {count} series")
        try:
            output.append(run_command(["/usr/bin/python3", "/home/pi/animepi/animepi_media.py", "--limit", "1"], timeout=7200))
        except Exception as exc:
            output.append(f"media conversion skipped: {exc}")
        self.log_run("Postprocess complete.", "\n".join(output))
        self.send_json({"ok": True, "message": "Postprocess complete.", "output": "\n".join(output)[-4000:]})

    def full_automation_task(self):
        output = []
        output.append(run_command(["/usr/bin/python3", "/home/pi/animepi/animepi.py", "poll"]))
        output.append(run_command(["/usr/bin/python3", "/home/pi/animepi/animepi.py", "watch"]))
        output.append(run_command(["/usr/bin/python3", "/home/pi/animepi/animepi_subs.py", "extract"]))
        cfg = self.cfg
        app_state = load_state(cfg)
        if cfg.get("jimaku_token"):
            output.append(run_command(["/usr/bin/python3", "/home/pi/animepi/animepi_subs.py", "jimaku"]))
        count = refresh_artwork(cfg, app_state)
        output.append(f"artwork refreshed for {count} series")
        self.log_run("Full automation complete.", "\n".join(output))
        self.send_json({"ok": True, "message": "Full automation complete.", "output": "\n".join(output)[-4000:]})

    def log_run(self, message, output):
        cfg = self.cfg
        with STATE_LOCK:
            app_state = load_state(cfg)
            app_state.setdefault("automation_runs", []).append({"created": int(time.time()), "message": message, "output": output[-2000:]})
            app_state["automation_runs"] = app_state["automation_runs"][-50:]
            save_state(cfg, app_state)

    def send_static(self, path, send_body=True):
        target = Path(path).resolve()
        try:
            target.relative_to(APP_DIR.resolve())
        except ValueError:
            self.send_error(403)
            return
        if not target.is_file():
            self.send_error(404)
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        data = target.read_bytes()
        cache = "no-cache" if target.name == "index.html" else "private, max-age=3600"
        self.send_cached_bytes(data, ctype, file_etag(target), cache, send_body=send_body)

    def send_manifest(self):
        data, etag = manifest_payload(self.cfg)
        self.send_cached_bytes(
            data, "application/json; charset=utf-8", etag,
            "private, max-age=3, stale-while-revalidate=60",
        )

    def send_shifted_subtitle(self, rel_path, offset_ms):
        target = safe_join(self.library_dir, rel_path)
        if target is None or not target.is_file() or target.suffix.lower() not in SUB_EXTS:
            self.send_error(404, "Subtitle not found")
            return
        text = subtitle_as_vtt(target)
        if offset_ms:
            text = shift_vtt(text, offset_ms)
        self.send_cached_bytes(
            text.encode("utf-8"), "text/vtt; charset=utf-8",
            file_etag(target, f"vtt:{offset_ms}"), "private, max-age=3600",
        )

    def send_synced_subtitle(self, video_rel, rel_path, language, offset_ms=0):
        db, _documents = repositories(self.cfg)
        media = MediaRepository(db, self.cfg["library_dir"], self.cfg.get("media", {}).get("rendition_cache_dir"))
        source = media.register_source(video_rel)
        target = media.resolve(rel_path)
        if target.suffix.lower() not in SUB_EXTS:
            self.send_error(404, "Subtitle not found")
            return
        syncs = SubtitleRepository(db)
        track = syncs.register_track(source["id"], rel_path, language or "und", target)
        result = syncs.result(source["id"], track["id"])
        transform = transform_from_record(result["transform"]) if result and result["status"] == "ready" else None
        cue_timings = syncs.cue_timings(result["id"]) if transform else {}
        app_state = load_state(self.cfg)
        profile_id = self.profile_id(app_state)
        adjustment = syncs.adjustment(profile_id, source["id"], track["id"])
        prof = profile_for(app_state, profile_id)
        legacy_offsets = prof.get("subtitle_offsets", {})
        settings_offset = int((prof.get("settings") or {}).get("global_subtitle_offset_ms", 0) or 0)
        legacy_delta = int(legacy_offsets.get(video_rel, settings_offset) or 0)
        secondary_prefix = f"{video_rel}::secondary::"
        for key, value in legacy_offsets.items():
            suffix = key[len(secondary_prefix):] if key.startswith(secondary_prefix) else ""
            if suffix and (suffix == language or suffix.startswith(language) or language.startswith(suffix)):
                legacy_delta += int(value or 0)
                break
        if legacy_delta and not adjustment.get("revision"):
            adjustment = syncs.save_adjustment(profile_id, source["id"], track["id"], legacy_delta, [])
        cache_root = Path(self.cfg["library_dir"]) / ".animepi_subtitle_cache"
        cache_root.mkdir(exist_ok=True)
        variant = hashlib.sha256(json.dumps({
            "track": track["fingerprint"], "transform": result.get("transform") if result else None,
            "engine_revision": result.get("revision") if result else 0,
            "adjustment_revision": adjustment.get("revision", 0), "offset": offset_ms,
        }, sort_keys=True).encode()).hexdigest()[:32]
        cached = cache_root / f"{variant}.vtt"
        if not cached.exists():
            text = render_vtt(
                parse_subtitle(target), transform, offset_ms, cue_timings,
                source.get("timeline_origin_ms", 0), adjustment,
            )
            temporary = cached.with_suffix(f".{os.getpid()}.tmp")
            temporary.write_text(text, encoding="utf-8")
            temporary.replace(cached)
        self.send_file_range(cached, cache_seconds=3600)

    def send_json(self, obj, status=200, headers=None):
        self.send_bytes(
            json.dumps(obj, indent=2, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8", status=status, headers=headers,
        )

    def response_is_compressible(self, data, content_type):
        return len(data) >= 1024 and (
            content_type.startswith("text/")
            or content_type.startswith("application/json")
            or content_type.startswith("application/javascript")
            or content_type.startswith("image/svg+xml")
        )

    def accepts_gzip(self):
        return "gzip" in {
            item.split(";", 1)[0].strip().lower()
            for item in self.headers.get("Accept-Encoding", "").split(",")
        }

    def send_bytes(self, data, content_type, status=200, send_body=True, headers=None):
        headers = dict(headers or {})
        compressible = self.response_is_compressible(data, content_type)
        if compressible:
            vary = {item.strip() for item in headers.get("Vary", "").split(",") if item.strip()}
            vary.add("Accept-Encoding")
            headers["Vary"] = ", ".join(sorted(vary))
        if compressible and self.accepts_gzip():
            data = gzip.compress(data, compresslevel=5, mtime=0)
            headers["Content-Encoding"] = "gzip"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", headers.pop("Cache-Control", "no-store"))
        self.send_security_headers()
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if send_body:
            self.wfile.write(data)

    def send_cached_bytes(self, data, content_type, etag, cache_control, send_body=True):
        compressible = self.response_is_compressible(data, content_type)
        encoded = compressible and self.accepts_gzip()
        representation_etag = f'{etag[:-1]}-gzip"' if encoded and etag.endswith('"') else etag
        if self.headers.get("If-None-Match") == representation_etag:
            self.send_response(304)
            self.send_header("ETag", representation_etag)
            self.send_header("Cache-Control", cache_control)
            if compressible:
                self.send_header("Vary", "Accept-Encoding")
            self.send_security_headers()
            self.end_headers()
            return
        self.send_bytes(
            data, content_type, send_body=send_body,
            headers={"ETag": representation_etag, "Cache-Control": cache_control},
        )

    def send_security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), geolocation=(), microphone=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; media-src 'self' blob:; font-src 'self'; "
            "connect-src 'self' http://127.0.0.1:* http://localhost:*; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )

    def send_media(self, requested, send_body=True):
        target = safe_join(self.library_dir, requested)
        if target is None or not target.is_file():
            self.send_error(404, "Media not found")
            return
        self.send_file_range(target, send_body=send_body)

    def send_stream(self, requested, send_body=True):
        if not re.fullmatch(r"[a-f0-9]{64}\.mp4", str(requested or "")):
            self.send_error(404, "Direct stream not found")
            return
        target = direct_stream_cache_dir(self.cfg) / requested
        if not target.is_file():
            self.send_error(404, "Direct stream not found")
            return
        try:
            os.utime(target, None)
        except OSError:
            pass
        self.send_file_range(target, send_body=send_body, cache_seconds=3600)

    def send_hls(self, requested, send_body=True):
        match = re.fullmatch(r"([a-f0-9]{32})/(index\.m3u8|init\.mp4|segment_\d{5}\.m4s)", requested)
        if not match:
            self.send_error(404, "Rendition asset not found")
            return
        db, _documents = repositories(self.cfg)
        media = MediaRepository(
            db, self.cfg["library_dir"], self.cfg.get("media", {}).get("rendition_cache_dir")
        )
        target = media.asset(match.group(1), match.group(2))
        if target is None:
            self.send_error(404, "Rendition asset not found")
            return
        self.send_file_range(target, send_body=send_body, cache_seconds=3600)

    def send_file_range(self, target, send_body=True, cache_seconds=86400):
        target_stat = target.stat()
        size = target_stat.st_size
        etag = file_etag(target)
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix.lower() == ".mkv":
            ctype = "video/x-matroska"
        elif target.suffix.lower() == ".m3u8":
            ctype = "application/vnd.apple.mpegurl"
        elif target.suffix.lower() == ".m4s":
            ctype = "video/iso.segment"
        elif target.suffix.lower() == ".vtt":
            ctype = "text/vtt; charset=utf-8"
        elif target.suffix.lower() in (".srt", ".ass", ".ssa"):
            ctype = "text/plain; charset=utf-8"
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get("Range")
        if not range_header and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", f"private, max-age={cache_seconds}")
            self.send_security_headers()
            self.end_headers()
            return
        if range_header:
            parsed = self.parse_range(range_header, size)
            if parsed is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("ETag", etag)
                self.send_security_headers()
                self.end_headers()
                return
            start, end = parsed
            status = 206
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Last-Modified", self.date_time_string(target_stat.st_mtime))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", f"private, max-age={cache_seconds}")
        self.send_header("Content-Disposition", f"inline; filename*=UTF-8''{quote(target.name)}")
        self.send_security_headers()
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if not send_body:
            return
        with target.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def parse_range(self, header, size):
        if not header.startswith("bytes=") or size < 1:
            return None
        spec = header.split("=", 1)[1].split(",", 1)[0].strip()
        if "-" not in spec:
            return None
        left, right = spec.split("-", 1)
        try:
            if left == "":
                length = int(right)
                if length <= 0:
                    return None
                return max(0, size - length), size - 1
            start = int(left)
            end = int(right) if right else size - 1
        except ValueError:
            return None
        if start < 0 or end < start or start >= size:
            return None
        return start, min(end, size - 1)


def main():
    parser = argparse.ArgumentParser(description="Serve AnimePi web UI and media library.")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args()
    cfg = load_config(args.config)
    Path(cfg["library_dir"]).mkdir(parents=True, exist_ok=True)
    httpd = ThreadingHTTPServer((args.host, args.port), AnimePiHandler)
    httpd.config_path = args.config
    print(f"AnimePi web serving {cfg['library_dir']} on http://{args.host}:{args.port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()

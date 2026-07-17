#!/usr/bin/env python3
"""
animepi.py  --  headless anime fetch/organize daemon for a Raspberry Pi 5

Pipeline
--------
    tracked series  ->  poll Nyaa API on an interval
                    ->  push new magnets to a local torrent client
    torrent client  ->  downloads into DROP_DIR
    watch loop      ->  organizes finished files into LIBRARY_DIR,
                        fetches JP subs from jimaku, keeps English subs,
                        rewrites manifest.json for your custom frontend

Nothing here torrents by itself -- it drives a local torrent client, which
does the actual transfer. If you'd rather not auto-push magnets, run with
--no-client and the daemon just writes .magnet files into DROP_DIR/_magnets
for you to handle however you like.

Config
------
All paths/creds come from a JSON config (default ./animepi.config.json) or
env vars. Nothing is hardcoded to a Mac path. Example config:

    {
      "library_dir": "/mnt/hdd/anime",
      "drop_dir":    "/mnt/hdd/downloads",
      "state_file":  "/mnt/hdd/anime/.animepi_state.json",
      "manifest":    "/mnt/hdd/anime/manifest.json",
      "jimaku_token": "xxxxx",
      "poll_interval": 1800,
      "watch_interval": 60,
      "client": "command",
      "client_command": [
        "transmission-remote", "127.0.0.1:9091",
        "--download-dir", "{save_path}",
        "--add", "{magnet}"
      ],
      "qbittorrent": {
        "url": "http://127.0.0.1:8080",
        "username": "admin",
        "password": "adminadmin",
        "category": "anime",
        "save_path": "/mnt/hdd/downloads"
      },
      "series": [
        {"title": "Sousou no Frieren", "anilist_id": 154587,
         "subcategory": "eng", "quality": "1080p", "group": "SubsPlease"}
      ]
    }

Usage
-----
    python animepi.py init                 # write a template config
    python animepi.py poll                  # one fetch cycle (cron-friendly)
    python animepi.py watch                 # one organize+subs pass
    python animepi.py daemon                # run both loops forever (systemd)
    python animepi.py add "Bocchi the Rock" --anilist-id 130003
    python animepi.py manifest              # rebuild manifest.json only

Requires: pip install requests
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import zipfile
from pathlib import Path

from animepi_app.storage import repositories

try:
    import requests
except ImportError:
    sys.exit("Need requests -> pip install requests")


NYAA_API = "https://nyaaapi.onrender.com"
JIMAKU_API = "https://jimaku.cc/api"
ANILIST_API = "https://graphql.anilist.co"

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".mov"}
SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt", ".sub"}

DEFAULT_CONFIG = "./animepi.config.json"

DEFAULT_ACQUISITION = {
    "audio_policy": "japanese_only",
    "subtitle_policy": "english_required",
    "trusted_groups": ["SubsPlease", "Erai-raws", "HorribleSubs", "Commie"],
    "allow_movies": False,
    "allow_ovas": False,
    "allow_batches": False,
    "browser_native_only": True,
    "max_per_series": 2,
    "max_pending_global": 8,
    "max_new_series_per_day": 2,
}


def is_generated_video(path):
    return path.name.endswith((".web.mp4", ".part.mp4")) or ".part." in path.name


# ===========================================================================
# Config + state
# ===========================================================================

def load_config(path):
    p = Path(path)
    if not p.exists():
        sys.exit(f"No config at {path} -- run `python animepi.py init` first.")
    cfg = json.loads(p.read_text())
    # env overrides for secrets
    cfg["jimaku_token"] = os.environ.get("JIMAKU_API_TOKEN") or cfg.get("jimaku_token", "")
    acquisition = cfg.setdefault("acquisition", {})
    for key, value in DEFAULT_ACQUISITION.items():
        acquisition.setdefault(key, value)
    media = cfg.setdefault("media", {})
    media.setdefault("rendition_cache_dir", str(Path(cfg["library_dir"]).parent / ".animepi_renditions"))
    media.setdefault("rendition_cache_gb", 100)
    media.setdefault("cache_high_water_percent", 80)
    media.setdefault("interactive_profile", "720p-superfast")
    media.setdefault("interactive_threads", 3)
    subtitle_sync = cfg.setdefault("subtitle_sync", {})
    subtitle_sync.setdefault("whisper_binary", "/home/pi/animepi/vendor/whisper.cpp/build/bin/whisper-cli")
    subtitle_sync.setdefault("model", "/home/pi/animepi/models/ggml-small-q5_1.bin")
    subtitle_sync.setdefault("vad_model", "/home/pi/animepi/models/ggml-silero-v6.2.0.bin")
    subtitle_sync.setdefault("cache_dir", str(Path(cfg["library_dir"]).parent / ".animepi_subtitle_analysis"))
    subtitle_sync.setdefault("threads", 3)
    subtitle_sync.setdefault("max_temp_c", 78)
    subtitle_sync.setdefault("resume_temp_c", 70)
    cfg["_path"] = str(p)
    return cfg


def persist_config(cfg):
    """Write config back to disk, dropping internal keys (those starting with _)."""
    path = cfg.get("_path")
    if not path:
        return
    data = {k: v for k, v in cfg.items() if not k.startswith("_")}
    p = Path(path)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    tmp.replace(p)


def write_template(path):
    template = {
        "library_dir": "/mnt/hdd/anime",
        "drop_dir": "/mnt/hdd/downloads",
        "state_file": "/mnt/hdd/anime/.animepi_state.json",
        "manifest": "/mnt/hdd/anime/manifest.json",
        "database": {"path": "/mnt/hdd/anime/.animepi.db"},
        "jimaku_token": "",
        "poll_interval": 1800,
        "watch_interval": 60,
        "sweep_interval": 1800,
        "acquire_min_score": 0,
        "acquisition": DEFAULT_ACQUISITION.copy(),
        "media": {
            "rendition_cache_dir": "/mnt/hdd/.animepi_renditions",
            "rendition_cache_gb": 100,
            "cache_high_water_percent": 80,
            "interactive_profile": "720p-superfast",
            "interactive_threads": 3,
            "max_temp_c": 78,
            "resume_temp_c": 70,
        },
        "subtitle_sync": {
            "whisper_binary": "/home/pi/animepi/vendor/whisper.cpp/build/bin/whisper-cli",
            "model": "/home/pi/animepi/models/ggml-small-q5_1.bin",
            "vad_model": "/home/pi/animepi/models/ggml-silero-v6.2.0.bin",
            "cache_dir": "/mnt/hdd/.animepi_subtitle_analysis",
            "threads": 3,
            "max_temp_c": 78,
            "resume_temp_c": 70,
        },
        "discover": {
            "enabled": False,
            "sort": "SCORE_DESC",
            "count": 15,
            "min_score": 75,
            "finished_only": True,
            "quality": "1080p",
            "group": "",
            "exclude_nsfw": True,
            "min_year": 1990,
            "max_year": 0,
            "preferred_genres": [],
            "excluded_genres": [],
            "priority_mode": "balanced",
            "max_episodes": 0,
        },
        "no_client": False,
        "client": "command",
        "client_command": [
            "transmission-remote", "127.0.0.1:9091",
            "--download-dir", "{save_path}",
            "--add", "{magnet}",
        ],
        "qbittorrent": {
            "url": "http://127.0.0.1:8080",
            "username": "admin",
            "password": "adminadmin",
            "category": "anime",
            "save_path": "/mnt/hdd/downloads",
        },
        "series": [
            {
                "title": "Sousou no Frieren",
                "anilist_id": 154587,
                "subcategory": "eng",
                "quality": "1080p",
                "group": "",
            }
        ],
    }
    Path(path).write_text(json.dumps(template, indent=2))
    print(f"Wrote template config -> {path}")
    print("Edit paths, jimaku_token, and torrent client settings before running.")


def load_state(cfg):
    _db, documents = repositories(cfg)
    state = documents.load("acquisition_state")
    if state is None:
        documents.import_json(
            "acquisition_state", cfg["state_file"], {"seen": {}, "candidates": []}
        )
        state = documents.load("acquisition_state", {"seen": {}, "candidates": []})
    state.setdefault("seen", {})
    state.setdefault("candidates", [])
    return state


def save_state(cfg, state):
    _db, documents = repositories(cfg)
    documents.save("acquisition_state", state)
    if not cfg.get("library_dir") and cfg.get("state_file"):
        p = Path(cfg["state_file"])
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(state, indent=2))
        tmp.replace(p)


def daily_acquisition_counts(state, day=None):
    """Return today's automated additions per series, resetting stale days."""
    day = day or time.strftime("%Y-%m-%d", time.localtime())
    bucket = state.get("daily_acquisition") or {}
    if bucket.get("date") != day:
        return day, {}
    raw = bucket.get("series") or {}
    if isinstance(raw, list):
        raw = {title: 1 for title in raw}
    return day, {str(title): max(0, int(count or 0)) for title, count in raw.items()}


# ===========================================================================
# Filename parsing  (shared with the desktop script)
# ===========================================================================

_EP_PATTERNS = [
    re.compile(r"[Ss](\d{1,2})[Ee](\d{1,3})"),
    re.compile(r"(?:^|[^A-Za-z0-9])[Ee][Pp]?\.?\s?(\d{1,3})(?:[^0-9]|$)"),
    re.compile(r"(?:^|[\s\-_])(\d{1,3})(?:\s?v\d)?(?:\s*[\[\(].*)?$"),
    re.compile(r"[\-_\s](\d{1,3})[\-_\s]"),
]
_SEASON_PATTERN = re.compile(r"[Ss](?:eason)?\s?(\d{1,2})")
_ORDINAL_SEASON_PATTERN = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\s+[Ss]eason\b")


def parse_episode(name):
    stem = Path(name).stem
    season = 1
    m = _SEASON_PATTERN.search(stem)
    if m:
        season = int(m.group(1))
    else:
        m = _ORDINAL_SEASON_PATTERN.search(stem)
        if m:
            season = int(m.group(1))
    m = _EP_PATTERNS[0].search(stem)
    if m:
        return int(m.group(1)), int(m.group(2))
    for pat in _EP_PATTERNS[1:]:
        m = pat.search(stem)
        if m:
            ep = int(m.group(1))
            if ep < 1000:
                return season, ep
    return season, None


def clean_series_name(raw):
    name = Path(raw).stem
    name = re.sub(r"\[[^\]]*\]", "", name)
    name = re.sub(r"\([^\)]*\)", "", name)
    name = _EP_PATTERNS[0].sub("", name)
    name = re.sub(r"[-_\.]", " ", name)
    name = re.split(
        r"\s(?:-\s)?\d{1,3}(?:v\d)?(?:\s|$)|\s\d{3,4}p\b|\s[Ss]\d{1,2}\b",
        name, maxsplit=1,
    )[0]
    name = _SEASON_PATTERN.sub("", name)
    name = re.sub(r"\s+", " ", name).strip(" -_")
    return name or raw


def sanitize(text):
    return re.sub(r'[<>:"/\\|?*]', "", text).strip()


def normalize_series_identity(text):
    """Normalize display/release title variants without losing meaningful words."""
    value = unicodedata.normalize("NFKC", text or "").casefold().replace("×", "x")
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def infer_jimaku_season(entry):
    """Infer the local franchise season represented by a Jimaku entry."""
    text = normalize_series_identity(" ".join(
        str(entry.get(key) or "") for key in ("name", "english_name")
    ))
    if "final season" in text:
        return 4
    patterns = (
        r"\bseason\s*(\d{1,2})\b",
        r"\b(\d{1,2})(?:st|nd|rd|th)\s+season\b",
        r"\bs\s*(\d{1,2})\b",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return int(match.group(1))
    # Jimaku's Shingeki entries use a bare sequel number in the romaji name.
    match = re.search(r"\b(?:shingeki no kyojin|attack on titan)\s+([23])\b", text)
    return int(match.group(1)) if match else None


_JIMAKU_SPINOFF_MARKERS = (
    " ova", "movie", "picture drama", "junior high", "no regrets",
    "crimson bow", "wings of freedom", "phantom rouge", "last mission",
)


def select_jimaku_entries(entries, series_title, seasons, configured_ids=()):
    """Choose only entries that can map unambiguously onto local seasons."""
    seasons = sorted({int(season) for season in seasons})
    if not seasons:
        return []
    configured_ids = {int(value) for value in configured_ids if value}
    title_norm = normalize_series_identity(series_title)
    candidates = []
    for entry in entries or []:
        flags = entry.get("flags") or {}
        text = normalize_series_identity(
            f"{entry.get('name', '')} {entry.get('english_name', '')}"
        )
        if flags.get("movie") or flags.get("adult") or flags.get("unverified"):
            continue
        if any(marker.strip() in text for marker in _JIMAKU_SPINOFF_MARKERS):
            continue
        target = infer_jimaku_season(entry)
        if target is None:
            if len(seasons) == 1 and len(entries or []) == 1:
                target = seasons[0]
            elif entry.get("anilist_id") in configured_ids and seasons == [1]:
                target = 1
            else:
                entry_names = {
                    normalize_series_identity(entry.get("name", "")),
                    normalize_series_identity(entry.get("english_name", "")),
                }
                if title_norm in entry_names and 1 in seasons:
                    target = 1
        if target in seasons:
            item = dict(entry)
            item["target_season"] = target
            candidates.append(item)

    # An ambiguous adaptation (notably Hunter x Hunter 1999 vs 2011) must
    # prefer the explicitly tracked AniList identity.
    configured = [e for e in candidates if e.get("anilist_id") in configured_ids]
    if len(seasons) == 1 and configured:
        same_target = {e["target_season"] for e in configured}
        candidates = [
            e for e in candidates
            if e.get("anilist_id") in configured_ids or e["target_season"] not in same_target
        ]
    return candidates


def safe_move(src: Path, dest: Path):
    """Move across filesystems safely (HDD <-> SD): copy to temp, fsync-ish, rename."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.stat().st_dev == os.stat(dest.parent).st_dev:
        shutil.move(str(src), str(dest))
        return
    tmp = dest.with_suffix(dest.suffix + ".part")
    shutil.copy2(str(src), str(tmp))
    tmp.replace(dest)
    src.unlink()


# ===========================================================================
# Nyaa
# ===========================================================================

def nyaa_search(query, subcategory="eng", session=None, attempts=5, timeout=60):
    s = session or requests.Session()
    params = {"q": query, "category": "anime", "sort": "seeders", "order": "desc"}
    if subcategory:
        params["subcategory"] = subcategory
    last = None
    for attempt in range(max(1, int(attempts))):
        try:
            r = s.get(f"{NYAA_API}/nyaa", params=params, timeout=max(5, int(timeout)))
            if r.status_code == 400 and subcategory:
                print(f"  ! Nyaa rejected required subcategory '{subcategory}' for '{query}'; refusing unrestricted fallback")
                return []
            r.raise_for_status()
            data = r.json()
            rows = data.get("data", data) if isinstance(data, dict) else data
            if not isinstance(rows, list):
                return []
            for row in rows:
                if isinstance(row, dict):
                    category = normalize_release(str(row.get("category", "")))
                    row["_subcategory_verified"] = bool(
                        subcategory == "eng" and "english translated" in category
                    )
            return rows
        except Exception as e:  # noqa
            last = e
            if attempt + 1 < max(1, int(attempts)):
                time.sleep(2 * (attempt + 1))
    print(f"  ! Nyaa search failed for '{query}': {last}")
    return []


def torrent_field(t, *keys):
    for k in keys:
        if t.get(k):
            return t[k]
    return None


def normalize_release(text):
    """Normalize punctuation and width so policy matching cannot be bypassed."""
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = text.replace("×", "x").replace("＆", "&")
    return re.sub(r"[^\w]+", " ", text, flags=re.UNICODE).strip()


def release_group(name):
    m = re.match(r"\s*\[([^\]]+)\]", name or "")
    return m.group(1).strip() if m else ""


def _has_phrase(normalized, phrase):
    phrase = normalize_release(phrase)
    return bool(re.search(rf"(?:^|\s){re.escape(phrase)}(?:\s|$)", normalized))


def dub_marker(name):
    normalized = normalize_release(name)
    if re.search(r"(?:^|\s)dubb?(?:ed)?(?:\s|$)", normalized):
        return "dub"
    for marker in ("dual audio", "multi audio", "english audio", "eng audio"):
        if _has_phrase(normalized, marker):
            return marker.replace(" ", "_")
    languages = (
        "arabic", "english", "french", "german", "spanish", "portuguese",
        "italian", "russian", "hindi", "tamil", "telugu", "korean", "chinese",
    )
    if any(_has_phrase(normalized, f"{lang} dub") for lang in languages):
        return "language_dub"
    return None


def non_english_release_marker(name):
    normalized = normalize_release(name)
    foreign = (
        "arabic", "french", "german", "spanish", "portuguese", "italian",
        "russian", "rus", "hindi", "tamil", "telugu", "korean", "chinese",
    )
    has_foreign = any(_has_phrase(normalized, language) for language in foreign)
    has_english_subs = any(
        _has_phrase(normalized, marker)
        for marker in ("eng sub", "eng subs", "english sub", "english subs", "multi sub", "multi subs", "multiple subtitle", "multiple subtitles")
    )
    return has_foreign and not has_english_subs


def is_episode_range(name):
    text = unicodedata.normalize("NFKC", name or "").casefold()
    patterns = (
        r"\b(?:s\d{1,2}e|e|ep\s*)\d{1,3}\s*(?:-|~|〜|–|—|\bto\b)\s*(?:e|ep\s*)?\d{1,3}\b",
        r"[\[(]\s*\d{1,3}\s*-\s*\d{1,3}\s*[\])]",
        r"\b\d{1,3}\s*(?:~|〜|–|—|\bto\b)\s*\d{1,3}\b",
        r"\bs\d{1,2}\s*-\s*s\d{1,2}\b",
    )
    return any(re.search(pattern, text) for pattern in patterns)


def title_aliases(series):
    values = [series.get("title", "")] + list(series.get("aliases") or [])
    return [normalize_release(v) for v in values if normalize_release(v)]


def title_matches(name, series):
    normalized = normalize_release(name)
    for alias in title_aliases(series):
        words = [w for w in alias.split() if w not in {"the", "season", "part"}]
        if words and all(re.search(rf"(?:^|\s){re.escape(w)}(?:\s|$)", normalized) for w in words):
            return True
    return False


def classify_candidate(torrent, series, cfg, manual=False):
    """Return a fail-closed acquisition decision with a stable reason code."""
    name = torrent_field(torrent, "name", "title") or ""
    normalized = normalize_release(name)
    policy = cfg.get("acquisition") or DEFAULT_ACQUISITION

    for term in series.get("exclude_terms") or []:
        if _has_phrase(normalized, term):
            return "rejected", "excluded_source_term"
    required_terms = [term for term in (series.get("required_terms") or []) if normalize_release(term)]
    if required_terms and not all(_has_phrase(normalized, term) for term in required_terms):
        return "rejected", "missing_required_source_term"

    expected_season = int(series.get("expected_season") or 0)
    if expected_season:
        release_season, _ = parse_episode(name)
        if release_season != expected_season:
            return "rejected", "wrong_season"

    if dub_marker(name):
        return "rejected", "dub_audio"
    if non_english_release_marker(name):
        return "rejected", "non_english_release"
    if policy.get("subtitle_policy") == "english_required" and not torrent.get("_subcategory_verified"):
        return "rejected", "subcategory_unverified"

    quality = normalize_release(series.get("quality", ""))
    if quality and quality not in normalized:
        return "rejected", "wrong_quality"

    if policy.get("browser_native_only", True) and release_codec_preference(name) == 0:
        return "rejected", "browser_incompatible_codec"

    configured_group = normalize_release(series.get("group", ""))
    actual_group = normalize_release(release_group(name))
    if configured_group and configured_group not in actual_group:
        return "rejected", "wrong_group"

    media_markers = {
        "movie": "allow_movies",
        "film": "allow_movies",
        "ova": "allow_ovas",
        "oad": "allow_ovas",
        "special": "allow_ovas",
        "recap": "allow_ovas",
        "collection": "allow_batches",
        "complete": "allow_batches",
        "batch": "allow_batches",
    }
    for marker, setting in media_markers.items():
        if _has_phrase(normalized, marker) and not policy.get(setting, False):
            return "rejected", "wrong_media_type"
    if is_episode_range(name) and not policy.get("allow_batches", False):
        return "rejected", "wrong_media_type"

    if not manual and not title_matches(name, series):
        return "needs_review", "title_unverified"

    _, episode = parse_episode(name)
    if not manual and episode is None and not policy.get("allow_batches", False):
        return "needs_review", "episode_unverified"

    trusted = [normalize_release(g) for g in policy.get("trusted_groups", [])]
    positive_jp = any(_has_phrase(normalized, marker) for marker in ("jpn", "japanese audio", "japanese"))
    if actual_group and actual_group in trusted:
        return "accepted", "trusted_english_sub_group"
    if manual:
        return "accepted", "manual_approval"
    if positive_jp:
        return "accepted", "verified_japanese_audio"
    return "needs_review", "audio_unverified"


def candidate_id(series_title, torrent):
    raw = f"{series_title}\0{torrent_field(torrent, 'magnet', 'magnetLink') or torrent_field(torrent, 'id', 'torrent_id') or torrent_field(torrent, 'name', 'title')}"
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:20]


def candidate_record(torrent, series, status, reason):
    name = torrent_field(torrent, "name", "title") or ""
    return {
        "id": candidate_id(series.get("title", ""), torrent),
        "series": series.get("title", ""),
        "name": name,
        "torrent_id": str(torrent_field(torrent, "id", "torrent_id") or ""),
        "magnet": torrent_field(torrent, "magnet", "magnetLink") or "",
        "status": status,
        "reason": reason,
        "group": release_group(torrent_field(torrent, "name", "title") or ""),
        "playback_preference": release_codec_preference(name),
        "created": int(time.time()),
    }


def release_codec_preference(name):
    normalized = normalize_release(name)
    if any(_has_phrase(normalized, marker) for marker in ("h 264", "h264", "x264", "avc")):
        return 2
    if any(_has_phrase(normalized, marker) for marker in ("h 265", "h265", "x265", "hevc", "10 bit", "10bit")):
        return 0
    return 1


# ===========================================================================
# Torrent clients
# ===========================================================================

class QBittorrent:
    def __init__(self, conf, session=None):
        self.base = conf["url"].rstrip("/")
        self.category = conf.get("category", "anime")
        self.save_path = conf.get("save_path")
        self.s = session or requests.Session()
        self._login(conf.get("username", ""), conf.get("password", ""))

    def _login(self, user, pw):
        r = self.s.post(f"{self.base}/api/v2/auth/login",
                        data={"username": user, "password": pw},
                        headers={"Referer": self.base}, timeout=20)
        if r.text.strip() != "Ok.":
            raise RuntimeError("qBittorrent login failed -- check creds/WebUI enabled.")

    def add_magnet(self, magnet):
        data = {"urls": magnet, "category": self.category}
        if self.save_path:
            data["savepath"] = self.save_path
        r = self.s.post(f"{self.base}/api/v2/torrents/add", data=data, timeout=30)
        r.raise_for_status()


class CommandTorrentClient:
    def __init__(self, cfg):
        self.save_path = cfg.get("drop_dir", "")
        self.command = cfg.get("client_command") or [
            "transmission-remote", "127.0.0.1:9091",
            "--download-dir", "{save_path}",
            "--add", "{magnet}",
        ]

    def add_magnet(self, magnet):
        args = [
            str(part).format(magnet=magnet, save_path=self.save_path)
            for part in self.command
        ]
        try:
            subprocess.run(args, check=True, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True, timeout=60)
        except subprocess.CalledProcessError as e:
            detail = (e.stderr or e.stdout or str(e)).strip()
            raise RuntimeError(detail) from e


def torrent_client(cfg, session):
    kind = cfg.get("client", "command").lower()
    if kind == "command":
        return CommandTorrentClient(cfg)
    if kind == "qbittorrent":
        return QBittorrent(cfg["qbittorrent"], session=session)
    if kind in ("none", "file", "files"):
        return None
    raise RuntimeError(f"unknown torrent client '{kind}'")


# ===========================================================================
# AniList + Jimaku
# ===========================================================================

def anilist_id_for(title, session=None):
    s = session or requests.Session()
    q = """query ($search: String) {
      Media (search: $search, type: ANIME) { id title { romaji } } }"""
    try:
        r = s.post(ANILIST_API, json={"query": q, "variables": {"search": title}}, timeout=30)
        r.raise_for_status()
        return r.json()["data"]["Media"]["id"]
    except Exception:  # noqa
        return None


def anilist_meta_for(title, anilist_id=None, session=None):
    """Fetch the quality signals we prioritise acquisition by."""
    s = session or requests.Session()
    q = """query ($id: Int, $search: String) {
      Media(id: $id, search: $search, type: ANIME) {
        id averageScore popularity status episodes seasonYear format genres isAdult trending favourites
        tags { name category rank } } }"""
    variables = {"id": anilist_id, "search": None if anilist_id else title}
    try:
        r = s.post(ANILIST_API, json={"query": q, "variables": variables}, timeout=30)
        r.raise_for_status()
        m = r.json().get("data", {}).get("Media") or {}
        return {
            "id": m.get("id"),
            "score": m.get("averageScore"),
            "popularity": m.get("popularity"),
            "status": m.get("status"),
            "episodes": m.get("episodes"),
            "year": m.get("seasonYear"),
            "format": m.get("format"),
            "genres": m.get("genres") or [],
            "is_adult": bool(m.get("isAdult")),
            "tags": m.get("tags") or [],
            "trending": m.get("trending") or 0,
            "favourites": m.get("favourites") or 0,
        }
    except Exception:  # noqa
        return {}


def anilist_top(sort="SCORE_DESC", count=15, min_score=75, finished_only=True, session=None):
    """Pull the current top anime from AniList by the chosen ranking."""
    s = session or requests.Session()
    filters = ["type: ANIME", "format_in: [TV, TV_SHORT]", "sort: [%s]" % sort]
    if min_score:
        filters.append("averageScore_greater: %d" % (int(min_score) - 1))
    if finished_only:
        filters.append("status: FINISHED")
    q = """query ($perPage: Int) {
      Page(page: 1, perPage: $perPage) {
        media(%s) {
          id title { romaji english native } averageScore popularity status episodes
          seasonYear format genres isAdult trending favourites tags { name category rank }
        }
      }
    }""" % ", ".join(filters)
    try:
        r = s.post(ANILIST_API, json={"query": q, "variables": {"perPage": int(count)}}, timeout=30)
        r.raise_for_status()
        return r.json().get("data", {}).get("Page", {}).get("media", []) or []
    except Exception as e:  # noqa
        print(f"  AniList discover failed: {e}")
        return []


NSFW_TAGS = {
    "ecchi", "nudity", "sexual content", "sex", "prostitution", "public sex",
    "tentacles", "bondage", "bdsm", "threesome", "group sex", "anal sex",
    "handjob", "fellatio", "cunnilingus", "masturbation", "facial", "cum",
    "large breasts", "female nudity", "male nudity",
}


def nsfw_reasons(media):
    reasons = []
    if media.get("isAdult") or media.get("is_adult"):
        reasons.append("anilist_adult")
    genres = {str(g).casefold() for g in (media.get("genres") or [])}
    if "hentai" in genres:
        reasons.append("hentai_genre")
    for tag in media.get("tags") or []:
        name = str(tag.get("name", "")).casefold()
        category = str(tag.get("category", "")).casefold()
        if category == "sexual content" or name in NSFW_TAGS:
            reasons.append("nsfw_tag:" + (name or category))
    return sorted(set(reasons))


def discovery_rejection(media, disc):
    if disc.get("exclude_nsfw", True) and nsfw_reasons(media):
        return "nsfw_metadata"
    year = int(media.get("seasonYear") or media.get("year") or 0)
    if disc.get("min_year") and year and year < int(disc["min_year"]):
        return "too_old"
    if disc.get("max_year") and year and year > int(disc["max_year"]):
        return "too_new"
    genres = {str(g).casefold() for g in (media.get("genres") or [])}
    excluded = {str(g).casefold() for g in (disc.get("excluded_genres") or [])}
    if genres & excluded:
        return "excluded_genre"
    episodes = int(media.get("episodes") or 0)
    if disc.get("max_episodes") and episodes and episodes > int(disc["max_episodes"]):
        return "too_many_episodes"
    return None


def recommendation_score(media, disc):
    score = float(media.get("averageScore") or media.get("score") or 0)
    popularity = min(float(media.get("popularity") or 0), 500000) / 25000
    trending = min(float(media.get("trending") or 0), 50000) / 5000
    favourites = min(float(media.get("favourites") or 0), 50000) / 5000
    year = int(media.get("seasonYear") or media.get("year") or 0)
    recency = max(0, min(10, (year - 2000) / 3)) if year else 0
    preferred = {str(g).casefold() for g in (disc.get("preferred_genres") or [])}
    genres = {str(g).casefold() for g in (media.get("genres") or [])}
    genre_fit = len(preferred & genres) * 12
    mode = disc.get("priority_mode", "balanced")
    weights = {
        "rating": (1.4, .2, .1, .1, .1),
        "popular": (.7, 1.8, .2, .5, .1),
        "trending": (.7, .5, 2.0, .2, .5),
        "recent": (.7, .4, .5, .2, 1.8),
        "balanced": (1.0, .8, .6, .4, .5),
    }.get(mode, (1.0, .8, .6, .4, .5))
    total = score * weights[0] + popularity * weights[1] + trending * weights[2]
    total += favourites * weights[3] + recency * weights[4] + genre_fit
    if media.get("status") == "FINISHED":
        total += 5
    return round(total, 2)


def discover_series(cfg, session):
    """Auto-track the top AniList-ranked series (the daemon then acquires them
    in priority order). Controlled by the `discover` config block."""
    disc = cfg.get("discover") or {}
    if not disc.get("enabled"):
        return 0
    media = anilist_top(
        sort=disc.get("sort", "SCORE_DESC"),
        count=min(50, max(int(disc.get("count", 15)) * 4, int(disc.get("count", 15)))),
        min_score=disc.get("min_score", 75),
        finished_only=disc.get("finished_only", True),
        session=session,
    )
    have_ids = {s.get("anilist_id") for s in cfg.get("series", [])}
    have_titles = {(s.get("title") or "").lower() for s in cfg.get("series", [])}
    added = 0
    safe_media = []
    for m in media:
        reason = discovery_rejection(m, disc)
        if reason:
            title = (m.get("title") or {}).get("romaji") or m.get("id")
            print(f"  discovery rejected [{title}]: {reason} ({', '.join(nsfw_reasons(m))})")
            continue
        m["recommendation_score"] = recommendation_score(m, disc)
        safe_media.append(m)
    safe_media.sort(key=lambda row: row["recommendation_score"], reverse=True)
    for m in safe_media[:int(disc.get("count", 15))]:
        titles = m.get("title") or {}
        title = titles.get("romaji") or titles.get("english") or titles.get("native")
        if not title or m.get("id") in have_ids or title.lower() in have_titles:
            continue
        entry = {
            "title": title,
            "anilist_id": m.get("id"),
            "subcategory": "eng",
            "quality": disc.get("quality", "1080p"),
            "group": disc.get("group", ""),
            "score": m.get("averageScore"),
            "popularity": m.get("popularity"),
            "status": m.get("status"),
            "year": m.get("seasonYear"),
            "genres": m.get("genres") or [],
            "is_adult": bool(m.get("isAdult")),
            "tags": m.get("tags") or [],
            "trending": m.get("trending") or 0,
            "favourites": m.get("favourites") or 0,
            "recommendation_score": m.get("recommendation_score"),
            "discovered": True,
        }
        entry["priority"] = round(series_priority(entry), 1)
        cfg.setdefault("series", []).append(entry)
        added += 1
    if added:
        persist_config(cfg)
        print(f"  discovered {added} new series from AniList ({disc.get('sort', 'SCORE_DESC')})")
    return added


def series_priority(s):
    """Higher = fetch first. Completed + highly rated + popular wins."""
    score = s.get("score") or 0                      # AniList averageScore 0-100
    pop = s.get("popularity") or 0                    # raw follower count
    finished = 20 if s.get("status") == "FINISHED" else 0
    return s.get("recommendation_score") or (finished + score + min(pop, 200000) / 20000)


def enrich_series_priority(cfg, session, force=False):
    """Fill in AniList score/popularity/status/priority for tracked series and
    persist them so the daemon and the web UI can rank acquisition."""
    changed = False
    for s in cfg.get("series", []):
        safety_cached = "is_adult" in s and "tags" in s and "genres" in s
        if not force and s.get("score") is not None and s.get("status") and safety_cached:
            blocked = bool((cfg.get("discover") or {}).get("exclude_nsfw", True) and nsfw_reasons(s))
            if blocked and s.get("acquisition_blocked") != "nsfw_metadata":
                s["acquisition_blocked"] = "nsfw_metadata"
                changed = True
            elif not blocked and s.pop("acquisition_blocked", None):
                changed = True
            s["recommendation_score"] = recommendation_score(s, cfg.get("discover") or {})
            newp = round(series_priority(s), 1)
            if s.get("priority") != newp:
                s["priority"] = newp
                changed = True
            continue
        meta = anilist_meta_for(s.get("title"), s.get("anilist_id"), session=session)
        if not meta:
            continue
        if meta.get("id") and not s.get("anilist_id"):
            s["anilist_id"] = meta["id"]
        s["score"] = meta.get("score")
        s["popularity"] = meta.get("popularity")
        s["status"] = meta.get("status")
        s.update({k: meta.get(k) for k in ("year", "format", "genres", "is_adult", "tags", "trending", "favourites")})
        if (cfg.get("discover") or {}).get("exclude_nsfw", True) and nsfw_reasons(s):
            s["acquisition_blocked"] = "nsfw_metadata"
        else:
            s.pop("acquisition_blocked", None)
        s["recommendation_score"] = recommendation_score(s, cfg.get("discover") or {})
        s["priority"] = round(series_priority(s), 1)
        changed = True
        time.sleep(0.3)
    if changed:
        persist_config(cfg)
    return changed


class Jimaku:
    def __init__(self, token, session=None):
        self.token = token
        self.s = session or requests.Session()
        if token:
            self.s.headers.update({"Authorization": token})

    def _get(self, path, **params):
        for _ in range(4):
            r = self.s.get(f"{JIMAKU_API}{path}", params=params, timeout=30)
            if r.status_code == 429:
                time.sleep(6)
                continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()

    def search_entry(self, query=None, anilist_id=None):
        params = {"anilist_id": anilist_id} if anilist_id else {"query": query}
        return self._get("/entries/search", **params)

    def files(self, entry_id):
        return self._get(f"/entries/{entry_id}/files")

    def download(self, url, dest):
        r = self.s.get(url, timeout=60)
        r.raise_for_status()
        Path(dest).write_bytes(r.content)


def fetch_jp_subs(series_title, series_dir: Path, cfg, anilist_id=None, session=None):
    token = cfg.get("jimaku_token")
    if not token:
        return
    j = Jimaku(token, session=session)
    try:
        entries = j.search_entry(query=series_title)
    except Exception as e:  # noqa
        print(f"    jimaku search failed: {e}")
        return
    if not entries:
        return
    seasons = {
        parse_episode(v.name)[0]
        for v in series_dir.rglob("*")
        if v.suffix.lower() in VIDEO_EXTS and ".web." not in v.name and ".part." not in v.name
    }
    configured_ids = {
        item.get("anilist_id") for item in cfg.get("series", [])
        if item.get("anilist_id")
    }
    if anilist_id:
        configured_ids.add(anilist_id)
    selected = select_jimaku_entries(entries, series_title, seasons, configured_ids)
    if not selected:
        print(f"    no season-safe Jimaku match for {series_title} (local seasons: {sorted(seasons)})")
        return

    sub_root = series_dir / ".subs_jp"
    sub_root.mkdir(parents=True, exist_ok=True)
    offsets = {}
    for season in sorted(seasons):
        prior = [
            ep for v in series_dir.rglob("*")
            if v.suffix.lower() in VIDEO_EXTS
            for parsed_season, ep in [parse_episode(v.name)]
            if parsed_season < season and ep is not None
        ]
        offsets[season] = max(prior, default=0) if season == 2 else sum(
            max((parse_episode(v.name)[1] or 0 for v in series_dir.rglob("*")
                 if v.suffix.lower() in VIDEO_EXTS and parse_episode(v.name)[0] == prior_season), default=0)
            for prior_season in seasons if prior_season < season
        )

    identities = []
    for entry in selected:
        entry_id = entry["id"]
        try:
            files = j.files(entry_id)
        except Exception as e:  # noqa
            print(f"    jimaku files failed for {entry_id}: {e}")
            continue
        sub_stage = sub_root / str(entry_id)
        sub_stage.mkdir(parents=True, exist_ok=True)
        for f in files:
            url, fname = f.get("url"), f.get("name", "")
            if not url:
                continue
            target = sub_stage / sanitize(fname)
            if target.exists():
                continue
            try:
                j.download(url, target)
                if target.suffix.lower() == ".zip":
                    try:
                        with zipfile.ZipFile(target) as z:
                            z.extractall(sub_stage)
                    except zipfile.BadZipFile:
                        pass
                time.sleep(0.3)
            except Exception as e:  # noqa
                print(f"    sub dl failed {fname}: {e}")
        target_season = entry["target_season"]
        _pair_subs(
            series_dir, sub_stage, target_season=target_season,
            episode_offset=offsets.get(target_season, 0), overwrite=True,
        )
        identities.append({
            "entry_id": entry_id,
            "anilist_id": entry.get("anilist_id"),
            "name": entry.get("name"),
            "english_name": entry.get("english_name"),
            "target_season": target_season,
        })
    if identities:
        (series_dir / ".animepi_identity.json").write_text(
            json.dumps({"series": series_title, "entries": identities}, indent=2, ensure_ascii=False)
        )


def _pair_subs(series_dir: Path, sub_stage: Path, target_season=None,
               episode_offset=0, overwrite=False):
    videos = {}
    for v in series_dir.rglob("*"):
        if v.suffix.lower() in VIDEO_EXTS and ".web." not in v.name and ".part." not in v.name:
            season, ep = parse_episode(v.name)
            if ep is not None:
                videos[(season, ep)] = v
    matches = {}
    for sub in sub_stage.rglob("*"):
        if sub.suffix.lower() not in SUB_EXTS:
            continue
        parsed_season, ep = parse_episode(sub.name)
        if ep is None:
            continue
        seasons = [target_season] if target_season is not None else [parsed_season]
        for season in seasons:
            episode_options = [(ep, 0)]
            if episode_offset and ep > episode_offset:
                episode_options.append((ep - episode_offset, 1))
            for local_ep, mapping_rank in episode_options:
                video = videos.get((season, local_ep))
                if not video:
                    continue
                ext_rank = {".srt": 0, ".ass": 1, ".ssa": 2, ".vtt": 3}.get(sub.suffix.lower(), 9)
                rank = (mapping_rank, ext_rank, len(sub.name), sub.name.casefold())
                if video not in matches or rank < matches[video][0]:
                    matches[video] = (rank, sub)
                break
    for video, (_, sub) in matches.items():
        paired = video.with_suffix(f".ja{sub.suffix.lower()}")
        if overwrite:
            for ext in SUB_EXTS:
                existing = video.with_suffix(f".ja{ext}")
                if existing != paired and existing.exists():
                    existing.unlink()
        if overwrite or not paired.exists():
            shutil.copy2(sub, paired)


# ===========================================================================
# Organize
# ===========================================================================

def organize_drop(cfg, session=None):
    drop = Path(cfg["drop_dir"])
    lib = Path(cfg["library_dir"])
    if not drop.exists():
        return []
    touched = set()
    files = [p for p in drop.rglob("*")
             if p.suffix.lower() in VIDEO_EXTS | SUB_EXTS and ".part" not in p.name]
    for p in sorted(files):
        # skip files still being written (client temp files / recent mtime)
        if p.suffix == ".!qB" or (time.time() - p.stat().st_mtime) < 30:
            continue
        series = clean_series_name(p.name)
        season, ep = parse_episode(p.name)
        if ep is None:
            continue
        series_c = sanitize(series)
        dest_dir = lib / series_c / f"Season {season:02d}"
        if p.suffix.lower() in VIDEO_EXTS:
            new = f"{series_c} - S{season:02d}E{ep:02d}{p.suffix.lower()}"
        else:
            low = p.name.lower()
            lang = ".en" if any(t in low for t in ("eng", ".en.", "_en", "english")) else \
                   (".ja" if any(t in low for t in ("jpn", ".ja.", "japanese")) else "")
            new = f"{series_c} - S{season:02d}E{ep:02d}{lang}{p.suffix.lower()}"
        dest = dest_dir / new
        if dest.exists():
            continue
        try:
            safe_move(p, dest)
            print(f"  organized: {new}")
            touched.add(series_c)
        except Exception as e:  # noqa
            print(f"  move failed {p.name}: {e}")
    return list(touched)


# ===========================================================================
# Manifest for the custom frontend
# ===========================================================================

def build_manifest(cfg):
    """Scan the library and emit manifest.json: series -> seasons -> episodes,
    each episode carrying its video URL-path plus any en/ja sub paths.
    Paths are relative to library_dir so your frontend can serve them however."""
    lib = Path(cfg["library_dir"])
    manifest = {"schema_version": 2, "generated": int(time.time()), "series": []}
    if not lib.exists():
        return manifest

    for series_dir in sorted(p for p in lib.iterdir() if p.is_dir()):
        seasons = {}
        for v in series_dir.rglob("*"):
            if v.suffix.lower() not in VIDEO_EXTS:
                continue
            if is_generated_video(v):
                continue
            season, ep = parse_episode(v.name)
            if ep is None:
                continue
            subs = {}
            subtitle_tracks = []
            for tag in ("en", "ja"):
                for ext in SUB_EXTS:
                    cand = v.with_suffix(f".{tag}{ext}")
                    if cand.exists():
                        relative_sub = str(cand.relative_to(lib))
                        subs[tag] = relative_sub
                        sub_stat = cand.stat()
                        track_id = hashlib.sha256(
                            f"{relative_sub}\0{sub_stat.st_size}\0{sub_stat.st_mtime_ns}".encode()
                        ).hexdigest()[:32]
                        subtitle_tracks.append({
                            "id": track_id, "key": tag, "language": tag,
                            "path": relative_sub, "format": cand.suffix.lower().lstrip("."),
                        })
                        break
            stat = v.stat()
            digest = hashlib.sha256(str(stat.st_size).encode())
            with v.open("rb") as handle:
                digest.update(handle.read(64 * 1024))
                if stat.st_size > 64 * 1024:
                    handle.seek(max(0, stat.st_size - 64 * 1024))
                    digest.update(handle.read(64 * 1024))
            episode_id = digest.hexdigest()[:32]
            seasons.setdefault(season, []).append({
                "episode": ep,
                "episode_id": episode_id,
                "video": str(v.relative_to(lib)),
                "subs": subs,
                "subtitle_tracks": subtitle_tracks,
                "source": {
                    "id": episode_id, "container": v.suffix.lower().lstrip("."),
                    "size": stat.st_size,
                },
            })
        if not seasons:
            continue
        manifest["series"].append({
            "title": series_dir.name,
            "seasons": [
                {"season": s, "episodes": sorted(eps, key=lambda e: e["episode"])}
                for s, eps in sorted(seasons.items())
            ],
        })

    out = Path(cfg["manifest"])
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(manifest, indent=2))
    tmp.replace(out)
    print(f"  manifest -> {out} ({len(manifest['series'])} series)")
    return manifest


# ===========================================================================
# Cycles
# ===========================================================================

def parse_transmission_items(out):
    """Parse the fast list view without depending on variable-width size/ETA columns."""
    items = []
    for raw in out.splitlines():
        head = re.match(r"\s*(\d+)\s+(\S+)\s+", raw)
        if not head:
            continue
        done = head.group(2)
        status = re.search(
            r"\s{2,}(Idle|Queued|Stopped|Seeding|Downloading|Up & Down|Checking|Will Verify|Download Pending|Seed Pending)\s+(.+)$",
            raw,
        )
        try:
            percent = float(done.rstrip("%")) if done.endswith("%") else 0.0
        except ValueError:
            percent = 0.0
        items.append({
            "id": head.group(1),
            "percent": percent,
            "state": status.group(1) if status else "",
            "name": status.group(2).strip() if status else "",
        })
    return items


def transmission_items():
    """Return enough Transmission state for queue caps and episode deduping."""
    try:
        out = subprocess.check_output(
            ["transmission-remote", "127.0.0.1:9091", "-l"],
            text=True, stderr=subprocess.STDOUT, timeout=15,
        )
    except Exception as exc:
        print(f"  ! Transmission queue inspection failed closed: {exc}")
        return None
    return parse_transmission_items(out)


def episode_key(name):
    season, episode = parse_episode(name or "")
    return (season, episode) if episode is not None else None


def existing_episode_keys(cfg, series, transmission):
    keys = set()
    aliases = title_aliases(series)
    library = Path(cfg["library_dir"])
    if library.exists():
        for path in library.rglob("*"):
            if path.suffix.lower() in VIDEO_EXTS and any(alias in normalize_release(str(path)) for alias in aliases):
                key = episode_key(path.name)
                if key:
                    keys.add(key)
    for item in transmission:
        name = item.get("name", "")
        if title_matches(name, series):
            key = episode_key(name)
            if key:
                keys.add(key)
    return keys


def select_torrents(results, series, cfg):
    """Classify every result, then keep one highest-seeded accepted result per episode."""
    records = []
    accepted_by_episode = {}
    for torrent in results:
        status, reason = classify_candidate(torrent, series, cfg)
        record = candidate_record(torrent, series, status, reason)
        record["_torrent"] = torrent
        if status == "accepted":
            key = episode_key(record["name"])
            if key in accepted_by_episode:
                previous = accepted_by_episode[key]
                if record["playback_preference"] > previous["playback_preference"]:
                    previous["status"] = "rejected"
                    previous["reason"] = "less_browser_compatible_duplicate"
                    accepted_by_episode[key] = record
                else:
                    record["status"] = "rejected"
                    record["reason"] = "duplicate_candidate"
            else:
                accepted_by_episode[key] = record
        records.append(record)
    return records


def poll_cycle(cfg, state, session, dry_run=False):
    client = None
    if not dry_run and not cfg.get("no_client"):
        try:
            client = torrent_client(cfg, session)
        except Exception as e:  # noqa
            print(f"  torrent client unavailable ({e}); falling back to .magnet files.")
    magnet_dir = Path(cfg["drop_dir"]) / "_magnets"

    # Optionally auto-track top AniList-ranked series, then rank acquisition:
    # completed + highly rated + popular first, with an optional quality gate.
    if not dry_run:
        discover_series(cfg, session)
        enrich_series_priority(cfg, session)
    min_score = cfg.get("acquire_min_score", 0) or 0
    ordered = sorted(cfg.get("series", []), key=series_priority, reverse=True)
    policy = cfg.get("acquisition") or DEFAULT_ACQUISITION
    max_per_series = max(1, int(policy.get("max_per_series", 2) or 2))
    max_pending = max(1, int(policy.get("max_pending_global", 8) or 8))
    max_daily_series = min(3, max(1, int(policy.get("max_new_series_per_day", 2) or 2)))
    budget_day, daily_counts = daily_acquisition_counts(state)
    transmission = transmission_items()
    if transmission is None:
        print("  ! poll aborted: unable to verify the current Transmission queue")
        return {"generated": int(time.time()), "dry_run": bool(dry_run), "aborted": "queue_unverified"}
    pending = sum(1 for item in transmission if item.get("percent", 0) < 100)
    all_records = []

    for series in ordered:
        title = series["title"]
        if series.get("enabled") is False:
            print(f"  [{title}] skipped: source disabled")
            continue
        if title not in daily_counts and len(daily_counts) >= max_daily_series:
            print(f"  [{title}] deferred: daily series limit {max_daily_series} reached")
            continue
        if daily_counts.get(title, 0) >= max_per_series:
            print(f"  [{title}] deferred: daily per-series limit {max_per_series} reached")
            continue
        if series.get("acquisition_blocked") == "nsfw_metadata" or (
            (cfg.get("discover") or {}).get("exclude_nsfw", True) and nsfw_reasons(series)
        ):
            print(f"  [{title}] skipped: nsfw_metadata")
            continue
        if min_score and (series.get("score") or 0) < min_score:
            print(f"  [{title}] skipped: score {series.get('score')} < acquire_min_score {min_score}")
            continue
        seen = set(state["seen"].get(title, []))
        results = nyaa_search(series.get("query") or title, subcategory=series.get("subcategory", "eng"),
                              session=session)
        candidates = select_torrents(results, series, cfg)
        existing = existing_episode_keys(cfg, series, transmission)
        new = 0
        budgeted = 0
        for candidate in candidates:
            t = candidate.pop("_torrent")
            tid = str(torrent_field(t, "id", "torrent_id") or
                      torrent_field(t, "magnet", "magnetLink") or t.get("name", ""))
            key = episode_key(candidate["name"])
            if candidate["status"] == "rejected":
                pass
            elif tid in seen:
                candidate["status"] = "rejected"
                candidate["reason"] = "already_seen"
            elif key and key in existing:
                candidate["status"] = "rejected"
                candidate["reason"] = "duplicate_episode"
            elif candidate["status"] == "accepted" and pending >= max_pending:
                candidate["reason"] = "queue_full"
                candidate["action"] = "deferred"
            elif candidate["status"] == "accepted" and daily_counts.get(title, 0) + budgeted >= max_per_series:
                candidate["reason"] = "daily_series_item_limit"
                candidate["action"] = "deferred"
            elif dry_run and candidate["status"] == "accepted":
                candidate["action"] = "preview"
            elif candidate["status"] != "accepted":
                pass
            elif not candidate.get("magnet"):
                candidate["status"] = "rejected"
                candidate["reason"] = "missing_magnet"
            elif client:
                try:
                    client.add_magnet(candidate["magnet"])
                    candidate["action"] = "queued"
                except Exception as e:  # noqa
                    candidate["status"] = "needs_review"
                    candidate["reason"] = "client_error"
                    candidate["detail"] = str(e)
            else:
                magnet_dir.mkdir(parents=True, exist_ok=True)
                (magnet_dir / f"{sanitize(tid)[:60]}.magnet").write_text(candidate["magnet"])
                candidate["action"] = "magnet_saved"

            if candidate.get("action") in ("queued", "magnet_saved"):
                seen.add(tid)
                if key:
                    existing.add(key)
                pending += 1
                new += 1
                budgeted += 1
            elif candidate.get("action") == "preview":
                budgeted += 1
            all_records.append(candidate)

        if budgeted:
            daily_counts[title] = daily_counts.get(title, 0) + budgeted
        if new:
            print(f"  [{title}] queued {new} new torrent(s)")
        if not dry_run:
            state["seen"][title] = list(seen)

    state["candidates"] = all_records[-2000:]
    state["candidate_scan"] = {
        "generated": int(time.time()),
        "dry_run": bool(dry_run),
        "counts": {
            status: sum(1 for row in all_records if row.get("status") == status)
            for status in ("accepted", "rejected", "needs_review")
        },
    }
    if not dry_run:
        state["daily_acquisition"] = {"date": budget_day, "series": daily_counts}
    save_state(cfg, state)
    return state["candidate_scan"]


def approve_candidate(cfg, state, candidate_key, session):
    candidate = next((row for row in state.get("candidates", []) if row.get("id") == candidate_key), None)
    if not candidate:
        raise ValueError("candidate not found; run a preview first")
    series = next((row for row in cfg.get("series", []) if row.get("title") == candidate.get("series")), None)
    if not series:
        raise ValueError("tracked series no longer exists")
    torrent = {
        "name": candidate.get("name", ""),
        "id": candidate.get("torrent_id", ""),
        "magnet": candidate.get("magnet", ""),
        "_subcategory_verified": True,
    }
    status, reason = classify_candidate(torrent, series, cfg, manual=True)
    if status != "accepted":
        candidate.update({"status": status, "reason": reason})
        save_state(cfg, state)
        raise ValueError(f"candidate cannot be approved: {reason}")
    if not candidate.get("magnet"):
        raise ValueError("candidate has no magnet")

    policy = cfg.get("acquisition") or DEFAULT_ACQUISITION
    transmission = transmission_items()
    if transmission is None:
        raise ValueError("cannot verify the current Transmission queue")
    pending = sum(1 for item in transmission if item.get("percent", 0) < 100)
    if pending >= int(policy.get("max_pending_global", 8) or 8):
        raise ValueError("global pending queue limit reached")

    client = torrent_client(cfg, session)
    if client is None:
        raise ValueError("torrent client is disabled")
    client.add_magnet(candidate["magnet"])
    candidate.update({"status": "accepted", "reason": reason, "action": "queued"})
    tid = candidate.get("torrent_id") or candidate.get("magnet")
    state.setdefault("seen", {}).setdefault(series["title"], []).append(str(tid))
    save_state(cfg, state)
    return candidate


def _tracked_for_dir(cfg, dir_name):
    """Map a sanitized library directory name back to its tracked series entry."""
    target = normalize_series_identity(dir_name)
    exact = [s for s in cfg.get("series", []) if normalize_series_identity(s.get("title")) == target]
    if exact:
        return exact[0]
    target_base = re.sub(r"\b(?:19|20)\d{2}\b|\bseason\s*\d+\b|\bs\s*\d+\b", "", target).strip()
    matches = []
    for series in cfg.get("series", []):
        value = normalize_series_identity(series.get("title"))
        base = re.sub(r"\b(?:19|20)\d{2}\b|\bseason\s*\d+\b|\bs\s*\d+\b", "", value).strip()
        if base and (base == target_base or base in target_base or target_base in base):
            matches.append(series)
    return matches[0] if len(matches) == 1 else None


def run_postprocess(cfg, session, scope_dirs=None, full=False):
    """The full 'make it watchable' chain, run after new files land (scoped to
    the touched series) or on a periodic full sweep (whole library, idempotent):

        embedded subtitle tracks  ->  sidecar files + WebVTT
        jimaku                    ->  Japanese subtitle tracks
        convert                   ->  WebVTT for every sidecar
        canonical migration       ->  one verified browser-playable MP4
        AniList                   ->  cover art / metadata
        manifest                  ->  rewrite manifest.json
    """
    lib = Path(cfg["library_dir"])
    roots = None if full else [Path(d) for d in (scope_dirs or [])]
    if not full and not roots:
        return
    try:
        import animepi_subs
        import animepi_media
    except Exception as e:  # noqa
        print(f"  postprocess unavailable: {e}")
        return

    # 1. Queue canonical migration. The low-priority conversion worker owns the
    #    CPU-heavy pass, so acquisition and subtitle extraction stay responsive.
    try:
        animepi_media.build_web_copies(cfg, roots=roots)
    except Exception as e:  # noqa
        print(f"  media conversion error: {e}")

    # 2. Embedded subtitle tracks -> sidecar files (+ VTT).
    try:
        animepi_subs.extract_embedded_subs(cfg, roots=roots, rebuild=False)
    except Exception as e:  # noqa
        print(f"  extract subs error: {e}")

    # 3. Japanese subtitles from jimaku.
    if cfg.get("jimaku_token") and not full:
        dirs = [p for p in lib.iterdir() if p.is_dir()] if full else roots
        for d in dirs:
            tracked = _tracked_for_dir(cfg, d.name)
            title = tracked["title"] if tracked else d.name
            anilist = tracked.get("anilist_id") if tracked else None
            try:
                print(f"  fetching JP subs for {title}...")
                fetch_jp_subs(title, d, cfg, anilist_id=anilist, session=session)
            except Exception as e:  # noqa
                print(f"  jimaku {title} error: {e}")

    # 4. Make sure every SRT/ASS sidecar has a browser-readable VTT.
    try:
        animepi_subs.convert_existing_sidecars(cfg, roots=roots, rebuild=False)
    except Exception as e:  # noqa
        print(f"  convert subs error: {e}")

    # 5. AniList cover art / metadata.
    try:
        import animepi_web
        app_state = animepi_web.load_state(cfg)
        if app_state.get("settings", {}).get("allow_anilist", True):
            animepi_web.refresh_artwork(cfg, app_state, only_missing=not full)
    except Exception as e:  # noqa
        print(f"  artwork error: {e}")

    # 6. Rewrite the manifest the frontend reads.
    build_manifest(cfg)


def watch_cycle(cfg, session):
    touched = organize_drop(cfg, session=session)
    if touched:
        lib = Path(cfg["library_dir"])
        run_postprocess(cfg, session, scope_dirs=[lib / t for t in touched])
    return touched


# ===========================================================================
# CLI
# ===========================================================================

def main():
    ap = argparse.ArgumentParser(description="Raspberry Pi anime fetch/organize daemon")
    ap.add_argument("--config", default=os.environ.get("ANIMEPI_CONFIG", DEFAULT_CONFIG))
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="write a template config file")
    sub.add_parser("poll", help="one fetch cycle")
    sub.add_parser("preview", help="classify candidates without touching Transmission")
    sub.add_parser("watch", help="one organize + subs + manifest pass")
    sub.add_parser("postprocess", help="full-library subs + web copies + art + manifest")
    sub.add_parser("daemon", help="run poll + watch loops forever")
    sub.add_parser("manifest", help="rebuild manifest.json only")

    ap_add = sub.add_parser("add", help="add a series to track")
    ap_add.add_argument("title")
    ap_add.add_argument("--anilist-id", type=int, default=None)
    ap_add.add_argument("--subcategory", default="eng")
    ap_add.add_argument("--quality", default="1080p")
    ap_add.add_argument("--group", default="")

    ap_approve = sub.add_parser("approve", help="manually approve a held candidate")
    ap_approve.add_argument("candidate_id")

    args = ap.parse_args()

    if args.cmd == "init":
        write_template(args.config)
        return

    cfg = load_config(args.config)
    session = requests.Session()

    if args.cmd == "add":
        p = Path(args.config)
        data = json.loads(p.read_text())
        aid = args.anilist_id or anilist_id_for(args.title, session=session)
        data.setdefault("series", []).append({
            "title": args.title, "anilist_id": aid,
            "subcategory": args.subcategory, "quality": args.quality,
            "group": args.group,
        })
        p.write_text(json.dumps(data, indent=2))
        print(f"Tracking '{args.title}' (anilist {aid}).")

    elif args.cmd == "poll":
        poll_cycle(cfg, load_state(cfg), session)

    elif args.cmd == "preview":
        scan = poll_cycle(cfg, load_state(cfg), session, dry_run=True)
        print(json.dumps(scan, indent=2))

    elif args.cmd == "approve":
        candidate = approve_candidate(cfg, load_state(cfg), args.candidate_id, session)
        print(f"Queued approved candidate: {candidate['name']}")

    elif args.cmd == "watch":
        watch_cycle(cfg, session)

    elif args.cmd == "manifest":
        build_manifest(cfg)

    elif args.cmd == "postprocess":
        run_postprocess(cfg, session, full=True)

    elif args.cmd == "daemon":
        state = load_state(cfg)
        last_poll = 0
        last_sweep = 0
        poll_iv = cfg.get("poll_interval", 1800)
        watch_iv = cfg.get("watch_interval", 60)
        sweep_iv = cfg.get("sweep_interval", 1800)
        print(f"daemon up: poll {poll_iv}s, watch {watch_iv}s, full sweep {sweep_iv}s")
        while True:
            try:
                now = time.time()
                if now - last_poll >= poll_iv:
                    print("[poll]")
                    poll_cycle(cfg, state, session)
                    last_poll = now
                watch_cycle(cfg, session)
                # Periodic (and startup) full sweep heals the whole library:
                # anything unconverted, missing subs, or missing art gets fixed.
                if now - last_sweep >= sweep_iv:
                    print("[sweep] full library postprocess")
                    run_postprocess(cfg, session, full=True)
                    last_sweep = now
            except KeyboardInterrupt:
                print("\nbye")
                break
            except Exception as e:  # noqa
                print(f"cycle error (continuing): {e}")
            time.sleep(watch_iv)


if __name__ == "__main__":
    main()

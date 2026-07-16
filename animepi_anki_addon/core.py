"""Pure helpers for the AnimePi Anki add-on."""

import ipaddress
import re
from urllib.parse import urlparse


ADDON_VERSION = "0.2.0"
PROTOCOL_VERSION = 2
MANAGED_MODEL = "AnimePi Immersion"
MANAGED_DECK = "AnimePi Immersion"
MANAGED_FIELDS = (
    "Sentence", "Expression", "Reading", "Meaning", "Audio", "Image",
    "Source", "Episode", "Timestamp", "AnimePiID",
)
OVERLAP_MS = 7 * 24 * 60 * 60 * 1000
MAX_BATCH = 1000


def validate_base_url(value):
    value = str(value or "").strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Enter a valid AnimePi http or https URL.")
    if parsed.scheme == "http":
        try:
            host = ipaddress.ip_address(parsed.hostname)
            allowed = host.is_private or host.is_loopback
        except ValueError:
            allowed = parsed.hostname == "localhost" or parsed.hostname.endswith(".local")
        if not allowed:
            raise ValueError("Plain HTTP is allowed only for private LAN addresses.")
    return value


def animepi_id_from_tags(tags):
    match = re.search(r"(?:^|\s)animepi::id::([a-f0-9]{32})(?:\s|$)", str(tags or ""))
    return match.group(1) if match else ""


def review_payload(row):
    revlog_id, card_id, ease, interval, previous_interval, duration_ms, review_type, tags = row
    return {
        "revlog_id": int(revlog_id),
        "card_id": int(card_id),
        "timestamp": int(revlog_id) // 1000,
        "rating": int(ease),
        "interval": int(interval),
        "previous_interval": int(previous_interval),
        "duration_ms": max(0, min(60000, int(duration_ms))),
        "review_type": int(review_type),
        "animepi_id": animepi_id_from_tags(tags),
    }


def scan_floor(watermark):
    return max(0, int(watermark or 0) - OVERLAP_MS)


def merge_config(config):
    base = {
        "base_url": "", "token": "", "device_id": "",
        "telemetry_scope": "animepi", "japanese_searches": ["tag:animepi"],
        "watermark": 0, "enabled": True,
    }
    base.update(config or {})
    if base["telemetry_scope"] not in ("animepi", "japanese", "all"):
        base["telemetry_scope"] = "japanese"
    return base

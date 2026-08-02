#!/usr/bin/env python3
"""Rebuild AnimePi's browser-media compatibility index."""

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import animepi


CANONICAL_VIDEO = "h264"
CANONICAL_AUDIO = {"", "aac"}
MEDIA_INDEX_VERSION = 1
MEDIA_SUMMARY_CACHE = {}


def inspect(path):
    output = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_streams", "-show_format", str(path),
        ],
        text=True,
    )
    return json.loads(output)


def select_audio_stream(streams):
    def rank(stream):
        tags = stream.get("tags") or {}
        language = str(tags.get("language") or "").casefold().split("-", 1)[0]
        title = str(tags.get("title") or "").casefold()
        japanese = language in {"ja", "jpn"} or "japanese" in title
        default = bool((stream.get("disposition") or {}).get("default"))
        return (not japanese, not default, int(stream.get("index") or 0))

    return sorted(streams, key=rank)[0] if streams else {}


def media_summary(path):
    path = Path(path)
    stat = path.stat()
    cache_key = str(path.resolve())
    signature = (stat.st_mtime_ns, stat.st_size)
    cached = MEDIA_SUMMARY_CACHE.get(cache_key)
    if cached and cached[0] == signature:
        return dict(cached[1])
    info = inspect(path)
    streams = info.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), {})
    audio = select_audio_stream([
        stream for stream in streams if stream.get("codec_type") == "audio"
    ])
    summary = {
        "video": video.get("codec_name", ""),
        "video_tag": video.get("codec_tag_string", ""),
        "audio": audio.get("codec_name", ""),
        "pix_fmt": video.get("pix_fmt", ""),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
    }
    if len(MEDIA_SUMMARY_CACHE) >= 4096:
        MEDIA_SUMMARY_CACHE.clear()
    MEDIA_SUMMARY_CACHE[cache_key] = (signature, summary)
    return dict(summary)


def verified_media_entry(path, summary=None):
    path = Path(path)
    stat = path.stat()
    summary = summary or media_summary(path)
    return {
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "playable": True,
        "reason": "ready",
        "video_codec": summary.get("video", ""),
        "audio_codec": summary.get("audio", ""),
        "pixel_format": summary.get("pix_fmt", ""),
        "codec_tag": summary.get("video_tag", ""),
        "width": int(summary.get("width") or 0),
        "height": int(summary.get("height") or 0),
        "verified_at": int(time.time()),
    }


def rebuild_media_index(cfg):
    """Probe MP4 media once and atomically rebuild the compatibility index."""
    library = Path(cfg["library_dir"]).resolve()
    items = {}
    checked = rejected = 0
    for path in sorted(library.rglob("*.mp4")):
        if not path.is_file() or ".part." in path.name or path.name.endswith(".part.mp4"):
            continue
        checked += 1
        try:
            summary = media_summary(path)
            ready = (
                summary.get("video") == CANONICAL_VIDEO
                and summary.get("audio") in CANONICAL_AUDIO
                and summary.get("pix_fmt") == "yuv420p"
            )
            if not ready:
                rejected += 1
                continue
            items[str(path.relative_to(library))] = verified_media_entry(path, summary)
        except Exception:
            rejected += 1
    index = {"version": MEDIA_INDEX_VERSION, "updated": int(time.time()), "items": items}
    with Path("/tmp/animepi-media-index.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        destination = library / ".animepi_media_index.json"
        temporary = destination.with_suffix(destination.suffix + ".tmp")
        temporary.write_text(json.dumps(index, separators=(",", ":")), encoding="utf-8")
        temporary.replace(destination)
    return {"checked": checked, "verified": len(items), "rejected": rejected}


def main():
    parser = argparse.ArgumentParser(description="Rebuild AnimePi's verified media index.")
    parser.add_argument(
        "--config",
        default=os.environ.get("ANIMEPI_CONFIG", "/home/pi/animepi/animepi.config.json"),
    )
    parser.add_argument("--reindex", action="store_true", help="Probe library MP4 files.")
    args = parser.parse_args()
    if not args.reindex:
        parser.error("the only supported operation is --reindex")
    if not shutil.which("ffprobe"):
        raise SystemExit("ffprobe is required")
    print(json.dumps(rebuild_media_index(animepi.load_config(args.config)), sort_keys=True))


if __name__ == "__main__":
    main()

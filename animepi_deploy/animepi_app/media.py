"""Non-destructive browser rendition pipeline."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import shutil
import subprocess
import time
from pathlib import Path


PROFILES = (
    {"name": "720p-superfast", "height": 720, "preset": "superfast", "crf": 23},
    {"name": "540p-veryfast", "height": 540, "preset": "veryfast", "crf": 22},
    {"name": "480p-veryfast", "height": 480, "preset": "veryfast", "crf": 21},
    {"name": "480p-ultrafast", "height": 480, "preset": "ultrafast", "crf": 21},
)


def cpu_temperature_c():
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def probe(path):
    result = subprocess.run([
        "ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path),
    ], check=True, capture_output=True, text=True, timeout=30)
    payload = json.loads(result.stdout)
    streams = payload.get("streams") or []
    video = next((item for item in streams if item.get("codec_type") == "video"), {})
    audios = [item for item in streams if item.get("codec_type") == "audio"]
    audio = next((item for item in audios if str((item.get("tags") or {}).get("language", "")).lower() in ("ja", "jpn")),
                 next((item for item in audios if (item.get("disposition") or {}).get("default")), audios[0] if audios else {}))
    fmt = payload.get("format") or {}
    return {
        "container": Path(path).suffix.lower().lstrip("."),
        "video_codec": str(video.get("codec_name") or ""),
        "video_tag": str(video.get("codec_tag_string") or ""),
        "pixel_format": str(video.get("pix_fmt") or ""),
        "profile": str(video.get("profile") or ""),
        "level": int(video.get("level") or 0),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "audio_codec": str(audio.get("codec_name") or ""),
        "audio_index": audio.get("index"),
        "audio_language": str((audio.get("tags") or {}).get("language") or ""),
        "duration": float(fmt.get("duration") or 0),
        "start_time": float(fmt.get("start_time") or 0),
        "bit_rate": int(fmt.get("bit_rate") or 0),
    }


def source_fingerprint(path):
    path = Path(path)
    stat = path.stat()
    digest = hashlib.sha256(f"{stat.st_size}\0{stat.st_mtime_ns}".encode())
    with path.open("rb") as handle:
        digest.update(handle.read(1024 * 1024))
        if stat.st_size > 1024 * 1024:
            handle.seek(max(0, stat.st_size - 1024 * 1024))
            digest.update(handle.read(1024 * 1024))
    return digest.hexdigest()


def direct_playable(summary):
    return (
        summary.get("container") in ("mp4", "m4v")
        and summary.get("video_codec") == "h264"
        and summary.get("pixel_format") == "yuv420p"
        and summary.get("audio_codec") in ("", "aac")
    )


def rendition_mode(summary, allow_hevc=False):
    if direct_playable(summary):
        return "direct"
    if summary.get("video_codec") == "h264" and summary.get("pixel_format") == "yuv420p":
        return "remux"
    if allow_hevc and summary.get("video_codec") == "hevc" and summary.get("pixel_format") in ("yuv420p", "yuv420p10le"):
        return "hevc-remux"
    return "transcode"


class MediaRepository:
    def __init__(self, database, library_dir, cache_dir=None):
        self.database = database
        self.library_dir = Path(library_dir).resolve()
        self.cache_dir = Path(cache_dir).resolve() if cache_dir else self.library_dir.parent / ".animepi_renditions"

    def resolve(self, relative_path):
        path = (self.library_dir / str(relative_path)).resolve()
        path.relative_to(self.library_dir)
        if not path.is_file():
            raise FileNotFoundError(relative_path)
        return path

    def register_source(self, relative_path):
        path = self.resolve(relative_path)
        fingerprint = source_fingerprint(path)
        source_id = hashlib.sha256(f"{relative_path}\0{fingerprint}".encode()).hexdigest()[:32]
        summary = probe(path)
        now = int(time.time())
        with self.database.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT id FROM media_sources WHERE relative_path=?", (relative_path,)).fetchone()
            if existing and existing["id"] != source_id:
                conn.execute("DELETE FROM media_sources WHERE id=?", (existing["id"],))
            conn.execute(
                """INSERT INTO media_sources(id,relative_path,fingerprint,probe,timeline_origin_ms,updated_at)
                   VALUES(?,?,?,?,?,?) ON CONFLICT(relative_path) DO UPDATE SET
                   fingerprint=excluded.fingerprint,probe=excluded.probe,
                   timeline_origin_ms=excluded.timeline_origin_ms,updated_at=excluded.updated_at""",
                (source_id, relative_path, fingerprint, json.dumps(summary), int(summary["start_time"] * 1000), now),
            )
        return {"id": source_id, "relative_path": relative_path, "fingerprint": fingerprint, "probe": summary,
                "timeline_origin_ms": int(summary["start_time"] * 1000)}

    def source(self, source_id):
        with self.database.connect() as conn:
            row = conn.execute("SELECT * FROM media_sources WHERE id=?", (source_id,)).fetchone()
        if not row:
            return None
        value = dict(row)
        value["probe"] = json.loads(value["probe"])
        return value

    def request(self, relative_path, profile=None, allow_hevc=False):
        source = self.register_source(relative_path)
        mode = rendition_mode(source["probe"], allow_hevc=allow_hevc)
        if mode == "direct":
            return {"state": "ready", "ready": True, "mode": mode, "source_id": source["id"],
                    "url": f"/media/{relative_path}", "playback": source["probe"], "timeline_origin_ms": source["timeline_origin_ms"]}
        profile = "copy" if mode in ("remux", "hevc-remux") else (profile or PROFILES[0]["name"])
        rendition_id = hashlib.sha256(f"{source['id']}\0{profile}\0{mode}".encode()).hexdigest()[:32]
        directory = self.cache_dir / rendition_id
        now = int(time.time())
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                """INSERT INTO renditions(id,source_id,profile,mode,status,directory,created_at,updated_at,last_accessed)
                   VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(source_id,profile,mode) DO UPDATE SET
                   last_accessed=excluded.last_accessed,
                   status=CASE WHEN renditions.status IN ('failed','evicted') THEN 'queued' ELSE renditions.status END,
                   error=CASE WHEN renditions.status IN ('failed','evicted') THEN NULL ELSE renditions.error END""",
                (rendition_id, source["id"], profile, mode, "queued", str(directory), now, now, now),
            )
            row = conn.execute("SELECT * FROM renditions WHERE id=?", (rendition_id,)).fetchone()
        return self.public_rendition(dict(row), source)

    def status(self, relative_path, profile=None, allow_hevc=False):
        source = self.register_source(relative_path)
        mode = rendition_mode(source["probe"], allow_hevc=allow_hevc)
        if mode == "direct":
            return {"state": "ready", "ready": True, "mode": mode, "source_id": source["id"],
                    "url": f"/media/{relative_path}", "playback": source["probe"],
                    "timeline_origin_ms": source["timeline_origin_ms"]}
        selected = "copy" if mode in ("remux", "hevc-remux") else (profile or PROFILES[0]["name"])
        rendition_id = hashlib.sha256(f"{source['id']}\0{selected}\0{mode}".encode()).hexdigest()[:32]
        existing = self.get(rendition_id)
        if existing:
            return existing
        return {
            "id": rendition_id, "source_id": source["id"], "profile": selected, "mode": mode,
            "state": "idle", "ready": False, "progress": 0, "speed": 0, "error": None, "url": None,
            "timeline_origin_ms": source["timeline_origin_ms"], "playback": source["probe"],
        }

    def get(self, rendition_id):
        with self.database.connect() as conn:
            row = conn.execute("SELECT * FROM renditions WHERE id=?", (rendition_id,)).fetchone()
        if not row:
            return None
        source = self.source(row["source_id"])
        return self.public_rendition(dict(row), source)

    def queued(self):
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE renditions SET status='interrupted' WHERE status IN ('running','streaming') AND updated_at<?",
                (int(time.time()) - 120,),
            )
            row = conn.execute(
                "SELECT * FROM renditions WHERE status IN ('queued','interrupted') ORDER BY created_at LIMIT 1"
            ).fetchone()
            if not row:
                return None
            conn.execute("UPDATE renditions SET status='running',updated_at=? WHERE id=?", (int(time.time()), row["id"]))
        return self.get(row["id"])

    def public_rendition(self, row, source):
        ready = row["status"] in ("streaming", "ready") and row.get("playlist") and Path(row["playlist"]).is_file()
        return {
            "id": row["id"], "source_id": row["source_id"], "profile": row["profile"], "mode": row["mode"],
            "state": row["status"], "ready": bool(ready), "progress": row["progress"], "speed": row["speed"],
            "error": row.get("error"), "url": f"/hls/{row['id']}/index.m3u8" if ready else None,
            "timeline_origin_ms": row["timeline_origin_ms"], "playback": source["probe"] if source else {},
        }

    def run(self, rendition_id, threads=3, max_temp_c=78, resume_temp_c=70):
        rendition = self.get(rendition_id)
        if not rendition:
            raise KeyError(rendition_id)
        source = self.source(rendition["source_id"])
        input_path = self.resolve(source["relative_path"])
        directory = self.cache_dir / rendition_id
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True, exist_ok=True)
        playlist = directory / "index.m3u8"
        init_name = "init.mp4"
        segment_pattern = directory / "segment_%05d.m4s"
        summary = source["probe"]
        audio_map = f"0:{summary['audio_index']}?" if summary.get("audio_index") is not None else "0:a:0?"
        command = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "warning", "-i", str(input_path),
                   "-map", "0:v:0", "-map", audio_map]
        if rendition["mode"] in ("remux", "hevc-remux"):
            command += ["-c:v", "copy", "-tag:v", "hvc1" if rendition["mode"] == "hevc-remux" else "avc1"]
        else:
            profile = next((item for item in PROFILES if item["name"] == rendition["profile"]), PROFILES[-1])
            height = min(profile["height"], int(summary.get("height") or profile["height"]))
            command += ["-vf", f"scale=-2:{height}", "-c:v", "libx264", "-preset", profile["preset"],
                        "-crf", str(profile["crf"]), "-pix_fmt", "yuv420p", "-profile:v", "high",
                        "-threads", str(max(1, threads)), "-g", "96", "-keyint_min", "96", "-sc_threshold", "0"]
        if summary.get("audio_codec") == "aac":
            command += ["-c:a", "copy"]
        else:
            command += ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
        command += ["-sn", "-dn", "-map_metadata", "-1", "-start_at_zero", "-avoid_negative_ts", "make_zero",
                    "-f", "hls", "-hls_time", "4", "-hls_list_size", "0", "-hls_playlist_type", "event",
                    "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", init_name,
                    "-hls_flags", "independent_segments+temp_file", "-hls_segment_filename", str(segment_pattern),
                    "-progress", "pipe:1", "-nostats", str(playlist)]
        started = time.monotonic()
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            out_seconds = 0.0
            speed = 0.0
            assert process.stdout is not None
            for raw in process.stdout:
                key, separator, value = raw.strip().partition("=")
                if not separator:
                    continue
                if key in ("out_time_us", "out_time_ms"):
                    try:
                        out_seconds = int(value) / 1_000_000.0
                    except ValueError:
                        pass
                elif key == "speed":
                    try:
                        speed = float(value.rstrip("x"))
                    except ValueError:
                        pass
                segments = len(list(directory.glob("segment_*.m4s")))
                temperature = cpu_temperature_c()
                if temperature is not None and temperature >= max_temp_c:
                    process.send_signal(signal.SIGSTOP)
                    while process.poll() is None:
                        time.sleep(5)
                        temperature = cpu_temperature_c()
                        if temperature is None or temperature < resume_temp_c:
                            process.send_signal(signal.SIGCONT)
                            break
                if segments >= 6 and rendition["mode"] == "transcode" and 0 < speed < 1.1:
                    profile_index = next(
                        (index for index, item in enumerate(PROFILES) if item["name"] == rendition["profile"]),
                        len(PROFILES) - 1,
                    )
                    if profile_index < len(PROFILES) - 1:
                        process.terminate()
                        process.wait(timeout=30)
                        fallback = PROFILES[profile_index + 1]["name"]
                        with self.database.transaction(immediate=True) as conn:
                            conn.execute(
                                "UPDATE renditions SET profile=?,status='running',playlist=NULL,progress=0,speed=0,"
                                "error=?,updated_at=? WHERE id=?",
                                (fallback, f"Automatic fallback from {rendition['profile']}: measured {speed:.2f}x",
                                 int(time.time()), rendition_id),
                            )
                        return self.run(
                            rendition_id, threads=threads,
                            max_temp_c=max_temp_c, resume_temp_c=resume_temp_c,
                        )
                progress = min(0.999, out_seconds / max(1.0, float(summary.get("duration") or 1)))
                status = "streaming" if segments >= 6 and playlist.is_file() else "running"
                if key == "progress":
                    with self.database.transaction(immediate=True) as conn:
                        conn.execute(
                            """UPDATE renditions SET status=?,playlist=?,progress=?,speed=?,updated_at=? WHERE id=?""",
                            (status, str(playlist) if playlist.is_file() else None, progress, speed,
                             int(time.time()), rendition_id),
                        )
            return_code = process.wait(timeout=30)
            if return_code:
                raise subprocess.CalledProcessError(return_code, command)
            # FFmpeg keeps EVENT in the completed manifest. Publish VOD atomically
            # so browsers know the duration and seeking window are final.
            completed_playlist = playlist.read_text(encoding="utf-8").replace(
                "#EXT-X-PLAYLIST-TYPE:EVENT", "#EXT-X-PLAYLIST-TYPE:VOD"
            )
            playlist_tmp = playlist.with_suffix(".m3u8.complete")
            playlist_tmp.write_text(completed_playlist, encoding="utf-8")
            os.replace(playlist_tmp, playlist)
            elapsed = max(0.1, time.monotonic() - started)
            speed = float(summary.get("duration") or 0) / elapsed
            size = sum(path.stat().st_size for path in directory.iterdir() if path.is_file())
            with self.database.transaction(immediate=True) as conn:
                conn.execute(
                    """UPDATE renditions SET status='ready',playlist=?,progress=1,speed=?,bytes=?,
                       timeline_origin_ms=0,updated_at=?,last_accessed=?,error=NULL WHERE id=?""",
                    (str(playlist), speed, size, int(time.time()), int(time.time()), rendition_id),
                )
        except BaseException as exc:
            with self.database.transaction(immediate=True) as conn:
                conn.execute("UPDATE renditions SET status='failed',error=?,updated_at=? WHERE id=?",
                             (str(exc)[:2000], int(time.time()), rendition_id))
            raise
        return self.get(rendition_id)

    def asset(self, rendition_id, requested):
        if not re_full_asset(requested):
            return None
        path = (self.cache_dir / rendition_id / requested).resolve()
        try:
            path.relative_to((self.cache_dir / rendition_id).resolve())
        except ValueError:
            return None
        if not path.is_file():
            return None
        with self.database.transaction(immediate=True) as conn:
            conn.execute("UPDATE renditions SET last_accessed=? WHERE id=?", (int(time.time()), rendition_id))
        return path

    def evict(self, max_bytes=100 * 1024 ** 3, high_water_percent=80):
        if not self.cache_dir.exists():
            return 0
        files = list(self.cache_dir.rglob("*"))
        total = sum(path.stat().st_size for path in files if path.is_file())
        disk = shutil.disk_usage(self.cache_dir)
        if total <= max_bytes and disk.used * 100 / max(1, disk.total) < high_water_percent:
            return 0
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT id,directory,bytes FROM renditions WHERE status='ready' AND last_accessed<? ORDER BY last_accessed",
                (int(time.time()) - 2 * 3600,),
            ).fetchall()
        removed = 0
        for row in rows:
            if total <= max_bytes and disk.used * 100 / max(1, disk.total) < high_water_percent:
                break
            shutil.rmtree(row["directory"], ignore_errors=True)
            total -= int(row["bytes"] or 0)
            removed += 1
            with self.database.transaction(immediate=True) as conn:
                conn.execute("UPDATE renditions SET status='evicted',playlist=NULL,bytes=0 WHERE id=?", (row["id"],))
        return removed


def re_full_asset(value):
    import re
    return bool(re.fullmatch(r"(?:index\.m3u8|init\.mp4|segment_\d{5}\.m4s)", str(value or "")))

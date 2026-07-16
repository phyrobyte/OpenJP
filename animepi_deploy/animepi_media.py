#!/usr/bin/env python3
"""Create verified, compact, broadly playable media for AnimePi."""

import argparse
import fcntl
import json
import os
import re
import signal
import shutil
import subprocess
import time
from pathlib import Path

import animepi
from animepi_app.media import MediaRepository
from animepi_app.storage import repositories

VIDEO_EXTS = {".mkv", ".mp4", ".m4v"}
CANONICAL_VIDEO = "h264"
CANONICAL_AUDIO = {"", "aac"}
MAX_SIZE_RATIO = 2.5
DEFAULT_MAX_TEMP_C = 72.0
DEFAULT_START_TEMP_C = 67.0
MEDIA_SUMMARY_CACHE = {}
MEDIA_INDEX_VERSION = 1


class ThermalLimitError(RuntimeError):
    pass


def run(args, timeout=None):
    return subprocess.run(
        args, check=True, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=timeout,
    )


def cpu_temp_c():
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def run_conversion(args, timeout=12 * 60 * 60, max_temp_c=DEFAULT_MAX_TEMP_C,
                   start_temp_c=DEFAULT_START_TEMP_C, poll_seconds=5):
    temperature = cpu_temp_c()
    if temperature is not None and temperature >= start_temp_c:
        raise ThermalLimitError(
            f"Pi is too warm to start conversion: {temperature:.1f}C "
            f"(start limit {start_temp_c:.1f}C)"
        )
    process = subprocess.Popen(
        args, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
    )
    started = time.monotonic()
    paused = False
    try:
        while process.poll() is None:
            if time.monotonic() - started > timeout:
                raise RuntimeError("conversion timed out")
            temperature = cpu_temp_c()
            if temperature is not None and temperature >= max_temp_c:
                process.send_signal(signal.SIGSTOP)
                paused = True
                pause_started = time.monotonic()
                while process.poll() is None:
                    time.sleep(max(1, poll_seconds))
                    temperature = cpu_temp_c()
                    if temperature is None or temperature < start_temp_c:
                        process.send_signal(signal.SIGCONT)
                        paused = False
                        started += time.monotonic() - pause_started
                        break
            time.sleep(max(1, poll_seconds))
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, args)
        return subprocess.CompletedProcess(args, process.returncode)
    except BaseException:
        if process.poll() is None:
            if paused:
                process.send_signal(signal.SIGCONT)
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        raise


def shutil_which(name):
    from shutil import which
    return which(name)


def inspect(path):
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_streams", "-show_format", "-show_chapters", str(path),
        ],
        text=True,
    )
    return json.loads(out)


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
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    audio = select_audio_stream(audio_streams)
    fmt = info.get("format", {})
    summary = {
        "video": video.get("codec_name", ""),
        "video_tag": video.get("codec_tag_string", ""),
        "audio": audio.get("codec_name", ""),
        "audio_index": audio.get("index"),
        "audio_language": str((audio.get("tags") or {}).get("language") or ""),
        "pix_fmt": video.get("pix_fmt", ""),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "duration": float(fmt.get("duration") or 0),
        "size": int(fmt.get("size") or stat.st_size),
        "video_streams": sum(s.get("codec_type") == "video" for s in streams),
        "audio_streams": len(audio_streams),
        "subtitle_streams": sum(s.get("codec_type") == "subtitle" for s in streams),
        "data_streams": sum(s.get("codec_type") == "data" for s in streams),
        "attachment_streams": sum(s.get("codec_type") == "attachment" for s in streams),
        "chapters": len(info.get("chapters") or []),
    }
    if len(MEDIA_SUMMARY_CACHE) >= 4096:
        MEDIA_SUMMARY_CACHE.clear()
    MEDIA_SUMMARY_CACHE[cache_key] = (signature, summary)
    return dict(summary)


def select_audio_stream(streams):
    def rank(stream):
        tags = stream.get("tags") or {}
        language = str(tags.get("language") or "").casefold().split("-", 1)[0]
        title = str(tags.get("title") or "").casefold()
        japanese = language in {"ja", "jpn"} or "japanese" in title
        default = bool((stream.get("disposition") or {}).get("default"))
        return (not japanese, not default, int(stream.get("index") or 0))
    return sorted(streams, key=rank)[0] if streams else {}


def replacement_blockers(summary):
    blockers = []
    if int(summary.get("video_streams", 1)) != 1:
        blockers.append("multiple video streams")
    return blockers


def media_index_path(cfg):
    return Path(cfg["library_dir"]) / ".animepi_media_index.json"


def load_media_index(cfg):
    try:
        value = json.loads(media_index_path(cfg).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        value = {}
    if value.get("version") != MEDIA_INDEX_VERSION or not isinstance(value.get("items"), dict):
        return {"version": MEDIA_INDEX_VERSION, "updated": 0, "items": {}}
    return value


def record_verified_media(cfg, path, summary=None):
    lib = Path(cfg["library_dir"]).resolve()
    path = Path(path).resolve()
    relative = str(path.relative_to(lib))
    entry = verified_media_entry(path, summary)
    with Path("/tmp/animepi-media-index.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        index = load_media_index(cfg)
        index["items"] = {
            key: value for key, value in index["items"].items()
            if key == relative or (lib / key).is_file()
        }
        index["items"][relative] = entry
        index["updated"] = int(time.time())
        destination = media_index_path(cfg)
        tmp = destination.with_suffix(destination.suffix + ".tmp")
        tmp.write_text(json.dumps(index, separators=(",", ":")), encoding="utf-8")
        tmp.replace(destination)
    return entry


def verified_media_entry(path, summary=None):
    path = Path(path)
    stat = path.stat()
    summary = summary or media_summary(path)
    return {
        "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
        "playable": True, "reason": "ready",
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
    lib = Path(cfg["library_dir"]).resolve()
    items = {}
    checked = rejected = 0
    for path in sorted(lib.rglob("*.mp4")):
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
            items[str(path.relative_to(lib))] = verified_media_entry(path, summary)
        except Exception:
            rejected += 1
    index = {"version": MEDIA_INDEX_VERSION, "updated": int(time.time()), "items": items}
    with Path("/tmp/animepi-media-index.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        destination = media_index_path(cfg)
        tmp = destination.with_suffix(destination.suffix + ".tmp")
        tmp.write_text(json.dumps(index, separators=(",", ":")), encoding="utf-8")
        tmp.replace(destination)
    return {"checked": checked, "verified": len(items), "rejected": rejected}


def canonical_path(video):
    return video if video.suffix.lower() == ".mp4" else video.with_suffix(".mp4")


def is_generated(path):
    return path.name.endswith((".web.mp4", ".part.mp4")) or ".part." in path.name


def has_canonical_streams(video, max_height=720):
    try:
        summary = media_summary(video)
    except Exception:
        return False
    return (
        summary["video"] == CANONICAL_VIDEO
        and summary["audio"] in CANONICAL_AUDIO
        and summary["pix_fmt"] == "yuv420p"
    )


def can_fast_remux(video):
    summary = media_summary(video)
    return (
        summary.get("video") == "h264"
        and summary.get("audio") in CANONICAL_AUDIO
        and summary.get("pix_fmt") == "yuv420p"
    )


def is_canonical(video, max_height=720):
    return video.suffix.lower() == ".mp4" and not is_generated(video) and has_canonical_streams(video, max_height)


def build_cmd(video, out_tmp, max_height=720, crf=24, cpu_cores="0,1", threads=1):
    source = media_summary(video)
    audio_map = f"0:{source['audio_index']}?" if source.get("audio_index") is not None else "0:a:0?"
    cmd = (["taskset", "-c", str(cpu_cores)] if cpu_cores and shutil_which("taskset") else []) + [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
        "-i", str(video), "-map", "0:v:0", "-map", audio_map,
    ]
    if source["height"] > max_height:
        cmd += ["-vf", f"scale=-2:{max_height}"]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-profile:v", "high", "-level", "4.1",
        "-threads", str(max(1, int(threads or 1))),
        "-c:a", "aac", "-b:a", "128k", "-ac", "2",
        "-movflags", "+faststart", str(out_tmp),
    ]
    return cmd


def build_remux_cmd(video, out_tmp, cpu_cores="0,1"):
    source = media_summary(video)
    audio_map = f"0:{source['audio_index']}?" if source.get("audio_index") is not None else "0:a:0?"
    return (["taskset", "-c", str(cpu_cores)] if cpu_cores and shutil_which("taskset") else []) + [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
        "-i", str(video), "-map", "0:v:0", "-map", audio_map,
        "-c", "copy", "-tag:v", "avc1",
        "-movflags", "+faststart", str(out_tmp),
    ]


def verify_output(source, output, max_size_ratio=MAX_SIZE_RATIO):
    before = media_summary(source)
    after = media_summary(output)
    if after["video"] != CANONICAL_VIDEO or after["audio"] not in CANONICAL_AUDIO:
        raise RuntimeError("converted file is not H.264/AAC")
    if after["pix_fmt"] != "yuv420p":
        raise RuntimeError(f"unsupported pixel format: {after['pix_fmt']}")
    tolerance = max(2.0, before["duration"] * 0.015)
    if before["duration"] <= 0 or abs(before["duration"] - after["duration"]) > tolerance:
        raise RuntimeError(
            f"duration mismatch: source {before['duration']:.2f}s, output {after['duration']:.2f}s"
        )
    if after["size"] < 1024 * 1024:
        raise RuntimeError("converted file is unexpectedly small")
    if before["size"] > 0 and after["size"] > before["size"] * max_size_ratio:
        raise RuntimeError(
            f"converted file grew too much: source {before['size']} bytes, output {after['size']} bytes"
        )
    sample_at = min(30.0, max(0.0, after["duration"] * 0.25))
    run(
        [
            "ffmpeg", "-v", "error", "-ss", str(sample_at), "-i", str(output),
            "-t", "2", "-map", "0:v:0", "-map", "0:a:0?", "-f", "null", "-",
        ],
        timeout=120,
    )
    return before, after


def recovery_path(path, label):
    recovery_dir = path.parent / ".animepi_recovery"
    recovery_dir.mkdir(exist_ok=True)
    stamp = int(time.time())
    return recovery_dir / f"{path.name}.{stamp}.{os.getpid()}.{label}.bak"


def ensure_conversion_space(video):
    source_size = video.stat().st_size
    required = max(512 * 1024 * 1024, min(int(source_size * 1.5), 8 * 1024 * 1024 * 1024))
    free = shutil.disk_usage(video.parent).free
    if free < required:
        raise RuntimeError(
            f"not enough temporary space: {free} bytes free, {required} bytes required"
        )


def preserve_embedded_subtitles(video, source):
    if not int(source.get("subtitle_streams", 0)):
        return 0, None
    try:
        import animepi_subs
        result = animepi_subs.extract_video_subtitles(video, lib=video.parent)
    except Exception as exc:
        return 0, f"embedded subtitle preservation failed: {exc}"
    if result["unsupported"]:
        codecs = ", ".join(str(item.get("codec") or "unknown") for item in result["unsupported"])
        return result["converted"], f"unsupported embedded subtitle tracks: {codecs}"
    return result["converted"], None


def cleanup_recovery_dir(path):
    recovery_dir = path.parent / ".animepi_recovery"
    try:
        recovery_dir.rmdir()
    except OSError:
        pass


def rollback_replacement(video, final, source_backup=None, final_backup=None):
    if video == final:
        if final.exists():
            final.unlink()
        if source_backup and source_backup.exists():
            source_backup.replace(final)
        return
    if final.exists():
        final.unlink()
    if final_backup and final_backup.exists():
        final_backup.replace(final)
    if source_backup and source_backup.exists() and not video.exists():
        source_backup.replace(video)


def replace_with_canonical(video, max_height=720, crf=24, max_episode_minutes=50,
                           cpu_cores="0,1", threads=1, max_temp_c=DEFAULT_MAX_TEMP_C,
                           start_temp_c=DEFAULT_START_TEMP_C):
    source = media_summary(video)
    blockers = replacement_blockers(source)
    if blockers:
        return None, False, "source preserved: " + ", ".join(blockers)
    preserved_subtitles, subtitle_error = preserve_embedded_subtitles(video, source)
    if subtitle_error:
        return None, False, "source preserved: " + subtitle_error
    if max_episode_minutes and source["duration"] > max_episode_minutes * 60:
        return None, False, f"needs review: {source['duration'] / 60:.1f} minute episode"
    ensure_conversion_space(video)
    final = canonical_path(video)
    if final != video and final.exists():
        return None, False, f"source preserved: canonical destination already exists ({final.name})"
    tmp = final.with_name(f"{final.stem}.{os.getpid()}.part.mp4")
    old_web = video.with_suffix(".web.mp4")
    old_web_size = old_web.stat().st_size if old_web.exists() and old_web != final else 0
    source_backup = None
    final_backup = None
    tmp.unlink(missing_ok=True)
    try:
        reused_web_copy = False
        if (
            old_web != final
            and old_web.is_file()
            and has_canonical_streams(old_web, max_height=max_height)
        ):
            try:
                before, after = verify_output(video, old_web)
                os.link(old_web, tmp)
                reused_web_copy = True
            except Exception:
                tmp.unlink(missing_ok=True)
        if not reused_web_copy:
            # Resolution is not a browser compatibility boundary. Preserve an
            # already-compatible H.264 stream and only change its container.
            remuxed = can_fast_remux(video)
            command = (
                build_remux_cmd(video, tmp, cpu_cores=cpu_cores)
                if remuxed else
                build_cmd(video, tmp, max_height=max_height, crf=crf, cpu_cores=cpu_cores, threads=threads)
            )
            if remuxed:
                temperature = cpu_temp_c()
                if temperature is not None and temperature >= max_temp_c:
                    raise ThermalLimitError(
                        f"Pi is too warm to start remux verification: {temperature:.1f}C "
                        f"(limit {max_temp_c:.1f}C)"
                    )
                run(command, timeout=20 * 60)
            else:
                run_conversion(
                    command,
                    max_temp_c=max_temp_c, start_temp_c=start_temp_c,
                )
            before, after = verify_output(video, tmp)
        source_backup = recovery_path(video, "source")
        video.replace(source_backup)
        if final != video and final.exists():
            final_backup = recovery_path(final, "final")
            final.replace(final_backup)
        tmp.replace(final)
        if not has_canonical_streams(final, max_height=max_height):
            raise RuntimeError("replacement verification failed at final path")
        if old_web != final:
            old_web.unlink(missing_ok=True)
        for generated_sidecar in video.parent.glob(f"{video.stem}.web.*"):
            if generated_sidecar != final:
                generated_sidecar.unlink(missing_ok=True)
        source_backup.unlink(missing_ok=True)
        if final_backup:
            final_backup.unlink(missing_ok=True)
        cleanup_recovery_dir(video)
        saved = max(0, before["size"] + old_web_size - after["size"])
        if reused_web_copy:
            method = "reused verified canonical copy; "
        elif remuxed:
            method = "fast remux; "
        else:
            method = "transcoded; "
        if preserved_subtitles:
            method += f"preserved {preserved_subtitles} subtitle track(s); "
        if saved:
            return final, True, f"{method}verified H.264/AAC, saved at least {saved} bytes"
        return final, True, f"{method}verified H.264/AAC, output {after['size']} bytes"
    except BaseException:
        tmp.unlink(missing_ok=True)
        rollback_replacement(video, final, source_backup, final_backup)
        cleanup_recovery_dir(video)
        raise


def media_candidates(lib, roots=None, newest_first=False):
    bases = [Path(root) for root in roots] if roots else [lib]
    candidates = []
    seen = set()
    for base in bases:
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if path.suffix.lower() not in VIDEO_EXTS or is_generated(path) or path in seen:
                continue
            seen.add(path)
            candidates.append(path)
    return sorted(candidates, key=lambda path: path.stat().st_mtime, reverse=newest_first)


def build_canonical_library(cfg, limit=None, roots=None, newest_first=False):
    lib = Path(cfg["library_dir"])
    policy = cfg.get("media", {})
    max_height = int(policy.get("max_height", 720))
    crf = int(policy.get("crf", 24))
    max_minutes = int(policy.get("max_episode_minutes", 50))
    cpu_cores = str(policy.get("cpu_cores", "0,1"))
    threads = int(policy.get("threads", 1))
    max_temp_c = float(policy.get("max_temp_c", DEFAULT_MAX_TEMP_C))
    start_temp_c = float(policy.get("start_temp_c", DEFAULT_START_TEMP_C))
    made = skipped = review = 0
    for video in media_candidates(lib, roots=roots, newest_first=newest_first):
        if is_canonical(video, max_height=max_height):
            duplicate = video.with_suffix(".web.mp4")
            if duplicate.exists():
                duplicate.unlink()
            record_verified_media(cfg, video)
            skipped += 1
            continue
        try:
            output, did, message = convert_selected(cfg, video)
            if did:
                made += 1
                print(f"canonical media [{message}] -> {output.relative_to(lib)}", flush=True)
                if limit and made >= limit:
                    break
            else:
                review += 1
                print(f"hold [{message}] -> {video.relative_to(lib)}", flush=True)
        except ThermalLimitError as exc:
            review += 1
            print(f"canonical media paused [{exc}]", flush=True)
            break
        except Exception as exc:
            review += 1
            print(f"conversion failed [{exc}] -> {video.relative_to(lib)}", flush=True)
    if made:
        animepi.build_manifest(cfg)
    print(f"canonical media pass: {made} replaced, {skipped} ready, {review} held", flush=True)
    return {"made": made, "skipped": skipped, "review": review}


def build_web_copies(cfg, limit=None, roots=None, force_transcode=False):
    """Compatibility entrypoint used by the acquisition daemon.

    Canonical conversion runs in its own low-priority worker so acquisition and
    subtitle processing never wait on a CPU-heavy encode.
    """
    print("canonical media deferred to dedicated conversion worker", flush=True)
    return {"made": 0, "skipped": 0, "review": 0}


def queue_path(cfg):
    return Path(cfg["library_dir"]) / ".animepi_media_queue.json"


def load_queue(cfg):
    path = queue_path(cfg)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def save_queue(cfg, queue):
    path = queue_path(cfg)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(queue[:100], indent=2), encoding="utf-8")
    tmp.replace(path)


def update_queue(cfg, update):
    with Path("/tmp/animepi-media-queue.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        queue = load_queue(cfg)
        updated = update(queue)
        save_queue(cfg, updated)
        return updated


def convert_selected(cfg, video):
    policy = cfg.get("media", {})
    kwargs = {
        "max_height": int(policy.get("max_height", 720)),
        "crf": int(policy.get("crf", 24)),
        "max_episode_minutes": int(policy.get("max_episode_minutes", 50)),
        "cpu_cores": str(policy.get("cpu_cores", "0,1")),
        "threads": int(policy.get("threads", 1)),
        "max_temp_c": float(policy.get("max_temp_c", DEFAULT_MAX_TEMP_C)),
        "start_temp_c": float(policy.get("start_temp_c", DEFAULT_START_TEMP_C)),
    }
    output, made, message = replace_with_canonical(video, **kwargs)
    if output and output.is_file() and has_canonical_streams(output, max_height=kwargs["max_height"]):
        record_verified_media(cfg, output)
    return output, made, message


def cleanup_stale_parts(lib, older_than_seconds=6 * 60 * 60):
    now = time.time()
    removed = bytes_removed = 0
    for path in Path(lib).rglob("*"):
        if not path.is_file() or ".part." not in path.name:
            continue
        if now - path.stat().st_mtime < older_than_seconds:
            continue
        match = re.search(r"\.(\d+)\.part\.mp4$", path.name)
        if match and Path("/proc").joinpath(match.group(1)).exists():
            continue
        size = path.stat().st_size
        path.unlink(missing_ok=True)
        removed += 1
        bytes_removed += size
    return {"removed": removed, "bytes": bytes_removed}


def process_priority_queue(cfg):
    with Path("/tmp/animepi-media-queue.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        queue = load_queue(cfg)
    if not queue:
        return None
    item = queue[0]
    video_rel = str(item.get("video") or "")
    video = Path(cfg["library_dir"]) / str(item.get("video") or "")
    try:
        video.resolve().relative_to(Path(cfg["library_dir"]).resolve())
    except ValueError:
        update_queue(cfg, lambda current: [x for x in current if x.get("video") != video_rel])
        return {"made": 0, "skipped": 0, "review": 1}
    if not video.is_file() or is_generated(video):
        update_queue(cfg, lambda current: [x for x in current if x.get("video") != video_rel])
        return {"made": 0, "skipped": 0, "review": 1}
    try:
        output, made, message = convert_selected(cfg, video)
    except ThermalLimitError as exc:
        print(f"priority media paused [{exc}]", flush=True)
        return {"made": 0, "skipped": 0, "review": 1}
    except Exception as exc:
        item["attempts"] = int(item.get("attempts", 0)) + 1
        item["error"] = str(exc)[:300]
        def retry(current):
            remaining = [x for x in current if x.get("video") != video_rel]
            return remaining + [item] if item["attempts"] < 3 else remaining
        update_queue(cfg, retry)
        print(f"priority media failed [{exc}] -> {video.relative_to(Path(cfg['library_dir']))}", flush=True)
        return {"made": 0, "skipped": 0, "review": 1}
    update_queue(cfg, lambda current: [x for x in current if x.get("video") != video_rel])
    if made:
        animepi.build_manifest(cfg)
    print(f"priority media [{'made' if made else 'hold'}: {message}] -> {output or video}", flush=True)
    return {"made": int(made), "skipped": int(not made), "review": 0}


def daemon(cfg, lock_path, sleep_seconds=45):
    cleanup = cleanup_stale_parts(cfg["library_dir"], older_than_seconds=0)
    if cleanup["removed"]:
        print(f"removed {cleanup['removed']} stale partial files ({cleanup['bytes']} bytes)", flush=True)
    while True:
        cfg = animepi.load_config(os.environ.get("ANIMEPI_CONFIG", "/home/pi/animepi/animepi.config.json"))
        with lock_path.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            db, _documents = repositories(cfg)
            media = MediaRepository(db, cfg["library_dir"], cfg.get("media", {}).get("rendition_cache_dir"))
            legacy = load_queue(cfg)
            if legacy:
                item = legacy[0]
                try:
                    media.request(str(item.get("video") or ""), allow_hevc=False)
                finally:
                    update_queue(cfg, lambda current: current[1:])
            rendition = media.queued()
            if rendition:
                try:
                    media.run(rendition["id"])
                    print(f"browser rendition ready -> {rendition['id']}", flush=True)
                except Exception as exc:
                    print(f"browser rendition failed [{exc}] -> {rendition['id']}", flush=True)
            media.evict(
                max_bytes=int(cfg.get("media", {}).get("rendition_cache_gb", 100)) * 1024 ** 3,
                high_water_percent=int(cfg.get("media", {}).get("cache_high_water_percent", 80)),
            )
        time.sleep(sleep_seconds if rendition else max(60, sleep_seconds))


def main():
    parser = argparse.ArgumentParser(description="Create verified compact H.264/AAC media.")
    parser.add_argument("--config", default=os.environ.get("ANIMEPI_CONFIG", "/home/pi/animepi/animepi.config.json"))
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--only", default=None, help="Convert one library-relative source.")
    parser.add_argument("--newest-first", action="store_true")
    parser.add_argument("--daemon", action="store_true")
    parser.add_argument("--reindex", action="store_true", help="Rebuild the verified media index without converting files.")
    parser.add_argument("--sleep", type=int, default=45)
    parser.add_argument("--allow-destructive", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    cfg = animepi.load_config(args.config)
    if not shutil_which("ffmpeg") or not shutil_which("ffprobe"):
        raise SystemExit("ffmpeg and ffprobe are required")
    if args.reindex:
        print(json.dumps(rebuild_media_index(cfg), sort_keys=True))
        return
    lock_path = Path("/tmp/animepi-media.lock")
    if args.daemon:
        daemon(cfg, lock_path, sleep_seconds=max(10, args.sleep))
        return
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not args.allow_destructive:
            raise SystemExit(
                "In-place conversion is disabled. Queue a managed browser rendition through AnimePi instead."
            )
        if args.only:
            video = Path(cfg["library_dir"]) / args.only
            if not video.is_file() or is_generated(video):
                raise SystemExit(f"not found or invalid source: {video}")
            output, did, message = convert_selected(cfg, video)
            if did:
                animepi.build_manifest(cfg)
            print(f"{'made' if did else 'hold'} [{message}] -> {output or video}")
        else:
            build_canonical_library(cfg, limit=args.limit, newest_first=args.newest_first)


if __name__ == "__main__":
    main()

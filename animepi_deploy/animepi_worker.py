#!/usr/bin/env python3
"""AnimePi persistent lightweight and rendition job worker."""

import argparse
import fcntl
import json
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path

import animepi
from animepi_app.jobs import JobRepository
from animepi_app.media import MediaRepository
from animepi_app.storage import repositories
from animepi_app.subtitle_engine import AudioLanguageMismatch, analyze_audio, lexical_correspondence
from animepi_app.subtitles import (
    SubtitleRepository, anchors_from_asr, cue_timings_from_asr, fit_transform,
    parse_subtitle, preflight_track,
)


ALLOWED_TASKS = {
    "poll": ("animepi.py", "poll"),
    "poll-preview": ("animepi.py", "preview"),
    "watch": ("animepi.py", "watch"),
    "extract-subs": ("animepi_subs.py", "extract"),
    "jimaku": ("animepi_subs.py", "jimaku"),
    "postprocess": ("animepi.py", "postprocess"),
}


def run_job(cfg, job, jobs, media):
    kind = job["kind"]
    if kind in ("media-rendition", "subtitle-sync"):
        lock = open("/tmp/animepi-cpu-heavy.lock", "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
    else:
        lock = None
    if kind == "media-rendition":
        try:
            policy = cfg.get("media") or {}
            result = media.run(
                job["payload"]["rendition_id"],
                threads=max(1, int(policy.get("interactive_threads", 3))),
                max_temp_c=float(policy.get("max_temp_c", 78)),
                resume_temp_c=float(policy.get("resume_temp_c", 70)),
            )
            media.evict(
                max_bytes=max(1, int(policy.get("rendition_cache_gb", 100))) * 1024 ** 3,
                high_water_percent=max(50, min(95, int(policy.get("cache_high_water_percent", 80)))),
            )
            jobs.complete(job["id"], f"Rendition {result['state']}")
        finally:
            lock.close()
        return
    if kind == "subtitle-sync":
        try:
            syncs = SubtitleRepository(jobs.database)
            sync = syncs.sync(job["payload"]["sync_id"])
            if not sync:
                raise KeyError("Subtitle synchronization record was not found")
            syncs.claim(sync["id"])
            source = media.source(sync["source_id"])
            track = syncs.track(sync["track_id"])
            if not source or not track:
                raise KeyError("Subtitle source identity is stale")
            video = media.resolve(source["relative_path"])
            subtitle = media.resolve(track["relative_path"])
            cues = parse_subtitle(subtitle)
            mismatch = preflight_track(
                cues, int(float(source["probe"].get("duration") or 0) * 1000), track["language"],
            )
            if mismatch:
                syncs.reject(sync["id"], mismatch)
                jobs.complete(job["id"], f"Rejected: {mismatch}")
                return

            policy = cfg.get("subtitle_sync") or {}

            def report(stage, fraction, eta, analysis_id):
                # Analysis occupies most of the work; reserve the tail for alignment and rendering.
                progress = 0.05 + fraction * 0.85
                syncs.update_stage(sync["id"], stage, progress, eta, analysis_id)
                jobs.update(job["id"], progress=progress, message=stage.replace("_", " ").title())
                with jobs.database.connect() as conn:
                    media_waiting = conn.execute(
                        "SELECT 1 FROM jobs WHERE kind='media-rendition' AND status IN ('queued','running') LIMIT 1"
                    ).fetchone()
                if media_waiting:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                    jobs.update(job["id"], message="Paused for interactive playback")
                    while True:
                        with jobs.database.connect() as conn:
                            media_waiting = conn.execute(
                                "SELECT 1 FROM jobs WHERE kind='media-rendition' AND status IN ('queued','running') LIMIT 1"
                            ).fetchone()
                        if not media_waiting:
                            break
                        time.sleep(2)
                    fcntl.flock(lock, fcntl.LOCK_EX)

            try:
                analysis, segments = analyze_audio(
                    jobs.database, source, video, sync["audio_fingerprint"], track["language"], policy, report,
                )
            except AudioLanguageMismatch as exc:
                syncs.reject(sync["id"], str(exc))
                jobs.complete(job["id"], f"Rejected: {exc}")
                return
            correspondence = lexical_correspondence(cues, segments, track["language"])
            if correspondence < 0.01:
                reason = "Subtitle dialogue has negligible correspondence with this episode's audio."
                syncs.reject(sync["id"], reason)
                jobs.complete(job["id"], f"Rejected: {reason}")
                return
            syncs.update_stage(sync["id"], "aligning", 0.92, 30, analysis["id"])
            jobs.update(job["id"], progress=0.92, message="Aligning subtitle cues")
            language = "en" if track["language"].startswith("en") else "ja"
            anchors = anchors_from_asr(cues, segments, language)
            if len(anchors) < 2:
                reason = "Too few reliable dialogue matches were found; raw timing remains active."
                syncs.reject(sync["id"], reason)
                jobs.complete(job["id"], f"Rejected: {reason}")
                return
            duration = max([cue.end_ms for cue in cues] or [0])
            transform = fit_transform(anchors, duration, len(cues))
            try:
                vad_segments = json.loads(
                    (Path(analysis["cache_dir"]) / "vad.json").read_text(encoding="utf-8")
                ).get("segments", [])
            except (OSError, ValueError):
                vad_segments = []
            timings = cue_timings_from_asr(cues, segments, language, vad_segments)
            result = syncs.save_result(sync["id"], transform, anchors, timings, analysis["id"])
            jobs.complete(
                job["id"],
                f"Subtitle {result['status']} at {transform.confidence:.2f} confidence",
            )
        finally:
            lock.close()
        return
    if kind == "command":
        task = str(job["payload"].get("task") or "")
        if task == "artwork":
            import animepi_web
            state = animepi_web.load_state(cfg)
            animepi_web.refresh_artwork(cfg, state, only_missing=False)
            animepi_web.save_state(cfg, state)
            jobs.complete(job["id"], "Artwork refreshed")
            return
        if task == "full-automation":
            for command in ("poll", "watch", "postprocess"):
                path = os.path.join(os.path.dirname(__file__), ALLOWED_TASKS[command][0])
                subprocess.run(["/usr/bin/python3", path, "--config", cfg["_path"], ALLOWED_TASKS[command][1]], check=True)
            jobs.complete(job["id"], "Full automation complete")
            return
        if task == "remove-done":
            import animepi_web
            removed = animepi_web.remove_completed_torrents()
            jobs.complete(job["id"], f"Removed {len(removed)} completed torrent(s)")
            return
        if task not in ALLOWED_TASKS:
            raise ValueError(f"Unsupported task: {task}")
        script, command = ALLOWED_TASKS[task]
        path = os.path.join(os.path.dirname(__file__), script)
        completed = subprocess.run(
            ["/usr/bin/python3", path, "--config", cfg["_path"], command],
            capture_output=True, text=True, timeout=12 * 3600,
        )
        if completed.returncode:
            raise RuntimeError((completed.stderr or completed.stdout or "Task failed")[-2000:])
        jobs.complete(job["id"], (completed.stdout or "Complete")[-500:])
        return
    raise ValueError(f"Unknown job kind: {kind}")


def main():
    parser = argparse.ArgumentParser(description="AnimePi job worker")
    parser.add_argument("--config", default=os.environ.get("ANIMEPI_CONFIG", "/home/pi/animepi/animepi.config.json"))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--kinds", default="command,media-rendition,subtitle-sync")
    args = parser.parse_args()
    cfg = animepi.load_config(args.config)
    db, _documents = repositories(cfg)
    jobs = JobRepository(db)
    media = MediaRepository(db, cfg["library_dir"], (cfg.get("media") or {}).get("rendition_cache_dir"))
    worker_id = f"{os.uname().nodename}-{uuid.uuid4().hex[:8]}"
    kinds = tuple(value.strip() for value in args.kinds.split(",") if value.strip())
    jobs.recover_interrupted(kinds)
    while True:
        job = jobs.claim(worker_id, kinds=kinds, lease_seconds=12 * 3600)
        if job:
            stopped = threading.Event()

            def renew_lease():
                while not stopped.wait(60):
                    jobs.update(job["id"], lease_seconds=12 * 3600)

            heartbeat = threading.Thread(target=renew_lease, name=f"job-{job['id'][:8]}-lease", daemon=True)
            heartbeat.start()
            try:
                run_job(cfg, job, jobs, media)
            except Exception as exc:
                if job["kind"] == "subtitle-sync":
                    SubtitleRepository(db).fail(job["payload"].get("sync_id"), exc)
                elif job["kind"] == "media-rendition":
                    with db.transaction(immediate=True) as conn:
                        conn.execute(
                            "UPDATE renditions SET status='failed',error=?,updated_at=? WHERE id=?",
                            (str(exc)[:2000], int(time.time()), job["payload"].get("rendition_id")),
                        )
                jobs.fail(job["id"], exc, retry=job["attempts"] < 3)
            finally:
                stopped.set()
                heartbeat.join(timeout=2)
        if args.once:
            break
        time.sleep(2 if job else 5)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Administrative checks, migrations, backups, and media benchmarks."""

import argparse
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import animepi
from animepi_app.media import PROFILES
from animepi_app.storage import database_path, migrate_legacy_state, repositories


def benchmark(cfg, source, seconds=60):
    source = Path(source).resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    results = []
    for profile in PROFILES:
        with tempfile.TemporaryDirectory(prefix="animepi-benchmark-") as tmp:
            output = Path(tmp) / "test.mp4"
            command = [
                "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-t", str(seconds),
                "-i", str(source), "-map", "0:v:0", "-an", "-vf", f"scale=-2:{profile['height']}",
                "-c:v", "libx264", "-preset", profile["preset"], "-crf", str(profile["crf"]),
                "-pix_fmt", "yuv420p", "-threads", "3", str(output),
            ]
            started = time.monotonic()
            completed = subprocess.run(command, capture_output=True, text=True)
            elapsed = max(0.001, time.monotonic() - started)
            speed = seconds / elapsed if completed.returncode == 0 else 0
            results.append({"profile": profile["name"], "speed": round(speed, 3), "ok": completed.returncode == 0})
            if speed >= 1.25:
                return {"selected": profile["name"], "results": results}
    return {"selected": PROFILES[-1]["name"], "results": results}


def main():
    parser = argparse.ArgumentParser(description="AnimePi administration")
    parser.add_argument("--config", default="/home/pi/animepi/animepi.config.json")
    commands = parser.add_subparsers(dest="command", required=True)
    migration = commands.add_parser("migrate-state")
    migration.add_argument("--dry-run", action="store_true")
    backup = commands.add_parser("backup")
    backup.add_argument("destination")
    export = commands.add_parser("export")
    export.add_argument("destination")
    restore = commands.add_parser("restore")
    restore.add_argument("source")
    commands.add_parser("health")
    media = commands.add_parser("benchmark-media")
    media.add_argument("source")
    media.add_argument("--seconds", type=int, default=60)
    args = parser.parse_args()
    cfg = animepi.load_config(args.config)
    if args.command == "migrate-state":
        result = migrate_legacy_state(cfg, dry_run=args.dry_run)
    elif args.command == "backup":
        db, _documents = repositories(cfg)
        result = {"backup": str(db.backup(args.destination))}
    elif args.command == "export":
        _db, documents = repositories(cfg)
        result = {"exported": documents.export_all(args.destination)}
    elif args.command == "restore":
        db, _documents = repositories(cfg)
        result = {"restored": str(db.restore(args.source)), "health": db.health()}
    elif args.command == "health":
        db, _documents = repositories(cfg)
        from animepi_app import japanese
        result = {"database": str(database_path(cfg)), **db.health(), "ffmpeg": bool(shutil.which("ffmpeg")),
                  "ffprobe": bool(shutil.which("ffprobe")), "japanese": japanese.health()}
    else:
        result = benchmark(cfg, args.source, max(10, min(300, args.seconds)))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

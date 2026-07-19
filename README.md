# AnimePi

[![GitHub Downloads](https://img.shields.io/github/downloads/phyrobyte/OpenJP/total?logo=github&label=downloads)](https://github.com/phyrobyte/OpenJP/releases)
[![License: PolyForm Noncommercial](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue?logo=opensourceinitiative)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Raspberry%20Pi-C51A4A?logo=raspberrypi&logoColor=white)](https://www.raspberrypi.com/)

AnimePi is a private Raspberry Pi anime library system with a local web player, non-destructive browser renditions, audio-grounded subtitle synchronization, acquisition automation, learning telemetry, and an Anki desktop bridge.

New to Raspberry Pi or self-hosting? Start with the [AnimePi Complete Beginner Megathread](docs/BEGINNER_MEGATHREAD.md). It covers prerequisites, first installation, every command, normal player use, subtitle syncing, Anki, troubleshooting, backups, updates, and rollback.

## What It Does

- Tracks configured anime series and can poll Nyaa/Jimaku metadata sources.
- Organizes finished video files into a local media library.
- Preserves source media and serves verified H.264 directly, remuxes compatible streams, or builds authenticated CMAF/fMP4 HLS renditions.
- Parses ASS/SSA/SRT/VTT through one canonical cue model, rejects mismatched tracks, aligns Japanese to local ASR, and aligns English independently to translated ASR with Silero speech boundaries.
- Provides distinct Watch and Study playback modes, revisioned subtitle calibration, and an evidence-only learning action dashboard.
- Serves a local web UI for playback, library browsing, profiles, telemetry, and learning data.
- Provides an authoritative Anki add-on bridge, managed `AnimePi Immersion` schema, durable outbox, and review telemetry.
- Stores mutable state and persistent jobs in a WAL-mode SQLite database with migration, backup, export, restore, and health commands.

## Repository Layout

```text
animepi_deploy/
  animepi_app/           # persistence, jobs, media, subtitles, and Japanese language domains
  animepi.py             # acquisition compatibility entrypoint
  animepi_web.py         # authenticated compatibility API and web entrypoint
  animepi_worker.py      # persistent command, rendition, and sync worker
  animepi_admin.py       # migration, backup, health, restore, and benchmarks
  animepi_jp.py          # Japanese layer compatibility and setup command
  web/                   # native ES modules, CSS, and pinned hls.js
  tests/                 # unit and integration tests

animepi_anki_addon/
  core.py                # pure Anki add-on helpers
  bridge.py              # Anki/AnimePi sync bridge
  manifest.json          # Anki add-on manifest
```

## Quick Start

```bash
cd animepi_deploy
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
pip install pytest
python animepi.py init
python animepi_admin.py --config ./animepi.config.json migrate-state --dry-run
python animepi_admin.py --config ./animepi.config.json migrate-state
python animepi.py manifest
python animepi_web.py --config ./animepi.config.json
```

For Raspberry Pi deployment and rollback details, see [`animepi_deploy/ARCHITECTURE.md`](animepi_deploy/ARCHITECTURE.md). Releases are activated through a versioned directory and `/home/pi/animepi/current` symlink.

## Anki Add-On

The Anki add-on source lives in `animepi_anki_addon`. It validates LAN URLs, creates the managed note type and deck idempotently, reports capabilities before accepting queued cards, and synchronizes AnimePi-tagged review telemetry. Existing note types such as `Snow` remain supported through validated field mappings.

## Development

```bash
cd animepi_deploy
python -m pytest
```

Keep secrets in local config files or environment variables; do not commit `animepi.config.json`, databases, JSON state backups, models, packaged add-ons, or generated media artifacts.

## License

This project is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE). You may view, modify, and use the code for personal and other noncommercial purposes. Commercial use is not permitted.

Required Notice: Copyright (c) 2026 phyrobyte. Do not remove copyright notices or represent this project or derived work as your original, unaffiliated creation.

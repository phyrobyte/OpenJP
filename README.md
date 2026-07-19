# AnimePi

[![GitHub Downloads](https://img.shields.io/github/downloads/phyrobyte/OpenJP/total?logo=github&label=downloads)](https://github.com/phyrobyte/OpenJP/releases)
[![License: PolyForm Noncommercial](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue?logo=opensourceinitiative)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Raspberry%20Pi-C51A4A?logo=raspberrypi&logoColor=white)](https://www.raspberrypi.com/)

AnimePi is a private Raspberry Pi anime library system with a local web player, non-destructive browser renditions, audio-grounded subtitle synchronization, acquisition automation, learning telemetry, and an Anki desktop bridge.

New to Raspberry Pi or self-hosting? Start with the [AnimePi Complete Beginner Megathread](docs/BEGINNER_MEGATHREAD.md). It covers prerequisites, first installation, every command, normal player use, subtitle syncing, Anki, troubleshooting, backups, updates, and rollback.

## Screenshots

<p align="center">
  <img src="docs/screenshots/library.jpg" alt="AnimePi library and Continue Watching screen" width="100%">
</p>

<table>
  <tr>
    <td width="50%"><img src="docs/screenshots/player.jpg" alt="AnimePi dual-subtitle player with Japanese transcript"></td>
    <td width="50%"><img src="docs/screenshots/subtitle-timing.jpg" alt="AnimePi subtitle timing and calibration panel"></td>
  </tr>
  <tr>
    <td><strong>Dual-subtitle player</strong><br>Japanese and English track selection, furigana transcript, popup dictionary, and codec-aware playback.</td>
    <td><strong>Subtitle calibration</strong><br>Track-level analysis status, automatic alignment, manual anchors, nudging, undo, and reset.</td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/learning.jpg" alt="AnimePi immersion and learning dashboard"></td>
    <td><img src="docs/screenshots/onboarding.jpg" alt="AnimePi guided onboarding summary"></td>
  </tr>
  <tr>
    <td><strong>Learning dashboard</strong><br>Daily immersion, recent vocabulary, weekly activity, episode progress, and Anki state.</td>
    <td><strong>Guided setup</strong><br>A six-step onboarding flow for learning goals, playback, subtitles, dictionaries, and Anki.</td>
  </tr>
</table>

<sub>Screenshots use synthetic demo fixture data. No personal library or account information is shown.</sub>

## Features

- **Private profiles and onboarding:** Authenticated profiles, per-user preferences, and guided setup for playback, subtitles, dictionaries, goals, and Anki.
- **Local media library:** Continue Watching, episode progress, acquisition tracking, and Nyaa/Jimaku metadata polling.
- **Codec-aware playback:** Original media stays untouched while AnimePi direct-plays compatible files, remuxes streams, or creates authenticated CMAF/fMP4 HLS renditions.
- **Japanese learning player:** Selectable Japanese and English tracks, furigana transcripts, a popup dictionary, and distinct Watch and Study modes.
- **Audio-grounded subtitle sync:** Independent Japanese and English alignment, mismatch rejection, confidence metrics, manual anchors, and revisioned VTT output.
- **Honest immersion tracking:** Daily goals, weekly activity, recent vocabulary, episode progress, and evidence-based Seen, Looked up, Mined, Reviewed, Known, and Ignored states.
- **Managed Anki integration:** An authoritative desktop bridge, validated schemas, durable card outbox, synchronized audio and screenshots, and review telemetry.
- **Reliable local persistence:** SQLite WAL storage, persistent jobs, versioned migrations, health checks, backups, export, restore, and rollback tooling.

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

Raspberry Pi deployment and rollback are covered in the [beginner megathread](docs/BEGINNER_MEGATHREAD.md). Releases are activated through a versioned directory and `/home/pi/animepi/current` symlink.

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

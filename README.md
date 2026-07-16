# AnimePi

[![GitHub Downloads](https://img.shields.io/github/downloads/phyrobyte/OpenJP/total?logo=github&label=downloads)](https://github.com/phyrobyte/OpenJP/releases)
[![License: PolyForm Noncommercial](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue?logo=opensourceinitiative)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Raspberry%20Pi-C51A4A?logo=raspberrypi&logoColor=white)](https://www.raspberrypi.com/)

AnimePi is a private Raspberry Pi anime library system with a local web player, subtitle extraction/conversion helpers, acquisition automation, learning telemetry, and an Anki add-on for review sync.

## What It Does

- Tracks configured anime series and can poll Nyaa/Jimaku metadata sources.
- Organizes finished video files into a local media library.
- Extracts embedded subtitle tracks and converts `.srt`, `.ass`, and `.ssa` sources into browser-friendly `.vtt`.
- Serves a local web UI for playback, library browsing, profiles, telemetry, and learning data.
- Provides an Anki add-on bridge for review telemetry and AnimePi card identifiers.
- Includes tests for acquisition policy, subtitle helpers, media identity, learning, social APIs, and Anki add-on core logic.

## Repository Layout

```text
animepi_deploy/
  animepi.py             # acquisition, organization, manifest generation
  animepi_web.py         # local web server and app API
  animepi_subs.py        # subtitle extraction/conversion/index helpers
  animepi_learning.py    # learning profile/card/review helpers
  animepi_social.py      # watch-room/social helpers
  web/                   # browser UI assets
  tests/                 # pytest suite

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
pip install requests pytest
python animepi.py init
python animepi.py manifest
python animepi_web.py --config ./animepi.config.json
```

For a Raspberry Pi deployment, copy `animepi_deploy` to `/home/pi/animepi`, edit `animepi.config.json`, then install the provided systemd service/timer files after reviewing paths and service names.

## Anki Add-On

The Anki add-on source lives in `animepi_anki_addon`. Package it as an `.ankiaddon` archive when distributing locally. The add-on validates the AnimePi base URL, restricts plain HTTP to private LAN addresses, scans Anki review rows with an overlap window, and sends review telemetry tagged with `animepi::id::<id>`.

## Development

```bash
cd animepi_deploy
python -m pytest
```

The current codebase is intentionally lightweight and mostly standard-library Python. Keep secrets in local config files or environment variables; do not commit `animepi.config.json`, state files, packaged add-ons, or generated media artifacts.

## License

This project is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE). You may view, modify, and use the code for personal and other noncommercial purposes. Commercial use is not permitted.

Required Notice: Copyright (c) 2026 phyrobyte. Do not remove copyright notices or represent this project or derived work as your original, unaffiliated creation.

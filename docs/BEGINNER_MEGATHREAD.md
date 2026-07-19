# AnimePi Complete Beginner Megathread

This is the start-to-finish AnimePi manual. It is written for someone who has
never administered a Raspberry Pi, used `systemctl`, or installed a Python
application before.

Use the section that matches what you are trying to do:

- [I only want to use an existing AnimePi](#part-1-use-an-existing-animepi)
- [I want to install a new Pi](#part-2-install-animepi-on-a-new-pi)
- [I need the command list](#part-3-command-reference)
- [I want to understand subtitles](#part-4-subtitles)
- [I want to connect Anki](#part-5-anki)
- [Something is broken](#part-6-troubleshooting)
- [I need backups, updates, or rollback](#part-7-backups-updates-and-rollback)

## What AnimePi Is

AnimePi is a private, self-hosted anime library and Japanese-learning system.
The Raspberry Pi stores and organizes the library, serves the web app, prepares
browser-compatible playback, aligns Japanese and English subtitles to episode
audio, tracks active immersion time, and sends mined cards to Anki Desktop.

AnimePi is intended for a trusted local network. Do not expose port `8090`
directly to the public internet. Use media and metadata sources you are legally
authorized to access.

## Words Used In This Guide

| Word | Meaning |
| --- | --- |
| Pi | The Raspberry Pi running AnimePi. |
| Terminal | A text window where you type commands. |
| SSH | A way to open the Pi's terminal from another computer. |
| Repository | This project's files and Git history. |
| Release | One version of AnimePi stored under `/home/pi/animepi/releases`. |
| Service | A background program managed by Linux and `systemd`. |
| Source media | The original episode file. AnimePi does not modify it. |
| Rendition | A disposable browser-compatible playback copy. |
| Sidecar | The transcript panel beside or below the normal video player. |
| VAD | Voice activity detection, used to find speech boundaries. |
| ASR | Speech recognition, provided locally by `whisper.cpp`. |
| Manifest | The library index read by the web app. |

# Part 1: Use An Existing AnimePi

If somebody has already installed AnimePi on your network, you do not need to
run installation commands.

## 1. Open The App

Ask the administrator for the Pi's address. Open this in a modern browser:

```text
http://PI_IP_ADDRESS:8090
```

For example:

```text
http://192.168.0.238:8090
```

Chromium, Chrome, Firefox, and Safari are supported. The computer or phone must
normally be connected to the same local network as the Pi.

## 2. Create Or Enter Your Account

The first account created on a new installation becomes the administrator.
Later accounts are learners unless an administrator changes the stored state.

Each account has private:

- Playback progress and Continue Watching history.
- Immersion time and daily goals.
- Vocabulary evidence and mined cards.
- Subtitle timing corrections.
- Player, dictionary, and Anki preferences.

Do not share an account if you want separate progress and learning history.

## 3. Complete Onboarding

New accounts are offered a six-step setup:

1. **Learning:** choose a daily immersion goal, preferred subtitle language,
   and Watch or Study mode.
2. **Playback:** test a real local episode against the current browser.
3. **Subtitles:** choose the fullscreen subtitle layout, scale, furigana, and
   popup dictionary behavior.
4. **Dictionary:** test a Japanese lookup.
5. **Anki:** optionally pair Anki Desktop.
6. **Ready:** review the selected settings.

Choices save after each step. You can leave and resume later. To run onboarding
again, open **Settings > Account > Run onboarding again**. Rerunning onboarding
does not erase progress, vocabulary, cards, or subtitle corrections.

## 4. Find And Play An Episode

1. Open **Library**.
2. Select a series.
3. Select an episode.
4. Press Play.

The normal player always shows the subtitle sidecar. Its **Primary** and
**Secondary** menus choose which tracks are visible. A typical learning setup is
Japanese as Primary and English as Secondary.

The subtitle setting controls fullscreen only:

- **Sidecar transcript:** fullscreen video and transcript.
- **Video overlay:** fullscreen video with captions over the image.
- **Overlay and sidecar:** both presentations in fullscreen.

## 5. Watch Mode And Study Mode

**Watch** is uninterrupted viewing. Captions, transcript lookup, progress,
auto-next, and immersion tracking remain active.

**Study** pauses at primary cue boundaries and shows previous, replay, next, and
Create Anki actions for the current cue.

The dictionary opens when you select a Japanese word in a tokenized Japanese
subtitle. Opening the dictionary pauses playback in Study mode.

## 6. How Immersion Time Is Counted

AnimePi records active time every few seconds only when all of these are true:

- An episode is selected and has loaded metadata.
- The video is playing.
- The player is not muted and volume is above zero.
- Enough media is buffered to play.
- The browser tab is visible.

Paused, muted, hidden-tab, and stalled time is not counted. Open **Learning** to
see today's active minutes, the seven-day total, recent episodes, recent
vocabulary, and Anki status.

## 7. Add Or Find Series

Only administrators see **Sources**.

- **On-demand** finds a specific series or season and previews release matches.
- **Idle** contains tracked series, automatic discovery, acquisition guards,
  and health tools.
- Preview and confirmation exist to prevent an incorrect adaptation, season,
  batch, dub, or recap from being queued accidentally.

Use sources only when you have the right to access their content.

# Part 2: Install AnimePi On A New Pi

## Prerequisites

### Required Hardware

- Raspberry Pi 5 running a 64-bit Raspberry Pi OS or compatible Debian system
  is strongly recommended. A Pi 4 may serve the basic web app, but local
  subtitle analysis and browser rendition generation will be much slower.
- A user named `pi`. The supplied service files and release scripts use this
  username. Advanced users may edit every unit and path for another username.
- At least 4 GB RAM; 8 GB is recommended for subtitle analysis.
- Reliable wired Ethernet is strongly recommended.
- A USB SSD or HDD mounted at `/mnt/hdd`.
- Enough free storage for the library plus the default 100 GiB rendition cache.
- Adequate Pi cooling. Subtitle and media processing can use several cores.

### Required Software And Accounts

- Python 3.11 or newer is recommended.
- Git, FFmpeg, CMake, a C/C++ build toolchain, and Transmission.
- GitHub access to this repository.
- Optional: a Jimaku API token for automatic Japanese subtitle retrieval.
- Optional: Anki Desktop 24.11 or newer on a computer on the same network.

### Before Typing Commands

- Commands beginning with `$` are run as the normal `pi` user. Do not type the
  `$` character.
- Commands beginning with `sudo` ask for the Pi user's password.
- Replace placeholders such as `YOUR_DRIVE_UUID` and `PI_IP_ADDRESS`.
- Never paste a command you do not understand into a machine containing the
  only copy of important data.
- Back up an existing drive before changing mount configuration.

## Step 1: Connect With SSH

Find the Pi's IP address from its screen or router, then connect from another
computer:

```bash
ssh pi@PI_IP_ADDRESS
```

On the Pi itself, show its current addresses with:

```bash
hostname -I
```

## Step 2: Update The Operating System

```bash
sudo apt update
sudo apt full-upgrade -y
sudo reboot
```

Reconnect with SSH after the reboot.

## Step 3: Install System Packages

```bash
sudo apt install -y \
  git curl ca-certificates python3 python3-venv python3-pip \
  ffmpeg transmission-daemon transmission-cli \
  build-essential cmake pkg-config
```

Confirm the important programs:

```bash
python3 --version
ffmpeg -version
ffprobe -version
transmission-remote --version
cmake --version
```

## Step 4: Mount The Media Drive At `/mnt/hdd`

First inspect drives. This is read-only:

```bash
lsblk -f
```

This guide assumes the media partition is already formatted. It deliberately
does not provide a formatting command because choosing the wrong device would
erase it.

Create the mount point and find the partition UUID:

```bash
sudo mkdir -p /mnt/hdd
sudo blkid
```

Back up the mount table before editing it:

```bash
sudo cp /etc/fstab /etc/fstab.before-animepi
sudo nano /etc/fstab
```

Add one line using the real UUID and filesystem type reported by `lsblk -f`.
This example is for `ext4`:

```text
UUID=YOUR_DRIVE_UUID /mnt/hdd ext4 defaults,nofail,x-systemd.device-timeout=10 0 2
```

Test the entry:

```bash
sudo mount -a
findmnt /mnt/hdd
df -h /mnt/hdd
```

If `sudo mount -a` prints an error, restore the backup before rebooting:

```bash
sudo cp /etc/fstab.before-animepi /etc/fstab
```

## Step 5: Create Media Directories And Permissions

Installing Transmission creates the `debian-transmission` group. Give the Pi
and Transmission shared access to AnimePi's directories:

```bash
sudo install -d -o pi -g debian-transmission -m 2775 \
  /mnt/hdd/anime \
  /mnt/hdd/downloads \
  /mnt/hdd/.animepi_renditions \
  /mnt/hdd/.animepi_subtitle_analysis

sudo usermod -aG debian-transmission pi
sudo systemctl enable --now transmission-daemon
```

Log out and reconnect after changing group membership. Then test Transmission:

```bash
transmission-remote 127.0.0.1:9091 -l
```

An empty torrent list is fine. A connection or authorization error is not; fix
Transmission RPC before enabling acquisition.

## Step 6: Clone The Repository

If the repository is private when you install it, GitHub will require an
authenticated SSH key or a personal access token with read access. Do not put a
token directly in a command or in this guide.

```bash
cd /home/pi
git clone https://github.com/phyrobyte/OpenJP.git OpenJP
cd /home/pi/OpenJP
```

## Step 7: Create AnimePi's Runtime And First Release

```bash
mkdir -p /home/pi/animepi/releases \
  /home/pi/animepi/backups \
  /home/pi/animepi/models \
  /home/pi/animepi/vendor

python3 -m venv /home/pi/animepi/venv
/home/pi/animepi/venv/bin/pip install --upgrade pip
/home/pi/animepi/venv/bin/pip install -r animepi_deploy/requirements.txt

RELEASE="/home/pi/animepi/releases/$(date +%Y%m%d-%H%M%S)-$(git rev-parse --short HEAD)"
mkdir -p "$RELEASE"
git archive HEAD:animepi_deploy | tar -x -C "$RELEASE"
```

## Step 8: Create And Edit The Configuration

```bash
/home/pi/animepi/venv/bin/python "$RELEASE/animepi.py" \
  --config /home/pi/animepi/animepi.config.json init

nano /home/pi/animepi/animepi.config.json
```

Important configuration keys:

| Key | Beginner meaning |
| --- | --- |
| `library_dir` | Organized episodes, normally `/mnt/hdd/anime`. |
| `drop_dir` | Completed downloads waiting to be organized. |
| `database.path` | SQLite state database. Keep it on persistent storage. |
| `jimaku_token` | Optional Jimaku token. Treat it as a secret. |
| `poll_interval` | Seconds between acquisition checks. |
| `watch_interval` | Seconds between completed-download checks. |
| `no_client` | Set `true` to disable sending anything to a torrent client. |
| `client_command` | Command used to add an approved magnet to Transmission. |
| `acquisition` | Audio, subtitle, quality, batch, and queue safety policy. |
| `media` | Rendition location, cache limit, quality, CPU, and temperature. |
| `subtitle_sync` | Whisper binary, model paths, cache, CPU, and temperature. |
| `series` | Initially tracked series. This can also be managed in the UI. |

For a first test, set `"no_client": true` until the web app and preview command
both work. Protect the config because it may contain a Jimaku token:

```bash
chmod 600 /home/pi/animepi/animepi.config.json
```

Check that the JSON is valid:

```bash
/home/pi/animepi/venv/bin/python -m json.tool \
  /home/pi/animepi/animepi.config.json >/dev/null
```

## Step 9: Install The Offline Japanese Dictionary

This downloads JMdict data and pitch-accent data into
`/home/pi/animepi/jpdata`:

```bash
/home/pi/animepi/venv/bin/python "$RELEASE/animepi_jp.py" setup
/home/pi/animepi/venv/bin/python "$RELEASE/animepi_jp.py" health
```

## Step 10: Build The Pinned Subtitle Engine

AnimePi expects the pinned `whisper.cpp` build and two models at fixed default
paths. The model download commands come from the official `whisper.cpp` model
scripts.

```bash
cd /home/pi/animepi/vendor
git clone https://github.com/ggml-org/whisper.cpp.git
cd whisper.cpp
git checkout 080bbbe85230f624f0b52127f1ae1218247989f9

cmake -B build \
  -DWHISPER_BUILD_TESTS=OFF \
  -DWHISPER_BUILD_EXAMPLES=ON
cmake --build build --config Release -j3

./models/download-ggml-model.sh small-q5_1
./models/download-vad-model.sh silero-v6.2.0

cp models/ggml-small-q5_1.bin /home/pi/animepi/models/
cp models/ggml-silero-v6.2.0.bin /home/pi/animepi/models/
```

Verify the expected files:

```bash
test -x /home/pi/animepi/vendor/whisper.cpp/build/bin/whisper-cli
test -x /home/pi/animepi/vendor/whisper.cpp/build/bin/whisper-vad-speech-segments
test -f /home/pi/animepi/models/ggml-small-q5_1.bin
test -f /home/pi/animepi/models/ggml-silero-v6.2.0.bin
```

AnimePi can play raw subtitles without these models, but automatic audio-grounded
synchronization cannot run without them.

## Step 11: Validate State And Activate The Release

Run the migration check first:

```bash
/home/pi/animepi/venv/bin/python "$RELEASE/animepi_admin.py" \
  --config /home/pi/animepi/animepi.config.json migrate-state --dry-run
```

Then activate. The script installs dependencies, backs up existing state, runs
the real migration, switches `/home/pi/animepi/current`, installs service files,
starts services, and runs health checks:

```bash
sh "$RELEASE/scripts/activate_release.sh" "$RELEASE"
```

Confirm all core services:

```bash
systemctl is-active \
  animepi.service \
  animepi-web.service \
  animepi-worker.service \
  animepi-convert.service \
  animepi-subtitle-sync.service
```

Every line should say `active`.

## Step 12: Open The Web App And Create The Administrator

Find the Pi address:

```bash
hostname -I
```

Open `http://PI_IP_ADDRESS:8090`. The first account becomes the administrator.
Complete onboarding, then test one small, known-good episode before enabling
automatic acquisition.

## Step 13: Add Existing Local Media

AnimePi expects one series directory containing episode files. For example:

```text
/mnt/hdd/anime/
  Sousou no Frieren/
    Sousou no Frieren - S01E01.mkv
    Sousou no Frieren - S01E01.ja.ass
    Sousou no Frieren - S01E01.en.srt
```

After adding files, rebuild the manifest:

```bash
/home/pi/animepi/venv/bin/python /home/pi/animepi/current/animepi.py \
  --config /home/pi/animepi/animepi.config.json manifest
```

The original media remains authoritative. Do not manually rename or delete a
source while AnimePi is generating a rendition or analyzing subtitles.

# Part 3: Command Reference

All examples assume the standard installation paths.

Set a short shell variable for this terminal session:

```bash
AP=/home/pi/animepi/current
PY=/home/pi/animepi/venv/bin/python
CFG=/home/pi/animepi/animepi.config.json
```

These variables disappear when the terminal closes. That is normal.

## Important Paths

| Path | Contents |
| --- | --- |
| `/home/pi/OpenJP` | Git repository clone used to build releases. |
| `/home/pi/animepi/current` | Symlink to the active release. |
| `/home/pi/animepi/releases` | Immutable code releases. |
| `/home/pi/animepi/backups` | Activation and manual database backups. |
| `/home/pi/animepi/venv` | Shared Python virtual environment. |
| `/home/pi/animepi/animepi.config.json` | Startup configuration and secrets. |
| `/home/pi/animepi/models` | Whisper and VAD model files. |
| `/home/pi/animepi/jpdata` | Offline Japanese dictionary and pitch data. |
| `/mnt/hdd/anime` | Original library, subtitles, manifest, and database. |
| `/mnt/hdd/downloads` | Completed downloads waiting for organization. |
| `/mnt/hdd/.animepi_renditions` | Disposable browser playback cache. |
| `/mnt/hdd/.animepi_subtitle_analysis` | Resumable VAD and ASR analysis cache. |

## What Each Service Does

| Service | Responsibility |
| --- | --- |
| `animepi.service` | Acquisition polling, download organization, and library sweeps. |
| `animepi-web.service` | Accounts, API, web app, manifest, subtitles, and media serving. |
| `animepi-worker.service` | Persistent administrative command jobs. |
| `animepi-convert.service` | Browser rendition and media cache jobs. |
| `animepi-subtitle-sync.service` | VAD, Whisper, translation, and subtitle alignment jobs. |
| `animepi-aci.timer` | Optional daily low-priority shadow learning analysis. |

## Safe Status Commands

These commands only inspect state:

```bash
readlink -f /home/pi/animepi/current
systemctl --failed
systemctl is-active animepi-web animepi-worker animepi-convert animepi-subtitle-sync animepi
df -h /mnt/hdd
findmnt /mnt/hdd
free -h
hostname -I
$PY "$AP/animepi_admin.py" --config "$CFG" health
$PY "$AP/animepi_jp.py" health
transmission-remote 127.0.0.1:9091 -l
```

## Service Logs

Show the newest 100 lines without entering an interactive viewer:

```bash
journalctl -u animepi-web.service -n 100 --no-pager
journalctl -u animepi.service -n 100 --no-pager
journalctl -u animepi-worker.service -n 100 --no-pager
journalctl -u animepi-convert.service -n 100 --no-pager
journalctl -u animepi-subtitle-sync.service -n 100 --no-pager
```

Follow one log live. Press `Ctrl+C` to stop watching:

```bash
journalctl -u animepi-subtitle-sync.service -f
```

## Start, Stop, And Restart Services

```bash
sudo systemctl restart animepi-web.service
sudo systemctl restart animepi-subtitle-sync.service
sudo systemctl restart animepi-convert.service
sudo systemctl restart animepi.service
```

Restart the complete stack after configuration changes:

```bash
sudo systemctl restart \
  animepi.service \
  animepi-worker.service \
  animepi-convert.service \
  animepi-subtitle-sync.service \
  animepi-web.service
```

## Library And Acquisition Commands

Preview candidates without touching Transmission:

```bash
$PY "$AP/animepi.py" --config "$CFG" preview
```

Run one acquisition poll. This can queue approved matches when a client is
enabled:

```bash
$PY "$AP/animepi.py" --config "$CFG" poll
```

Run one completed-download organization pass:

```bash
$PY "$AP/animepi.py" --config "$CFG" watch
```

Rebuild only the library manifest:

```bash
$PY "$AP/animepi.py" --config "$CFG" manifest
```

Run the full subtitle, artwork, media-index, and manifest sweep:

```bash
$PY "$AP/animepi.py" --config "$CFG" postprocess
```

Track a series from the command line:

```bash
$PY "$AP/animepi.py" --config "$CFG" add "Sousou no Frieren" \
  --anilist-id 154587 --subcategory eng --quality 1080p
```

Approve a candidate that the guard held for manual review:

```bash
$PY "$AP/animepi.py" --config "$CFG" approve CANDIDATE_ID
```

Prefer the web **Sources** screen for normal use because it shows the candidate
metadata and confirmation context before state changes.

## Subtitle File Commands

Extract text subtitles embedded in MKV files and create VTT sidecars:

```bash
$PY "$AP/animepi_subs.py" --config "$CFG" extract
```

Convert existing SRT, ASS, and SSA sidecars to VTT:

```bash
$PY "$AP/animepi_subs.py" --config "$CFG" convert
```

Fetch Japanese subtitles for tracked series using Jimaku:

```bash
$PY "$AP/animepi_subs.py" --config "$CFG" jimaku
```

Automatic timing analysis is queued from the player's subtitle timing panel and
processed by `animepi-subtitle-sync.service`.

## Japanese Dictionary Commands

```bash
$PY "$AP/animepi_jp.py" setup
$PY "$AP/animepi_jp.py" health
$PY "$AP/animepi_jp.py" lookup "見る"
$PY "$AP/animepi_jp.py" tokenize "日本語を勉強します"
```

## Media Commands

Rebuild the verified media index without converting originals:

```bash
$PY "$AP/animepi_media.py" --config "$CFG" --reindex
```

Benchmark a representative file and select a Pi-friendly rendition profile:

```bash
$PY "$AP/animepi_admin.py" --config "$CFG" benchmark-media \
  "/mnt/hdd/anime/Series/Series - S01E01.mkv" --seconds 60
```

Do not use hidden destructive media options. Request managed renditions through
the player or worker so originals remain unchanged.

## Database Commands

Health and integrity:

```bash
$PY "$AP/animepi_admin.py" --config "$CFG" health
```

Create a consistent SQLite backup while services are running:

```bash
$PY "$AP/animepi_admin.py" --config "$CFG" backup \
  "/home/pi/animepi/backups/manual-$(date +%Y%m%d-%H%M%S)/animepi.db"
```

Export human-readable state documents for inspection:

```bash
$PY "$AP/animepi_admin.py" --config "$CFG" export \
  "/home/pi/animepi/exports/$(date +%Y%m%d-%H%M%S)"
```

## Development And Test Commands

Run these from a repository clone on a development computer or the Pi. They do
not require the system services:

```bash
cd /home/pi/OpenJP/animepi_deploy
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

PYTHONPATH=. python -m unittest discover -s tests -p 'test_*.py'
node --check web/app.js
git diff --check
```

`node --check` requires Node.js and is optional for normal Pi operation. The
Python test suite is the authoritative repository regression suite.

# Part 4: Subtitles

## Track Selection

The normal player sidecar always contains:

- **Primary:** the main cue timeline used by Study mode and card mining.
- **Secondary:** an optional complementary subtitle, usually English when the
  primary track is Japanese.

Select `None` for Secondary to display one track. Track selection changes what
is rendered; it does not modify the source subtitle files.

## Raw, Ready, Review, Rejected, And Failed

- **Raw:** source timing is being used.
- **Ready:** engine timing passed strict quality gates and is active.
- **Review:** a plausible result exists but is not safe to auto-apply.
- **Rejected:** the track appears mismatched, wrong-language, or from another
  episode. AnimePi intentionally refuses to warp it.
- **Failed:** a required model, tool, file, or processing stage failed.

Raw subtitles remain playable while analysis runs.

## Analyze Or Recompute A Track

1. Open an episode.
2. Select the desired Primary and Secondary tracks.
3. Open **Subtitle timing**.
4. Choose **Analyze** for a new result or **Recompute** to invalidate and rerun.
5. Leave the page if desired. The persistent job continues on the Pi.

The Pi analyzes audio locally in resumable chunks. A first Japanese and English
analysis can take around an hour on a Pi 5. Cached audio, VAD, ASR, translation,
and alignment results make later work faster.

## Manual Timing Corrections

- **-100 ms / +100 ms:** nudge the selected track.
- **Match cue to now:** anchor the active subtitle cue to the current video time.
- **Undo:** return to the previous correction revision.
- **Reset:** remove profile-specific correction and return to engine timing.

One anchor supplies an offset. Two anchors can represent offset and drift. Three
or more can support a constrained piecewise correction. Corrections belong to
the current profile and do not overwrite subtitle source files.

## Fullscreen Subtitle Layout

Open **Settings > Subtitles > Fullscreen subtitles**:

- Sidecar transcript keeps video and transcript together in fullscreen.
- Video overlay fullscreen shows captions over the video.
- Overlay and sidecar fullscreen shows both.

This setting never hides the sidecar in the normal player.

# Part 5: Anki

## Requirements

- Anki Desktop 24.11 or newer.
- The desktop computer can reach `http://PI_IP_ADDRESS:8090`.
- The AnimePi Bridge add-on from `animepi_anki_addon`.

The browser does not contact AnkiConnect. The desktop bridge is authoritative.

## Package And Install The Add-On

On a computer with this repository and the `zip` command:

```bash
cd animepi_anki_addon
zip -r ../animepi_bridge.ankiaddon \
  __init__.py bridge.py core.py manifest.json config.json config.md
```

In Anki Desktop:

1. Open **Tools > Add-ons**.
2. Choose **Install from file**.
3. Select `animepi_bridge.ankiaddon`.
4. Restart Anki.

## Pair Anki

1. In AnimePi, open **Settings > Anki** or onboarding's Anki step.
2. Create a six-digit pairing code.
3. In Anki Desktop, open **Tools > AnimePi > Pair**.
4. Enter `http://PI_IP_ADDRESS:8090`.
5. Enter the six-digit code before its ten-minute expiry.
6. Open **Tools > AnimePi > Status** to verify the bridge.

The bridge creates the `AnimePi Immersion` deck and note type idempotently. The
managed fields are Sentence, Expression, Reading, Meaning, Audio, Image, Source,
Episode, Timestamp, and AnimePiID.

## Mine A Card

1. Play an episode in Study mode.
2. Select or reach the desired primary subtitle cue.
3. Choose **Create Anki**.
4. Keep Anki Desktop open and choose **Tools > AnimePi > Sync Now** if the item
   does not import automatically.

Audio and image media use synchronized playback time. Repeated imports use an
idempotency key to avoid duplicate AnimePi cards.

## Review Telemetry Privacy

By default, the bridge reads review metadata only for `tag:animepi` cards. It
does not upload card text, answers, media, or unrelated tags. In Anki, use
**Tools > AnimePi > Settings** to choose the telemetry scope and searches.

# Part 6: Troubleshooting

If this is a new terminal session, define the command shortcuts again:

```bash
AP=/home/pi/animepi/current
PY=/home/pi/animepi/venv/bin/python
CFG=/home/pi/animepi/animepi.config.json
```

## The Website Does Not Open

On the Pi:

```bash
hostname -I
systemctl status animepi-web.service --no-pager
journalctl -u animepi-web.service -n 100 --no-pager
ss -ltn | grep 8090
```

Confirm the client is on the same network and uses `http`, not `https`. Restart
only the web service if the other services are healthy:

```bash
sudo systemctl restart animepi-web.service
```

## Login Or Onboarding Is Stuck

First reload once to receive the latest cache-busted JavaScript. Then inspect:

```bash
journalctl -u animepi-web.service -n 100 --no-pager
$PY "$AP/animepi_admin.py" --config "$CFG" health
```

Do not delete the database to reset a UI problem. Account and onboarding state
is stored there.

## An Episode Is Missing

```bash
$PY "$AP/animepi.py" --config "$CFG" manifest
find /mnt/hdd/anime -maxdepth 3 -type f | head -100
```

Check that the file extension is MKV, MP4, AVI, M4V, or MOV and that AnimePi can
read the file and parent directory.

## Video Takes A Long Time Or Will Not Play

The original codec may not be browser-compatible. Use **Prepare this episode**
and inspect the conversion worker:

```bash
journalctl -u animepi-convert.service -f
df -h /mnt/hdd
$PY "$AP/animepi_admin.py" --config "$CFG" health
```

Direct H.264 should start quickly. HEVC, AV1, VP9, 10-bit, or incompatible audio
may require a managed rendition. The first rendition is CPU-heavy; later plays
reuse the cache.

## Sidecar Or Track Menus Are Missing

The sidecar must be visible outside fullscreen regardless of fullscreen subtitle
preference. Reload the page and confirm the current release:

```bash
readlink -f /home/pi/animepi/current
```

If it still disappears, capture the browser width and current release, then
check `animepi-web` logs. On narrow screens the sidecar appears below the video.

## Subtitles Are Badly Timed

1. Confirm the correct episode and track are selected.
2. Open **Subtitle timing** and inspect Raw, Ready, Review, or Rejected status.
3. Analyze the track and watch the worker log.
4. Use Match cue to now only after confirming the cue belongs to this episode.

```bash
journalctl -u animepi-subtitle-sync.service -f
test -x /home/pi/animepi/vendor/whisper.cpp/build/bin/whisper-cli
ls -lh /home/pi/animepi/models/
```

A wrong-episode English file should be Rejected. That is a safety feature, not a
sync failure.

## Subtitle Analysis Pauses

AnimePi yields subtitle work to playback and rendition jobs. It also pauses at
the configured thermal limit. Check temperature and logs:

```bash
cat /sys/class/thermal/thermal_zone0/temp
journalctl -u animepi-subtitle-sync.service -n 100 --no-pager
```

The thermal value is thousandths of a degree Celsius. For example, `72000`
means 72 C.

## Dictionary Lookup Fails

```bash
$PY "$AP/animepi_jp.py" health
$PY "$AP/animepi_jp.py" lookup "見る"
```

If the database is missing, rerun:

```bash
$PY "$AP/animepi_jp.py" setup
sudo systemctl restart animepi-web.service
```

## Anki Does Not Import Cards

1. Keep Anki Desktop open.
2. Use **Tools > AnimePi > Status**.
3. Use **Tools > AnimePi > Sync Now**.
4. In AnimePi, inspect **Learning > Anki** and **Settings > Anki**.
5. Pair again if the device token was revoked.

The server rejects new card jobs when pairing or schema validation is invalid,
instead of silently losing the card.

## Disk Space Is Low

```bash
df -h /mnt/hdd
du -sh /mnt/hdd/.animepi_renditions
du -sh /mnt/hdd/.animepi_subtitle_analysis
du -sh /mnt/hdd/anime
```

The rendition cache is disposable and has LRU eviction. Source media is not.
Use the Storage settings and health tools before deleting files by hand.

## Transmission Does Not Accept Jobs

```bash
systemctl status transmission-daemon.service --no-pager
transmission-remote 127.0.0.1:9091 -l
journalctl -u transmission-daemon.service -n 100 --no-pager
```

Verify `drop_dir`, `client_command`, and directory permissions. Keep
`"no_client": true` while diagnosing acquisition rules.

# Part 7: Backups, Updates, And Rollback

If this is a new terminal session, define the command shortcuts again:

```bash
AP=/home/pi/animepi/current
PY=/home/pi/animepi/venv/bin/python
CFG=/home/pi/animepi/animepi.config.json
```

## What Must Be Backed Up

At minimum, back up:

- `/mnt/hdd/anime/.animepi.db`
- `/home/pi/animepi/animepi.config.json`
- Original media and subtitle source files if they are not replaceable.
- `/home/pi/animepi/jpdata` if you want to avoid rebuilding dictionaries.

Renditions and subtitle-analysis caches can be regenerated.

## Manual Backup

```bash
STAMP=$(date +%Y%m%d-%H%M%S)
$PY "$AP/animepi_admin.py" --config "$CFG" backup \
  "/home/pi/animepi/backups/$STAMP/animepi.db"
cp -p "$CFG" "/home/pi/animepi/backups/$STAMP/animepi.config.json"
```

Copy the resulting backup directory to another physical device. A backup stored
only on the same drive is not protection against drive failure.

## Update AnimePi

From the repository clone:

```bash
cd /home/pi/OpenJP
git fetch origin
git pull --ff-only origin main

RELEASE="/home/pi/animepi/releases/$(date +%Y%m%d-%H%M%S)-$(git rev-parse --short HEAD)"
mkdir -p "$RELEASE"
git archive HEAD:animepi_deploy | tar -x -C "$RELEASE"

sh "$RELEASE/scripts/activate_release.sh" "$RELEASE"
```

Activation automatically creates a timestamped database backup, stops services
around migration, and prints the final health report. Read that report and do
not consider the update successful unless database integrity is `ok` and the
required tools report healthy.

Verify after updating:

```bash
readlink -f /home/pi/animepi/current
systemctl is-active animepi animepi-web animepi-worker animepi-convert animepi-subtitle-sync
$PY /home/pi/animepi/current/animepi_admin.py --config "$CFG" health
```

## Roll Back Code

List releases newest first:

```bash
ls -1dt /home/pi/animepi/releases/*
```

Choose the known-good previous directory, then run:

```bash
sh /home/pi/animepi/current/scripts/rollback_release.sh \
  /home/pi/animepi/releases/PREVIOUS_RELEASE_DIRECTORY
```

## Roll Back Code And Database

Only restore a database when the release migration or stored state is known to
be bad. This discards changes made after that backup.

List backups:

```bash
find /home/pi/animepi/backups -maxdepth 2 -name animepi.db -print
```

Then supply both the previous release and matching backup:

```bash
sh /home/pi/animepi/current/scripts/rollback_release.sh \
  /home/pi/animepi/releases/PREVIOUS_RELEASE_DIRECTORY \
  /home/pi/animepi/backups/BACKUP_TIMESTAMP/animepi.db
```

Confirm services and database health immediately after rollback.

# Beginner Safety Checklist

Before enabling unattended acquisition and processing, confirm every item:

- [ ] `/mnt/hdd` mounts automatically after reboot.
- [ ] `df -h /mnt/hdd` shows the expected physical drive and free space.
- [ ] Transmission responds locally.
- [ ] The configuration parses as valid JSON.
- [ ] The dictionary health command succeeds.
- [ ] The Whisper binary and both model files exist.
- [ ] Database integrity reports `ok`.
- [ ] All five core AnimePi services are active.
- [ ] The web app opens from another device on the LAN.
- [ ] A test account can complete onboarding.
- [ ] One H.264 episode plays directly.
- [ ] One incompatible episode can prepare a rendition without modifying its
  source hash.
- [ ] Primary and Secondary subtitle selectors are visible outside fullscreen.
- [ ] A known Japanese subtitle can be analyzed.
- [ ] A deliberately wrong subtitle is rejected rather than warped.
- [ ] Anki pairs and imports one test card, if Anki is enabled.
- [ ] A database backup exists on another physical device.

## Getting Useful Help

When reporting a problem, include:

```bash
readlink -f /home/pi/animepi/current
$PY "$AP/animepi_admin.py" --config "$CFG" health
systemctl --failed
journalctl -u RELEVANT-SERVICE.service -n 100 --no-pager
```

Also include the browser name, device type, episode codec, selected subtitle
track, and the exact visible error. Remove passwords, tokens, cookies, pairing
codes, database files, and private media paths before posting logs.

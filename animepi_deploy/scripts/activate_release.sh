#!/bin/sh
set -eu

if [ "$#" -ne 1 ]; then
  echo "usage: $0 RELEASE_DIRECTORY" >&2
  exit 2
fi

ROOT=/home/pi/animepi
RELEASE=$(readlink -f "$1")
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP="$ROOT/backups/$STAMP"

test -f "$RELEASE/animepi_web.py"
mkdir -p "$ROOT/releases" "$ROOT/backups" /mnt/hdd/anime
mkdir -p "$BACKUP"
sudo install -d -o pi -g debian-transmission -m 2775 /mnt/hdd/.animepi_renditions
sudo install -d -o pi -g debian-transmission -m 2775 /mnt/hdd/.animepi_subtitle_analysis

if [ -e /mnt/hdd/anime/.animepi.db ]; then
  "$ROOT/venv/bin/python" "$RELEASE/animepi_admin.py" --config "$ROOT/animepi.config.json" backup "$BACKUP/animepi.db"
fi
for state in /mnt/hdd/anime/.animepi_web_state.json /mnt/hdd/anime/.animepi_state.json; do
  [ ! -f "$state" ] || cp -p "$state" "$BACKUP/"
done

"$ROOT/venv/bin/pip" install --disable-pip-version-check -r "$RELEASE/requirements.txt"
"$ROOT/venv/bin/python" "$RELEASE/animepi_admin.py" --config "$ROOT/animepi.config.json" migrate-state --dry-run

sudo systemctl stop animepi-web animepi-worker animepi-subtitle-sync animepi-convert animepi || true
"$ROOT/venv/bin/python" "$RELEASE/animepi_admin.py" --config "$ROOT/animepi.config.json" migrate-state
ln -sfn "$RELEASE" "$ROOT/current.new"
mv -Tf "$ROOT/current.new" "$ROOT/current"

for unit in animepi.service animepi-web.service animepi-worker.service animepi-convert.service animepi-subtitle-sync.service; do
  sudo install -m 0644 "$RELEASE/$unit" "/etc/systemd/system/$unit"
done
sudo systemctl disable --now animepi-postprocess.timer 2>/dev/null || true
sudo rm -f /etc/systemd/system/animepi-postprocess.timer /etc/systemd/system/animepi-postprocess.service
sudo systemctl disable --now animepi-aci.timer animepi-aci.service 2>/dev/null || true
sudo rm -f /etc/systemd/system/animepi-aci.timer /etc/systemd/system/animepi-aci.service
sudo systemctl daemon-reload
sudo systemctl enable animepi animepi-web animepi-worker animepi-convert animepi-subtitle-sync
sudo systemctl restart animepi animepi-worker animepi-convert animepi-subtitle-sync animepi-web

"$ROOT/venv/bin/python" "$RELEASE/animepi_admin.py" --config "$ROOT/animepi.config.json" health
echo "release=$RELEASE backup=$BACKUP"

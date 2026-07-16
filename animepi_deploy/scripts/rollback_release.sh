#!/bin/sh
set -eu

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
  echo "usage: $0 PREVIOUS_RELEASE [DATABASE_BACKUP]" >&2
  exit 2
fi

ROOT=/home/pi/animepi
PREVIOUS=$(readlink -f "$1")
DATABASE=${2:-}
test -f "$PREVIOUS/animepi_web.py"

sudo systemctl stop animepi-web animepi-worker animepi-subtitle-sync animepi-convert animepi || true
if [ -n "$DATABASE" ]; then
  test -f "$DATABASE"
  cp -p "$DATABASE" /mnt/hdd/anime/.animepi.db
  rm -f /mnt/hdd/anime/.animepi.db-wal /mnt/hdd/anime/.animepi.db-shm
fi
ln -sfn "$PREVIOUS" "$ROOT/current.new"
mv -Tf "$ROOT/current.new" "$ROOT/current"
sudo systemctl daemon-reload
sudo systemctl restart animepi animepi-worker animepi-convert animepi-subtitle-sync animepi-web


#!/bin/sh
# Backup game asset dengan beberapa generasi + symlink latest.
# Pakai: tools/backup-game.sh [game] [jumlah-generasi]
set -eu
GAME=${1:-projectqt}
KEEP=${2:-3}
SRC=/opt/spine-viewer/assets/$GAME
B=/opt/backups/spine-viewer/$GAME
[ -d "$SRC" ] || { echo "tidak ada: $SRC" >&2; exit 1; }
mkdir -p "$B"
TS=$(date +%Y%m%dT%H%M%S)
cp -a "$SRC" "$B/$TS"
ln -sfn "$TS" "$B/latest"
# Hapus generasi tertua di atas batas; symlink latest tidak ikut.
ls -1d "$B"/20* 2>/dev/null | sort | head -n -"$KEEP" | while read -r old; do
	rm -rf "$old"
done
echo "$B/$TS"

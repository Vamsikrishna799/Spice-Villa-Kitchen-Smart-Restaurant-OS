#!/bin/bash
# Timestamped backup of the whole database (one file = all your data).
# Usage: ./backup.sh [backup-folder]   (default: ./backups)
# Tip: schedule daily, e.g. cron:  0 23 * * *  cd /path/to/spice-villa-app && ./backup.sh
set -e
cd "$(dirname "$0")"
DB="${SPICE_DB:-spice_villa.db}"
DEST="${1:-backups}"
mkdir -p "$DEST"
STAMP="$(date +%Y%m%d-%H%M%S)"
OUT="$DEST/spice_villa-$STAMP.db"
if command -v sqlite3 >/dev/null 2>&1; then
  sqlite3 "$DB" ".backup '$OUT'"   # safe even while app is running (WAL)
else
  .venv/bin/python - "$DB" "$OUT" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close(); src.close()
PY
fi
echo "Backup saved: $OUT"
# keep the newest 30 backups
ls -t "$DEST"/spice_villa-*.db 2>/dev/null | tail -n +31 | xargs -r rm -f

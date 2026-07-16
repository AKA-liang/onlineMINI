#!/usr/bin/env bash
set -Eeuo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_DIR="${1:-}"

[ -n "$TARGET_DIR" ] || { echo "Usage: bash scripts/sync-to-existing-linux.sh /srv/onlinemini" >&2; exit 2; }
command -v rsync >/dev/null 2>&1 || { echo "FATAL: rsync is required" >&2; exit 1; }
[ -d "$TARGET_DIR" ] || { echo "FATAL: target does not exist: $TARGET_DIR" >&2; exit 1; }
[ -f "$TARGET_DIR/.env" ] || { echo "FATAL: target .env is missing: $TARGET_DIR/.env" >&2; exit 1; }

rsync -a --delete \
  --exclude '.env' \
  --exclude 'backups/' \
  --exclude '.git/' \
  --exclude '.venv/' \
  --exclude '.pytest_cache/' \
  --exclude '.ruff_cache/' \
  --exclude '.mypy_cache/' \
  --exclude '__pycache__/' \
  "$SOURCE_DIR/" "$TARGET_DIR/"

echo "Sync complete; preserved .env and backups/"

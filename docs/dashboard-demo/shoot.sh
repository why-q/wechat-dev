#!/usr/bin/env bash
# Screenshot rendered dashboard snapshots with headless Chromium.
# Usage: docs/dashboard-demo/shoot.sh [snapshot_dir] [width] [height] [suffix]
set -euo pipefail
DIR="${1:-.tmp/snapshots}"
W="${2:-1440}"
H="${3:-2000}"
SUFFIX="${4:-}"
CHROME="$(ls -d "$HOME"/.cache/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell 2>/dev/null | head -1)"
for f in "$DIR"/*.html; do
  name="$(basename "$f" .html)"
  "$CHROME" --no-sandbox --disable-gpu --no-zygote --single-process --hide-scrollbars \
    --force-device-scale-factor=1 --window-size="$W,$H" \
    --screenshot="$DIR/$name$SUFFIX.png" "file://$(realpath "$f")" >/dev/null 2>&1 || echo "fail $name"
done
ls "$DIR"/*.png

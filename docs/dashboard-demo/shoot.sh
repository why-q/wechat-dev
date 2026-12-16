#!/usr/bin/env bash
# Screenshot rendered dashboard snapshots with headless Chromium.
# Usage: docs/dashboard-demo/shoot.sh [snapshot_dir] [width] [height] [suffix]
set -euo pipefail
DIR="${1:-.tmp/snapshots}"
W="${2:-1440}"
H="${3:-2000}"
SUFFIX="${4:-}"
shopt -s nullglob
html_files=("$DIR"/*.html)
if ((${#html_files[@]} == 0)); then
  printf 'fail: no HTML snapshots in %s\n' "$DIR" >&2
  exit 1
fi
chromes=("$HOME"/.cache/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell)
if ((${#chromes[@]} == 0)) || [[ ! -x ${chromes[0]} ]]; then
  printf 'fail: Chromium headless shell not found\n' >&2
  exit 1
fi
CHROME="${chromes[0]}"
images=()
failed=0
for f in "${html_files[@]}"; do
  name="$(basename "$f" .html)"
  image="$DIR/$name$SUFFIX.png"
  rm -f -- "$image"
  if "$CHROME" --no-sandbox --disable-gpu --no-zygote --single-process --hide-scrollbars \
    --force-device-scale-factor=1 --window-size="$W,$H" \
    --screenshot="$image" "file://$(realpath "$f")" >/dev/null 2>&1; then
    if [[ -s $image ]]; then
      images+=("$image")
    else
      printf 'fail %s: screenshot was not created\n' "$name" >&2
      failed=1
    fi
  else
    status=$?
    rm -f -- "$image"
    printf 'fail %s: Chromium exited %s\n' "$name" "$status" >&2
    failed=1
  fi
done
if ((failed)); then
  for image in "${images[@]}"; do rm -f -- "$image"; done
  exit 1
fi
printf '%s\n' "${images[@]}"

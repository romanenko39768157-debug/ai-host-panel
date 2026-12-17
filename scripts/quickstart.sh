#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 022
target=.lab/models/llm/stories/stories15M-q4_0.gguf
sha=66967fbece6dbe97886593fdbb73589584927e29119ec31f08090732d1861739
base=https://huggingface.co/ggml-org/models/resolve/499bc8821c6b12b4e53c5bffcb21ec206f212d81
mkdir -p "$(dirname "$target")" .lab/models/loras .lab/models/loras_src
if [ ! -f "$target" ]; then
    tmp=$(mktemp "$target.XXXXXXXX")
    trap 'rm -f -- "$tmp"' EXIT
    curl -fsSL --retry 3 --connect-timeout 15 --max-time 180 "$base/tinyllamas/stories15M-q4_0.gguf" -o "$tmp"
    printf '%s  %s\n' "$sha" "$tmp" | sha256sum -c -
    chmod 644 "$tmp"
    mv "$tmp" "$target"
fi
printf '%s  %s\n' "$sha" "$target" | sha256sum -c -
docker compose -p ai-panel-lab -f compose.cpu.yaml config --quiet
docker compose -p ai-panel-lab -f compose.cpu.yaml up --build -d --wait --wait-timeout 150
curl -fsS "http://127.0.0.1:${PANEL_LAB_PORT:-18010}/healthz"
printf '\nPanel ready at http://127.0.0.1:%s\n' "${PANEL_LAB_PORT:-18010}"

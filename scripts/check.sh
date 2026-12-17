#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
compose() { docker compose -p ai-panel-lab -f compose.cpu.yaml "$@"; }
sh scripts/quickstart.sh
compose run --rm --no-deps -T -v "$PWD/tests:/app/tests:ro" panel python -m unittest discover -s tests -v
compose exec -T panel python - before < scripts/smoke.py
compose up --force-recreate --no-deps --wait --wait-timeout 90 -d panel
compose exec -T panel python - after < scripts/smoke.py
echo 'PASS: fresh install, inference, quota, persistence, revocation'

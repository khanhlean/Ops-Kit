#!/bin/bash
set -euo pipefail
bash -n install.sh
ruff check .
ruff format --check .
python -m unittest discover -v
for file in config/sites/*/hosts/*.yaml; do
  host=$(basename "$file" .yaml)
  site=$(basename "$(dirname "$(dirname "$file")")")
  python build.py "$site/$host"
  artifact="dist/opskit-$site-$host.pyz"
  python -I -S "$artifact" plan >/dev/null
  units=$(mktemp -d)
  python -I -S "$artifact" render "$units" >/dev/null
  systemd-analyze verify --man=no "$units"/*
done

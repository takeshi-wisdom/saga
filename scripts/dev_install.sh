#!/usr/bin/env bash
# Install this checkout as the global `saga` tool (editable), stamping a unique
# local version (<base>+<YYYYmmddHHMMSS>) so the startup banner shows which
# install is running. The stamp lives only in the installed metadata;
# pyproject.toml is restored afterwards.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
ROOT="$SCRIPT_DIR/.."
PYPROJECT="$ROOT/pyproject.toml"

base="$(sed -nE 's/^version = "([^"+]+).*"/\1/p' "$PYPROJECT" | head -1)"
version="${base}+$(date +%Y%m%d%H%M%S)"

backup="$(mktemp)"
cp "$PYPROJECT" "$backup"
trap 'cp "$backup" "$PYPROJECT"; rm -f "$backup"' EXIT

sed -i -E "0,/^version = \".*\"/s//version = \"${version}\"/" "$PYPROJECT"
uv tool install --reinstall --editable "$ROOT"
echo "installed saga ${version}"

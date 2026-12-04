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

# No `sed -i`: GNU and BSD (macOS) sed disagree on its argument, and BSD sed
# took the next flag as a backup suffix and stamped nothing.
sed -E "s/^version = \"[^\"]*\"/version = \"${version}\"/" "$backup" >"$PYPROJECT"
uv tool install --reinstall --editable "$ROOT"

# Report what the installed tool says, not what was intended, so a stamp that
# didn't take fails here instead of passing for one that did.
installed="$("$(uv tool dir --bin)/saga" --version)"
if [[ "$installed" != "saga ${version}" ]]; then
  echo "error: expected saga ${version}, but the installed tool reports: ${installed}" >&2
  exit 1
fi
echo "installed ${installed}"

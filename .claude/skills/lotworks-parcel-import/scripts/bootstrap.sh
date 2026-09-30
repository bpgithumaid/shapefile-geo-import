#!/usr/bin/env bash
# Create (once) the skill's private Python venv and print its python path.
# Usage: PY=$(bash scripts/bootstrap.sh)
set -euo pipefail
SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$SKILL_DIR/.venv"
REQS="$SKILL_DIR/scripts/requirements.txt"
STAMP="$VENV/.reqs.sha"

want="$(shasum "$REQS" | cut -d' ' -f1)"
if [[ ! -x "$VENV/bin/python" ]]; then
  python3 -m venv "$VENV" >&2
fi
if [[ ! -f "$STAMP" || "$(cat "$STAMP")" != "$want" ]]; then
  "$VENV/bin/pip" install -q --upgrade pip >&2
  "$VENV/bin/pip" install -q -r "$REQS" >&2
  echo "$want" > "$STAMP"
fi
echo "$VENV/bin/python"

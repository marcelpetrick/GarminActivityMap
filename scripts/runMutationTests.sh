#!/usr/bin/env bash
# Run the mutation tests and enforce the score. Pass mutant name patterns such as
# "activity_map.geo*" to check only a part; the gate then needs all other parts.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
# shellcheck disable=SC1091
. .venv/bin/activate

export QT_QPA_PLATFORM=offscreen
export ACTIVITY_MAP_DISABLE_TILES=1

if [ "$#" -eq 0 ]; then
  # Cached results follow only code changes, so weaker tests would go unnoticed.
  rm -rf mutants
fi
mutmut run "$@"
if [ "$#" -eq 0 ]; then
  python scripts/quality_gate.py mutation mutants
fi

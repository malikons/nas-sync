#!/usr/bin/env bash
# Builds dist/nas-sync, one file that needs only Python 3.12+ and Unison, plus the source archive and
# SHA256SUMS. Reproducible: the same commit gives the same bytes. Options: see tools/build.py --help.
set -euo pipefail
cd "$(dirname "$0")"
exec python3 tools/build.py "$@"

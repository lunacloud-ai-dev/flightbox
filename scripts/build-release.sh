#!/usr/bin/env bash
# Fills <folder> with what goes into the release zip. Called by .github/scripts/pack-release.sh.
#   bash scripts/build-release.sh <version> <folder>
set -euo pipefail
exec python3 -I "$(dirname "$0")/build_release.py" "$1" "$2"

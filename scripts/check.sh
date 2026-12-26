#!/usr/bin/env bash
# Project checks: tests, linters, type checks. CI and the Claude Code Stop hook both run this.
# When the first code lands, replace the last line, marker included: CI then fails until you do.
# A repo without code, such as prompts only, can leave it as it is.
#   Python: python -m pip install --require-hashes -r .github/security/requirements-ci.txt
#           ruff check . && ruff format --check . && mypy && pytest
#   Java:   ./mvnw -B verify
set -euo pipefail
exit 0 # TEMPLATE-MARKER: no project checks chosen yet

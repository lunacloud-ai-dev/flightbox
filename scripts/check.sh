#!/usr/bin/env bash
# Project checks: linters, type checks, tests. CI and the Claude Code Stop hook both run this.
# Outside CI, a tool that is not installed is skipped with a note. The exact versions are in
# .github/security/requirements-ci.txt.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "${CI:-}" = "true" ]; then
  python3 -m pip install --quiet --disable-pip-version-check --require-hashes -r .github/security/requirements-ci.txt
fi

check() {
  if command -v "$1" >/dev/null || [ "${CI:-}" = "true" ]; then
    "$@"
  else
    echo "skipped: $1 is not installed"
  fi
}

check ruff check src scripts tests
check ruff format --check src scripts tests
check mypy
PYTHONPATH=src:tests python3 -m unittest discover -s tests </dev/null

# Advisory: they report, a person decides.
check bandit -r src scripts -ll -q || echo "::warning::bandit reported findings, see above"
if [ "${CI:-}" = "true" ]; then
  pip-audit -r .github/security/requirements-ci.txt --no-deps --disable-pip || echo "::warning::pip-audit reported findings"
fi
if [ "${CI:-}" = "true" ]; then
  # Its own environment, so that its dependencies cannot change the tools above.
  venv="$(mktemp -d)/semgrep"
  {
    python3 -m venv "$venv" &&
      "$venv/bin/python" -m pip install --quiet --disable-pip-version-check --require-hashes \
        -r .github/security/requirements-semgrep.txt &&
      SEMGREP_SEND_METRICS=off "$venv/bin/semgrep" --config .github/semgrep/ --metrics=off \
        --disable-version-check --error --quiet src scripts
  } || echo "::warning::semgrep failed or reported findings, see above"
fi

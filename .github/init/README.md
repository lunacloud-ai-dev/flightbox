# {{PROJECT_NAME}}

[![CI](https://github.com/{{PROJECT_REPO}}/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/{{PROJECT_REPO}}/actions/workflows/ci.yml?query=branch%3Amain)
[![License: {{PROJECT_LICENSE}}](https://img.shields.io/badge/license-{{PROJECT_LICENSE_BADGE}}-green)](LICENSE)

[Latest release](https://github.com/{{PROJECT_REPO}}/releases/latest) ·
[Changelog](CHANGELOG.md)

{{PROJECT_DESCRIPTION}}

> **Status:** FILL-IN: what works today, what is planned.

<!-- Add a screenshot or a short output sample here if the result is visual. -->

## What it does

- FILL-IN: the main things a user gets, one per line.

## Quick start

FILL-IN: the shortest path from download to a first result.

```bash
# FILL-IN
```

## Requirements

- FILL-IN: runtime and version, operating systems, accounts or keys.

## Install

1. Download `{{PROJECT_NAME}}-X.Y.Z.zip` from the
   [latest release](https://github.com/{{PROJECT_REPO}}/releases/latest) and unpack it.
2. FILL-IN: the install command, for each platform if they differ.

## Use

FILL-IN: the common tasks, each with a command or a short example.

## Configuration

| Setting | Default | What it does |
|---|---|---|
| FILL-IN | | |

## Upgrade

FILL-IN: how to move to a newer version, and what is kept.

## Uninstall

FILL-IN: the command, what it removes, and what stays (settings, data).

## Known issues and limitations

- FILL-IN, or "None known".

## Security and privacy

FILL-IN: what data it reads, what it stores, and when it uses the network.

## Repository layout

| Path | What it holds |
|---|---|
| `src/`, `tests/` | Code and tests |
| `scripts/` | `check.sh` (tests and linters), `build-release.sh` (contents of the release zip) |
| `docs/` | The project website |
| `private_docs/` | Plans, decision records, AI files; not on the website |

## Development

```bash
bash scripts/check.sh     # the same checks CI runs
```

Work on a branch, open a pull request with a Conventional Commits title (`feat:`, `fix:`), and turn
on auto-merge: it merges by itself once `validate` is green.

## License

{{PROJECT_LICENSE}}, see [LICENSE](LICENSE).

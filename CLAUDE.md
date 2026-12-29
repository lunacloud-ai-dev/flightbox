# CLAUDE.md

Guidance for Claude Code in this repository.

## What this is

FlightBox: Local, tamper-evident record of what AI coding agents did, for Claude Code, Copilot CLI and VS Code

## Commands

```bash
bash scripts/check.sh                                          # project tests and linters
python3 -I .github/scripts/check_structure.py .                # repo skeleton
python3 -I .github/scripts/check_workflows.py .github/workflows
python3 -I .github/scripts/redflag_scan.py .
python3 -I .github/scripts/secret_scan.py . --history
```

## Conventions

- Work on a branch and open a pull request; `main` accepts only pull requests, merged with `validate` green.
- Pull request titles use Conventional Commits (`feat:`, `fix:`, `feat!:`). The title becomes the
  commit on `main` for merge and squash; with rebase, each commit title counts.
- Add user-visible changes under `## Unreleased` in `CHANGELOG.md`.
- `.github/workflows/ci.yml`, `release.yml`, `.github/rulesets/` and `.github/scripts/` come from
  `lunacloud-repo-template`. Change them there, not here. Project specifics go in
  `scripts/check.sh`, `scripts/build-release.sh` and `.github/repo-standard.json`.
- `docs/` is the public website and nothing else. This repository is public: do not commit plans,
  decision records or AI working files, and do not create `private_docs/`.
- Update `README.md` (install, use, upgrade, uninstall) in the pull request that changes behaviour.
- Workflows: actions pinned to a full commit SHA, a top-level `permissions:` block,
  `persist-credentials: false` on checkout, no `pull_request_target`,
  `workflow_run` or `issue_comment`. Pass `github.event.*` and branch names (`github.ref`, `head_ref`,
  `base_ref`, `ref_name`) to `run:` steps through `env:`.
- Explain decisions that are hard to reverse in the pull request description.

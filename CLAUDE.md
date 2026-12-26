# CLAUDE.md

Guidance for Claude Code in this repository.

## What this is

The template and settings standard for lunacloud repositories. `.github/init/` holds the files that
`init_repo.py` copies into a new project; `.github/standard/settings.json` holds the settings standard.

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
- This repo is the source of the managed files (`MANAGED` in `.github/scripts/repo_standard.py`).
  Keep them project-neutral; projects set specifics in `scripts/check.sh`,
  `scripts/build-release.sh` and `.github/repo-standard.json`.
- Settings standard: `.github/standard/settings.json`. Rules and migration: `private_docs/repo-standard.md`.
- Workflows: actions pinned to a full commit SHA, a top-level `permissions:` block,
  `persist-credentials: false` on checkout, no `pull_request_target`,
  `workflow_run` or `issue_comment`. Pass `github.event.*` and branch names (`github.ref`, `head_ref`,
  `base_ref`, `ref_name`) to `run:` steps through `env:`.
- Decisions that are hard to reverse get a short record in `private_docs/adr/`.

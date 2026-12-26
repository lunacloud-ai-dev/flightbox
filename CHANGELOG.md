# Changelog

Versions follow [Semantic Versioning](https://semver.org/). Releases are tagged `vX.Y.Z`.

## Unreleased

- First version. Records sessions of Claude Code, Copilot CLI and VS Code in a local, hash-chained ledger:
  prompts, replies, tool calls, file hashes before and after, Git state and token counts.
- Secrets are redacted before anything is stored. Prompts and tool output are capped at 16 KB each.
- `verify`, external anchors (a file or a Git repository), evidence bundles with a proof-only mode, and
  disclosure of single events.
- Optional signatures with OpenSSH's `ssh-keygen`.
- `scripts/install.py` installs, upgrades and removes flightbox from a clone. Recording is off until `flightbox on`.
- Parts of the code come from PromptSuite's flightlog (MIT, Emre Kaplan), changed and hardened.

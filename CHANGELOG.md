# Changelog

Versions follow [Semantic Versioning](https://semver.org/). Releases are tagged `vX.Y.Z`.

## Unreleased

- The tool is now written FlightBox, and its command is `luna-app-flightbox` instead of `flightbox`. Run the new
  `install.py` to switch: on Linux and macOS it removes the old command, on Windows it prints the new line for your
  PowerShell profile. Hooks, records, settings and the `FLIGHTBOX*` environment variables keep their names.
- First version. Records sessions of Claude Code, Copilot CLI and VS Code in a local, hash-chained ledger:
  prompts, replies, tool calls, file hashes before and after, Git state and token counts.
- Permission requests, denials and their reasons, answers to MCP questions, settings changes, tool duration and the
  agent's reasoning are recorded where the host provides them. Permission hooks only observe.
- What is missing is recorded as a gap with its cause, and shown in `status`, `trace`, reports and exports.
- `trace` follows a session from prompt to reasoning, tool call, permission, result and changed files. Links that are
  only inferred are marked.
- Secrets are redacted before anything is stored. Prompts and tool output are capped at 16 KB each.
- Passwords in commands, such as `--password x`, `mysql -px`, `curl -u name:x` and `DB_PASS=x`, are redacted.
- The Git checkpoint is skipped, with a gap, if the repository's settings cannot be checked for programs.
- `verify`, external anchors (a file or a Git repository), evidence bundles with a proof-only mode, and
  disclosure of single events.
- Optional signatures with OpenSSH's `ssh-keygen`.
- Every merge to `main` publishes a release with one zip: the program, `install.py`, a short guide and the license.
- `install.py` installs, upgrades and removes FlightBox, from the release zip or from a clone. Recording is off until `luna-app-flightbox on`.
- Parts of the code come from PromptSuite's flightlog (MIT, Emre Kaplan), changed and hardened.

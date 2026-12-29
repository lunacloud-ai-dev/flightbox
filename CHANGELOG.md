# Changelog

Versions follow [Semantic Versioning](https://semver.org/). Releases are tagged `vX.Y.Z`.

## Unreleased

- Security policy (`SECURITY.md`): report vulnerabilities privately.
- Pull requests that change Python get a CodePicture diagram.
- Security: on Git 2.54 and later, a hook named in a repository's `.git/config` could run when FlightBox took a Git
  checkpoint there. FlightBox no longer lets `git diff` rewrite the index, so no hook is started.
- With `fail-closed` on, Claude Code actions whose hook input is over 32 MB, or is not valid JSON, are now blocked.
- A transcript line over 4 MB, or text still unread when a session ends, is now recorded as a gap.
- With `--json`, `timeline`, `trace`, `search`, `show` and `files` say on standard error that recorded text is
  untrusted. `files` says so in its text output too. Standard output is unchanged JSON.
- Experimental support for Google Antigravity, added only with `install.py --host antigravity`. Built from its
  documentation and tested with sample data, not yet on a real install.

## 0.3.1 - 2026-12-27

- Website: the footer now has the lunacloud copyright, license, trademark and AI output notes, and a contact address.

## 0.3.0 - 2026-12-27

- Finished record files are packed into one zip per month, `segments/YYYY-MM.zip`, which any zip tool opens. The file
  being written stays plain. Each copy is checked before its original is deleted, and existing records are packed step
  by step. `pack` does it at once. FlightBox 0.2.x and older cannot read the zips.
- A record file is now also finished when a new month starts, so the 90-day limit also applies when little is recorded.
- The size limit counts packed records at their compressed size, so more history fits.

## 0.2.0 - 2026-12-27

- The tool is now written FlightBox, and its command is `luna-app-flightbox` instead of `flightbox`. Run the new
  `install.py` to switch: on Linux and macOS it removes the old command, on Windows it prints the new line for your
  PowerShell profile. Hooks, records, settings and the `FLIGHTBOX*` environment variables keep their names.

## 0.1.1 - 2026-12-26

- Website: each headline sentence stays on one line.

## 0.1.0 - 2026-12-26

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

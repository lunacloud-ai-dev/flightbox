# FlightBox

[![CI](https://github.com/lunacloud-ai-dev/flightbox/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lunacloud-ai-dev/flightbox/actions/workflows/ci.yml?query=branch%3Amain)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Works with Claude Code | Copilot CLI | VS Code](https://img.shields.io/badge/works%20with-Claude%20Code%20%7C%20Copilot%20CLI%20%7C%20VS%20Code-8A2BE2)](#what-it-records)
[![Platforms: Linux | macOS | Windows](https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey)](.github/workflows/)
[![Dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen)](pyproject.toml)

[Project website](https://lunacloud-ai-dev.github.io/flightbox/) · [Changelog](CHANGELOG.md) · [Security](private_docs/security.md)

The vault for your AI coding sessions. Like the event data recorder in a vehicle, FlightBox keeps what was done and what happened as a consequence, so you can understand the situation at hand. It is lightweight and tamper-evident, keeps its records on your own computer, and works with **Claude Code**, **Copilot CLI** and **VS Code**.

> **Status:** alpha. See [Limits](#limits) for what has been tested, and the [latest release](https://github.com/lunacloud-ai-dev/flightbox/releases/latest) for the current version.

## Quick start

Download `flightbox-<version>.zip` from the [latest release](https://github.com/lunacloud-ai-dev/flightbox/releases/latest) and unpack it. While the repository is private, you need access to it. Then, in the unpacked folder:

```sh
python3 install.py                     # copies FlightBox, adds the hooks, asks about signing
luna-app-flightbox on                  # recording is off until now
luna-app-flightbox status
```

Restart Claude Code, Copilot CLI or VS Code, work as usual, then:

```sh
luna-app-flightbox trace last          # from prompt to consequence, step by step
luna-app-flightbox verify              # check that nothing was changed
```

## Install

**Requirements**

- **Python 3.10 or later**, standard library only. On Windows, use `py -3` instead of `python3`.
- **Git**, to record the state of your repositories.
- **ssh-keygen** from OpenSSH 8.1 or later (optional), for signing. Without it, recording continues and `status` warns that signing is off.

The installer copies the program to your user data folder and adds hooks to the hosts' settings. It downloads nothing, uses no `pip` and needs no administrator rights. You can delete the unpacked folder afterwards.

```sh
python3 install.py                  # install or upgrade
python3 install.py --yes            # ask nothing
python3 install.py --host claude    # Claude Code only (copilot: Copilot CLI and VS Code)
python3 install.py --host antigravity    # Google Antigravity, experimental
python3 install.py --uninstall      # remove the program and hooks, keep the records
python3 install.py --uninstall --purge    # also delete every record
```

- **Upgrade:** download and unpack the newer zip, then run its `install.py`. Your records and settings stay, and so does recording if it was on.
- **From 0.1.x:** the command was called `flightbox`. The installer replaces it with `luna-app-flightbox` on Linux and macOS. On Windows, replace the line in your PowerShell profile with the new one it prints.
- **Check the download:** the SHA-256 of the zip is in the release notes. Compare it with `sha256sum` (Linux), `shasum -a 256` (macOS) or `Get-FileHash` (PowerShell).
- **From a clone:** run `python3 scripts/install.py` with the same options, and again after `git pull` to upgrade. `luna-app-flightbox --version` then shows `0.0.0+source`.

### Google Antigravity (experimental)

> **Not yet tried on a real install.** It is built from [Google's hook documentation](https://antigravity.google/docs/hooks) and third-party reports, and tested with sample data. It is added only when you name it.

```sh
python3 install.py --host antigravity    # adds hooks to ~/.gemini/config/hooks.json
luna-app-flightbox on                    # if recording is off
```

- Restart Antigravity, then give the agent a small task that runs a command. If the tool call is refused, remove the hooks with `luna-app-flightbox uninstall --host antigravity`.
- Recorded: prompts, tool calls with parameters and results, the model name, and from Antigravity's session log the replies, reasoning and token counts.
- Not provided by Antigravity: permission requests and decisions, tool duration, session start and end. These show as gaps.
- There is no prompt event, so prompts are read from each hook's latest input. The same text sent twice without the turn ending is recorded once.
- On Windows the installer refuses folders with spaces or symbols in their path.

On Linux and macOS the command goes to `~/.local/bin/luna-app-flightbox`. On Windows the installer prints a line for your PowerShell profile that adds it.

## Use

A recorded session is called a **flight**. Run `luna-app-flightbox --help` for every command.

### Look at a session

```sh
luna-app-flightbox flights                 # list recorded sessions
luna-app-flightbox trace last              # from prompt to reasoning, tool call, permission, result and files
luna-app-flightbox timeline last           # the newest session, event by event
luna-app-flightbox show 42                 # one event in full
luna-app-flightbox search "migration"      # search the recorded text
luna-app-flightbox files                   # file changes, with SHA-256 before and after
luna-app-flightbox mark "Checked the failed deploy" --severity incident
luna-app-flightbox report --last --format html -o report.html
```

### Keep and share evidence

```sh
luna-app-flightbox verify                                         # check the chain and the anchors
luna-app-flightbox pin last --reason "incident 42"                # keep it when old records are deleted
luna-app-flightbox anchor set --file /other/place/anchors.jsonl   # or --git PATH-TO-A-CLONE
luna-app-flightbox anchor now
luna-app-flightbox bundle --last --mode proof-only -o proof.zip   # leaves out all content
luna-app-flightbox verify-bundle proof.zip
luna-app-flightbox disclose 42 -o event.json                      # reveal one event later
luna-app-flightbox verify-disclosure proof.zip event.json
```

A bundle on its own only shows that it is consistent. To show who made it or when, compare it with an anchor kept elsewhere (`--anchor-file`) or require a signature you trust (`--allowed-signers` with `--require-signature`).

### Settings and upkeep

```sh
luna-app-flightbox off                             # pause recording
luna-app-flightbox doctor                          # check hooks, file permissions and errors
luna-app-flightbox config                          # show the settings
luna-app-flightbox config preset minimal           # store no text
luna-app-flightbox config retention --max-mb 500 --max-days 90
luna-app-flightbox config signing                  # set up signing
luna-app-flightbox config fail-closed on           # block actions that cannot be recorded
luna-app-flightbox prune                           # show what would be deleted; --yes deletes
luna-app-flightbox pack                            # pack finished record files now
```

### Where the records are

In the `segments` folder of the data folder that `luna-app-flightbox status` shows:

- `2026-12.zip`: the finished files of one month (UTC). Open it like any other zip; each line in a file is one event.
- `seg-000042.jsonl`: the file being written. It is finished at 10 MB or when a new month starts, then packed by itself when a session starts or a turn ends.

The original is deleted only after its packed copy has been read back and compared. Leave the zips as they are: `verify` reports a changed one. Do not go back to 0.2.x or older without unpacking the zips into the same folder first.

## What it records

| Item | Default |
|---|---|
| Recording | Off after install |
| Prompts and tool output | Redacted, up to 16 KB each |
| Tool calls | Name, parameters and result or error |
| File changes | SHA-256 before and after, for the agent's edit tools |
| Git | Branch, commit and changed files at session start and after each turn |
| Origin | Username, computer name and repository |
| Tokens | From the Claude Code and Copilot session files |
| Retention | Up to 500 MB on disk or 90 days; pinned flights are kept. The search index is not counted |

Copilot CLI and VS Code's Copilot agent send the same data, so both are recorded as `copilot`. The hosts report different things:

| Item | Claude Code | Copilot CLI and agent | VS Code Local agent |
|---|---|---|---|
| Prompts, tool calls, results | Yes | Yes | Yes |
| Replies and tokens | From the session file | From the session file | No |
| Reasoning | A summary, often withheld | From the session file | No |
| Permission requests | Yes | Copilot CLI only | No |
| Permission denials | Yes | From the session file | No |
| Permission approvals | No; only inferred when the tool runs | From the session file | No |

What is missing is recorded as a **gap**, with its cause where known, and shown in `status`, `trace`, reports and exports. Links that FlightBox can only infer are marked as inferred. Permission hooks only observe; they never decide.

## Security and privacy

- Records stay on your computer. Only `luna-app-flightbox anchor push` uses the network, when you type it.
- Secrets are masked before anything is saved. Redaction finds known patterns and can miss some, so review an export before you share it.
- The records are not encrypted, and neither are the zips or the search index. Use disk encryption, such as FileVault or BitLocker.
- `proof-only` exports still show times, repository, branch, username and computer name.
- Recorded prompts, file names and tool output are treated as untrusted data and are never run. Commands that print them say so; with `--json` the note goes to standard error.
- Session records can contain personal or confidential data. Check your organization's rules before you record or share.

Details and tests: [private_docs/security.md](private_docs/security.md).

## Limits

- Copilot CLI and VS Code are tested with sample data, not with the real apps. In Claude Code, only the session start, prompt and session end hooks have run in the real app.
- Tamper-evident does not mean tamper-proof: FlightBox can show that a record was changed, not prevent it.
- Someone with full access to your computer could rebuild the whole chain. An anchor kept elsewhere is what exposes that.
- Recorded reasoning is what the AI tool gives. It does not prove why the agent acted.
- It records only what the AI tool reports. By default, a recording error does not stop your work; it is logged and marked as a gap.

## Roadmap

- **Next version:** Google Antigravity. Experimental until it has run on a real install.

## Repository layout

| Path | What it holds |
|---|---|
| `src/`, `tests/` | Code and tests |
| `scripts/` | `install.py` (install, upgrade, uninstall), `check.sh` (tests and linters), `build_release.py` (release zip) |
| `docs/` | The project website |
| `private_docs/` | Decision records and security notes; not on the website |

## Development

```bash
bash scripts/check.sh     # the same project checks CI runs
```

Work on a branch and open a pull request with a Conventional Commits title (`feat:`, `fix:`). It can merge once `validate` is green.

**Releases:** every merge to `main` publishes one, with `flightbox-<version>.zip` as its only attachment.

- `feat:` raises the minor version, `!` or `BREAKING CHANGE:` the major version, and anything else, such as `docs:` or `chore:`, the patch version.
- `[skip release]` in the merge commit message skips it. The changes then ship with the next release.
- Merges in quick succession can share one release: GitHub keeps only the newest waiting run.
- `scripts/build_release.py` lists the files a release may hold. Any other file stops the build.
- GitHub adds "Source code" links to every release. `.gitattributes` limits those archives to the README and the license.

## License

MIT, see [LICENSE](LICENSE).

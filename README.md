# flightbox

[![CI](https://github.com/lunacloud-ai-dev/flightbox/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lunacloud-ai-dev/flightbox/actions/workflows/ci.yml?query=branch%3Amain)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Planned for Claude Code | Copilot CLI | VS Code](https://img.shields.io/badge/planned%20for-Claude%20Code%20%7C%20Copilot%20CLI%20%7C%20VS%20Code-8A2BE2)](#what-it-will-do)

[Changelog](CHANGELOG.md)

The vault for your AI coding sessions. Like the event data recorder in a vehicle, flightbox is designed to keep what was done and what happened as a consequence, so you can understand the situation at hand. It is lightweight and tamper-evident, keeps its records on your own computer, and is being built for **Claude Code**, **Copilot CLI** and **VS Code**.

> **Status:** in development. There is no release yet. This README describes version 1; commands will be added once they are in the repository.

## What it will do

- **Tamper-evident record:** every event carries a hash of the one before it, so `verify` finds edits and gaps.
- **Redaction first:** detected secrets are masked before anything is written to disk.
- **External anchors:** the chain's fingerprint can be saved to a file or Git repository you keep somewhere else.
- **Proof-only export:** share proof that the record is intact, without the prompts and outputs in it.
- **Selective disclosure:** reveal a single event later, and let others check it against the proof.
- **Optional signing:** sign exports and anchor files with your SSH key.
- **Token counts:** stored with each event, where the AI tool reports them.
- **Git checkpoints:** tie a session to the state of the repository it worked on.

## Install

Not available yet. Version 1 will install from a clone of this repository with a Python script. Recording stays **off** until you turn it on.

Signing is optional and needs `ssh-keygen` from OpenSSH 8.1 or later. Without it, flightbox keeps recording and warns that signing is off.

## Defaults

| Item | Default in version 1 |
|---|---|
| Recording | Off after install |
| Prompts | Redacted, up to 16 KB each |
| Tool output | Redacted, up to 16 KB each |
| Username | Recorded |
| Retention | Up to 500 MB or 90 days; pinned sessions are kept |

## Security and privacy

- Records stay on your computer. Nothing leaves it unless you export a record or set up an anchor somewhere else.
- Redaction finds known patterns and can miss some. Review an export before you share it.
- Recorded prompts, file names and tool output are treated as untrusted data and are never run.
- Session records can contain personal or confidential data. Check your organization's rules before you record or share.

## Limits

- Tamper-evident does not mean tamper-proof: flightbox can show that a record was changed, not prevent it.
- Someone with full access to your computer could rebuild the whole chain. An anchor kept elsewhere is what exposes that.
- It records only what the AI tool reports through its hooks.

## Roadmap

- **Version 1 (in development):** Claude Code, Copilot CLI and VS Code.
- **Next version (planned):** Google Antigravity.

## Repository layout

| Path | What it holds |
|---|---|
| `src/`, `tests/` | Code and tests |
| `scripts/` | `check.sh`: the project's tests and linters |
| `docs/` | The project website |
| `private_docs/` | Plans, decision records, AI files; not on the website |

## Development

```bash
bash scripts/check.sh     # the same project checks CI runs
```

Work on a branch and open a pull request with a Conventional Commits title (`feat:`, `fix:`). It can merge once `validate` is green.

## License

MIT, see [LICENSE](LICENSE).

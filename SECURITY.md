# Security policy

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use
[private vulnerability reporting](https://github.com/lunacloud-ai-dev/flightbox/security/advisories/new)
instead: only the maintainers see it.

Helpful details: the version (`luna-app-flightbox --version`), your operating system, the AI coding tool
you record, the steps to show the problem, and what an attacker gains. Do not attach your own records:
they can hold prompts and command output.

## Supported versions

Only the [latest release](https://github.com/lunacloud-ai-dev/flightbox/releases/latest) gets
security fixes. To upgrade, see [Install](README.md#install) in the README.

## What counts

FlightBox runs inside AI coding sessions, in folders its user may not trust. These are security problems:

- a repository, file name or tool input that makes FlightBox run code or reach the network;
- a secret that should be redacted but is stored;
- a way to change, remove or forge records without the checks noticing;
- a way around the checks of the installer or the release.

Known limits are in the README under [Limits](README.md#limits).

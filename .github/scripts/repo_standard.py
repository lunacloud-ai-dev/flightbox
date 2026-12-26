"""Audit repositories against the lunacloud standard, or apply it. Needs the `gh` CLI, signed in
as an admin of the repository. Run from a clone of lunacloud-repo-template:

  python3 .github/scripts/repo_standard.py audit OWNER/REPO [OWNER/REPO ...]
  python3 .github/scripts/repo_standard.py apply OWNER/REPO          # shows the plan only
  python3 .github/scripts/repo_standard.py apply OWNER/REPO --yes    # makes the changes

`apply` sets merge/feature settings, Actions token defaults, Dependabot, CodeQL and secret scanning
(public repos; it never turns on a paid product for a private one) and the `main: require validate` ruleset. It never deletes a ruleset and never changes
who has access: those are reported for a person to decide.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = json.loads((ROOT / ".github/standard/settings.json").read_text(encoding="utf-8"))
RULESET = json.loads((ROOT / ".github/rulesets/main.json").read_text(encoding="utf-8"))
CI_FILE = ".github/workflows/ci.yml"
CONFIG = ".github/repo-standard.json"
CODEQL_FILE = ".github/workflows/codeql.yml"
BLOCK_AI_SECRETS = (
    "Settings > Advanced Security > Secret Protection > Block AI-detected secrets: on"
    " (uses AI credits)"
)
HOMEPAGE = "repo page > About (gear) > keep Releases ticked, untick Deployments and Packages"
# Identical in every repo. A project changes behaviour through repo-standard.json and scripts/.
MANAGED = (
    CI_FILE,
    ".github/workflows/release.yml",
    ".github/workflows/pages.yml",
    CODEQL_FILE,
    ".github/rulesets/main.json",
    ".github/scripts/check_site.py",
    ".github/scripts/check_structure.py",
    ".github/scripts/codeql_plan.py",
    ".github/scripts/check_workflows.py",
    ".github/scripts/next-bump.sh",
    ".github/scripts/pack-release.sh",
    ".github/scripts/plan-release.sh",
    ".github/scripts/redflag_scan.py",
    ".github/scripts/secret_scan.py",
)


class ApiError(Exception):
    pass


def gh(path: str, method: str = "GET", body: object | None = None) -> Any:
    cmd = ["gh", "api", "-X", method, path]
    if body is not None:
        cmd += ["--input", "-"]
    done = subprocess.run(
        cmd,
        input=None if body is None else json.dumps(body),
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise ApiError((done.stderr.strip() or done.stdout.strip()).splitlines()[-1])
    return json.loads(done.stdout) if done.stdout.strip() else None


def differences(want: Any, have: Any, where: str = "") -> list[str]:
    """What `want` asks for that `have` lacks. Extra keys in `have` are ignored."""
    if isinstance(want, dict):
        found: list[str] = []
        for key, value in want.items():
            current = have.get(key) if isinstance(have, dict) else None
            found += differences(value, current, f"{where}.{key}" if where else key)
        return found
    return [] if want == have else [f"{where}: {json.dumps(have)} -> {json.dumps(want)}"]


def ruleset_differences(have: dict[str, Any], want: dict[str, Any] = RULESET) -> list[str]:
    found = differences({k: want[k] for k in ("enforcement", "conditions")}, have)
    if have.get("bypass_actors"):
        found.append("bypass_actors: someone can bypass the ruleset")
    rules = {rule["type"]: rule.get("parameters", {}) for rule in have.get("rules", [])}
    for rule in want["rules"]:
        if rule["type"] not in rules:
            found.append(f"rule missing: {rule['type']}")
        else:
            found += differences(rule.get("parameters", {}), rules[rule["type"]], rule["type"])
    return found


def ruleset_for(has_validate: bool) -> dict[str, Any]:
    """The ruleset to apply. Pull requests are always required; the `validate` check only where a
    workflow reports it, because a required check that never arrives blocks every merge."""
    if has_validate:
        return RULESET
    rules = [rule for rule in RULESET["rules"] if rule["type"] != "required_status_checks"]
    return {**RULESET, "rules": rules}


def has_secret_protection(public: bool, security: dict[str, Any]) -> bool:
    """Free for public repos. For a private one it counts only if somebody already turned it on:
    this tool never starts a paid product."""
    return public or bool(security.get("secret_scanning", {}).get("status") == "enabled")


def blob_sha(data: bytes, like: str) -> str:
    """Git object id of `data`, in the same hash format (SHA-1 or SHA-256) as `like`."""
    algorithm = "sha256" if len(like) == 64 else "sha1"
    return hashlib.new(algorithm, b"blob %d\0" % len(data) + data).hexdigest()


class Repo:
    def __init__(self, name: str) -> None:
        self.name = name
        self.info = gh(f"repos/{name}")
        self.public = self.info["visibility"] == "public"
        self.drift: list[str] = []
        self.notes: list[str] = []
        self.by_hand: list[str] = [HOMEPAGE]
        self.plan: list[tuple[str, str, str, object | None]] = []

    def path(self, suffix: str) -> str:
        return f"repos/{self.name}{suffix}"

    def read(self, suffix: str, what: str) -> Any:
        try:
            return gh(self.path(suffix))
        except ApiError as error:
            self.notes.append(f"could not read {what}: {error}")
            return None

    def add(self, text: str, method: str, suffix: str, body: object | None = None) -> None:
        self.plan.append((text, method, self.path(suffix), body))

    def check_settings(self) -> None:
        want = dict(SETTINGS["repository"])
        if not self.public:  # public repos may limit who opens pull requests
            want.update(SETTINGS["private_only_repository"])
        found = differences(want, self.info)
        if self.info["default_branch"] != "main":
            self.drift.append(f"default_branch: {self.info['default_branch']} (rename to main)")
        if found:
            self.drift += found
            # Only what differs: GitHub can refuse a setting that the organization enforces.
            changed = {k: v for k, v in want.items() if self.info.get(k) != v}
            self.add("repository settings", "PATCH", "", changed)
        self.check_secret_protection()
        self.check_codeql()
        dependabot = (self.info.get("security_and_analysis") or {}).get(
            "dependabot_security_updates", {}
        )
        if dependabot.get("status") != "enabled":
            self.drift.append("Dependabot alerts and security updates: not enabled")
            self.add("Dependabot alerts", "PUT", "/vulnerability-alerts")
            self.add("Dependabot security updates", "PUT", "/automated-security-fixes")

    def check_secret_protection(self) -> None:
        current = self.info.get("security_and_analysis") or {}
        if not has_secret_protection(self.public, current):
            self.notes.append("private repo: GitHub secret scanning needs a paid license")
            return
        want = {k: {"status": v} for k, v in SETTINGS["secret_protection"].items()}
        missing = differences(want, current)
        if missing:
            self.drift += missing
            self.add("secret protection", "PATCH", "", {"security_and_analysis": want})
        # GitHub's repository API does not report this one, so it cannot be checked here.
        self.by_hand.append(BLOCK_AI_SECRETS)
        if not self.public or not SETTINGS["public_only_private_vulnerability_reporting"]:
            return
        reporting = self.read("/private-vulnerability-reporting", "vulnerability reporting")
        if reporting is not None and not reporting["enabled"]:
            self.drift.append("private vulnerability reporting: not enabled")
            self.add("private vulnerability reporting", "PUT", "/private-vulnerability-reporting")

    def check_codeql(self) -> None:
        security = self.info.get("security_and_analysis") or {}
        if not self.public and security.get("code_security", {}).get("status") != "enabled":
            self.notes.append("private repo: CodeQL is skipped until it is public (or licensed)")
            return
        setup = self.read("/code-scanning/default-setup", "CodeQL setup")
        if setup is None:
            return
        # GitHub rejects workflow results while default setup is on, so exactly one may be active.
        want = "not-configured" if self.file_text(CODEQL_FILE) else "configured"
        if setup["state"] != want:
            self.drift.append(f"CodeQL default setup: {setup['state']} -> {want}")
            self.add(
                "CodeQL default setup", "PATCH", "/code-scanning/default-setup", {"state": want}
            )

    def check_actions(self) -> None:
        want = SETTINGS["actions_workflow_permissions"]
        have = self.read("/actions/permissions/workflow", "Actions token defaults")
        found = differences(want, have) if have is not None else []
        if found:
            self.drift += found
            self.add("Actions token defaults", "PUT", "/actions/permissions/workflow", want)

    def check_ruleset(self) -> None:
        listed = self.read("/rulesets?includes_parents=false", "rulesets")
        if listed is None:
            self.drift.append("rulesets: unavailable, so main is not protected")
            return
        ours = next((r for r in listed if r["name"] == RULESET["name"]), None)
        for other in listed:
            if other is not ours and other["target"] == "branch":
                self.drift.append(f"extra repo ruleset to review: {other['name']}")
        live = gh(self.path(f"/rulesets/{ours['id']}")) if ours else None
        if live is None:
            self.drift.append(f"ruleset missing: {RULESET['name']}")
        else:
            self.drift += ruleset_differences(live)
        # Never drop a status check that is already required.
        required = live is not None and "required_status_checks" in {
            rule["type"] for rule in live["rules"]
        }
        has_validate = self.has_validate_job()
        if not has_validate and not required:
            self.notes.append(f"required check held back: no validate job in {CI_FILE} on main")
        want = ruleset_for(has_validate or required)
        label = "require pull requests" + (" and validate" if want is RULESET else "")
        if live is None:
            self.add(f"create ruleset ({label})", "POST", "/rulesets", want)
        elif ruleset_differences(live, want):
            self.add(f"update ruleset ({label})", "PUT", f"/rulesets/{live['id']}", want)

    def has_validate_job(self) -> bool:
        return "\n  validate:" in self.file_text(CI_FILE)

    def file_text(self, name: str) -> str:
        """The file on the default branch, or an empty string."""
        try:
            return base64.b64decode(gh(self.path(f"/contents/{name}"))["content"]).decode("utf-8")
        except ApiError:
            return ""

    def check_files(self) -> None:
        branch = self.info["default_branch"]
        tree = self.read(f"/git/trees/{branch}?recursive=1", "files")
        if tree is None:
            return
        shas = {item["path"]: item["sha"] for item in tree["tree"]}
        config = json.loads(self.file_text(CONFIG) or "{}")
        exceptions: dict[str, str] = config.get("managed_exceptions", {})
        for name in MANAGED:
            if exceptions.get(name):
                self.notes.append(f"own version of {name}: {exceptions[name]}")
            elif name not in shas:
                self.drift.append(f"file missing: {name}")
            elif shas[name] != blob_sha((ROOT / name).read_bytes(), shas[name]):
                self.drift.append(f"file differs from the template: {name}")
        if "LICENSE" not in shas:
            self.drift.append("file missing: LICENSE")

    def check_access(self) -> None:
        access = SETTINGS["access"]
        people = self.read("/collaborators?affiliation=direct&per_page=100", "collaborators")
        for person in people or []:
            if person["login"] not in access["expected_admins"]:
                self.drift.append(f"access to review: {person['login']} ({person['role_name']})")
        for team in self.read("/teams", "teams") or []:
            if team["slug"] not in access["expected_teams"]:
                self.drift.append(f"team access to review: {team['slug']} ({team['permission']})")
        if self.info["has_pages"] and not self.public:
            self.notes.append("private repo with a GitHub Pages site: check who can open the site")

    def check_release(self) -> None:
        try:
            release = gh(self.path("/releases/latest"))
        except ApiError:
            return  # no release yet
        names = [asset["name"] for asset in release["assets"]]
        if len(names) != 1 or not names[0].endswith(".zip"):
            listed = ", ".join(names) or "no assets"
            self.drift.append(f"release {release['tag_name']} is not a single zip: {listed}")

    def inspect(self) -> None:
        self.check_settings()
        self.check_actions()
        self.check_ruleset()
        self.check_files()
        self.check_release()
        self.check_access()


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", choices=("audit", "apply"))
    parser.add_argument("repos", nargs="+", metavar="OWNER/REPO")
    parser.add_argument("--yes", action="store_true", help="with apply: make the changes")
    args = parser.parse_args()
    failed = False
    for name in args.repos:
        print(f"\n== {name}")
        try:
            repo = Repo(name)
            repo.inspect()
        except ApiError as error:
            print(f"  error: {error}")
            failed = True
            continue
        for line in repo.drift:
            print(f"  drift: {line}")
        for line in repo.notes:
            print(f"  note:  {line}")
        if args.command == "audit":
            failed = failed or bool(repo.drift)
            continue
        for line in repo.by_hand:
            print(f"  by hand: {line}")
        for text, method, path, body in repo.plan:
            if not args.yes:
                print(f"  would apply: {text}")
                continue
            try:
                gh(path, method, body)
                print(f"  applied: {text}")
            except ApiError as error:
                print(f"  FAILED: {text}: {error}")
                failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

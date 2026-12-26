"""Turn a fresh copy of the template into a project. Run once, in the new repo:

python3 .github/scripts/init_repo.py --repo lunacloud-ai-dev/my-tool --description "What it does"

The license is MIT unless you pass another one: --license Apache-2.0 --license-file PATH
"""

from __future__ import annotations

import argparse
import datetime
import html
import json
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SITE_KIT = ("docs/index.html", "docs/logo.svg")
TEMPLATE_ONLY = (
    ".github/scripts/repo_standard.py",
    ".github/scripts/test_repo_standard.py",
    "private_docs/repo-standard.md",
    "private_docs/adr/0001-repo-standard.md",
)


def init(
    root: Path, repo: str, description: str, license_name: str = "MIT", license_text: str = ""
) -> None:
    config_path = root / ".github" / "repo-standard.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if not config.get("is_template"):
        raise SystemExit("already initialised")
    if license_name != "MIT" and not license_text:
        raise SystemExit("a license other than MIT needs --license-file")
    values = {
        "{{PROJECT_REPO}}": repo,
        "{{PROJECT_NAME}}": repo.split("/")[-1],
        "{{PROJECT_DESCRIPTION}}": description,
        "{{PROJECT_LICENSE}}": license_name,
        "{{PROJECT_LICENSE_BADGE}}": license_name.replace("-", "--").replace(" ", "_"),
    }
    source = root / ".github" / "init"
    pairs = [(p, root / p.relative_to(source)) for p in source.rglob("*") if p.is_file()]
    pairs += [(root / name, root / name) for name in SITE_KIT]
    for item, target in sorted(pairs):
        # Values land in HTML and SVG too, where & and < need escaping.
        escape = html.escape if item.suffix in (".html", ".svg") else str
        text = item.read_text(encoding="utf-8")
        for placeholder, value in values.items():
            text = text.replace(placeholder, escape(value))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    license_path = root / "LICENSE"
    if license_text:
        license_path.write_text(license_text, encoding="utf-8")
    else:
        year = f"Copyright (c) {datetime.datetime.now(tz=datetime.UTC).year}"
        text = license_path.read_text(encoding="utf-8")
        license_path.write_text(re.sub(r"Copyright \(c\) \d{4}", year, text), encoding="utf-8")
    shutil.rmtree(source)
    shutil.rmtree(root / ".github" / "standard")
    for name in TEMPLATE_ONLY:
        (root / name).unlink()
    config["is_template"] = False
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--repo", required=True, metavar="OWNER/NAME")
    parser.add_argument("--description", required=True)
    parser.add_argument("--license", default="MIT", metavar="NAME")
    parser.add_argument("--license-file", type=Path)
    args = parser.parse_args()
    if args.repo.count("/") != 1:
        parser.error("--repo must be OWNER/NAME")
    text = args.license_file.read_text(encoding="utf-8") if args.license_file else ""
    init(ROOT, args.repo, args.description, args.license, text)
    print("Initialised. Next: fill in README.md, put the project's checks in scripts/check.sh")
    print("and remove its marker. A repo without code can leave scripts/check.sh as it is.")


if __name__ == "__main__":
    main()

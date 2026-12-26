#!/usr/bin/env python3
"""Fill a folder with the files of one release: the program, its installer, a short guide and the license.

    python3 scripts/build_release.py <version> <empty folder>

Only the files in `EXPECTED` may be in a release. Anything else, or anything missing, stops the build.
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION = re.compile(r"\d+\.\d+\.\d+")
VERSION_LINE = re.compile(r'^__version__ = "[^"]*"$', re.MULTILINE)
REQUIRED = {"LICENSE", "README.txt", "install.py", "app/flightbox_run.py", "app/flightbox/__init__.py"}
EXPECTED = re.compile(r"LICENSE|README\.txt|install\.py|app/flightbox_run\.py|app/flightbox/[a-z_]+\.py")


class BuildError(RuntimeError):
    """The message says what is wrong."""


def problems(names: set[str]) -> list[str]:
    """What is wrong with the files of a release, given their paths inside it."""
    unexpected = [f"not on the expected list: {name}" for name in sorted(names) if not EXPECTED.fullmatch(name)]
    return unexpected + [f"missing: {name}" for name in sorted(REQUIRED - names)]


def build(version: str, folder: Path, root: Path = ROOT) -> None:
    if not VERSION.fullmatch(version):
        raise BuildError(f"not a version: {version}")
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
        raise BuildError(f"{folder} is not empty")
    shutil.copytree(root / "src", folder / "app", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(root / "LICENSE", folder / "LICENSE")
    shutil.copy(root / "scripts" / "install.py", folder / "install.py")
    guide = (root / "scripts" / "release-readme.txt").read_text(encoding="utf-8")
    (folder / "README.txt").write_text(guide.replace("{version}", version), encoding="utf-8")

    found = problems({path.relative_to(folder).as_posix() for path in folder.rglob("*") if not path.is_dir()})
    if found:
        raise BuildError("\n".join(found))

    init = folder / "app" / "flightbox" / "__init__.py"
    text, count = VERSION_LINE.subn(f'__version__ = "{version}"', init.read_text(encoding="utf-8"))
    if count != 1:
        raise BuildError("src/flightbox/__init__.py needs exactly one __version__ line")
    init.write_text(text, encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: build_release.py <version> <empty folder>", file=sys.stderr)
        return 2
    try:
        build(argv[0], Path(argv[1]))
    except (BuildError, OSError) as exc:
        print(f"build_release: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

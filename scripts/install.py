#!/usr/bin/env python3
"""Install, upgrade or remove FlightBox, from an unpacked release or from a clone of its repository.

    python3 install.py              install, or upgrade
    python3 install.py --uninstall  remove the program and its hooks, keep the records

In a clone, the script is `scripts/install.py`. It copies the program to your user data folder, so that
moving or deleting the folder it came from does not break the hooks, then adds the hooks. It downloads
nothing, needs no administrator rights and installs no Python packages. Recording stays off until you
run `luna-app-flightbox on`.
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MIN_PYTHON = (3, 10)
HERE = Path(__file__).resolve().parent
SOURCE = HERE / "app" if (HERE / "app").is_dir() else HERE.parent / "src"  # a release, or a clone
RUNNER = "flightbox_run.py"
COMMAND = "luna-app-flightbox"
OLD_COMMAND = "flightbox"  # up to version 0.1.x
# Marks the command files this script wrote. Files from 0.1.x hold the same line, so do not change it.
WRAPPER_NOTE = "# Starts flightbox. Written by flightbox's scripts/install.py."


class InstallError(RuntimeError):
    """The message says what to do."""


def default_app_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "flightbox-app"


def python_exe() -> str:
    """The real interpreter: hooks must outlive a virtual environment that is active right now."""
    return os.path.abspath(getattr(sys, "_base_executable", None) or sys.executable)


def check_app_dir(app: Path) -> None:
    """Refuse a folder that this script did not create; it gets replaced or deleted."""
    if app.is_symlink():
        raise InstallError(f"{app} is a link; choose another folder with --app-dir")
    if app.exists() and not (app / RUNNER).is_file():
        raise InstallError(f"{app} exists but is not a FlightBox folder; choose another one with --app-dir")
    if SOURCE.is_relative_to(app.resolve()):
        raise InstallError("the app folder cannot hold the files to install")


def copy_app(app: Path) -> None:
    """Copy the program next to the target, then swap folders, so a failed copy leaves the old version."""
    app.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".flightbox-", dir=app.parent))
    try:
        shutil.copytree(SOURCE, staging / "new", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".*"))
        if os.name != "nt":  # a loose umask must not let other accounts change what the hooks run
            for item in (staging / "new", *(staging / "new").rglob("*")):
                item.chmod(0o755 if item.is_dir() else 0o644)
        if app.exists():
            app.rename(staging / "old")
        try:
            (staging / "new").rename(app)
        except OSError:
            if (staging / "old").exists():
                (staging / "old").rename(app)
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def run_flightbox(folder: Path, *args: str) -> int:
    sys.stdout.flush()  # keep the order when the output goes to a file
    # No timeout: the command asks the user questions and waits for the answers.
    return subprocess.run([python_exe(), "-I", str(folder / RUNNER), *args], check=False).returncode  # nosemgrep


def wrapper_path(name: str = COMMAND) -> Path:
    return Path.home() / ".local" / "bin" / name


def is_our_wrapper(path: Path) -> bool:
    try:
        return not path.is_symlink() and WRAPPER_NOTE in path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def add_command(app: Path) -> None:
    """Make `luna-app-flightbox` a command. On Windows a script file would be blocked or need a .bat, so only explain."""
    command = [python_exe(), "-I", str(app / RUNNER)]
    if os.name == "nt":
        quoted = " ".join("'" + part.replace("'", "''") + "'" for part in command)
        print("\nTo get the `luna-app-flightbox` command, add this line to your PowerShell profile ($PROFILE):")
        print(f"  function {COMMAND} {{ & {quoted} @args }}")
        print(f"If the profile has a `function {OLD_COMMAND}` line from version 0.1.x, delete that line.")
        return
    path = wrapper_path()
    if os.path.lexists(path) and not is_our_wrapper(path):
        print(
            f"\n{path} belongs to something else, so it was left alone. Start FlightBox with:\n  {shlex.join(command)}"
        )
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\n{WRAPPER_NOTE}\nexec {shlex.join(command)} "$@"\n', encoding="utf-8")
    path.chmod(0o755)
    print(f"\nCommand: {path}")
    old = wrapper_path(OLD_COMMAND)
    if is_our_wrapper(old):
        old.unlink()
        print(f"It replaces `{OLD_COMMAND}`, which was removed.")
    if str(path.parent) not in os.environ.get("PATH", "").split(os.pathsep):
        print(f"{path.parent} is not on your PATH. Add it, or use the full path.")


def install(args: argparse.Namespace) -> int:
    app = Path(args.app_dir).expanduser().absolute()
    check_app_dir(app)
    copy_app(app)
    print(f"Copied FlightBox to {app}")
    init = ["init", *(["--yes"] if args.yes else [])]
    for host in args.host or []:
        init += ["--host", host]
    if args.ssh_keygen is not None:
        init.append(f"--ssh-keygen={args.ssh_keygen}")
    if args.signing_key is not None:
        init.append(f"--signing-key={args.signing_key}")
    code = run_flightbox(app, *init)
    if code != 0:
        raise InstallError("the hooks were not added; fix the problem above and run this script again")
    add_command(app)
    print("\nNext: run `luna-app-flightbox on`, then restart the AI tools you use.")
    return 0


def uninstall(args: argparse.Namespace) -> int:
    app = Path(args.app_dir).expanduser().absolute()
    check_app_dir(app)
    remove = ["uninstall", *(["--purge"] if args.purge else []), *(["--yes"] if args.yes else [])]
    code = run_flightbox(app if app.exists() else SOURCE, *remove)
    if code != 0:
        raise InstallError(f"stopped; the program is still in {app}")
    for path in (wrapper_path(), wrapper_path(OLD_COMMAND)):
        if is_our_wrapper(path):
            path.unlink()
    if app.exists():
        shutil.rmtree(app)
        print(f"Removed {app}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install, upgrade or remove FlightBox.")
    parser.add_argument(
        "--host",
        action="append",
        choices=("claude", "copilot", "antigravity"),
        help="only this host; repeatable. antigravity is added only when named",
    )
    parser.add_argument("--ssh-keygen", metavar="PATH", help="turn signing on with this ssh-keygen; empty for off")
    parser.add_argument("--signing-key", metavar="PATH", help="SSH private key to sign with")
    parser.add_argument("--app-dir", metavar="FOLDER", default=str(default_app_dir()), help="default: %(default)s")
    parser.add_argument("--yes", action="store_true", help="ask nothing")
    parser.add_argument("--uninstall", action="store_true", help="remove the program and its hooks")
    parser.add_argument("--purge", action="store_true", help="with --uninstall: also delete every record")
    args = parser.parse_args(argv)
    if args.purge and not args.uninstall:
        parser.error("--purge needs --uninstall")
    if sys.version_info < MIN_PYTHON:
        print(f"FlightBox needs Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or later.", file=sys.stderr)
        return 1
    try:
        return uninstall(args) if args.uninstall else install(args)
    except (InstallError, OSError) as exc:
        print(f"install: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

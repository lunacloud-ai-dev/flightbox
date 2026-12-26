"""Find a program on PATH without ever looking in the current folder.

Hooks run in the folder of the project. Windows starts a `git.exe` from there before the real one, and
`shutil.which` did the same before Python 3.12. A relative entry in PATH has that effect everywhere.
"""

from __future__ import annotations

import os


def find(name: str) -> str | None:
    """Absolute path of `name`, or None."""
    endings = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if os.name == "nt" else [""]
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        folder = folder.strip('"')
        if not os.path.isabs(folder):
            continue
        for ending in endings:
            path = os.path.join(folder, name + ending)
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    return None

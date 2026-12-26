"""Start flightbox: `<python> -I /path/to/flightbox_run.py <command>`.

Hooks run with the current folder set to whatever project the agent has open. `python -m flightbox`
would put that folder first on the import path, so a repository holding a file named `json.py` could
run its own code inside the hook. Isolated mode (`-I`) ignores the current folder, PYTHONPATH and
the user site folder; this file then adds only its own folder. It refuses to run any other way.
"""

import sys

if not sys.flags.isolated:
    sys.stderr.write("flightbox: start this file with `python -I` (isolated mode)\n")
    raise SystemExit(0 if "hook" in sys.argv[1:2] else 2)

import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from flightbox.cli import main

if __name__ == "__main__":
    raise SystemExit(main())

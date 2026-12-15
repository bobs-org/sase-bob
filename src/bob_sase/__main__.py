"""``python -m bob_sase`` runs the same command tree as ``sase bob``."""

from __future__ import annotations

import sys

from bob_sase.cli import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], prog="python -m bob_sase"))

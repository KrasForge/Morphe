"""CLI convenience entry point; inputs and exit statuses match morphe."""

import sys

from morphe.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["check-datasheet-limits"] + sys.argv[1:]))

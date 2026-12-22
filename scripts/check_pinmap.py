"""CLI convenience entry point; inputs and exit statuses match morphe."""

import sys

from morphe.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["check", "check_fpga_pin_plan"] + sys.argv[1:]))

"""Compatibility entry point for environment."""

import sys

from morphe.cli import main

raise SystemExit(main(["doctor", *sys.argv[1:]]))

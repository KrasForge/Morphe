"""Compatibility entry point for release."""

import sys

from morphe.cli import main

raise SystemExit(main(["release", *sys.argv[1:]]))

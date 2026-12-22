"""Compatibility entry point for evaluate-gates."""

import sys

from morphe.cli import main

raise SystemExit(main(["evaluate-gates", *sys.argv[1:]]))

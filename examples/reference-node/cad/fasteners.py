"""Simplified bodies of bought parts. Origin: under the head, Z points out of the enclosure."""

from build123d import Align, Cylinder

UP = (Align.CENTER, Align.CENTER, Align.MIN)
DOWN = (Align.CENTER, Align.CENTER, Align.MAX)


def screw(length: float = 16.0):
    """M3 with a cylinder head. The thread is a plain cylinder of its outer diameter."""
    return Cylinder(2.75, 3.0, align=UP) + Cylinder(1.5, length, align=DOWN)

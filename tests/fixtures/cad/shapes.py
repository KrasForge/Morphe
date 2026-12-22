"""Sound and broken parts for the tests of the geometry gate."""

import secrets

from build123d import (
    Align,
    Axis,
    Box,
    Compound,
    Cylinder,
    Face,
    Plane,
    Polygon,
    Pos,
    Rectangle,
    Shell,
    Solid,
    Vector,
    extrude,
    fillet,
    loft,
)

LOW = (Align.CENTER, Align.CENTER, Align.MIN)


def tray(wall=2.0, floor=2.0):
    outer = Box(40, 30, 15, align=LOW)
    return outer - Pos(0, 0, floor) * Box(40 - 2 * wall, 30 - 2 * wall, 15, align=LOW)


def filleted(radius=0.5):
    box = Box(20, 20, 10)
    return fillet(box.edges().filter_by(Axis.Z), radius)


def pin(diameter=1.0):
    return Box(10, 10, 2, align=LOW) + Pos(0, 0, 2) * Cylinder(diameter / 2, 8, align=LOW)


def hole_near_wall(web=0.5):
    return Box(20, 20, 5) - Pos(10 - 2 - web, 0, 0) * Cylinder(2, 10)


def wedge(height=3.0):
    return extrude(Plane.XZ * Polygon((0, 0), (20, 0), (0, height), align=None), 10)


def groove():
    """A sharp groove in thick material is no wall."""
    cut = extrude(Plane.XZ * Polygon((-1, 10), (1, 10), (0, 4), align=None), 40, both=True)
    return Box(30, 30, 10, align=LOW) - cut


def slot(width=0.5):
    """A narrow slot is a gap, also at its open ends."""
    return Box(20, 20, 10, align=LOW) - Pos(0, 0, 5) * Box(width, 40, 10, align=LOW)


def touching():
    """Two boxes that meet in one edge."""
    return Compound([]) + Box(10, 10, 10) + Pos(10, 10, 0) * Box(10, 10, 10)


def crossing_loft():
    """The third section lies below the second, so the skin passes through itself."""
    sections = [(0, 20), (20, 8), (5, 14), (30, 14)]
    return loft([Pos(0, 0, z) * Rectangle(s, s) for z, s in sections], ruled=True)


def open_shell():
    return Shell(Box(10, 10, 10).faces()[:5])


def reversed_box():
    from nanocct import TopoDS

    return Solid(TopoDS.Solid(Box(5, 5, 5).solid().wrapped.Reversed()))


def two_boxes():
    return Compound([Box(5, 5, 5), Pos(20, 0, 0) * Box(5, 5, 5)])


def with_loose_face():
    return Compound([Box(5, 5, 5).solid(), Face.make_rect(3, 3).moved(Pos(20, 0, 0))])


def unstable():
    return Box(10, 10, 10 + secrets.randbelow(10**6) / 10**6)


def nothing():
    return None


def center():
    return Vector(0, 0, 0)

"""Two-part enclosure of the reference node, in the frame of KiCad's STEP export.

X runs along the board, Y is KiCad's Y with the opposite sign, Z = 0 is the bottom of the board.
"""

from build123d import Align, Box, Cylinder, Pos

BOARD = (50.0, 35.0, 1.6)
HOLES = [(3.5, -3.5), (46.5, -3.5), (3.5, -31.5), (46.5, -31.5)]
CONNECTOR_Y, CONNECTOR_WIDTH, CONNECTOR_HEIGHT = -17.5, 12.6, 7.0
STANDOFF = 4.0  # below the board
HEADROOM = 8.3  # above the board
LOW = (Align.CENTER, Align.CENTER, Align.MIN)
CENTER = (BOARD[0] / 2, -BOARD[1] / 2)


def block(width, depth, bottom, height):
    return Pos(*CENTER, bottom) * Box(width, depth, height, align=LOW)


def outside(wall, gap):
    return BOARD[0] + 2 * (gap + wall), BOARD[1] + 2 * (gap + wall)


def base(
    wall: float = 2.0,
    gap: float = 1.0,
    opening_width: float = CONNECTOR_WIDTH + 0.6,
    opening_bottom: float = BOARD[2] - 0.3,
):
    """Tray with four standoffs for M3 screws and an opening for the cable."""
    top = BOARD[2] + HEADROOM
    bottom = -STANDOFF - wall
    body = block(*outside(wall, gap), bottom, top - bottom)
    body -= block(BOARD[0] + 2 * gap, BOARD[1] + 2 * gap, -STANDOFF, top + STANDOFF)
    for x, y in HOLES:
        body += Pos(x, y, -STANDOFF) * Cylinder(3.2, STANDOFF, align=LOW)
    for x, y in HOLES:
        body -= Pos(x, y, -STANDOFF - 0.5) * Cylinder(1.25, STANDOFF + 0.5, align=LOW)
    opening = Box(wall * 2, opening_width, CONNECTOR_HEIGHT + 20, align=LOW)
    return body - Pos(-gap - wall / 2, CONNECTOR_Y, opening_bottom) * opening


def lid(wall: float = 2.0, gap: float = 1.0):
    """Plate with four posts that hold the board down."""
    top = BOARD[2] + HEADROOM
    body = block(*outside(wall, gap), top, wall)
    for x, y in HOLES:
        body += Pos(x, y, BOARD[2]) * Cylinder(3.6, HEADROOM, align=LOW)
    for x, y in HOLES:
        body -= Pos(x, y, BOARD[2]) * Cylinder(1.7, HEADROOM + wall, align=LOW)
    return body

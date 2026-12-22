from build123d import Align, Box


def arm(length: float = 50.0, width: float = 10.0, height: float = 5.0):
    """Beam along X, held at X = 0."""
    return Box(length, width, height, align=(Align.MIN, Align.CENTER, Align.CENTER))

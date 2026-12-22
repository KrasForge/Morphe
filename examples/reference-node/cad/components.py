"""Bodies of the components, for the 3D model of the board. Origin: footprint, on the board."""

from build123d import Align, Box, Cylinder, Pos

LOW = (Align.CENTER, Align.CENTER, Align.MIN)


def capacitor(height: float = 8.0, diameter: float = 6.3):
    """Electrolytic capacitor. The lid leaves 0.3 mm above the default height."""
    return Cylinder(diameter / 2, height, align=LOW)


def passive():
    return Box(1.25, 2.0, 0.8, align=LOW)


def fpga():
    return Box(4.0, 10.4, 1.6, align=LOW)


def sensor():
    return Box(3.0, 3.0, 1.0, align=LOW)


def connector():
    """Right-angle housing. It ends 2 mm outside of the board, where the cable plugs in."""
    return Pos(-5.5, 0, 0) * Box(7.0, 12.6, 7.0, align=LOW)


ALL = {
    "CP_D6.3": capacitor,
    "Passive_0805": passive,
    "FPGA_SO16": fpga,
    "Sensor_4": sensor,
    "Conn_1x04_RA": connector,
}

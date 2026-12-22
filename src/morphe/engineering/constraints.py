"""Pin assignments from FPGA constraint files: `.xdc`, `.lpf` and `.pcf`.

Only plain assignments are read. A command that this module does not know is an error, because it
could move a pin.
"""

import re
from pathlib import Path

from morphe.models import StrictModel


class Port(StrictModel):
    pin: str
    io_standard: str | None = None


class Constraints(StrictModel):
    ports: dict[str, Port]
    bank_voltages: dict[str, float] = {}


# Timing, configuration and routing: they place no port.
XDC_OTHER = re.compile(
    r"(create_(generated_)?clock|set_(input|output)_delay|set_clock_groups|set_false_path|"
    r"set_(max|min)_delay|set_multicycle_path|set_clock_(uncertainty|latency)|set_input_jitter|"
    r"set_system_jitter|group_path)\s"
)
XDC_HARMLESS = re.compile(
    r"(CFGBVS|CONFIG_VOLTAGE|BITSTREAM\.[\w.]+|DRIVE|SLEW|PULLUP|PULLDOWN|PULLTYPE|KEEPER|"
    r"IOB|CLOCK_DEDICATED_ROUTE|ASYNC_REG|IN_TERM|OFFCHIP_TERM|DIFF_TERM|INTERNAL_VREF)$",
    re.IGNORECASE,
)
LPF_OTHER = re.compile(
    r"(BLOCK|SYSCONFIG|FREQUENCY|PERIOD|INPUT_SETUP|CLOCK_TO_OUT|MULTICYCLE|MAXDELAY|OUTPUT|"
    r"INPUT|USE|GSR_NET|VOLTAGE|TEMPERATURE|COMMERCIAL|INDUSTRIAL|RVL_ALIAS)\b",
    re.IGNORECASE,
)
STANDARD_FLAG = "-io_std"


class _Reader:
    def __init__(self):
        self.pins: dict[str, str] = {}
        self.standards: dict[str, str] = {}
        self.default: str | None = None
        self.banks: dict[str, float] = {}

    def place(self, port: str, pin: str) -> None:
        if port in self.pins:
            raise ValueError(f"Port {port} is placed twice")
        self.pins[port] = pin

    def standard(self, port: str, name: str) -> None:
        if self.standards.get(port, name) != name:
            raise ValueError(f"Port {port} has two I/O standards")
        self.standards[port] = name

    def result(self) -> Constraints:
        lost = self.standards.keys() - self.pins.keys()
        if lost:
            raise ValueError(f"I/O standard for ports without a pin: {', '.join(sorted(lost))}")
        if not self.pins:
            raise ValueError("The file places no port")
        return Constraints(
            ports={
                port: Port(pin=pin, io_standard=self.standards.get(port, self.default))
                for port, pin in self.pins.items()
            },
            bank_voltages=self.banks,
        )


def _xdc_commands(text: str):
    text = re.sub(r"\\\r?\n", " ", text)
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # Tcl: a comment behind a command starts with ";#".
        for command in re.split(r";", re.sub(r";\s*#.*", "", line)):
            if command.strip():
                yield number, command.strip()


def read_xdc(text: str) -> Constraints:
    reader = _Reader()
    wildcard: list[str] = []
    for number, command in _xdc_commands(text):
        if XDC_OTHER.match(command):
            continue
        match = re.fullmatch(
            r"set_property\s+(?:-dict\s+(?:\{([^{}]*)\}|\"([^\"]*)\")|(\S+)\s+(\{[^{}]*\}|\S+))"
            r"\s+\[\s*(get_ports|current_design|get_nets|get_cells)\s*(\{[^{}]*\}|\"[^\"]*\"|\S*?)\s*\]",
            command,
        )
        if not match or "$" in command:
            raise ValueError(f"Line {number} is not a plain constraint: {command}")
        dictionary, quoted, key, value, kind, target = match.groups()
        words = (dictionary or quoted or "").split() or [key, value.strip("{} ")]
        if len(words) % 2:
            raise ValueError(f"Line {number}: a property has no value")
        properties = {k.upper(): v for k, v in zip(words[::2], words[1::2], strict=True)}
        # Vivado writes the bus port a[3] as {a[3]}; the inner brackets belong to the name.
        ports = target.strip('{}" ').split()
        for name, setting in properties.items():
            if name in {"PACKAGE_PIN", "LOC"}:
                if kind != "get_ports" or len(ports) != 1 or "*" in ports[0] or "?" in ports[0]:
                    raise ValueError(f"Line {number}: a pin needs exactly one port")
                reader.place(ports[0], setting)
            elif name == "IOSTANDARD":
                if kind != "get_ports" or not ports:
                    raise ValueError(f"Line {number}: an I/O standard needs ports")
                for port in ports:
                    if port == "*":
                        wildcard.append(setting)
                    elif "*" in port or "?" in port:
                        raise ValueError(f"Line {number}: name the ports instead of a pattern")
                    else:
                        reader.standard(port, setting)
            elif not XDC_HARMLESS.match(name):
                raise ValueError(f"Line {number}: unknown property {name}")
    if len(set(wildcard)) > 1:
        raise ValueError("Two I/O standards for all ports")
    reader.default = wildcard[0] if wildcard else None
    return reader.result()


def read_lpf(text: str) -> Constraints:
    reader = _Reader()
    text = re.sub(r"(#|//)[^\n]*", "", text)
    for command in (" ".join(c.split()) for c in text.split(";")):
        if not command or LPF_OTHER.match(command):
            continue
        if m := re.fullmatch(r'LOCATE COMP "([^"]+)" SITE "([^"]+)"', command, re.I):
            reader.place(m[1], m[2])
        elif m := re.fullmatch(
            r'IOBUF (?:PORT "([^"]+)"|(ALLPORTS))((?: \w+=\S+)*)', command, re.I
        ):
            settings = dict(s.split("=", 1) for s in m[3].split())
            standard = {k.upper(): v for k, v in settings.items()}.get("IO_TYPE")
            if standard and m[2]:
                if reader.default not in (None, standard):
                    raise ValueError("Two I/O standards for all ports")
                reader.default = standard
            elif standard:
                reader.standard(m[1], standard)
        elif m := re.fullmatch(r"BANK (\w+) VCCIO ([0-9.]+) ?V", command, re.I):
            if reader.banks.setdefault(m[1], float(m[2])) != float(m[2]):
                raise ValueError(f"Bank {m[1]} has two voltages")
        else:
            raise ValueError(f"Not a plain constraint: {command}")
    return reader.result()


def read_pcf(text: str) -> Constraints:
    reader = _Reader()
    for number, raw in enumerate(text.splitlines(), 1):
        words = raw.split("#", 1)[0].split()
        if not words or words[0] == "set_frequency":
            continue
        if words[0] != "set_io":
            raise ValueError(f"Line {number} is not a plain constraint: {raw.strip()}")
        names, standard, rest = [], None, iter(words[1:])
        for word in rest:
            if word in {"-nowarn", "--warn-no-port"}:
                continue
            if word in {"-pullup", "-pullup_resistor", STANDARD_FLAG}:
                value = next(rest, None)
                if value is None:
                    raise ValueError(f"Line {number}: {word} has no value")
                standard = value if word == STANDARD_FLAG else standard
            elif word.startswith("-"):
                raise ValueError(f"Line {number}: unknown option {word}")
            else:
                names.append(word)
        if len(names) != 2:
            raise ValueError(f"Line {number}: expected a port and a pin")
        reader.place(*names)
        if standard:
            reader.standard(names[0], standard)
    return reader.result()


READERS = {".xdc": read_xdc, ".lpf": read_lpf, ".pcf": read_pcf}


def read_constraints(path: Path) -> Constraints:
    return READERS[path.suffix](path.read_text())

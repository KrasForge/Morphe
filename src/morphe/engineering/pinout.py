"""Compares the pins that an FPGA design uses with the pins that the schematic connects."""

import re

from morphe.engineering.constraints import Constraints
from morphe.engineering.fpga import FamilyRules
from morphe.kicad.netlist import Netlist
from morphe.models import CheckResult, CheckStatus


def plain(name: str) -> tuple[str, ...]:
    """led[3], LED_3 and /io/LED3 are one name in three notations; led[1][2] and led12 are not."""
    return tuple(re.findall(r"[a-z]+|[0-9]+|[+-]", name.rpartition("/")[2].lower()))


def compare_pins(
    *,
    refdes: str,
    constraints: Constraints,
    rules: FamilyRules,
    netlist: Netlist,
    rails: dict[str, float],
    nets: dict[str, str],
    unused: tuple[str, ...] = (),
    io_standard: str | None = None,
) -> CheckResult:
    """`nets` maps ports to nets with another name; `unused` are nets the design leaves alone."""
    faults: list[str] = []
    affected: list[str] = []

    def fault(message: str, *objects: str) -> None:
        faults.append(message)
        affected.extend(o for o in objects if o not in affected)

    def result(status: CheckStatus, message: str) -> CheckResult:
        return CheckResult(
            check_id=f"fpga.pins.{refdes}",
            name=f"Pins of {refdes}",
            status=status,
            message=message,
            affected_objects=tuple(affected),
            evidence=tuple(s.evidence.model_dump_json() for s in rules.standards.values()),
            source="FPGA constraints and KiCad netlist",
        )

    component = netlist.components.get(refdes)
    if component is None:
        return result(CheckStatus.ERROR, f"The schematic has no {refdes}")
    if rules.part not in (component.fields.get("MPN"), component.value):
        fault(f"{refdes} is not the {rules.part} of the device file", refdes)
    wired = {pin: net for pin, net in component.pins.items() if netlist.ends(net) > 1}
    known = rules.pin_banks.keys() | rules.supply_pins.keys() | rules.other_pins.keys()
    alike: dict[tuple[str, ...], set[str]] = {}
    for net in wired.values():
        alike.setdefault(plain(net), set()).add(net)
    for pin in sorted(component.pins.keys() - known):
        fault(f"The device file does not describe pin {pin}", f"{refdes}.{pin}")

    # What the board feeds each bank with.
    banks: dict[str, float | None] = {}
    for bank in sorted(set(rules.pin_banks.values())):
        supplies = [p for p, b in rules.supply_pins.items() if b == bank]
        voltages = {rails.get(wired.get(p, "")) for p in supplies}
        voltage = voltages.pop() if len(voltages) == 1 else None
        banks[bank] = voltage
        if voltage is None:
            fault(
                f"No single known supply voltage for bank {bank}",
                *(f"{refdes}.{p}" for p in supplies),
            )
        declared = constraints.bank_voltages.get(bank)
        if declared is not None and voltage is not None and abs(declared - voltage) > 1e-6:
            fault(f"Bank {bank} is declared as {declared} V and fed with {voltage} V", bank)
    for bank in sorted(constraints.bank_voltages.keys() - banks.keys()):
        fault(f"The device has no bank {bank}", bank)

    for port in sorted(nets.keys() - constraints.ports.keys()):
        fault(f"The manifest maps port {port}, which has no pin", port)
    taken: dict[str, str] = {}
    for port, placed in sorted(constraints.ports.items()):
        pin = placed.pin
        here = f"{refdes}.{pin}"
        if pin in taken:
            fault(f"Pin {pin} is used by {taken[pin]} and {port}", here)
        taken[pin] = port
        bank = rules.pin_banks.get(pin)
        if bank is None:
            fault(f"{port} is on pin {pin}, which is no I/O pin", here, port)
            continue
        net = wired.get(pin)
        if net is None:
            fault(f"{port} is on pin {pin}, which the schematic leaves open", here, port)
        elif net != nets.get(port) and (port in nets or plain(net) != plain(port)):
            fault(f"{port} is on pin {pin}, which the schematic connects to {net}", here, port, net)
        elif port not in nets and len(alike[plain(net)]) > 1:
            names = " and ".join(sorted(alike[plain(net)]))
            fault(f"{port} could be {names}: name its net in the manifest", port)
        name = placed.io_standard or io_standard
        standard = rules.standards.get(name or "")
        if standard is None:
            fault(
                f"{port} has {'an unknown' if name else 'no'} I/O standard {name or ''}".strip(),
                port,
            )
        elif banks[bank] is not None and not any(
            abs(banks[bank] - v) < 1e-6 for v in standard.allowed_vcco_v
        ):
            fault(
                f"{port} is {name}, but bank {bank} is fed with {banks[bank]} V", here, port, bank
            )
    for pin, net in sorted(wired.items()):
        if pin in rules.pin_banks and pin not in taken and net not in unused:
            fault(f"Nothing in the constraints uses {net} on pin {pin}", f"{refdes}.{pin}", net)
    if faults:
        return result(CheckStatus.FAIL, "; ".join(faults))
    return result(CheckStatus.PASS, f"{len(taken)} ports agree with the schematic")

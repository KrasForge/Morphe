"""Compares the boot and configuration wiring of a schematic with device rules and the pin plan."""

import re
from typing import Literal

from pydantic import Field, model_validator

from morphe.datasheets import DatasheetEvidence
from morphe.engineering.fpga_device import BootPlan, DeviceRules
from morphe.kicad.netlist import Netlist
from morphe.models import CheckResult, CheckStatus, StrictModel, VerificationReport

RESISTANCE = re.compile(r"(\d+)(?:\.(\d+))?([RkKM]?)(\d*)(?:Ω|[Oo]hm)?")
FACTOR = {"": 1.0, "R": 1.0, "k": 1e3, "K": 1e3, "M": 1e6}


def ohms(value: str) -> float | None:
    """4k7, 4.7k, 330, 0R1 and 1M; None for anything else, also for a lower-case m."""
    match = RESISTANCE.fullmatch(value.strip())
    if match is None:
        return None
    whole, decimals, unit, after = match.groups()
    if after and (decimals or not unit):
        return None
    return float(f"{whole}.{decimals or after or 0}") * FACTOR[unit]


class BootLink(StrictModel):
    """One signal between the FPGA and its boot device."""

    function: str = Field(min_length=1)
    fpga_pin: str = Field(min_length=1)
    flash_pin: str = Field(min_length=1)
    maximum_series_ohm: float = Field(default=0, ge=0, description="0 allows only a direct net")
    evidence: DatasheetEvidence


class PinLevel(StrictModel):
    """A strap or pull that the device needs on one of its pins."""

    function: str = Field(min_length=1)
    fpga_pin: str = Field(min_length=1)
    level: Literal["high", "low"]
    strap: str | None = Field(default=None, description="Name in required_boot_straps")
    minimum_ohm: float = Field(ge=0, description="0 allows a direct connection")
    maximum_ohm: float = Field(gt=0)
    evidence: DatasheetEvidence

    @model_validator(mode="after")
    def ordered(self):
        if self.minimum_ohm > self.maximum_ohm:
            raise ValueError("Inverted resistance range")
        return self


class FlashDevice(StrictModel):
    mpn: str = Field(min_length=1)
    supply_pins: tuple[str, ...] = Field(min_length=1)
    ground_pins: tuple[str, ...] = Field(min_length=1)
    minimum_supply_v: float = Field(gt=0)
    maximum_supply_v: float = Field(gt=0)
    evidence: DatasheetEvidence

    @model_validator(mode="after")
    def ordered(self):
        if self.minimum_supply_v > self.maximum_supply_v:
            raise ValueError("Inverted supply range")
        return self


class BootWiringRules(StrictModel):
    """What the data sheets say about one configuration interface of one device."""

    interface: str = Field(min_length=1)
    flash: FlashDevice
    configuration_supply_pins: tuple[str, ...] = Field(min_length=1)
    links: tuple[BootLink, ...] = Field(min_length=1)
    levels: tuple[PinLevel, ...] = ()
    header: dict[str, str] = Field(
        default={}, description="Function of the programming header: FPGA pin"
    )

    @model_validator(mode="after")
    def unique(self):
        for names in (
            [x.function for x in self.links],
            [x.fpga_pin for x in self.links],
            [x.flash_pin for x in self.links],
            [x.fpga_pin for x in self.levels],
        ):
            if len(set(names)) != len(names):
                raise ValueError("A function or pin has two boot rules")
        named: dict[str, str] = {}
        for pin, function in [(x.fpga_pin, x.function) for x in (*self.links, *self.levels)]:
            if named.setdefault(pin, function) != function:
                raise ValueError(f"Pin {pin} has two functions")
        return self


class BootWiringInput(StrictModel):
    plan: BootPlan
    device: DeviceRules
    rules: BootWiringRules
    pin_plan: dict
    netlist: Netlist
    rails: dict[str, float] = Field(description="Net: voltage; ground nets are 0")
    fpga: str = Field(min_length=1)
    flash: str = Field(min_length=1)
    header: str | None = None
    header_pins: dict[str, str] = Field(default={}, description="Function: pin of the header")

    def audit(self) -> VerificationReport:
        parts = self.netlist.fitted()
        missing = [r for r in (self.fpga, self.flash) if r not in parts or not parts[r].pins]
        if missing:
            return VerificationReport(
                results=(
                    self._result(
                        "parts",
                        [],
                        [],
                        f"Not fitted in the schematic: {', '.join(missing)}",
                        missing,
                        status=CheckStatus.ERROR,
                    ),
                )
            )
        return VerificationReport(
            results=(
                self._identity(parts),
                *(self._link(parts, link) for link in self.rules.links),
                *(self._level(parts, level) for level in self.rules.levels),
                self._straps(),
                self._supplies(parts),
                self._header(parts),
            )
        )

    def _identity(self, parts) -> CheckResult:
        rules, plan = self.rules, self.plan
        faults, unknown = [], []
        for reference, expected in ((self.fpga, plan.part), (self.flash, plan.boot_mpn)):
            part = parts[reference]
            fitted = part.fields.get("MPN")
            if not fitted:
                unknown.append(f"{reference} has no MPN in the schematic")
            elif fitted != expected:
                faults.append(f"{reference} is {fitted}, the boot plan names {expected}")
        if rules.flash.mpn != plan.boot_mpn:
            faults.append(f"The flash rules are for {rules.flash.mpn}, not {plan.boot_mpn}")
        if rules.interface != plan.interface:
            faults.append(f"The wiring rules are for {rules.interface}, not {plan.interface}")
        if (plan.part, plan.package) != (self.device.banks.part, self.device.banks.package):
            faults.append("The device rules are for another part or package")
        return self._result(
            "parts", faults, unknown, "Fitted parts match the boot plan", (self.fpga, self.flash)
        )

    def _planned(self, pin: str, function: str) -> list[str]:
        fpga = self.pin_plan.get("fpga", {})
        names = [fpga.get("dedicated_pins", {}).get(pin)]
        for bank in fpga.get("banks", {}).values():
            names += [s["name"] for s in bank["signals"] if s["pin"] == pin]
        named = [n for n in names if n]
        if not named:
            return [f"The pin plan does not name pin {pin} ({function})"]
        return [
            f"The pin plan uses pin {pin} as {n}, not {function}" for n in named if n != function
        ]

    def _resistors(self, parts, net: str) -> list[tuple[str, str, float | None]]:
        """Reference, net at the other end and value of each resistor on a net."""
        found = []
        for reference, part in parts.items():
            nets = list(part.pins.values())
            if re.fullmatch(r"R\d+", reference) and len(nets) == 2 and nets.count(net) == 1:
                other = nets[1] if nets[0] == net else nets[0]
                found.append((reference, other, ohms(part.value)))
        return sorted(found)

    def _path(self, parts, start, end, limit, what) -> tuple[list[str], list[str], str]:
        """Faults, unknowns and a description of the way from one net to another."""
        if start is None or end is None or self.netlist.ends(start) < 2:
            return [f"{what} is not connected"], [], ""
        if start == end:
            return [], [], f"{what} on {start}"
        between = [(r, value) for r, other, value in self._resistors(parts, start) if other == end]
        if not between:
            return [f"{what} connects {start} with {end}, which are different nets"], [], ""
        names = " and ".join(r for r, _ in between)
        if len(between) > 1:
            return [], [f"{what} has several resistors in parallel: {names}"], ""
        value = between[0][1]
        if value is None:
            return [], [f"{what} goes through {names} of unknown value"], ""
        if value > limit:
            return [f"{what} goes through {names} of {value:g} ohm; allowed {limit:g}"], [], ""
        return [], [], f"{what} through {names} of {value:g} ohm"

    def _link(self, parts, link: BootLink) -> CheckResult:
        faults, unknown, message = self._path(
            parts,
            parts[self.fpga].pins.get(link.fpga_pin),
            parts[self.flash].pins.get(link.flash_pin),
            link.maximum_series_ohm,
            f"{link.function} from {self.fpga}.{link.fpga_pin} to {self.flash}.{link.flash_pin}",
        )
        return self._result(
            f"link.{link.function}",
            [*self._planned(link.fpga_pin, link.function), *faults],
            unknown,
            message,
            (f"{self.fpga}.{link.fpga_pin}", f"{self.flash}.{link.flash_pin}"),
            link.evidence,
        )

    def _level(self, parts, level: PinLevel) -> CheckResult:
        faults = self._planned(level.fpga_pin, level.function)
        unknown: list[str] = []
        net = parts[self.fpga].pins.get(level.fpga_pin)
        supply = self.plan.bank_supply_v
        message = ""

        def side(other: str) -> str | None:
            voltage = self.rails.get(other)
            if voltage is None:
                return None
            if abs(voltage) < 1e-6:
                return "low"
            return "high" if abs(voltage - supply) < 1e-6 else f"{voltage:g} V"

        if net is None or self.netlist.ends(net) < 2:
            faults.append(f"{level.function} floats, needs {level.level}")
        elif net in self.rails:
            if side(net) != level.level:
                faults.append(f"{level.function} is tied to {net}, needs {level.level}")
            elif level.minimum_ohm > 0:
                faults.append(
                    f"{level.function} is tied directly to {net}, "
                    f"needs at least {level.minimum_ohm:g} ohm"
                )
            message = f"{level.function} is tied to {net}"
        else:
            pulls = [
                (r, side(other), value)
                for r, other, value in self._resistors(parts, net)
                if side(other) is not None
            ]
            wrong = [f"{r} ({s})" for r, s, _ in pulls if s != level.level]
            right = [(r, value) for r, s, value in pulls if s == level.level]
            if wrong:
                faults.append(
                    f"{level.function} is pulled elsewhere than {level.level} by {', '.join(wrong)}"
                )
            if not right:
                faults.append(f"{level.function} has no resistor that pulls it {level.level}")
            elif any(value is None for _, value in right):
                unknown.append("Unknown resistance: " + ", ".join(r for r, v in right if v is None))
            else:
                values = [value for _, value in right]
                total = 0.0 if 0 in values else 1 / sum(1 / v for v in values)
                names = " and ".join(r for r, _ in right)
                message = f"{level.function} is pulled {level.level} by {names}, {total:.6g} ohm"
                if not level.minimum_ohm <= total * (1 + 1e-9) or total > level.maximum_ohm * (
                    1 + 1e-9
                ):
                    faults.append(
                        f"{names} give {total:.6g} ohm; allowed {level.minimum_ohm:g} "
                        f"to {level.maximum_ohm:g}"
                    )
        return self._result(
            f"level.{level.function}",
            faults,
            unknown,
            message,
            (f"{self.fpga}.{level.fpga_pin}",),
            level.evidence,
        )

    def _straps(self) -> CheckResult:
        """The wiring rules have to cover the straps that the device rules ask for."""
        required = self.device.required_boot_straps.get(self.plan.interface)
        covered = {x.strap: x.level for x in self.rules.levels if x.strap}
        if required is None:
            return self._result(
                "straps", [], ["The device rules have no straps for this interface"], "", ()
            )
        faults = [
            f"Strap {name} needs {level}, the wiring rules say {covered[name]}"
            for name, level in required.items()
            if name in covered and covered[name] != level
        ]
        unknown = [f"No wiring rule for strap {n}" for n in required if n not in covered]
        return self._result(
            "straps", faults, unknown, "Every strap has a wiring rule", tuple(required)
        )

    def _supplies(self, parts) -> CheckResult:
        faults, unknown = [], []

        def voltages(reference, pins):
            for pin in pins:
                net = parts[reference].pins.get(pin)
                if net is None or self.netlist.ends(net) < 2:
                    faults.append(f"{reference}.{pin} is not connected")
                elif net not in self.rails:
                    unknown.append(f"The voltage of {net} at {reference}.{pin} is unknown")
                else:
                    yield pin, self.rails[net]

        flash = self.rules.flash
        for pin, voltage in voltages(self.flash, flash.supply_pins):
            if not flash.minimum_supply_v <= voltage <= flash.maximum_supply_v:
                faults.append(
                    f"{self.flash}.{pin} gets {voltage:g} V; allowed "
                    f"{flash.minimum_supply_v:g} to {flash.maximum_supply_v:g} V"
                )
            if abs(voltage - self.plan.flash_supply_v) > 1e-6:
                faults.append(
                    f"{self.flash}.{pin} gets {voltage:g} V, "
                    f"the boot plan says {self.plan.flash_supply_v:g} V"
                )
        for pin, voltage in voltages(self.flash, flash.ground_pins):
            if abs(voltage) > 1e-6:
                faults.append(f"{self.flash}.{pin} is ground and gets {voltage:g} V")
        for pin, voltage in voltages(self.fpga, self.rules.configuration_supply_pins):
            if abs(voltage - self.plan.bank_supply_v) > 1e-6:
                faults.append(
                    f"{self.fpga}.{pin} gets {voltage:g} V, "
                    f"the boot plan says {self.plan.bank_supply_v:g} V"
                )
        return self._result(
            "supplies",
            faults,
            unknown,
            "Supplies match the boot plan",
            (self.fpga, self.flash),
            flash.evidence,
        )

    def _header(self, parts) -> CheckResult:
        if not self.rules.header:
            return self._result("header", [], ["No rules for the programming header"], "", ())
        if self.header is None or self.header not in parts:
            return self._result(
                "header", [f"No programming header {self.header or ''} fitted".strip()], [], "", ()
            )
        faults, unknown = [], []
        for function, pin in self.rules.header.items():
            faults += self._planned(pin, function)
            at = self.header_pins.get(function)
            if at is None:
                faults.append(f"The header has no pin for {function}")
                continue
            wrong, open_questions, _ = self._path(
                parts,
                parts[self.fpga].pins.get(pin),
                parts[self.header].pins.get(at),
                0,
                f"{function} from {self.fpga}.{pin} to {self.header}.{at}",
            )
            faults += wrong
            unknown += open_questions
        return self._result(
            "header",
            faults,
            unknown,
            f"{len(self.rules.header)} functions reach {self.header}",
            (self.header,),
        )

    def _result(self, name, faults, unknown, message, affected, evidence=None, *, status=None):
        if status is None:
            status = (
                CheckStatus.FAIL if faults else CheckStatus.SKIP if unknown else CheckStatus.PASS
            )
        return CheckResult(
            check_id=f"fpga.boot-wiring.{name}",
            name="FPGA boot wiring",
            status=status,
            message="; ".join([*faults, *unknown]) or message,
            affected_objects=tuple(affected),
            evidence=((evidence or self.device.evidence).model_dump_json(),),
            source="KiCad netlist, pin plan and cited boot rules",
        )

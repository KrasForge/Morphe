"""Netlist of a schematic as KiCad exports it."""

from pathlib import Path

from morphe.kicad import KiCadCLI
from morphe.kicad.snapshot import nodes, parse_sexpr
from morphe.models import StrictModel


class Component(StrictModel):
    value: str
    footprint: str = ""
    fields: dict[str, str] = {}
    pins: dict[str, str] = {}  # pin number: net
    marks: frozenset[str] = frozenset()  # KiCad's "dnp" and "exclude_from_bom"


class Netlist(StrictModel):
    components: dict[str, Component]

    def fitted(self) -> dict[str, Component]:
        """What has to be bought and put on the board."""
        return {
            reference: component
            for reference, component in self.components.items()
            if not component.marks & {"dnp", "exclude_from_bom"}
        }

    def ends(self, net: str) -> int:
        return sum(list(c.pins.values()).count(net) for c in self.components.values())


def _one(node: list, name: str) -> str:
    return next((str(n[1]) for n in node if isinstance(n, list) and n[:1] == [name] and n[1:]), "")


def parse(text: str) -> Netlist:
    tree = parse_sexpr(text)
    if tree[:1] != ["export"]:
        raise ValueError("Not a KiCad netlist")
    found: dict[str, dict] = {}
    for component in nodes(tree, "comp"):
        reference = _one(component, "ref")
        if not reference or reference in found:
            raise ValueError(f"Missing or repeated reference: {reference!r}")
        fields = {
            _one(field, "name"): str(field[-1]) if isinstance(field[-1], str) else ""
            for field in nodes(component, "field")
        }
        found[reference] = {
            "value": _one(component, "value"),
            "footprint": _one(component, "footprint"),
            "fields": fields,
            "marks": {_one(p, "name") for p in nodes(component, "property")}
            & {"dnp", "exclude_from_bom"},
            "pins": {},
        }
    for net in nodes(tree, "net"):
        for node in nodes(net, "node"):
            pins = found[_one(node, "ref")]["pins"]
            if _one(node, "pin") in pins:
                raise ValueError(f"Pin in two nets: {_one(node, 'ref')}.{_one(node, 'pin')}")
            pins[_one(node, "pin")] = _one(net, "name")
    return Netlist(components=found)


def read_netlist(schematic: Path, output: Path) -> Netlist:
    result = KiCadCLI().export("netlist", schematic, output)
    if result.error or result.exit_code != 0:
        raise ValueError(f"No netlist: {result.error or result.stderr.strip()}")
    return parse(output.read_text())

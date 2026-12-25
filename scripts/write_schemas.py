"""Writes the JSON schemas that follow from the Python models."""

import json
from pathlib import Path

from morphe.agents.change_plan import ChangePlan
from morphe.bom.alternates import Alternate
from morphe.bom.rollup import Bom
from morphe.engineering.audio import AudioChain, NoiseBudget, OpAmpEnvelope
from morphe.engineering.boot import BootWiringRules
from morphe.engineering.clocks import ClockTree
from morphe.engineering.fpga_device import DeviceRules
from morphe.engineering.sequencing import SequencingRules
from morphe.kicad.visual import ViewSet
from morphe.kicad.visual_review import VisualReview
from morphe.project import Project
from morphe.receipt import Receipt, TrustedKeyRing
from morphe.verifier.planned import PLANNED

SCHEMAS = {
    "morphe.project-v1.json": Project,
    "morphe.bom-v1.json": Bom,
    "morphe.receipt-v1.json": Receipt,
    "morphe.trusted-keys-v1.json": TrustedKeyRing,
    "morphe.views-v1.json": ViewSet,
}
CHECK_INPUTS = {
    "alternate.schema.json": Alternate,
    "boot-wiring.schema.json": BootWiringRules,
    "audio-chain.schema.json": AudioChain,
    "change-plan.schema.json": ChangePlan,
    "clock-tree.schema.json": ClockTree,
    "fpga-device-rules.schema.json": DeviceRules,
    "noise-budget.schema.json": NoiseBudget,
    "opamp-envelope.schema.json": OpAmpEnvelope,
    "power-sequencing.schema.json": SequencingRules,
    "visual-review.schema.json": VisualReview,
}
PLANNED_INPUTS = {f"planned/{name}.schema.json": model for name, (model, _) in PLANNED.items()}
DIALECT = "https://json-schema.org/draft/2020-12/schema"
DIRECTORY = Path(__file__).parents[1] / "schemas"


def text(model) -> str:
    return json.dumps(model.model_json_schema(by_alias=True), indent=2, sort_keys=True) + "\n"


def input_text(model) -> str:
    return json.dumps(model.model_json_schema() | {"$schema": DIALECT}, indent=2) + "\n"


if __name__ == "__main__":
    for name, model in SCHEMAS.items():
        (DIRECTORY / name).write_text(text(model))
    (DIRECTORY / "planned").mkdir(exist_ok=True)
    for name, model in (CHECK_INPUTS | PLANNED_INPUTS).items():
        (DIRECTORY / name).write_text(input_text(model))

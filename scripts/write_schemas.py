"""Writes the JSON schemas that follow from the Python models."""

import json
from pathlib import Path

from morphe.bom.rollup import Bom
from morphe.project import Project
from morphe.receipt import Receipt

SCHEMAS = {
    "morphe.project-v1.json": Project,
    "morphe.bom-v1.json": Bom,
    "morphe.receipt-v1.json": Receipt,
}
DIRECTORY = Path(__file__).parents[1] / "schemas"


def text(model) -> str:
    return json.dumps(model.model_json_schema(by_alias=True), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    for name, model in SCHEMAS.items():
        (DIRECTORY / name).write_text(text(model))

import json
import shutil
from pathlib import Path

import pytest

from morphe.kicad import CAMERAS, KiCadCLI
from morphe.kicad.snapshot import parse_sexpr
from morphe.kicad.visual import layers, outline, render_board
from morphe.models.provenance import file_digest
from morphe.verification.process import ProcessResult

ROOT = Path(__file__).parents[1]
NODE = ROOT / "examples/reference-node"
PNG = b"\x89PNG\r\n\x1a\n"


class Renderer(KiCadCLI):
    """Stands in for KiCad: a unit test of what surrounds the images."""

    def __init__(self, broken=()):
        super().__init__()
        self.broken = broken
        self.commands = []

    def _execute(self, args, design, output):
        self.commands.append(args)
        if output.stem in self.broken:
            return ProcessResult(
                command=("test",), exit_code=1, error="Broken", tool_version="10.0"
            )
        output.write_bytes(PNG + output.stem.encode())
        return ProcessResult(
            command=("test",),
            exit_code=0,
            tool_version="10.0.6",
            artifact_hashes={str(output.resolve()): file_digest(output)},
        )


@pytest.fixture
def node(tmp_path):
    shutil.copytree(NODE, tmp_path / "node")
    return tmp_path / "node/node.kicad_pcb"


def change(board, old, new):
    text = board.read_text()
    assert old in text
    board.write_text(text.replace(old, new))


def render(board, renderer=None, **options):
    output = board.parent / "views"
    report = render_board(board, output, renderer or Renderer(), **options)
    found = {r.check_id.removeprefix("visual.pcb."): r for r in report.results}
    views = output / "views.json"
    return found, json.loads(views.read_text()) if views.is_file() else None


def holes(views):
    return {r: "Mounting hole" for r in views["models_missing"]}


def test_a_complete_board_with_its_metadata(node):
    renderer = Renderer()
    found, views = render(node, renderer)
    # The reference node has mounting holes: they have no body.
    assert found["models"].status == "WARN"
    shutil.rmtree(node.parent / "views")
    found, views = render(node, exemptions=holes(views))
    assert {r.status for r in found.values()} == {"PASS"}, found
    assert set(found) == {"top", "bottom", "isometric", "models", "layers"}
    assert views["schema"] == "morphe.views-v1"
    assert views["board_sha256"] == file_digest(node)
    assert views["tool_version"] == "10.0.6"
    assert views["outline_mm"] == [[0, 0], [50, 35]]
    assert {"F.Cu", "F.SilkS", "B.Mask", "Edge.Cuts"} <= set(views["layers_shown"])
    assert {"U1", "U2", "J1", "C14"} <= views["models_drawn"].keys()
    assert "mirrored" in views["views"]["bottom"]["camera"]["image_axes"]
    for name, view in views["views"].items():
        assert view["sha256"] == file_digest(node.parent / "views" / view["file"])
        assert view["file"] == f"{name}.png"
    assert [c[2:] for c in renderer.commands] == [c.arguments() for c in CAMERAS.values()]


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("models/FPGA_SO16.step", "models/ABSENT.step", "Not available"),
        ("${KIPRJMOD}/models/FPGA_SO16.step", "${UNKNOWN}/FPGA_SO16.step", "Not available"),
        ("${KIPRJMOD}/models/FPGA_SO16.step", "${KIPRJMOD}/../outside.step", "Not available"),
        ('FPGA_SO16.step"', 'FPGA_SO16.step"\n(hide yes)', "Hidden"),
    ],
)
def test_a_part_that_is_not_drawn_is_named(node, old, new, reason):
    (node.parents[1] / "outside.step").write_text("outside of the project")
    change(node, old, new)
    found, views = render(node)
    assert found["models"].status == "WARN"
    assert "U1" in found["models"].affected_objects
    assert reason in views["models_missing"]["U1"]
    assert "U1" not in views["models_drawn"]


def test_models_of_the_library_are_found_where_kicad_looks(node, tmp_path, monkeypatch):
    change(node, "${KIPRJMOD}/models/FPGA_SO16.step", "${KICAD10_3DMODEL_DIR}/SO.3dshapes/a.step")
    monkeypatch.setenv("KICAD10_3DMODEL_DIR", str(tmp_path / "library"))
    assert "U1" in render(node)[1]["models_missing"]
    shutil.rmtree(node.parent / "views")
    (tmp_path / "library/SO.3dshapes").mkdir(parents=True)
    (tmp_path / "library/SO.3dshapes/a.step").write_text("model")
    assert "U1" in render(node)[1]["models_drawn"]


def test_an_exemption_needs_a_reason_and_covers_only_its_part(node):
    with pytest.raises(ValueError, match="reason"):
        render(node, exemptions={"H1": " "})
    change(node, "models/FPGA_SO16.step", "models/ABSENT.step")
    found, views = render(node, exemptions={"C1": "Drawn anyway"})
    assert "U1" in views["models_missing"] and views["models_exempt"] == {}


def test_a_hidden_layer_is_a_warning(node):
    # Bit 5 is the silkscreen of the front.
    change(node, "0x00000000_00000000_55555555_5755f5ff", "0x00000000_00000000_55555555_5755f5df")
    found, views = render(node)
    assert found["layers"].status == "WARN" and "F.SilkS" in found["layers"].message
    assert found["layers"].affected_objects == ("F.SilkS",)
    assert "F.SilkS" in views["layers_hidden"]


def test_a_board_without_plot_settings_has_unknown_layers(node):
    change(node, "(layerselection 0x00000000_00000000_55555555_5755f5ff)", "")
    assert render(node)[0]["layers"].status == "SKIP"


def test_without_a_renderer_there_is_one_error_and_no_view(node):
    report = render_board(node, node.parent / "views", KiCadCLI(executable="absent-kicad-cli"))
    assert [(r.check_id, r.status) for r in report.results] == [("visual.pcb.renderer", "ERROR")]
    assert "KiCad 10 is required" in report.results[0].message
    assert [p.name for p in (node.parent / "views").iterdir()] == ["renders.json"]


def test_a_failed_view_is_not_described(node):
    found, views = render(node, Renderer(broken=("bottom",)))
    assert found["bottom"].status == "ERROR" and found["top"].status == "PASS"
    assert set(views["views"]) == {"top", "isometric"}


@pytest.mark.parametrize(
    ("drawing", "box"),
    [
        ('(gr_circle (center 5 5) (end 8 9) (layer "Edge.Cuts"))', ((0, 0), (10, 10))),
        # A half circle bulges out over the line between its ends.
        ('(gr_arc (start 0 0) (mid 5 5) (end 0 10) (layer "Edge.Cuts"))', ((0, 0), (5, 10))),
        ('(gr_arc (start 0 0) (mid -5 5) (end 0 10) (layer "Edge.Cuts"))', ((-5, 0), (0, 10))),
        ('(gr_poly (pts (xy 1 2) (xy 3 9) (xy 0 4)) (layer "Edge.Cuts"))', ((0, 2), (3, 9))),
        ('(gr_line (start 1 1) (end 4 2) (layer "F.SilkS"))', None),
    ],
)
def test_outline_of_every_kind_of_drawing(drawing, box):
    found = outline(parse_sexpr(f"(kicad_pcb {drawing})"))
    assert (found is None) == (box is None)
    if box:
        assert [c for p in found for c in p] == pytest.approx([c for p in box for c in p], abs=1e-9)


def test_layers_need_a_readable_selection():
    assert layers(parse_sexpr("(kicad_pcb (setup (pcbplotparams (layerselection all))))")) is None


@pytest.mark.integration
def test_kicad_draws_what_the_metadata_says(node):
    """A model or a layer that is reported as missing changes the image."""
    if not shutil.which("kicad-cli"):
        pytest.skip("KiCad CLI unavailable")
    whole = render_board(node, node.parent / "whole")
    assert {r.status for r in whole.results if "models" not in r.check_id} == {"PASS"}
    change(node, "models/FPGA_SO16.step", "models/ABSENT.step")
    render_board(node, node.parent / "without")
    views = [json.loads((node.parent / d / "views.json").read_text()) for d in ("whole", "without")]
    assert "U1" in views[0]["models_drawn"] and "U1" in views[1]["models_missing"]
    images = [v["views"] for v in views]
    assert images[0]["top"]["sha256"] != images[1]["top"]["sha256"]
    assert images[0]["bottom"]["sha256"] == images[1]["bottom"]["sha256"]

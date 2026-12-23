import pytest
from pydantic import ValidationError

from morphe.kicad import CAMERAS
from morphe.kicad.visual import NEEDED_LAYERS, View, ViewSet
from morphe.kicad.visual_review import CATEGORIES, Corroboration, Observation, VisualReview

DIGEST = "a" * 64
AGREES = {"check_id": "pcb.drc", "status": "PASS", "detail": "No violation"}
OBJECTS = {**AGREES, "status": "FAIL", "detail": "courtyards_overlap C1 U1"}


def views(**changes):
    values = {
        "schema": "morphe.views-v1",
        "board": "board.kicad_pcb",
        "board_sha256": "b" * 64,
        "tool_version": "10.0.6",
        "outline_mm": ((0, 0), (10, 10)),
        "drill_origin_mm": (0, 0),
        "grid_origin_mm": (0, 0),
        "layers_shown": NEEDED_LAYERS,
        "layers_hidden": (),
        "models_drawn": {},
        "models_missing": {},
        "models_exempt": {},
        "views": {n: View(file=f"{n}.png", sha256="c" * 64, camera=c) for n, c in CAMERAS.items()},
    }
    return ViewSet.model_validate({**values, **changes})


def seen(category="overlap", what="nothing", *others, **changes):
    values = {
        "category": category,
        "seen": what,
        "views": ("top",),
        "affected_objects": ("C1",) if what == "fault" else (),
        "description": "Synthetic observation",
        "corroboration": others,
    }
    return Observation.model_validate({**values, **changes})


def audit(*observations, digest=DIGEST, **described):
    review = VisualReview(views_sha256=DIGEST, reviewer="Test", observations=observations)
    report = review.audit(views(**described), digest)
    return {r.check_id.removeprefix("visual.review."): r for r in report.results}


def test_a_complete_review_with_agreeing_checks_passes():
    found = audit(*(seen(c, "nothing", AGREES) for c in CATEGORIES))
    assert {k: r.status for k, r in found.items()} == dict.fromkeys(CATEGORIES, "PASS")
    assert found["overlap"].source == "Test" and DIGEST in found["overlap"].evidence[0]


@pytest.mark.parametrize(
    ("what", "others", "status"),
    [
        ("fault", (), "WARN"),
        ("fault", (AGREES,), "WARN"),
        ("fault", (OBJECTS,), "FAIL"),
        ("nothing", (), "SKIP"),
        ("nothing", (AGREES,), "PASS"),
        ("nothing", (OBJECTS,), "FAIL"),
        ("nothing", (AGREES, {**OBJECTS, "status": "WARN"}), "WARN"),
        ("occluded", (), "SKIP"),
        ("occluded", (AGREES,), "SKIP"),
        ("occluded", (OBJECTS,), "FAIL"),
    ],
)
def test_an_image_alone_neither_confirms_nor_clears(what, others, status):
    assert audit(seen("overlap", what, *others))["overlap"].status == status


def test_what_was_not_reviewed_is_unknown():
    found = audit(seen("overlap", "nothing", AGREES))
    assert {r.status for k, r in found.items() if k != "overlap"} == {"SKIP"}
    assert set(found) == set(CATEGORIES)


@pytest.mark.parametrize(
    ("category", "described"),
    [
        ("obstruction", {"models_missing": {"C14": "No model assigned"}}),
        ("silkscreen", {"layers_shown": ("F.Cu", "B.Cu", "F.SilkS")}),
        ("routing", {"layers_shown": ("F.Cu", "F.SilkS", "B.SilkS")}),
        ("overlap", {"views": {}}),
    ],
)
def test_nothing_seen_means_nothing_if_the_image_does_not_show_it(category, described):
    assert audit(seen(category, "nothing", AGREES), **described)[category].status == "SKIP"


def test_a_review_of_other_images_is_an_error():
    found = audit(seen(), digest="d" * 64)
    assert [(k, r.status) for k, r in found.items()] == [("input", "ERROR")]


def test_several_observations_of_one_category_stay_apart():
    found = audit(seen("overlap", "fault", OBJECTS), seen("overlap", "fault"))
    assert found["overlap.0"].status == "FAIL" and found["overlap.1"].status == "WARN"


def test_unusable_records_are_refused():
    with pytest.raises(ValidationError, match="corroborate"):
        Corroboration(check_id="visual.pcb.top", status="PASS", detail="Looks fine")
    with pytest.raises(ValidationError, match="affected"):
        seen("overlap", "fault", affected_objects=())
    with pytest.raises(ValidationError):
        seen("beauty")

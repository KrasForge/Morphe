"""Record of a visual board review. Images nominate faults; only another check confirms them."""

from typing import Literal, get_args

from pydantic import Field, model_validator

from morphe.kicad.visual import NEEDED_LAYERS, ViewSet
from morphe.models import CheckResult, CheckStatus, StrictModel, VerificationReport

Category = Literal[
    "connector-direction", "placement", "silkscreen", "overlap", "obstruction", "routing"
]
CATEGORIES: tuple[Category, ...] = get_args(Category)
# What has to be in the images before "nothing seen" says anything.
NEEDS_MODELS = {"connector-direction", "placement", "overlap", "obstruction"}
NEEDS_LAYERS = {"silkscreen": ("F.SilkS", "B.SilkS"), "routing": ("F.Cu", "B.Cu")}
assert all(layer in NEEDED_LAYERS for used in NEEDS_LAYERS.values() for layer in used)


class Corroboration(StrictModel):
    """Result of a check that does not look at images: DRC, geometry, netlist, measurement."""

    check_id: str = Field(min_length=1)
    status: Literal["PASS", "FAIL", "WARN"]
    detail: str = Field(min_length=1)

    @model_validator(mode="after")
    def not_visual(self):
        if self.check_id.startswith("visual."):
            raise ValueError("An image cannot corroborate an image")
        return self


class Observation(StrictModel):
    category: Category
    seen: Literal["fault", "nothing", "occluded"]
    views: tuple[Literal["top", "bottom", "isometric"], ...] = Field(min_length=1)
    affected_objects: tuple[str, ...] = ()
    description: str = Field(min_length=1, description="What is seen, or what hides it")
    corroboration: tuple[Corroboration, ...] = ()

    @model_validator(mode="after")
    def names_the_fault(self):
        if self.seen == "fault" and not self.affected_objects:
            raise ValueError("A fault needs the affected objects")
        return self


class VisualReview(StrictModel):
    views_sha256: str = Field(pattern="^[0-9a-f]{64}$", description="Digest of views.json")
    reviewer: str = Field(min_length=1)
    observations: tuple[Observation, ...]

    def audit(self, views: ViewSet, views_sha256: str) -> VerificationReport:
        if views_sha256 != self.views_sha256:
            return VerificationReport(
                results=(
                    self._result("input", CheckStatus.ERROR, "The review is for other images"),
                )
            )
        results = []
        for category in CATEGORIES:
            found = [o for o in self.observations if o.category == category]
            if not found:
                results.append(self._result(category, CheckStatus.SKIP, "Not reviewed"))
            for index, observation in enumerate(found):
                status, reason = self._judge(observation, views)
                name = category if len(found) == 1 else f"{category}.{index}"
                results.append(
                    self._result(name, status, f"{reason}: {observation.description}", observation)
                )
        return VerificationReport(results=tuple(results))

    @staticmethod
    def _judge(observation: Observation, views: ViewSet) -> tuple[CheckStatus, str]:
        others = {c.status for c in observation.corroboration}
        if observation.seen == "fault":
            if "FAIL" in others:
                return CheckStatus.FAIL, "Seen and confirmed by another check"
            return CheckStatus.WARN, "Seen, not confirmed by another check"
        if others & {"FAIL", "WARN"}:
            return CheckStatus.FAIL if "FAIL" in others else CheckStatus.WARN, (
                "Not seen, but reported by another check"
            )
        if absent := set(observation.views) - views.views.keys():
            return CheckStatus.SKIP, f"No image of: {', '.join(sorted(absent))}"
        if observation.seen == "occluded":
            return CheckStatus.SKIP, "Hidden from view"
        if observation.category in NEEDS_MODELS and views.models_missing:
            return CheckStatus.SKIP, f"Not drawn: {', '.join(views.models_missing)}"
        layers = NEEDS_LAYERS.get(observation.category, ())
        if hidden := [layer for layer in layers if layer not in views.layers_shown]:
            return CheckStatus.SKIP, f"Layers not shown: {', '.join(hidden)}"
        if not others:
            return CheckStatus.SKIP, "Nothing seen, and no other check"
        return CheckStatus.PASS, "Nothing seen, and another check agrees"

    def _result(self, name, status, message, observation=None) -> CheckResult:
        return CheckResult(
            check_id=f"visual.review.{name}",
            name="Visual board review",
            status=status,
            message=message,
            affected_objects=observation.affected_objects if observation else (),
            evidence=(
                f"views.json sha256:{self.views_sha256}",
                *((observation.model_dump_json(),) if observation else ()),
            ),
            source=self.reviewer,
        )

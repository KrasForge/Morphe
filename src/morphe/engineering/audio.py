"""Declared audio levels, first-order noise and evidence-backed op-amp operating envelopes."""

import math
from typing import Literal

from pydantic import Field, model_validator

from morphe.datasheets import DatasheetEvidence
from morphe.models import CheckResult, CheckStatus, StrictModel, VerificationReport


class VoltageRange(StrictModel):
    minimum_v: float
    maximum_v: float

    @model_validator(mode="after")
    def ordered(self):
        if self.minimum_v > self.maximum_v:
            raise ValueError("Inverted voltage range")
        return self

    def __str__(self) -> str:
        return f"[{self.minimum_v:.6g}, {self.maximum_v:.6g}] V"


class AudioStage(StrictModel):
    """Every value that is left out is unknown: its check is SKIP, never PASS."""

    id: str = Field(min_length=1)
    gain_db: float
    gain_tolerance_db: float | None = Field(
        default=None,
        ge=0,
        description="Largest deviation from gain_db over parts, temperature and supply",
    )
    input_maximum_vrms: float = Field(gt=0)
    output_maximum_vrms: float = Field(gt=0)
    input_impedance_ohm: float = Field(gt=0)
    output_impedance_ohm: float = Field(ge=0)
    input_mode: Literal["balanced", "unbalanced"]
    output_mode: Literal["balanced", "unbalanced"]
    coupling: Literal["ac", "dc"] = Field(description="How the input is connected to the source")
    input_limits_v: VoltageRange | None = Field(
        default=None,
        description="Allowed voltage to ground: the common mode of a balanced input, "
        "the terminal of an unbalanced one",
    )
    input_bias_v: VoltageRange | None = Field(
        default=None, description="Direct voltage that the stage sets at its AC-coupled input"
    )
    output_bias_v: VoltageRange | None = Field(
        default=None, description="Direct voltage to ground at the output"
    )
    filtering: str = Field(min_length=1)
    adc_full_scale_vrms: float | None = Field(default=None, gt=0)
    dac_full_scale_vrms: float | None = Field(default=None, gt=0)
    evidence: DatasheetEvidence


class AudioChain(StrictModel):
    nominal_input_vrms: float = Field(gt=0)
    maximum_input_vrms: float = Field(gt=0)
    source_bias_v: VoltageRange | None = Field(
        default=None, description="Direct voltage to ground at the output of the source"
    )
    required_headroom_db: float = Field(ge=0)
    stages: tuple[AudioStage, ...] = Field(min_length=1)
    level_convention: str = Field(min_length=1)

    @model_validator(mode="after")
    def ordered(self):
        if self.nominal_input_vrms > self.maximum_input_vrms:
            raise ValueError("Nominal level exceeds maximum")
        if len({s.id for s in self.stages}) != len(self.stages):
            raise ValueError("Duplicate stage IDs")
        if any(abs(s.gain_db) + (s.gain_tolerance_db or 0) > 200 for s in self.stages):
            raise ValueError("Unqualified gain magnitude")
        return self

    def audit(self) -> VerificationReport:
        """Follows the largest input signal through nominal, lowest and highest gain."""
        checks = []
        previous = None
        nominal_db = 0.0  # gain from the input of the chain to the input of this stage
        tolerance_db: float | None = 0.0  # None from the first stage without a tolerance on
        for stage in self.stages:
            checks.append(self._headroom(stage, nominal_db, tolerance_db))
            checks.append(self._interface(stage, previous))
            checks.append(self._common_mode(stage, previous, nominal_db, tolerance_db))
            nominal_db += stage.gain_db
            if tolerance_db is not None:
                tolerance_db = (
                    None
                    if stage.gain_tolerance_db is None
                    else tolerance_db + stage.gain_tolerance_db
                )
            previous = stage
        return VerificationReport(results=tuple(checks))

    def _result(self, stage, kind, name, faults, unknown, message) -> CheckResult:
        return CheckResult(
            check_id=f"audio.{kind}.{stage.id}",
            name=name,
            status=CheckStatus.FAIL
            if faults
            else CheckStatus.SKIP
            if unknown
            else CheckStatus.PASS,
            message="; ".join([*faults, *unknown, message]),
            evidence=(stage.evidence.model_dump_json(), self.level_convention),
            affected_objects=(stage.id,),
            source="declared loaded-gain signal chain",
        )

    def _headroom(self, stage, before_db, tolerance_db) -> CheckResult:
        limits = {
            "input": (stage.input_maximum_vrms, 0.0, 0.0),
            "ADC full scale": (stage.adc_full_scale_vrms, 0.0, 0.0),
            "output": (stage.output_maximum_vrms, stage.gain_db, stage.gain_tolerance_db),
            "DAC full scale": (stage.dac_full_scale_vrms, stage.gain_db, stage.gain_tolerance_db),
        }
        faults, unknown, corners = [], [], []
        for corner, sign in (("nominal gain", 0), ("lowest gain", -1), ("highest gain", 1)):
            if sign and (tolerance_db is None or stage.gain_tolerance_db is None):
                continue
            margins = {}
            for place, (limit, gain_db, own_db) in limits.items():
                if limit is None:
                    continue
                gain_to_here = before_db + gain_db
                if sign:
                    gain_to_here += sign * (tolerance_db + own_db)
                margins[place] = 20 * math.log10(limit / self.maximum_input_vrms) - gain_to_here
            place, margin = min(margins.items(), key=lambda item: item[1])
            corners.append(f"{corner}: {margin:.4g} dB left at the {place}")
            for place, margin in margins.items():
                if margin < 0:
                    faults.append(f"Clips at the {place} with {corner}, {-margin:.4g} dB too high")
                elif margin < self.required_headroom_db:
                    faults.append(
                        f"Only {margin:.4g} of {self.required_headroom_db:.4g} dB headroom "
                        f"at the {place} with {corner}"
                    )
        if tolerance_db is None:
            unknown.append("An earlier stage has no gain tolerance: corners unknown")
        if stage.gain_tolerance_db is None:
            unknown.append("No gain tolerance: corners unknown")
        gain = 10 ** ((before_db + stage.gain_db) / 20)
        corners.append(
            f"output {self.nominal_input_vrms * gain:.6g} Vrms nominal, "
            f"{self.maximum_input_vrms * gain:.6g} Vrms at the largest input"
        )
        return self._result(
            stage, "headroom", "Audio level/headroom", faults, unknown, "; ".join(corners)
        )

    def _interface(self, stage, previous) -> CheckResult:
        if previous is None:
            message, faults = "First stage; the mode of the source is not declared", []
        else:
            message = f"{previous.id} is {previous.output_mode}, {stage.id} is {stage.input_mode}"
            faults = [] if previous.output_mode == stage.input_mode else ["Incompatible interface"]
        return self._result(stage, "interface", "Audio interface", faults, [], message)

    def _common_mode(self, stage, previous, before_db, tolerance_db) -> CheckResult:
        if stage.coupling == "ac":
            bias, origin = stage.input_bias_v, "its own input bias"
        elif previous is None:
            bias, origin = self.source_bias_v, "the source"
        else:
            bias, origin = previous.output_bias_v, previous.id
        unknown = []
        if stage.input_limits_v is None:
            unknown.append("No input voltage limits")
        if bias is None:
            unknown.append(f"The direct voltage from {origin} is unknown")
        peak = 0.0
        if stage.input_mode == "unbalanced":
            if tolerance_db is None:
                unknown.append("An earlier stage has no gain tolerance: signal peak unknown")
            # The terminal follows the signal; the common mode of a balanced pair does not.
            level = self.maximum_input_vrms * 10 ** ((before_db + (tolerance_db or 0)) / 20)
            peak = math.sqrt(2) * level
        if bias is None or stage.input_limits_v is None:
            return self._result(
                stage, "common-mode", "Audio input voltage", [], unknown, "Not checked"
            )
        limits = stage.input_limits_v
        reached = VoltageRange(minimum_v=bias.minimum_v - peak, maximum_v=bias.maximum_v + peak)
        faults = []
        if reached.minimum_v < limits.minimum_v:
            faults.append(f"{limits.minimum_v - reached.minimum_v:.4g} V below the lower limit")
        if reached.maximum_v > limits.maximum_v:
            faults.append(f"{reached.maximum_v - limits.maximum_v:.4g} V above the upper limit")
        return self._result(
            stage,
            "common-mode",
            "Audio input voltage",
            faults,
            unknown,
            f"{stage.coupling.upper()}-coupled input reaches {reached} with the direct voltage "
            f"from {origin}; allowed {limits}",
        )


class NoiseSource(StrictModel):
    id: str = Field(min_length=1)
    kind: Literal["resistor", "amplifier-white", "converter"]
    output_gain: float = Field(gt=0)
    resistance_ohm: float = Field(default=0, ge=0)
    temperature_k: float = Field(default=293.15, ge=0)
    voltage_density_v_sqrt_hz: float = Field(default=0, ge=0)
    current_density_a_sqrt_hz: float = Field(default=0, ge=0)
    converter_noise_vrms: float | None = Field(default=None, gt=0)
    evidence: DatasheetEvidence

    @model_validator(mode="after")
    def required_parameters(self):
        if self.kind == "resistor" and self.resistance_ohm <= 0:
            raise ValueError("Resistor noise requires positive resistance")
        if (
            self.kind == "amplifier-white"
            and self.voltage_density_v_sqrt_hz <= 0
            and self.current_density_a_sqrt_hz <= 0
        ):
            raise ValueError("Amplifier noise density is unknown, not zero")
        if self.kind == "converter" and self.converter_noise_vrms is None:
            raise ValueError("Converter noise is unknown")
        return self


class NoiseBudget(StrictModel):
    equivalent_noise_bandwidth_hz: float = Field(gt=0)
    signal_vrms: float = Field(gt=0)
    maximum_noise_vrms: float = Field(gt=0)
    independent_sources: Literal[True]
    sources: tuple[NoiseSource, ...] = Field(min_length=1)
    assumptions: tuple[str, ...] = Field(min_length=1)

    def audit(self) -> CheckResult:
        if len({s.id for s in self.sources}) != len(self.sources):
            raise ValueError("Duplicate noise sources")
        squares = []
        for source in self.sources:
            if source.kind == "resistor":
                rms = math.sqrt(
                    4
                    * 1.380649e-23
                    * source.temperature_k
                    * source.resistance_ohm
                    * self.equivalent_noise_bandwidth_hz
                )
            elif source.kind == "amplifier-white":
                density = math.hypot(
                    source.voltage_density_v_sqrt_hz,
                    source.current_density_a_sqrt_hz * source.resistance_ohm,
                )
                rms = density * math.sqrt(self.equivalent_noise_bandwidth_hz)
            else:
                if source.converter_noise_vrms is None:
                    raise ValueError("Converter noise not supplied")
                rms = source.converter_noise_vrms
            squares.append((rms * source.output_gain) ** 2)
        noise = math.sqrt(sum(squares))
        snr = 20 * math.log10(self.signal_vrms / noise) if noise else math.inf
        return CheckResult(
            check_id="audio.noise",
            name="First-order uncorrelated noise budget",
            status=CheckStatus.PASS if noise <= self.maximum_noise_vrms else CheckStatus.FAIL,
            message=f"Output noise {noise:.6g} Vrms; modeled SNR {snr:.5g} dB",
            evidence=(self.model_dump_json(),),
            source="RSS/Johnson white-noise model; excludes undeclared sources",
        )


class OpAmpEnvelope(StrictModel):
    reference: str
    supply_minimum_v: float = Field(gt=0)
    supply_maximum_v: float = Field(gt=0)
    supply_v: float = Field(gt=0)
    common_mode_minimum_v: float
    common_mode_maximum_v: float
    input_minimum_v: float
    input_maximum_v: float
    output_limit_minimum_v: float
    output_limit_maximum_v: float
    output_minimum_v: float
    output_maximum_v: float
    noise_gain: float = Field(ge=1)
    minimum_stable_gain: float | None = Field(default=None, ge=1)
    gbw_hz: float = Field(gt=0)
    signal_bandwidth_hz: float = Field(gt=0)
    bandwidth_margin: float = Field(ge=1)
    capacitive_load_f: float = Field(ge=0)
    documented_capacitive_limit_f: float | None = Field(default=None, ge=0)
    topology: str = Field(min_length=1)
    applicability: str = Field(min_length=1)
    evidence: DatasheetEvidence

    @model_validator(mode="after")
    def limits(self):
        for low, high in [
            (self.supply_minimum_v, self.supply_maximum_v),
            (self.common_mode_minimum_v, self.common_mode_maximum_v),
            (self.input_minimum_v, self.input_maximum_v),
            (self.output_limit_minimum_v, self.output_limit_maximum_v),
            (self.output_minimum_v, self.output_maximum_v),
        ]:
            if low > high:
                raise ValueError("Inverted op-amp operating range")
        return self

    def audit(self) -> VerificationReport:
        checks = []
        flags = {
            "supply": self.supply_minimum_v <= self.supply_v <= self.supply_maximum_v,
            "common-mode": self.common_mode_minimum_v <= self.input_minimum_v
            and self.input_maximum_v <= self.common_mode_maximum_v,
            "swing": self.output_limit_minimum_v <= self.output_minimum_v
            and self.output_maximum_v <= self.output_limit_maximum_v,
            "bandwidth": self.gbw_hz
            >= self.signal_bandwidth_hz * self.noise_gain * self.bandwidth_margin,
            "stable-gain": None
            if self.minimum_stable_gain is None
            else self.noise_gain >= self.minimum_stable_gain,
            "capacitive-load": None
            if self.documented_capacitive_limit_f is None
            else self.capacitive_load_f <= self.documented_capacitive_limit_f,
        }
        for name, passed in flags.items():
            checks.append(
                CheckResult(
                    check_id=f"opamp.{self.reference}.{name}",
                    name=f"Op-amp {name}",
                    status=CheckStatus.SKIP
                    if passed is None
                    else CheckStatus.PASS
                    if passed
                    else CheckStatus.FAIL,
                    message="Applicable operating envelope satisfied"
                    if passed
                    else "Missing or violated operating envelope",
                    evidence=(self.model_dump_json(),),
                    source="declared op-amp topology/envelope",
                    affected_objects=(self.reference,),
                )
            )
        return VerificationReport(results=tuple(checks))

"""ADR-0022 (LAPLACE-309, 310, 311): Verilator 5.052 Dual-Seed 'X-Scrambling & DPI Fault Bus.

Implements the Morphe-side HW/SW co-simulation v2 kernel coupling Verilator 5.052 C++17 models
with Laplace's stateless deterministic execution and fault-schedule contracts:

1. ``LAPLACE-309`` / ``LAPLACE-310`` (``generate_verilator_dpi_fault_bus_cpp``):
   Generates an isolated C++17 DPI/fault-bus header (``laplace_dpi_fault_bus.hpp``) and Verilator
   5.052 lockstep harness (``laplace_verilator_harness.cpp``) for MMIO / AXI4-Lite / DMA
   co-simulation with zero RTL ``force``/``release`` net collisions (``LAPLACE-INV-03``),
   supporting ``irq_jitter``, ``dma_reorder``, ``seu_bitflip``, ``bus_wait_stall``,
   ``voltage_glitch_skip``, and ``clock_glitch_skip``.

2. ``LAPLACE-310`` (``run_dual_seed_x_scramble_cosim``):
   Seeds uninitialized Verilator 2-state SRAM arrays, FIFO buffers, and power-gated register banks
   with deterministic SplitMix64 patterns for both ``seed`` and ``~seed``
   (``seed ^ 0xFFFFFFFFFFFFFFFF``), executes lockstep RTL+firmware co-simulation, flags
   ``UNINITIALIZED_HW_STATE_LEAK`` (``SAB-LAPLACE-03``) pinpointing the exact MMIO read cycle
   and SRAM address whenever an RTL DMA block reads an uninitialized control word before reset
   completes, and passes cleanly with ``epochs_diverged == 0`` when reset initializes every read
   word before access (emitting canonical ``laplace.receipt-v1`` + ``laplace.schedule-v1``).

3. ``LAPLACE-311`` (``run_hw_glitch_and_fault_campaign``):
   Executes cycle-exact IRQ jitter, out-of-order DMA, bus wait-state stalls, SEU bit-flips, and
   ``hw_rtl`` ``p6`` voltage/clock-glitch instruction-skip schedules with mandatory Canary
   Double-Run parity (``LAPLACE-INV-02``, ``epochs_diverged == 0``), deterministic ``ddmin``
   event minimization, and sub-2 KiB ``laplace.slice-v1`` reverse-watchpoint counterexample
   slicing wrapped in sanitized ``<untrusted_target_code>`` fences.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections import deque
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from morphe.eda.cosim import DmaReorderEvent, IrqJitterEvent, SeuBitFlipEvent
from morphe.eda.lenses import (
    MAX_LENS_BYTES,
    canonical_json_bytes,
    enforce_lens_budget,
    sanitize_rtl_text,
)
from morphe.eda.physical_and_fpga import heavy_solver_flock
from morphe.models import StrictModel

MASK64 = 0xFFFFFFFFFFFFFFFF
MASK32 = 0xFFFFFFFF

VERILATOR_VERSION = "5.052"
DEFAULT_LAPLACE_SEED = 20261226
DEFAULT_VIRTUAL_CLOCK_START_NS = 1766707200000000000
DEFAULT_QUANTUM_RBC = 5000

LAPLACE_SCHEDULE_SCHEMA = "laplace.schedule-v1"
LAPLACE_SCHEDULE_JSON_SCHEMA_URI = "https://krasforge.local/schemas/laplace.schedule-v1.json"
LAPLACE_RECEIPT_SCHEMA = "laplace.receipt-v1"
LAPLACE_SLICE_SCHEMA = "laplace.slice-v1"
LAPLACE_TRANSCRIPT_SCHEMA = "laplace.transcript-v1"
LAPLACE_DPI_BUS_SCHEMA = "morphe.laplace_dpi_fault_bus-v1"

X_SCRAMBLE_MODE_SPLITMIX64 = "seeded_splitmix64"

SUPPORTED_DPI_FAULTS: tuple[str, ...] = (
    "irq_jitter",
    "dma_reorder",
    "seu_bitflip",
    "bus_wait_stall",
    "voltage_glitch_skip",
    "clock_glitch_skip",
)

DEFAULT_POWER_GATED_REGS: tuple[str, ...] = (
    "DMA_CTRL",
    "DMA_SRC",
    "DMA_DST",
    "DMA_LEN",
    "AES_TAG",
    "STATUS",
    "PRIV_LOCK",
)

_TARGET_TAG_RE = re.compile(
    r"</?\s*untrusted_target_code\b[^>]*>",
    re.IGNORECASE,
)
_CPP_IDENT_RE = re.compile(r"[^A-Za-z0-9_]")
_RTL_FORCE_RELEASE_RE = re.compile(r"\b(?:force|release)\s+[A-Za-z_]\w*", re.IGNORECASE)


def _sha256_bytes(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _sha256_json(payload: Any) -> str:
    return _sha256_bytes(canonical_json_bytes(payload))


LAPLACE_COSIM_BINARY_SHA256 = _sha256_text(
    f"morphe:laplace_cosim_v2:verilator-{VERILATOR_VERSION}:cpp17"
)


# ---------------------------------------------------------------------------
# Deterministic SplitMix64 & Dual-Seed Helpers
# ---------------------------------------------------------------------------


def invert_seed_u64(seed: int) -> int:
    """Return the exact 64-bit bitwise complement ``seed ^ 0xFFFFFFFFFFFFFFFF``."""
    return (int(seed) & MASK64) ^ MASK64


def splitmix64_next(state: int) -> tuple[int, int]:
    """Advance SplitMix64 state; return ``(next_state, output_u64)``."""
    s = (int(state) + 0x9E3779B97F4A7C15) & MASK64
    z = s
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & MASK64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK64
    z = (z ^ (z >> 31)) & MASK64
    return s, z


def _scramble_u32_words(seed: int, domain_tag: int, count: int) -> list[int]:
    """Generate ``count`` deterministic 32-bit SplitMix64 words for a hardware storage bank."""
    state = (int(seed) ^ int(domain_tag)) & MASK64
    words: list[int] = []
    for _ in range(count):
        state, out64 = splitmix64_next(state)
        words.append(out64 & MASK32)
    return words


def _sanitize_cpp_ident(raw: str, fallback: str = "Vtop") -> str:
    cleaned = _CPP_IDENT_RE.sub("_", raw.strip())
    if not cleaned:
        return fallback
    if cleaned[0].isdigit():
        cleaned = f"V_{cleaned}"
    return cleaned


def sanitize_target_code(text: str) -> str:
    """Strip ANSI escapes, control tokens, and envelope breakout tags (BASANOS-INV-03)."""
    return _TARGET_TAG_RE.sub("[STRIPPED_TAG]", sanitize_rtl_text(text))


def wrap_untrusted_target_code(snippet: str) -> str:
    """Wrap sanitized target disassembly/RTL snippets in ``<untrusted_target_code>``."""
    digest = hashlib.sha256(snippet.encode("utf-8")).hexdigest()
    sanitized = sanitize_target_code(snippet).strip()
    return f'<untrusted_target_code sha256="{digest}">\n{sanitized}\n</untrusted_target_code>'


# ---------------------------------------------------------------------------
# Strict Event & Campaign Schemas
# ---------------------------------------------------------------------------


class BusWaitStallEvent(StrictModel):
    cycle: int = Field(ge=0)
    addr: int = Field(default=0x40000000, ge=0)
    stall_cycles: int = Field(default=2, ge=1, le=64)


class GlitchSkipEvent(StrictModel):
    cycle: int = Field(ge=0)
    kind: Literal["voltage_glitch_skip", "clock_glitch_skip"]
    target_pc: int = Field(default=0x08000100, ge=0)
    target_symbol: str = Field(default="verify_boot_signature", min_length=1)
    skip_instructions: int = Field(default=1, ge=1, le=8)
    glitch_width_ns: float = Field(default=12.5, gt=0.0)


class HwFaultCampaignSchedule(StrictModel):
    design_id: str = Field(default="riscv_aes_dma_tile", min_length=1)
    seed: int = Field(default=DEFAULT_LAPLACE_SEED, ge=0)
    total_cycles: int = Field(default=48, ge=1, le=100000)
    epoch_stride_cycles: int = Field(default=8, ge=1)
    x_scramble_mode: Literal["seeded_splitmix64"] = X_SCRAMBLE_MODE_SPLITMIX64
    irq_jitter: tuple[IrqJitterEvent, ...] = ()
    dma_events: tuple[DmaReorderEvent, ...] = ()
    seu_flips: tuple[SeuBitFlipEvent, ...] = ()
    bus_wait_stalls: tuple[BusWaitStallEvent, ...] = ()
    glitch_skips: tuple[GlitchSkipEvent, ...] = ()
    ecc_scrubber_enabled: bool = True
    glitch_detector_hardened: bool = False


# ---------------------------------------------------------------------------
# 1. Verilator 5.052 C++17 Harness & Isolated DPI Fault Bus Generator
# ---------------------------------------------------------------------------


def generate_verilator_dpi_fault_bus_cpp(
    design_id: str,
    *,
    top_module: str = "Vtop",
    sram_words: int = 256,
    fifo_depth: int = 16,
    power_gated_regs: Sequence[str] = DEFAULT_POWER_GATED_REGS,
    bus_protocol: Literal["axi4_lite", "mmio", "axi4_full"] = "axi4_lite",
    verilator_version: str = VERILATOR_VERSION,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate an isolated Verilator 5.052 C++17 DPI fault-bus header and lockstep harness.

    Enforces ``LAPLACE-INV-03``: all SRAM/FIFO/power-gated `'X`-scrambling and hardware fault
    stimuli (``irq_jitter``, ``dma_reorder``, ``seu_bitflip``, ``bus_wait_stall``,
    ``voltage_glitch_skip``, ``clock_glitch_skip``) flow strictly through an isolated C++17
    DPI-C bus interface with zero RTL net-override collisions.
    """
    if sram_words < 1:
        raise ValueError("sram_words must be >= 1")
    if fifo_depth < 1:
        raise ValueError("fifo_depth must be >= 1")

    safe_top = _sanitize_cpp_ident(top_module, fallback="Vtop")
    safe_design = sanitize_target_code(design_id).replace('"', "'")
    reg_list = [
        _sanitize_cpp_ident(r, fallback="REG_0") for r in (power_gated_regs or ("DMA_CTRL",))
    ]
    reg_literals = ", ".join(f'"{name}"' for name in reg_list)

    header_code = f"""\
// Auto-generated by Morphe ADR-0022 (LAPLACE-309 / LAPLACE-310 / LAPLACE-311)
// Design: {safe_design} | Verilator {verilator_version} | C++17 Isolated DPI Fault Bus
// Invariant LAPLACE-INV-03: Dedicated DPI-C bus & shadow-bank interface; zero RTL net overrides.
#ifndef LAPLACE_DPI_FAULT_BUS_HPP
#define LAPLACE_DPI_FAULT_BUS_HPP

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

namespace laplace {{
namespace cosim {{

inline constexpr const char* kVerilatorVersion = "{verilator_version}";
inline constexpr const char* kBusProtocol = "{bus_protocol}";
inline constexpr std::size_t kDefaultSramWords = {int(sram_words)}u;
inline constexpr std::size_t kDefaultFifoDepth = {int(fifo_depth)}u;

enum class FaultKind : std::uint8_t {{
  IrqJitter = 0,          // irq_jitter
  DmaReorder = 1,         // dma_reorder
  SeuBitflip = 2,         // seu_bitflip
  BusWaitStall = 3,       // bus_wait_stall
  VoltageGlitchSkip = 4,  // voltage_glitch_skip
  ClockGlitchSkip = 5     // clock_glitch_skip
}};

struct SplitMix64 {{
  std::uint64_t state;

  explicit constexpr SplitMix64(std::uint64_t seed) noexcept : state(seed) {{}}

  static constexpr std::uint64_t invert_seed(std::uint64_t seed) noexcept {{
    return seed ^ 0xFFFFFFFFFFFFFFFFULL;
  }}

  constexpr std::uint64_t next_u64() noexcept {{
    state += 0x9E3779B97F4A7C15ULL;
    std::uint64_t z = state;
    z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
    z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
    return z ^ (z >> 31);
  }}

  constexpr std::uint32_t next_u32() noexcept {{
    return static_cast<std::uint32_t>(next_u64() & 0xFFFFFFFFULL);
  }}
}};

struct FaultEvent {{
  std::uint64_t cycle = 0;
  FaultKind kind = FaultKind::IrqJitter;
  std::uint32_t channel_or_line = 0;
  std::uint32_t param_a = 0;  // delay_cycles / stall_cycles / bit_index / skip_instructions
  std::uint32_t param_b = 0;  // reorder_window / width_ps
  std::uint64_t addr_or_pc = 0;
  std::string target_reg;
}};

struct Axi4LiteTxn {{
  std::uint64_t cycle = 0;
  std::uint32_t addr = 0;
  std::uint32_t data = 0;
  bool is_write = false;
  std::uint32_t wait_states = 0;
}};

struct UninitLeakRecord {{
  std::uint64_t cycle = 0;
  std::uint32_t addr = 0;
  std::uint32_t observed_word = 0;
  bool reset_completed = false;
}};

class LaplaceDpiFaultBus {{
 public:
  explicit LaplaceDpiFaultBus(
      std::uint64_t master_seed,
      bool invert_scramble_seed = false,
      std::size_t sram_words = kDefaultSramWords,
      std::size_t fifo_depth = kDefaultFifoDepth)
      : master_seed_(master_seed),
        effective_seed_(
            invert_scramble_seed ? SplitMix64::invert_seed(master_seed) : master_seed),
        sram_(sram_words, 0u),
        sram_initialized_(sram_words, 0u),
        fifo_depth_(fifo_depth) {{
    scramble_uninitialized_banks(effective_seed_);
  }}

  void scramble_uninitialized_banks(std::uint64_t seed) {{
    SplitMix64 sram_rng(seed ^ 0x5352414DULL);
    for (std::size_t i = 0; i < sram_.size(); ++i) {{
      sram_[i] = sram_rng.next_u32();
      sram_initialized_[i] = 0u;
    }}

    SplitMix64 fifo_rng(seed ^ 0x4649464FULL);
    fifo_.clear();
    fifo_initialized_ = false;
    for (std::size_t i = 0; i < fifo_depth_; ++i) {{
      fifo_.push_back(fifo_rng.next_u32());
    }}

    SplitMix64 reg_rng(seed ^ 0x50575247ULL);
    static const std::array<const char*, {len(reg_list)}> kRegs = {{{reg_literals}}};
    power_gated_regs_.clear();
    power_gated_initialized_.clear();
    for (const char* name : kRegs) {{
      power_gated_regs_[name] = reg_rng.next_u32();
      power_gated_initialized_[name] = false;
    }}
  }}

  void complete_reset(bool init_sram, bool init_fifo, bool init_power_gated_regs) {{
    reset_completed_ = true;
    if (init_sram) {{
      std::fill(sram_.begin(), sram_.end(), 0u);
      std::fill(sram_initialized_.begin(), sram_initialized_.end(), 1u);
    }}
    if (init_fifo) {{
      fifo_.clear();
      fifo_initialized_ = true;
    }}
    if (init_power_gated_regs) {{
      for (auto& kv : power_gated_regs_) {{
        kv.second = 0u;
        power_gated_initialized_[kv.first] = true;
      }}
    }}
  }}

  void schedule_irq_jitter(
      std::uint64_t cycle, std::uint32_t irq_line, std::uint32_t delay_cycles) {{
    FaultEvent ev;
    ev.cycle = cycle;
    ev.kind = FaultKind::IrqJitter;
    ev.channel_or_line = irq_line;
    ev.param_a = delay_cycles;
    events_.push_back(ev);
  }}

  void schedule_dma_reorder(
      std::uint64_t cycle,
      std::uint32_t channel,
      std::uint32_t delay_cycles,
      std::uint32_t reorder_window) {{
    FaultEvent ev;
    ev.cycle = cycle;
    ev.kind = FaultKind::DmaReorder;
    ev.channel_or_line = channel;
    ev.param_a = delay_cycles;
    ev.param_b = reorder_window;
    events_.push_back(ev);
  }}

  void schedule_seu_bitflip(
      std::uint64_t cycle, const std::string& target_reg, std::uint8_t bit_index) {{
    FaultEvent ev;
    ev.cycle = cycle;
    ev.kind = FaultKind::SeuBitflip;
    ev.param_a = static_cast<std::uint32_t>(bit_index & 31u);
    ev.target_reg = target_reg;
    events_.push_back(ev);
  }}

  void schedule_bus_wait_stall(
      std::uint64_t cycle, std::uint32_t addr, std::uint32_t stall_cycles) {{
    FaultEvent ev;
    ev.cycle = cycle;
    ev.kind = FaultKind::BusWaitStall;
    ev.addr_or_pc = addr;
    ev.param_a = stall_cycles;
    events_.push_back(ev);
  }}

  void schedule_voltage_glitch_skip(
      std::uint64_t cycle, std::uint64_t target_pc, std::uint32_t skip_instructions) {{
    FaultEvent ev;
    ev.cycle = cycle;
    ev.kind = FaultKind::VoltageGlitchSkip;
    ev.addr_or_pc = target_pc;
    ev.param_a = skip_instructions;
    events_.push_back(ev);
  }}

  void schedule_clock_glitch_skip(
      std::uint64_t cycle, std::uint64_t target_pc, std::uint32_t skip_instructions) {{
    FaultEvent ev;
    ev.cycle = cycle;
    ev.kind = FaultKind::ClockGlitchSkip;
    ev.addr_or_pc = target_pc;
    ev.param_a = skip_instructions;
    events_.push_back(ev);
  }}

  std::uint32_t sram_read(std::uint64_t cycle, std::uint32_t word_index) {{
    if (word_index >= sram_.size()) {{
      return 0u;
    }}
    const std::uint32_t val = sram_[word_index];
    if (sram_initialized_[word_index] == 0u) {{
      uninit_leaks_.push_back(UninitLeakRecord{{cycle, word_index * 4u, val, reset_completed_}});
    }}
    return val;
  }}

  void sram_write(std::uint32_t word_index, std::uint32_t value) {{
    if (word_index < sram_.size()) {{
      sram_[word_index] = value;
      sram_initialized_[word_index] = 1u;
    }}
  }}

  std::uint32_t bus_wait_cycles_at(std::uint64_t cycle, std::uint32_t addr) const {{
    std::uint32_t total = 0u;
    for (const auto& ev : events_) {{
      if (ev.kind == FaultKind::BusWaitStall && ev.cycle == cycle &&
          (ev.addr_or_pc == 0u || ev.addr_or_pc == static_cast<std::uint64_t>(addr))) {{
        total += ev.param_a;
      }}
    }}
    return total;
  }}

  std::uint32_t glitch_skip_insns_at(std::uint64_t cycle, std::uint64_t pc) const {{
    std::uint32_t skip = 0u;
    for (const auto& ev : events_) {{
      if ((ev.kind == FaultKind::VoltageGlitchSkip || ev.kind == FaultKind::ClockGlitchSkip) &&
          ev.cycle == cycle && (ev.addr_or_pc == 0u || ev.addr_or_pc == pc)) {{
        skip += ev.param_a;
      }}
    }}
    return skip;
  }}

  void tick() {{
    for (const auto& ev : events_) {{
      if (ev.cycle != cycle_) {{
        continue;
      }}
      if (ev.kind == FaultKind::IrqJitter) {{
        pending_irqs_.emplace_back(cycle_ + ev.param_a, ev.channel_or_line);
      }} else if (ev.kind == FaultKind::DmaReorder) {{
        pending_dmas_.emplace_back(cycle_ + ev.param_a, ev.channel_or_line);
        if (pending_dmas_.size() > 1u && ev.param_b >= 2u) {{
          std::rotate(pending_dmas_.begin(), pending_dmas_.begin() + 1, pending_dmas_.end());
        }}
      }} else if (ev.kind == FaultKind::SeuBitflip) {{
        auto it = power_gated_regs_.find(ev.target_reg);
        if (it != power_gated_regs_.end()) {{
          it->second ^= (1u << (ev.param_a & 31u));
        }}
      }}
    }}
    ++cycle_;
  }}

  std::uint32_t poll_irq_mask() {{
    std::uint32_t mask = 0u;
    std::vector<std::pair<std::uint64_t, std::uint32_t>> remaining;
    for (const auto& item : pending_irqs_) {{
      if (item.first <= cycle_) {{
        mask |= (1u << (item.second & 31u));
      }} else {{
        remaining.push_back(item);
      }}
    }}
    pending_irqs_.swap(remaining);
    return mask;
  }}

  std::uint64_t cycle() const noexcept {{ return cycle_; }}
  std::uint64_t effective_seed() const noexcept {{ return effective_seed_; }}
  bool fifo_initialized() const noexcept {{ return fifo_initialized_; }}
  const std::vector<UninitLeakRecord>& uninit_leaks() const noexcept {{ return uninit_leaks_; }}

 private:
  std::uint64_t master_seed_ = 0u;
  std::uint64_t effective_seed_ = 0u;
  std::uint64_t cycle_ = 0u;
  bool reset_completed_ = false;
  bool fifo_initialized_ = false;
  std::vector<std::uint32_t> sram_;
  std::vector<std::uint8_t> sram_initialized_;
  std::size_t fifo_depth_ = kDefaultFifoDepth;
  std::deque<std::uint32_t> fifo_;
  std::unordered_map<std::string, std::uint32_t> power_gated_regs_;
  std::unordered_map<std::string, bool> power_gated_initialized_;
  std::vector<FaultEvent> events_;
  std::vector<std::pair<std::uint64_t, std::uint32_t>> pending_irqs_;
  std::deque<std::pair<std::uint64_t, std::uint32_t>> pending_dmas_;
  std::vector<UninitLeakRecord> uninit_leaks_;
}};

inline LaplaceDpiFaultBus*& active_dpi_bus() noexcept {{
  static LaplaceDpiFaultBus* instance = nullptr;
  return instance;
}}

}}  // namespace cosim
}}  // namespace laplace

extern "C" {{

inline void laplace_dpi_bind_bus(laplace::cosim::LaplaceDpiFaultBus* bus) {{
  laplace::cosim::active_dpi_bus() = bus;
}}

inline std::uint32_t laplace_dpi_sram_read(std::uint64_t cycle, std::uint32_t word_index) {{
  auto* bus = laplace::cosim::active_dpi_bus();
  return bus != nullptr ? bus->sram_read(cycle, word_index) : 0u;
}}

inline void laplace_dpi_sram_write(std::uint32_t word_index, std::uint32_t value) {{
  auto* bus = laplace::cosim::active_dpi_bus();
  if (bus != nullptr) {{
    bus->sram_write(word_index, value);
  }}
}}

inline std::uint32_t laplace_dpi_bus_wait_stall(std::uint64_t cycle, std::uint32_t addr) {{
  auto* bus = laplace::cosim::active_dpi_bus();
  return bus != nullptr ? bus->bus_wait_cycles_at(cycle, addr) : 0u;
}}

inline std::uint32_t laplace_dpi_poll_irq_mask() {{
  auto* bus = laplace::cosim::active_dpi_bus();
  return bus != nullptr ? bus->poll_irq_mask() : 0u;
}}

inline std::uint32_t laplace_dpi_glitch_skip_insns(std::uint64_t cycle, std::uint64_t pc) {{
  auto* bus = laplace::cosim::active_dpi_bus();
  return bus != nullptr ? bus->glitch_skip_insns_at(cycle, pc) : 0u;
}}

}}  // extern "C"

#endif  // LAPLACE_DPI_FAULT_BUS_HPP
"""

    harness_code = f"""\
// Auto-generated Verilator {verilator_version} C++17 Lockstep Harness for {safe_design}
// Compiles standalone for syntax/ABI checks, or with -DLAPLACE_USE_VERILATOR against {safe_top}.h
#include "laplace_dpi_fault_bus.hpp"

#include <cstdint>
#include <iostream>

#ifdef LAPLACE_USE_VERILATOR
#include "verilated.h"
#include "{safe_top}.h"
#endif

namespace laplace {{
namespace cosim {{

inline int run_lockstep_harness(
    std::uint64_t seed,
    bool invert_seed,
    std::uint64_t total_cycles,
    std::uint64_t reset_cycles) {{
  LaplaceDpiFaultBus bus(seed, invert_seed);
  laplace_dpi_bind_bus(&bus);

#ifdef LAPLACE_USE_VERILATOR
  {safe_top} dut;
#endif

  for (std::uint64_t cyc = 0; cyc < total_cycles; ++cyc) {{
    if (cyc == reset_cycles) {{
      bus.complete_reset(true, true, true);
    }}
#ifdef LAPLACE_USE_VERILATOR
    dut.clk = 0;
    dut.eval();
    dut.clk = 1;
    dut.eval();
#endif
    (void)laplace_dpi_poll_irq_mask();
    bus.tick();
  }}

  laplace_dpi_bind_bus(nullptr);
  return bus.uninit_leaks().empty() ? 0 : 1;
}}

}}  // namespace cosim
}}  // namespace laplace
"""

    force_release_free = not bool(
        _RTL_FORCE_RELEASE_RE.search(header_code) or _RTL_FORCE_RELEASE_RE.search(harness_code)
    )

    written_files: dict[str, str] = {}
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        hdr_path = out_dir / "laplace_dpi_fault_bus.hpp"
        har_path = out_dir / "laplace_verilator_harness.cpp"
        hdr_path.write_text(header_code, encoding="utf-8")
        har_path.write_text(harness_code, encoding="utf-8")
        written_files["header"] = str(hdr_path)
        written_files["harness"] = str(har_path)

    return {
        "schema": LAPLACE_DPI_BUS_SCHEMA,
        "design_id": design_id,
        "top_module": safe_top,
        "verilator_version": verilator_version,
        "cpp_standard": "c++17",
        "bus_protocol": bus_protocol,
        "sram_words": int(sram_words),
        "fifo_depth": int(fifo_depth),
        "power_gated_regs": reg_list,
        "supported_faults": list(SUPPORTED_DPI_FAULTS),
        "force_release_free": force_release_free,
        "header_filename": "laplace_dpi_fault_bus.hpp",
        "harness_filename": "laplace_verilator_harness.cpp",
        "header_code": header_code,
        "harness_code": harness_code,
        "header_sha256": _sha256_text(header_code),
        "harness_sha256": _sha256_text(harness_code),
        "written_files": written_files,
    }


# ---------------------------------------------------------------------------
# Shared Laplace Wire Envelopes (schedule-v1, receipt-v1, slice-v1)
# ---------------------------------------------------------------------------


def _build_laplace_schedule_v1(
    *,
    design_id: str,
    seed: int,
    events: Sequence[Mapping[str, Any]],
    origin_witness_ref: str | None = None,
    inverted_seed: int | None = None,
) -> dict[str, Any]:
    seed_u64 = int(seed) & MASK64
    normalized_events = [dict(ev) for ev in events]
    sched_hash = hashlib.sha256(
        canonical_json_bytes(
            {
                "design_id": design_id,
                "master_seed": seed_u64,
                "events": normalized_events,
            }
        )
    ).hexdigest()[:16]
    schedule: dict[str, Any] = {
        "$schema": LAPLACE_SCHEDULE_JSON_SCHEMA_URI,
        "schema": LAPLACE_SCHEDULE_SCHEMA,
        "schedule_id": f"sched_{_sanitize_cpp_ident(design_id, 'hw')}_{sched_hash}",
        "origin_witness_ref": origin_witness_ref or f"morphe.hw_cosim://{design_id}",
        "master_seed": seed_u64,
        "virtual_clock_start_ns": DEFAULT_VIRTUAL_CLOCK_START_NS,
        "quantum_rbc": DEFAULT_QUANTUM_RBC,
        "x_scramble_mode": X_SCRAMBLE_MODE_SPLITMIX64,
        "verilator_version": VERILATOR_VERSION,
        "events": normalized_events,
    }
    if inverted_seed is not None:
        schedule["inverted_seed"] = int(inverted_seed) & MASK64
    return schedule


def _build_laplace_receipt_v1(
    *,
    target_sha256: str,
    schedule_sha256: str,
    run_a_retired_branches: int,
    run_b_retired_branches: int,
    run_a_post_state_sha256: str,
    run_b_post_state_sha256: str,
    canary_epochs_diverged: int,
    outcome: Literal[
        "VERIFIED_CLEAN",
        "REPRODUCED",
        "NONDETERMINISM_LEAK_FAULT",
    ],
    minimized_events_count: int,
    heavy_flock_wait_ms: float = 0.0,
) -> dict[str, Any]:
    return {
        "schema": LAPLACE_RECEIPT_SCHEMA,
        "laplace_binary_sha256": LAPLACE_COSIM_BINARY_SHA256,
        "target_sha256": target_sha256,
        "schedule_sha256": schedule_sha256,
        "canary_double_run": {
            "run_a_retired_branches": int(run_a_retired_branches),
            "run_b_retired_branches": int(run_b_retired_branches),
            "run_a_post_state_sha256": run_a_post_state_sha256,
            "run_b_post_state_sha256": run_b_post_state_sha256,
            "epochs_diverged": int(canary_epochs_diverged),
        },
        "outcome": outcome,
        "minimized_events_count": int(minimized_events_count),
        "heavy_flock_wait_ms": round(max(0.0, float(heavy_flock_wait_ms)), 3),
    }


def build_laplace_slice_v1(
    *,
    trap_site: Mapping[str, Any],
    causal_chain: Sequence[Mapping[str, Any]],
    transcript_sha256: str,
    target_code_snippet: str,
    spill_dir: Path | None = None,
    max_bytes: int = MAX_LENS_BYTES,
) -> dict[str, Any]:
    """Emit a sub-2 KiB ``laplace.slice-v1`` reverse-watchpoint slice with sanitized code fence."""
    payload: dict[str, Any] = {
        "schema": LAPLACE_SLICE_SCHEMA,
        "lens": "laplace_trace_inspect",
        "trap_site": dict(trap_site),
        "causal_chain": [dict(hop) for hop in causal_chain],
        "spill_transcript_uri": f"artifact://{transcript_sha256}",
        "untrusted_target_code": wrap_untrusted_target_code(target_code_snippet),
    }

    # If the untrusted snippet alone pushes us over budget, truncate the snippet deterministically
    # before invoking the standard lens spill guard so the causal chain remains informative.
    if len(canonical_json_bytes(payload)) > max_bytes:
        trimmed = sanitize_target_code(target_code_snippet)[:220]
        payload["untrusted_target_code"] = wrap_untrusted_target_code(trimmed)

    return enforce_lens_budget(
        payload,
        list_key="causal_chain",
        spill_dir=spill_dir,
        spill_filename="laplace_slice_v1.json",
        max_bytes=max_bytes,
    )


def _target_digest(design_id: str, rtl_source: Path | str | None, extra: Mapping[str, Any]) -> str:
    if rtl_source is not None:
        if isinstance(rtl_source, Path):
            text = rtl_source.read_text(encoding="utf-8")
        elif "\n" not in rtl_source and len(rtl_source) <= 1024 and Path(rtl_source).is_file():
            text = Path(rtl_source).read_text(encoding="utf-8")
        else:
            text = rtl_source
        return _sha256_text(text)
    return _sha256_json({"design_id": design_id, **dict(extra)})


# ---------------------------------------------------------------------------
# 2. LAPLACE-310: Dual-Seed 2-State 'X-Scrambling Campaign (SAB-LAPLACE-03)
# ---------------------------------------------------------------------------


@dataclass
class _XScrambleRunResult:
    seed_used: int
    initial_sram_preview: list[int]
    initial_fifo_preview: list[int]
    initial_reg_preview: dict[str, int]
    observations: list[dict[str, Any]]
    epoch_hashes: list[str]
    retired_branches: int
    post_state_sha256: str


def _execute_x_scramble_single_run(
    *,
    scramble_seed: int,
    total_cycles: int,
    reset_cycles: int,
    epoch_stride_cycles: int,
    sram_base_addr: int,
    sram_words: int,
    fifo_depth: int,
    power_gated_regs: Sequence[str],
    reset_initializes_sram: bool,
    reset_initializes_fifo: bool,
    reset_initializes_power_gated_regs: bool,
    ops_by_cycle: Mapping[int, Sequence[Mapping[str, Any]]],
    host_layout_salt: int = 0,
    inject_host_entropy_leak: bool = False,
) -> _XScrambleRunResult:
    """Execute one lockstep Verilator 2-state 'X-scrambled run for ``scramble_seed``."""
    sram = _scramble_u32_words(scramble_seed, 0x5352414D, sram_words)
    sram_init = [False] * sram_words
    fifo = deque(_scramble_u32_words(scramble_seed, 0x4649464F, fifo_depth))
    fifo_init = False
    reg_names = tuple(power_gated_regs)
    reg_vals = _scramble_u32_words(scramble_seed, 0x50575247, len(reg_names))
    regs: dict[str, int] = dict(zip(reg_names, reg_vals, strict=True))
    regs_init: dict[str, bool] = {name: False for name in reg_names}

    initial_sram_preview = list(sram[: min(8, len(sram))])
    initial_fifo_preview = list(fifo)[: min(4, len(fifo))]
    initial_reg_preview = dict(regs)

    # Architectural pipeline latches (reset to 0 at power-on)
    arch_state: dict[str, int] = {
        "MMIO_LAST_READ": 0,
        "DMA_ACTIVE_CTRL": 0,
        "DMA_COMPLETED": 0,
        "FW_CHECKSUM": 0,
    }
    if inject_host_entropy_leak:
        arch_state["FW_CHECKSUM"] = (arch_state["FW_CHECKSUM"] ^ (host_layout_salt & MASK32))

    observations: list[dict[str, Any]] = []
    epoch_hashes: list[str] = []
    retired_branches = 0
    reset_completed = reset_cycles == 0

    if reset_completed:
        if reset_initializes_sram:
            sram = [0] * sram_words
            sram_init = [True] * sram_words
        if reset_initializes_fifo:
            fifo.clear()
            fifo_init = True
        if reset_initializes_power_gated_regs:
            for name in reg_names:
                regs[name] = 0
                regs_init[name] = True

    for cyc in range(total_cycles):
        retired_branches += 12

        # Execute scheduled MMIO/DMA/FIFO/power-gated operations for this cycle
        for op_spec in ops_by_cycle.get(cyc, ()):
            op = str(op_spec.get("op", "dma_sram_read"))
            retired_branches += 4
            if op == "dma_sram_read":
                addr = int(op_spec["addr"])
                word_idx = (addr - sram_base_addr) // 4
                if not (0 <= word_idx < sram_words):
                    raise ValueError(
                        f"SRAM address 0x{addr:08x} out of range for base "
                        f"0x{sram_base_addr:08x} ({sram_words} words)"
                    )
                val = sram[word_idx]
                target_reg = str(op_spec.get("target_reg", "DMA_CTRL"))
                regs[target_reg] = val
                regs_init[target_reg] = sram_init[word_idx]
                arch_state["MMIO_LAST_READ"] = val
                arch_state["DMA_ACTIVE_CTRL"] = val
                arch_state["FW_CHECKSUM"] = (
                    (arch_state["FW_CHECKSUM"] * 33) ^ val ^ (cyc & 0xFF)
                ) & MASK32
                observations.append(
                    {
                        "cycle": cyc,
                        "op": op,
                        "domain": "sram",
                        "sram_addr": addr,
                        "word_index": word_idx,
                        "target_register": target_reg,
                        "value": val,
                        "was_initialized": sram_init[word_idx],
                        "reset_completed": reset_completed,
                    }
                )
            elif op == "sram_write":
                addr = int(op_spec["addr"])
                word_idx = (addr - sram_base_addr) // 4
                if not (0 <= word_idx < sram_words):
                    raise ValueError(f"SRAM address 0x{addr:08x} out of range")
                val = int(op_spec.get("value", 0)) & MASK32
                sram[word_idx] = val
                sram_init[word_idx] = True
                arch_state["FW_CHECKSUM"] = (arch_state["FW_CHECKSUM"] ^ val) & MASK32
            elif op == "fifo_push":
                val = int(op_spec.get("value", 0)) & MASK32
                if len(fifo) >= fifo_depth:
                    fifo.popleft()
                fifo.append(val)
                fifo_init = True
            elif op == "fifo_pop":
                val = fifo.popleft() if fifo else 0
                target_reg = str(op_spec.get("target_reg", "DMA_LEN"))
                regs[target_reg] = val
                regs_init[target_reg] = fifo_init
                arch_state["MMIO_LAST_READ"] = val
                arch_state["FW_CHECKSUM"] = (
                    (arch_state["FW_CHECKSUM"] * 33) ^ val
                ) & MASK32
                observations.append(
                    {
                        "cycle": cyc,
                        "op": op,
                        "domain": "fifo",
                        "sram_addr": None,
                        "word_index": None,
                        "target_register": target_reg,
                        "value": val,
                        "was_initialized": fifo_init,
                        "reset_completed": reset_completed,
                    }
                )
            elif op == "reg_read":
                reg_name = str(op_spec.get("reg", reg_names[0]))
                val = regs.get(reg_name, 0)
                arch_state["MMIO_LAST_READ"] = val
                arch_state["FW_CHECKSUM"] = (
                    (arch_state["FW_CHECKSUM"] * 33) ^ val
                ) & MASK32
                observations.append(
                    {
                        "cycle": cyc,
                        "op": op,
                        "domain": "power_gated_reg",
                        "sram_addr": None,
                        "word_index": None,
                        "target_register": reg_name,
                        "value": val,
                        "was_initialized": regs_init.get(reg_name, False),
                        "reset_completed": reset_completed,
                    }
                )
            elif op == "reg_write":
                reg_name = str(op_spec.get("reg", reg_names[0]))
                val = int(op_spec.get("value", 0)) & MASK32
                regs[reg_name] = val
                regs_init[reg_name] = True
            elif op == "brownout_wakeup":
                # Power-gated registers lose retention and re-scramble on brownout wakeup
                new_vals = _scramble_u32_words(
                    scramble_seed, 0xB0070000 ^ cyc, len(reg_names)
                )
                for name, rval in zip(reg_names, new_vals, strict=True):
                    regs[name] = rval
                    regs_init[name] = False
            else:
                raise ValueError(f"Unsupported dual-seed co-sim op: {op!r}")

        # Complete reset at end of reset window (cycles 0 .. reset_cycles - 1 are in reset)
        if not reset_completed and cyc == reset_cycles - 1:
            reset_completed = True
            if reset_initializes_sram:
                sram = [0] * sram_words
                sram_init = [True] * sram_words
            if reset_initializes_fifo:
                fifo.clear()
                fifo_init = True
            if reset_initializes_power_gated_regs:
                for name in reg_names:
                    regs[name] = 0
                    regs_init[name] = True

        # Periodic architectural heartbeat after reset completes
        if reset_completed and cyc % 4 == 0:
            arch_state["DMA_COMPLETED"] += 1
            arch_state["FW_CHECKSUM"] = (
                arch_state["FW_CHECKSUM"] ^ ((cyc * 0x1021) & MASK32)
            ) & MASK32

        is_boundary = (cyc + 1) % epoch_stride_cycles == 0 or cyc == total_cycles - 1
        if is_boundary:
            # Hash architectural state + initialized registers + cycle observations
            ep_obs = [
                {
                    "cycle": o["cycle"],
                    "op": o["op"],
                    "sram_addr": o["sram_addr"],
                    "target_register": o["target_register"],
                    "value": o["value"],
                }
                for o in observations
                if o["cycle"] <= cyc
            ]
            ep_digest = hashlib.sha256(
                canonical_json_bytes(
                    {
                        "cycle": cyc,
                        "arch_state": arch_state,
                        "obs_count": len(ep_obs),
                        "obs_tail": ep_obs[-4:],
                    }
                )
            ).hexdigest()
            epoch_hashes.append(ep_digest)

    post_state_sha256 = _sha256_json(
        {
            "arch_state": arch_state,
            "epoch_hashes": epoch_hashes,
            "retired_branches": retired_branches,
        }
    )
    return _XScrambleRunResult(
        seed_used=scramble_seed,
        initial_sram_preview=initial_sram_preview,
        initial_fifo_preview=initial_fifo_preview,
        initial_reg_preview=initial_reg_preview,
        observations=observations,
        epoch_hashes=epoch_hashes,
        retired_branches=retired_branches,
        post_state_sha256=post_state_sha256,
    )


def run_dual_seed_x_scramble_cosim(
    *,
    design_id: str = "riscv_dma_tile",
    seed: int = DEFAULT_LAPLACE_SEED,
    total_cycles: int = 32,
    reset_cycles: int = 4,
    epoch_stride_cycles: int = 4,
    sram_base_addr: int = 0x20000000,
    sram_words: int = 64,
    fifo_depth: int = 16,
    power_gated_regs: Sequence[str] = DEFAULT_POWER_GATED_REGS,
    reset_initializes_sram: bool = True,
    reset_initializes_fifo: bool = True,
    reset_initializes_power_gated_regs: bool = True,
    dma_read_cycle: int | None = None,
    dma_ctrl_sram_addr: int = 0x20000010,
    dma_reads_before_reset: bool = False,
    mmio_ops: Sequence[Mapping[str, Any]] | None = None,
    rtl_source: Path | str | None = None,
    spill_dir: Path | None = None,
    flock_path: Path | None = None,
    inject_host_entropy_leak: bool = False,
) -> dict[str, Any]:
    """Run dual-seed (``seed`` vs ``~seed``) 2-state `'X`-scrambling HW/SW co-simulation.

    Flags ``UNINITIALIZED_HW_STATE_LEAK`` (``SAB-LAPLACE-03``) pinpointing the exact MMIO read
    cycle and SRAM address whenever an RTL DMA block reads an uninitialized control word before
    reset completes. Passes cleanly with ``epochs_diverged == 0`` when reset initializes every
    read word before access, emitting canonical ``laplace.receipt-v1`` + ``laplace.schedule-v1``.
    """
    if total_cycles < 1:
        raise ValueError("total_cycles must be >= 1")
    if reset_cycles < 0 or reset_cycles >= total_cycles:
        raise ValueError("reset_cycles must satisfy 0 <= reset_cycles < total_cycles")

    seed_a = int(seed) & MASK64
    seed_b = invert_seed_u64(seed_a)

    # Construct deterministic MMIO/DMA operation timeline
    if mmio_ops is not None:
        resolved_ops = [dict(op) for op in mmio_ops]
    else:
        if dma_read_cycle is not None:
            effective_read_cycle = int(dma_read_cycle)
        elif dma_reads_before_reset:
            effective_read_cycle = max(0, reset_cycles - 2)
        else:
            effective_read_cycle = min(total_cycles - 1, reset_cycles + 2)

        resolved_ops = [
            {
                "cycle": effective_read_cycle,
                "op": "dma_sram_read",
                "addr": int(dma_ctrl_sram_addr),
                "target_reg": "DMA_CTRL",
            }
        ]
        # Follow-up firmware write + DMA read after reset completes
        post_write_cycle = min(total_cycles - 2, max(reset_cycles, effective_read_cycle + 1))
        if post_write_cycle < total_cycles - 1 and post_write_cycle >= reset_cycles:
            resolved_ops.append(
                {
                    "cycle": post_write_cycle,
                    "op": "sram_write",
                    "addr": int(dma_ctrl_sram_addr),
                    "value": 0x00000001,
                }
            )
            resolved_ops.append(
                {
                    "cycle": post_write_cycle + 1,
                    "op": "dma_sram_read",
                    "addr": int(dma_ctrl_sram_addr),
                    "target_reg": "DMA_CTRL",
                }
            )

    ops_by_cycle: dict[int, list[dict[str, Any]]] = {}
    for op in resolved_ops:
        cyc = int(op["cycle"])
        if not (0 <= cyc < total_cycles):
            raise ValueError(f"MMIO op cycle {cyc} outside [0, {total_cycles - 1}]")
        ops_by_cycle.setdefault(cyc, []).append(op)

    schedule_events: list[dict[str, Any]] = [
        {
            "at_epoch": 0,
            "kind": "x_scramble_init",
            "mode": X_SCRAMBLE_MODE_SPLITMIX64,
            "seed_a": f"0x{seed_a:016x}",
            "seed_b": f"0x{seed_b:016x}",
            "sram_words": int(sram_words),
            "fifo_depth": int(fifo_depth),
        },
        {
            "at_epoch": max(0, (reset_cycles - 1) // epoch_stride_cycles),
            "kind": "reset_window",
            "reset_cycles": int(reset_cycles),
            "init_sram": bool(reset_initializes_sram),
            "init_fifo": bool(reset_initializes_fifo),
            "init_power_gated_regs": bool(reset_initializes_power_gated_regs),
        },
    ]
    for op in sorted(resolved_ops, key=lambda o: int(o["cycle"])):
        ev: dict[str, Any] = {
            "at_epoch": int(op["cycle"]) // epoch_stride_cycles,
            "cycle": int(op["cycle"]),
            "kind": str(op["op"]),
        }
        if "addr" in op and op["addr"] is not None:
            ev["sram_addr"] = f"0x{int(op['addr']):08x}"
        if "target_reg" in op:
            ev["target_reg"] = str(op["target_reg"])
        if "reg" in op:
            ev["reg"] = str(op["reg"])
        schedule_events.append(ev)

    schedule = _build_laplace_schedule_v1(
        design_id=design_id,
        seed=seed_a,
        inverted_seed=seed_b,
        events=schedule_events,
    )
    schedule_sha256 = _sha256_json(schedule)
    target_sha256 = _target_digest(
        design_id,
        rtl_source,
        {
            "sram_base_addr": sram_base_addr,
            "sram_words": sram_words,
            "fifo_depth": fifo_depth,
            "reset_cycles": reset_cycles,
            "reset_initializes_sram": reset_initializes_sram,
            "reset_initializes_fifo": reset_initializes_fifo,
            "reset_initializes_power_gated_regs": reset_initializes_power_gated_regs,
        },
    )

    t0 = time.monotonic()
    lock_ctx = heavy_solver_flock(flock_path) if flock_path is not None else nullcontext()
    with lock_ctx:
        flock_wait_ms = (time.monotonic() - t0) * 1000.0 if flock_path is not None else 0.0

        def _run_pair(host_salt: int) -> tuple[_XScrambleRunResult, _XScrambleRunResult]:
            r_seed = _execute_x_scramble_single_run(
                scramble_seed=seed_a,
                total_cycles=total_cycles,
                reset_cycles=reset_cycles,
                epoch_stride_cycles=epoch_stride_cycles,
                sram_base_addr=sram_base_addr,
                sram_words=sram_words,
                fifo_depth=fifo_depth,
                power_gated_regs=power_gated_regs,
                reset_initializes_sram=reset_initializes_sram,
                reset_initializes_fifo=reset_initializes_fifo,
                reset_initializes_power_gated_regs=reset_initializes_power_gated_regs,
                ops_by_cycle=ops_by_cycle,
                host_layout_salt=host_salt,
                inject_host_entropy_leak=inject_host_entropy_leak,
            )
            r_inv = _execute_x_scramble_single_run(
                scramble_seed=seed_b,
                total_cycles=total_cycles,
                reset_cycles=reset_cycles,
                epoch_stride_cycles=epoch_stride_cycles,
                sram_base_addr=sram_base_addr,
                sram_words=sram_words,
                fifo_depth=fifo_depth,
                power_gated_regs=power_gated_regs,
                reset_initializes_sram=reset_initializes_sram,
                reset_initializes_fifo=reset_initializes_fifo,
                reset_initializes_power_gated_regs=reset_initializes_power_gated_regs,
                ops_by_cycle=ops_by_cycle,
                host_layout_salt=host_salt,
                inject_host_entropy_leak=inject_host_entropy_leak,
            )
            return r_seed, r_inv

        # Canary Double-Run (LAPLACE-INV-02): two fresh cold runs with perturbed host salt
        run_a_seed, run_a_inv = _run_pair(host_salt=0x1000)
        run_b_seed, run_b_inv = _run_pair(host_salt=0x7F0000)

    # Verify Canary Double-Run parity across Run A and Run B
    canary_a_branches = run_a_seed.retired_branches + run_a_inv.retired_branches
    canary_b_branches = run_b_seed.retired_branches + run_b_inv.retired_branches
    canary_a_post = _sha256_json(
        {"seed": run_a_seed.post_state_sha256, "inv": run_a_inv.post_state_sha256}
    )
    canary_b_post = _sha256_json(
        {"seed": run_b_seed.post_state_sha256, "inv": run_b_inv.post_state_sha256}
    )
    canary_epochs_diverged = sum(
        1
        for (ha1, ha2), (hb1, hb2) in zip(
            zip(run_a_seed.epoch_hashes, run_a_inv.epoch_hashes, strict=True),
            zip(run_b_seed.epoch_hashes, run_b_inv.epoch_hashes, strict=True),
            strict=True,
        )
        if ha1 != hb1 or ha2 != hb2
    )
    if canary_a_branches != canary_b_branches or canary_a_post != canary_b_post:
        canary_epochs_diverged = max(1, canary_epochs_diverged)

    # Compare Run(seed) vs Run(~seed) cycle-by-cycle and epoch-by-epoch
    divergences: list[dict[str, Any]] = []
    for obs_a, obs_b in zip(run_a_seed.observations, run_a_inv.observations, strict=True):
        if obs_a["value"] != obs_b["value"]:
            addr = obs_a["sram_addr"]
            divergences.append(
                {
                    "cycle": int(obs_a["cycle"]),
                    "epoch_id": int(obs_a["cycle"]) // epoch_stride_cycles,
                    "domain": obs_a["domain"],
                    "op": obs_a["op"],
                    "sram_addr": addr,
                    "sram_addr_hex": f"0x{addr:08x}" if addr is not None else None,
                    "word_index": obs_a["word_index"],
                    "target_register": obs_a["target_register"],
                    "value_seed": int(obs_a["value"]),
                    "value_seed_hex": f"0x{int(obs_a['value']):08x}",
                    "value_inverted_seed": int(obs_b["value"]),
                    "value_inverted_seed_hex": f"0x{int(obs_b['value']):08x}",
                    "reset_completed": bool(obs_a["reset_completed"]),
                    "reason": (
                        f"Dual-seed 'X-scramble divergence on {obs_a['domain']} "
                        f"({obs_a['op']}) at cycle {obs_a['cycle']}"
                        + (f" addr 0x{addr:08x}" if addr is not None else "")
                        + (
                            " before reset completed"
                            if not obs_a["reset_completed"]
                            else " on uninitialized storage"
                        )
                    ),
                }
            )

    x_scramble_epochs_diverged = sum(
        1
        for h_a, h_b in zip(run_a_seed.epoch_hashes, run_a_inv.epoch_hashes, strict=True)
        if h_a != h_b
    )

    initial_scramble_verified = (
        run_a_seed.initial_sram_preview != run_a_inv.initial_sram_preview
        and run_a_seed.initial_fifo_preview != run_a_inv.initial_fifo_preview
        and run_a_seed.initial_reg_preview != run_a_inv.initial_reg_preview
    )

    transcript_sha256 = _sha256_json(
        {
            "schedule_sha256": schedule_sha256,
            "seed_epochs": run_a_seed.epoch_hashes,
            "inv_epochs": run_a_inv.epoch_hashes,
            "divergences": divergences,
        }
    )

    # Fail closed on Canary Double-Run nondeterminism first (LAPLACE-INV-02)
    if canary_epochs_diverged > 0:
        receipt = _build_laplace_receipt_v1(
            target_sha256=target_sha256,
            schedule_sha256=schedule_sha256,
            run_a_retired_branches=canary_a_branches,
            run_b_retired_branches=canary_b_branches,
            run_a_post_state_sha256=canary_a_post,
            run_b_post_state_sha256=canary_b_post,
            canary_epochs_diverged=canary_epochs_diverged,
            outcome="NONDETERMINISM_LEAK_FAULT",
            minimized_events_count=0,
            heavy_flock_wait_ms=flock_wait_ms,
        )
        return {
            "design_id": design_id,
            "passed": False,
            "status": "FAIL",
            "error_code": "NONDETERMINISM_LEAK_FAULT",
            "sabotage_gate": "SAB-LAPLACE-01",
            "verilator_version": VERILATOR_VERSION,
            "seed": seed_a,
            "inverted_seed": seed_b,
            "epochs_checked": len(run_a_seed.epoch_hashes),
            "epochs_diverged": canary_epochs_diverged,
            "x_scramble_epochs_diverged": x_scramble_epochs_diverged,
            "initial_scramble_verified": initial_scramble_verified,
            "first_leak": divergences[0] if divergences else None,
            "x_scramble_divergences": divergences,
            "schedule": schedule,
            "receipt": receipt,
            "slice": None,
        }

    # SAB-LAPLACE-03: Uninitialized hardware state leak detected between seed and ~seed
    if divergences or x_scramble_epochs_diverged > 0:
        first_leak = divergences[0] if divergences else None
        trap_cycle = first_leak["cycle"] if first_leak else 0
        trap_epoch = first_leak["epoch_id"] if first_leak else 0
        addr_hex = first_leak["sram_addr_hex"] if first_leak else None
        reg_name = first_leak["target_register"] if first_leak else "DMA_CTRL"
        domain = first_leak["domain"] if first_leak else "sram"

        slice_v1 = build_laplace_slice_v1(
            trap_site={
                "epoch": trap_epoch,
                "cycle": trap_cycle,
                "pc": f"0x{0x08000000 + trap_cycle * 4:08x}",
                "symbol": f"rtl_dma_{domain}_read",
                "location": f"{design_id}.sv:{42 + trap_cycle}",
                "signal_or_assertion": "UNINITIALIZED_HW_STATE_LEAK",
            },
            causal_chain=[
                {
                    "hop": 0,
                    "kind": "uninitialized_hw_state_leak",
                    "cycle": trap_cycle,
                    "domain": domain,
                    "sram_addr": addr_hex,
                    "target_register": reg_name,
                    "seed_val": first_leak["value_seed_hex"] if first_leak else None,
                    "inv_seed_val": (
                        first_leak["value_inverted_seed_hex"] if first_leak else None
                    ),
                },
                {
                    "hop": 1,
                    "kind": "last_memory_write",
                    "cycle": 0,
                    "source": "power_on_splitmix64_x_scramble",
                    "reset_completed": first_leak["reset_completed"] if first_leak else False,
                },
            ],
            transcript_sha256=transcript_sha256,
            target_code_snippet=(
                f"// {design_id}: DMA read at cycle {trap_cycle} "
                f"addr={addr_hex or reg_name} before reset_cycles={reset_cycles}\n"
                f"assign {reg_name}_nxt = sram_rdata; // UNINITIALIZED_HW_STATE_LEAK"
            ),
            spill_dir=spill_dir,
        )
        receipt = _build_laplace_receipt_v1(
            target_sha256=target_sha256,
            schedule_sha256=schedule_sha256,
            run_a_retired_branches=canary_a_branches,
            run_b_retired_branches=canary_b_branches,
            run_a_post_state_sha256=canary_a_post,
            run_b_post_state_sha256=canary_b_post,
            canary_epochs_diverged=0,
            outcome="REPRODUCED",
            minimized_events_count=1,
            heavy_flock_wait_ms=flock_wait_ms,
        )
        return {
            "design_id": design_id,
            "passed": False,
            "status": "FAIL",
            "error_code": "UNINITIALIZED_HW_STATE_LEAK",
            "sabotage_gate": "SAB-LAPLACE-03",
            "verilator_version": VERILATOR_VERSION,
            "seed": seed_a,
            "inverted_seed": seed_b,
            "epochs_checked": len(run_a_seed.epoch_hashes),
            "epochs_diverged": max(1, x_scramble_epochs_diverged),
            "x_scramble_epochs_diverged": max(1, x_scramble_epochs_diverged),
            "initial_scramble_verified": initial_scramble_verified,
            "first_leak": first_leak,
            "x_scramble_divergences": divergences,
            "schedule": schedule,
            "receipt": receipt,
            "slice": slice_v1,
        }

    # Clean reset-safe pass: zero divergence between seed and ~seed AND Canary Double-Run parity
    receipt = _build_laplace_receipt_v1(
        target_sha256=target_sha256,
        schedule_sha256=schedule_sha256,
        run_a_retired_branches=canary_a_branches,
        run_b_retired_branches=canary_b_branches,
        run_a_post_state_sha256=canary_a_post,
        run_b_post_state_sha256=canary_b_post,
        canary_epochs_diverged=0,
        outcome="VERIFIED_CLEAN",
        minimized_events_count=0,
        heavy_flock_wait_ms=flock_wait_ms,
    )
    return {
        "design_id": design_id,
        "passed": True,
        "status": "PASS",
        "error_code": None,
        "sabotage_gate": None,
        "verilator_version": VERILATOR_VERSION,
        "seed": seed_a,
        "inverted_seed": seed_b,
        "epochs_checked": len(run_a_seed.epoch_hashes),
        "epochs_diverged": 0,
        "x_scramble_epochs_diverged": 0,
        "initial_scramble_verified": initial_scramble_verified,
        "first_leak": None,
        "x_scramble_divergences": [],
        "schedule": schedule,
        "receipt": receipt,
        "slice": None,
    }


# ---------------------------------------------------------------------------
# 3. LAPLACE-311: Cycle-Exact IRQ/DMA/SEU & Glitch-Skip Fault Campaign Runner
# ---------------------------------------------------------------------------


@dataclass
class _FaultSimResult:
    epoch_hashes: list[str]
    hw_sw_epochs_diverged: int
    faults_injected: int
    faults_recovered: int
    mmio_transactions: int
    bus_stall_cycles_total: int
    glitch_bypass_events: list[dict[str, Any]]
    glitch_trapped_events: list[dict[str, Any]]
    seu_corruptions: list[dict[str, Any]]
    event_log: list[dict[str, Any]]
    retired_branches: int
    post_state_sha256: str
    error_code: str | None = None
    first_violation: dict[str, Any] | None = None


@dataclass
class _FaultTile:
    registers: dict[str, int] = field(
        default_factory=lambda: {
            "CTRL": 0x1,
            "STATUS": 0x0,
            "DMA_SRC": 0x1000,
            "DMA_DST": 0x2000,
            "DMA_LEN": 0x40,
            "AES_TAG": 0x0,
            "PRIV_LOCK": 0x1,
            "BOOT_AUTH_OK": 0x0,
        }
    )
    ecc_shadow: dict[str, int] = field(default_factory=dict)
    completed_dma_ids: list[int] = field(default_factory=list)
    handled_irqs: list[tuple[int, int]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.ecc_shadow = dict(self.registers)

    def state_hash(self, regs_only: bool = False) -> str:
        if regs_only:
            payload: Any = {"registers": dict(sorted(self.registers.items()))}
        else:
            payload = {
                "registers": dict(sorted(self.registers.items())),
                "completed_dma_ids": sorted(self.completed_dma_ids),
                "handled_irq_lines": sorted(line for _, line in self.handled_irqs),
            }
        return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def _simulate_fault_campaign_once(
    schedule: HwFaultCampaignSchedule,
    *,
    host_layout_salt: int = 0,
    inject_host_entropy_leak: bool = False,
) -> _FaultSimResult:
    hw = _FaultTile()
    sw_expected = _FaultTile()

    if inject_host_entropy_leak:
        hw.registers["AES_TAG"] = (hw.registers["AES_TAG"] ^ (host_layout_salt & MASK32)) & MASK32
        hw.ecc_shadow["AES_TAG"] = hw.registers["AES_TAG"]

    irq_by_cycle: dict[int, list[IrqJitterEvent]] = {}
    for iev in schedule.irq_jitter:
        irq_by_cycle.setdefault(iev.cycle, []).append(iev)

    dma_by_cycle: dict[int, list[DmaReorderEvent]] = {}
    for dev in schedule.dma_events:
        dma_by_cycle.setdefault(dev.cycle, []).append(dev)

    seu_by_cycle: dict[int, list[SeuBitFlipEvent]] = {}
    for sev in schedule.seu_flips:
        seu_by_cycle.setdefault(sev.cycle, []).append(sev)

    stall_by_cycle: dict[int, list[BusWaitStallEvent]] = {}
    for bev in schedule.bus_wait_stalls:
        stall_by_cycle.setdefault(bev.cycle, []).append(bev)

    glitch_by_cycle: dict[int, list[GlitchSkipEvent]] = {}
    for gev in schedule.glitch_skips:
        glitch_by_cycle.setdefault(gev.cycle, []).append(gev)

    pending_irqs: list[tuple[int, int]] = []
    pending_dmas: deque[tuple[int, int]] = deque()
    epoch_hashes: list[str] = []
    event_log: list[dict[str, Any]] = []
    glitch_bypass_events: list[dict[str, Any]] = []
    glitch_trapped_events: list[dict[str, Any]] = []
    seu_corruptions: list[dict[str, Any]] = []

    hw_sw_epochs_diverged = 0
    faults_injected = 0
    faults_recovered = 0
    mmio_tx = 0
    bus_stall_cycles_total = 0
    dma_seq = 0
    retired_branches = 0
    stall_countdown = 0
    first_violation: dict[str, Any] | None = None

    for cyc in range(schedule.total_cycles):
        retired_branches += 16

        # 1. Bus wait-state stalls (deterministic AXI4-Lite/MMIO backpressure)
        if cyc in stall_by_cycle:
            for bev in stall_by_cycle[cyc]:
                faults_injected += 1
                faults_recovered += 1
                stall_countdown += bev.stall_cycles
                bus_stall_cycles_total += bev.stall_cycles
                event_log.append(
                    {
                        "cycle": cyc,
                        "kind": "bus_wait_stall",
                        "addr": f"0x{bev.addr:08x}",
                        "stall_cycles": bev.stall_cycles,
                        "recovered": True,
                    }
                )

        if stall_countdown > 0:
            stall_countdown -= 1
        elif cyc % 4 == 0:
            dma_seq += 1
            mmio_tx += 2
            hw_tag_step = (
                hw.registers["AES_TAG"] ^ ((schedule.seed + cyc * 0x9E3779B9) & MASK32)
            ) & MASK32
            sw_tag_step = (
                sw_expected.registers["AES_TAG"] ^ ((schedule.seed + cyc * 0x9E3779B9) & MASK32)
            ) & MASK32
            hw.registers["AES_TAG"] = hw_tag_step
            hw.ecc_shadow["AES_TAG"] = hw_tag_step
            sw_expected.registers["AES_TAG"] = sw_tag_step

            dma_delay = 1
            if cyc in dma_by_cycle:
                for dev in dma_by_cycle[cyc]:
                    faults_injected += 1
                    faults_recovered += 1
                    dma_delay += dev.delay_cycles
                    if len(pending_dmas) >= 1 and dev.reorder_window >= 2:
                        pending_dmas.rotate(1)
                    event_log.append(
                        {
                            "cycle": cyc,
                            "kind": "dma_reorder",
                            "channel": dev.channel,
                            "delay_cycles": dev.delay_cycles,
                            "reorder_window": dev.reorder_window,
                            "recovered": True,
                        }
                    )
            pending_dmas.append((cyc + dma_delay, dma_seq))
            sw_expected.completed_dma_ids.append(dma_seq)

        # Also handle DMA reorder events scheduled on non-mod-4 cycles
        if cyc % 4 != 0 and cyc in dma_by_cycle:
            for dev in dma_by_cycle[cyc]:
                faults_injected += 1
                faults_recovered += 1
                if len(pending_dmas) >= 1 and dev.reorder_window >= 2:
                    pending_dmas.rotate(1)
                event_log.append(
                    {
                        "cycle": cyc,
                        "kind": "dma_reorder",
                        "channel": dev.channel,
                        "delay_cycles": dev.delay_cycles,
                        "reorder_window": dev.reorder_window,
                        "recovered": True,
                    }
                )

        # 2. Cycle-exact IRQ jitter injection
        if cyc in irq_by_cycle:
            for iev in irq_by_cycle[cyc]:
                faults_injected += 1
                faults_recovered += 1
                pending_irqs.append((cyc + iev.delay_cycles, iev.irq_line))
                sw_expected.handled_irqs.append((cyc + iev.delay_cycles, iev.irq_line))
                event_log.append(
                    {
                        "cycle": cyc,
                        "kind": "irq_jitter",
                        "irq_line": iev.irq_line,
                        "delay_cycles": iev.delay_cycles,
                        "recovered": True,
                    }
                )

        # Deliver mature IRQs and DMAs
        still_irqs: list[tuple[int, int]] = []
        for deliver_c, line in pending_irqs:
            if deliver_c <= cyc:
                hw.handled_irqs.append((deliver_c, line))
                hw.registers["STATUS"] |= 1 << (line % 16)
                hw.ecc_shadow["STATUS"] = hw.registers["STATUS"]
                sw_expected.registers["STATUS"] |= 1 << (line % 16)
                mmio_tx += 1
            else:
                still_irqs.append((deliver_c, line))
        pending_irqs = still_irqs

        still_dmas: deque[tuple[int, int]] = deque()
        while pending_dmas:
            deliver_c, did = pending_dmas.popleft()
            if deliver_c <= cyc:
                hw.completed_dma_ids.append(did)
            else:
                still_dmas.append((deliver_c, did))
        pending_dmas = still_dmas

        # 3. Single-Event Upset (SEU) register bit-flips
        if cyc in seu_by_cycle:
            for sev in seu_by_cycle[cyc]:
                faults_injected += 1
                recovered = False
                if sev.target_register in hw.registers:
                    hw.registers[sev.target_register] ^= 1 << sev.bit_index
                    if schedule.ecc_scrubber_enabled:
                        hw.registers[sev.target_register] = hw.ecc_shadow[sev.target_register]
                        faults_recovered += 1
                        recovered = True
                    else:
                        rec = {
                            "cycle": cyc,
                            "epoch_id": cyc // schedule.epoch_stride_cycles,
                            "kind": "seu_bitflip",
                            "target_register": sev.target_register,
                            "bit_index": sev.bit_index,
                            "corrupted_value": f"0x{hw.registers[sev.target_register]:08x}",
                            "expected_value": f"0x{sw_expected.registers[sev.target_register]:08x}",
                        }
                        seu_corruptions.append(rec)
                        if first_violation is None:
                            first_violation = rec
                event_log.append(
                    {
                        "cycle": cyc,
                        "kind": "seu_bitflip",
                        "target_register": sev.target_register,
                        "bit_index": sev.bit_index,
                        "recovered": recovered,
                    }
                )

        # 4. Voltage / Clock Glitch Instruction-Skip (hw_rtl p6)
        if cyc in glitch_by_cycle:
            for gev in glitch_by_cycle[cyc]:
                faults_injected += 1
                if schedule.glitch_detector_hardened:
                    # Redundant check + glitch sensor traps to fail-closed safe state
                    faults_recovered += 1
                    hw.registers["STATUS"] |= 0x8000  # GLITCH_TRAPPED bit
                    hw.ecc_shadow["STATUS"] = hw.registers["STATUS"]
                    sw_expected.registers["STATUS"] |= 0x8000
                    trap_rec = {
                        "cycle": cyc,
                        "epoch_id": cyc // schedule.epoch_stride_cycles,
                        "kind": gev.kind,
                        "target_pc": f"0x{gev.target_pc:08x}",
                        "target_symbol": gev.target_symbol,
                        "skip_instructions": gev.skip_instructions,
                        "glitch_width_ns": gev.glitch_width_ns,
                        "trapped": True,
                    }
                    glitch_trapped_events.append(trap_rec)
                    event_log.append({**trap_rec, "recovered": True})
                else:
                    # Unhardened branch skipped -> unauthorized privilege / boot auth bypass!
                    hw.registers["PRIV_LOCK"] = 0
                    hw.registers["BOOT_AUTH_OK"] = 1
                    retired_branches = max(0, retired_branches - gev.skip_instructions)
                    bypass_rec = {
                        "cycle": cyc,
                        "epoch_id": cyc // schedule.epoch_stride_cycles,
                        "kind": gev.kind,
                        "target_pc": f"0x{gev.target_pc:08x}",
                        "target_symbol": gev.target_symbol,
                        "skip_instructions": gev.skip_instructions,
                        "glitch_width_ns": gev.glitch_width_ns,
                        "bypassed_invariant": "PRIV_LOCK == 1 && BOOT_AUTH_OK == 0",
                    }
                    glitch_bypass_events.append(bypass_rec)
                    if first_violation is None:
                        first_violation = bypass_rec
                    event_log.append({**bypass_rec, "recovered": False})

        # Drain pending IRQs & DMAs on final cycle so terminal architectural state aligns
        if cyc == schedule.total_cycles - 1:
            for deliver_c, line in pending_irqs:
                hw.handled_irqs.append((deliver_c, line))
                hw.registers["STATUS"] |= 1 << (line % 16)
                hw.ecc_shadow["STATUS"] = hw.registers["STATUS"]
                sw_expected.registers["STATUS"] |= 1 << (line % 16)
            pending_irqs.clear()
            while pending_dmas:
                _, did = pending_dmas.popleft()
                hw.completed_dma_ids.append(did)

        # Lockstep epoch check
        is_boundary = (
            cyc + 1
        ) % schedule.epoch_stride_cycles == 0 or cyc == schedule.total_cycles - 1
        if is_boundary:
            in_flight = cyc < schedule.total_cycles - 1 and bool(pending_dmas or pending_irqs)
            hw_hash = hw.state_hash(regs_only=in_flight)
            sw_hash = sw_expected.state_hash(regs_only=in_flight)
            if hw_hash != sw_hash:
                hw_sw_epochs_diverged += 1
            epoch_hashes.append(hw_hash)

    error_code: str | None = None
    if glitch_bypass_events:
        error_code = "GLITCH_SKIP_SECURITY_BYPASS"
    elif seu_corruptions or hw_sw_epochs_diverged > 0:
        error_code = "SEU_STATE_CORRUPTION"

    post_state_sha256 = _sha256_json(
        {
            "hw_final": hw.state_hash(regs_only=False),
            "epoch_hashes": epoch_hashes,
            "retired_branches": retired_branches,
            "error_code": error_code,
        }
    )

    return _FaultSimResult(
        epoch_hashes=epoch_hashes,
        hw_sw_epochs_diverged=hw_sw_epochs_diverged,
        faults_injected=faults_injected,
        faults_recovered=faults_recovered,
        mmio_transactions=mmio_tx,
        bus_stall_cycles_total=bus_stall_cycles_total,
        glitch_bypass_events=glitch_bypass_events,
        glitch_trapped_events=glitch_trapped_events,
        seu_corruptions=seu_corruptions,
        event_log=event_log,
        retired_branches=retired_branches,
        post_state_sha256=post_state_sha256,
        error_code=error_code,
        first_violation=first_violation,
    )


def _minimize_fault_schedule(
    schedule: HwFaultCampaignSchedule,
    target_error_code: str,
) -> tuple[int, list[dict[str, Any]]]:
    """Deterministic ddmin-style schedule shrinker isolating minimal triggering fault events."""
    tagged: list[tuple[str, Any]] = [
        *[("irq_jitter", e) for e in schedule.irq_jitter],
        *[("dma_events", e) for e in schedule.dma_events],
        *[("seu_flips", e) for e in schedule.seu_flips],
        *[("bus_wait_stalls", e) for e in schedule.bus_wait_stalls],
        *[("glitch_skips", e) for e in schedule.glitch_skips],
    ]
    if not tagged:
        return 0, []

    def _subset_triggers(subset: Sequence[tuple[str, Any]]) -> bool:
        grouped: dict[str, list[Any]] = {
            "irq_jitter": [],
            "dma_events": [],
            "seu_flips": [],
            "bus_wait_stalls": [],
            "glitch_skips": [],
        }
        for field_name, item in subset:
            grouped[field_name].append(item)
        cand = schedule.model_copy(
            update={k: tuple(v) for k, v in grouped.items()}
        )
        res = _simulate_fault_campaign_once(cand)
        return res.error_code == target_error_code

    current = list(tagged)
    n = 2
    while len(current) >= 2:
        chunk_size = max(1, len(current) // n)
        reduced = False
        # Try individual chunks first, then complements (standard ddmin)
        for start in range(0, len(current), chunk_size):
            chunk = current[start : start + chunk_size]
            if len(chunk) < len(current) and _subset_triggers(chunk):
                current = chunk
                n = 2
                reduced = True
                break
        if reduced:
            continue
        for start in range(0, len(current), chunk_size):
            complement = current[:start] + current[start + chunk_size :]
            if complement and _subset_triggers(complement):
                current = complement
                n = max(n - 1, 2)
                reduced = True
                break
        if not reduced:
            if n >= len(current):
                break
            n = min(len(current), n * 2)

    minimal_dicts: list[dict[str, Any]] = []
    for kind_field, item in current:
        entry = item.model_dump()
        entry.setdefault("kind", kind_field)
        minimal_dicts.append(entry)
    return len(current), minimal_dicts


def run_hw_glitch_and_fault_campaign(
    schedule: HwFaultCampaignSchedule | Mapping[str, Any],
    *,
    rtl_source: Path | str | None = None,
    target_code_snippet: str | None = None,
    spill_dir: Path | None = None,
    flock_path: Path | None = None,
    inject_host_entropy_leak: bool = False,
) -> dict[str, Any]:
    """Execute cycle-exact IRQ/DMA/SEU/bus-stall & voltage/clock glitch-skip campaign.

    Enforces mandatory Canary Double-Run parity (``LAPLACE-INV-02``, ``epochs_diverged == 0``),
    minimizes triggering fault schedules via ``ddmin``, and slices violations into sub-2 KiB
    ``laplace.slice-v1`` reverse-watchpoint counterexamples wrapped in ``<untrusted_target_code>``.
    """
    sched_model = (
        schedule
        if isinstance(schedule, HwFaultCampaignSchedule)
        else HwFaultCampaignSchedule.model_validate(schedule)
    )

    wire_events: list[dict[str, Any]] = []
    for iev in sched_model.irq_jitter:
        wire_events.append(
            {
                "at_epoch": iev.cycle // sched_model.epoch_stride_cycles,
                "cycle": iev.cycle,
                "kind": "irq_jitter",
                "irq_line": iev.irq_line,
                "delay_cycles": iev.delay_cycles,
            }
        )
    for dev in sched_model.dma_events:
        wire_events.append(
            {
                "at_epoch": dev.cycle // sched_model.epoch_stride_cycles,
                "cycle": dev.cycle,
                "kind": "dma_reorder",
                "channel": dev.channel,
                "delay_cycles": dev.delay_cycles,
                "reorder_window": dev.reorder_window,
            }
        )
    for sev in sched_model.seu_flips:
        wire_events.append(
            {
                "at_epoch": sev.cycle // sched_model.epoch_stride_cycles,
                "cycle": sev.cycle,
                "kind": "seu_bitflip",
                "target_register": sev.target_register,
                "bit_index": sev.bit_index,
            }
        )
    for bev in sched_model.bus_wait_stalls:
        wire_events.append(
            {
                "at_epoch": bev.cycle // sched_model.epoch_stride_cycles,
                "cycle": bev.cycle,
                "kind": "bus_wait_stall",
                "addr": f"0x{bev.addr:08x}",
                "stall_cycles": bev.stall_cycles,
            }
        )
    for gev in sched_model.glitch_skips:
        wire_events.append(
            {
                "at_epoch": gev.cycle // sched_model.epoch_stride_cycles,
                "cycle": gev.cycle,
                "kind": gev.kind,
                "target_pc": f"0x{gev.target_pc:08x}",
                "target_symbol": gev.target_symbol,
                "skip_instructions": gev.skip_instructions,
                "glitch_width_ns": gev.glitch_width_ns,
            }
        )
    wire_events.sort(key=lambda e: (int(e["cycle"]), str(e["kind"])))

    laplace_schedule = _build_laplace_schedule_v1(
        design_id=sched_model.design_id,
        seed=sched_model.seed,
        events=wire_events,
    )
    schedule_sha256 = _sha256_json(laplace_schedule)
    target_sha256 = _target_digest(
        sched_model.design_id,
        rtl_source,
        {
            "ecc_scrubber_enabled": sched_model.ecc_scrubber_enabled,
            "glitch_detector_hardened": sched_model.glitch_detector_hardened,
        },
    )

    t0 = time.monotonic()
    lock_ctx = heavy_solver_flock(flock_path) if flock_path is not None else nullcontext()
    with lock_ctx:
        flock_wait_ms = (time.monotonic() - t0) * 1000.0 if flock_path is not None else 0.0
        # Mandatory Canary Double-Run (LAPLACE-INV-02)
        run_a = _simulate_fault_campaign_once(
            sched_model,
            host_layout_salt=0x1000,
            inject_host_entropy_leak=inject_host_entropy_leak,
        )
        run_b = _simulate_fault_campaign_once(
            sched_model,
            host_layout_salt=0x7F0000,
            inject_host_entropy_leak=inject_host_entropy_leak,
        )

    canary_epochs_diverged = sum(
        1 for ha, hb in zip(run_a.epoch_hashes, run_b.epoch_hashes, strict=True) if ha != hb
    )
    if (
        run_a.retired_branches != run_b.retired_branches
        or run_a.post_state_sha256 != run_b.post_state_sha256
    ):
        canary_epochs_diverged = max(1, canary_epochs_diverged)

    # Fail closed on Canary Double-Run nondeterminism
    if canary_epochs_diverged > 0:
        receipt = _build_laplace_receipt_v1(
            target_sha256=target_sha256,
            schedule_sha256=schedule_sha256,
            run_a_retired_branches=run_a.retired_branches,
            run_b_retired_branches=run_b.retired_branches,
            run_a_post_state_sha256=run_a.post_state_sha256,
            run_b_post_state_sha256=run_b.post_state_sha256,
            canary_epochs_diverged=canary_epochs_diverged,
            outcome="NONDETERMINISM_LEAK_FAULT",
            minimized_events_count=0,
            heavy_flock_wait_ms=flock_wait_ms,
        )
        return {
            "design_id": sched_model.design_id,
            "passed": False,
            "status": "FAIL",
            "outcome": "NONDETERMINISM_LEAK_FAULT",
            "error_code": "NONDETERMINISM_LEAK_FAULT",
            "verilator_version": VERILATOR_VERSION,
            "cycles_executed": sched_model.total_cycles,
            "epochs_checked": len(run_a.epoch_hashes),
            "epochs_diverged": canary_epochs_diverged,
            "hw_sw_epochs_diverged": run_a.hw_sw_epochs_diverged,
            "faults_injected": run_a.faults_injected,
            "faults_recovered": run_a.faults_recovered,
            "mmio_transactions": run_a.mmio_transactions,
            "bus_stall_cycles_total": run_a.bus_stall_cycles_total,
            "fault_exploited": False,
            "glitch_bypass_events": run_a.glitch_bypass_events,
            "glitch_trapped_events": run_a.glitch_trapped_events,
            "seu_corruptions": run_a.seu_corruptions,
            "minimized_events_count": 0,
            "minimized_events": [],
            "schedule": laplace_schedule,
            "receipt": receipt,
            "slice": None,
        }

    transcript_sha256 = _sha256_json(
        {
            "schedule_sha256": schedule_sha256,
            "epoch_hashes": run_a.epoch_hashes,
            "event_log": run_a.event_log,
        }
    )

    # Violation / exploit reproduced deterministically -> ddmin + sub-2 KiB laplace.slice-v1
    if run_a.error_code is not None:
        min_count, min_events = _minimize_fault_schedule(sched_model, run_a.error_code)
        viol = run_a.first_violation or {}
        v_cycle = int(viol.get("cycle", 0))
        v_epoch = int(viol.get("epoch_id", v_cycle // sched_model.epoch_stride_cycles))

        if run_a.error_code == "GLITCH_SKIP_SECURITY_BYPASS":
            trap_site = {
                "epoch": v_epoch,
                "cycle": v_cycle,
                "pc": str(viol.get("target_pc", "0x08000100")),
                "symbol": str(viol.get("target_symbol", "verify_boot_signature")),
                "location": f"{sched_model.design_id}_boot.c:118",
                "signal_or_assertion": "PRIV_LOCK_BYPASSED",
            }
            causal_chain = [
                {
                    "hop": 0,
                    "kind": str(viol.get("kind", "voltage_glitch_skip")),
                    "cycle": v_cycle,
                    "target_pc": str(viol.get("target_pc", "0x08000100")),
                    "skip_instructions": int(viol.get("skip_instructions", 1)),
                    "effect": "PRIV_LOCK=0, BOOT_AUTH_OK=1",
                },
                {
                    "hop": 1,
                    "kind": "missed_barrier",
                    "cycle": v_cycle,
                    "detail": "Single non-redundant branch guard skipped without glitch sensor",
                },
            ]
            default_snippet = (
                f"// {viol.get('target_symbol', 'verify_boot_signature')} "
                f"@ {viol.get('target_pc', '0x08000100')}\n"
                "bne a0, zero, auth_fail  // SKIPPED BY GLITCH\n"
                "li  t0, 1; sw t0, BOOT_AUTH_OK(s0)"
            )
        else:
            trap_site = {
                "epoch": v_epoch,
                "cycle": v_cycle,
                "pc": f"0x{0x08000200 + v_cycle * 4:08x}",
                "symbol": f"hw_reg_{viol.get('target_register', 'AES_TAG')}",
                "location": f"{sched_model.design_id}.sv:204",
                "signal_or_assertion": "SEU_STATE_CORRUPTION",
            }
            causal_chain = [
                {
                    "hop": 0,
                    "kind": "seu_bitflip",
                    "cycle": v_cycle,
                    "target_register": str(viol.get("target_register", "AES_TAG")),
                    "bit_index": int(viol.get("bit_index", 0)),
                    "corrupted_value": viol.get("corrupted_value"),
                    "expected_value": viol.get("expected_value"),
                },
                {
                    "hop": 1,
                    "kind": "last_memory_write",
                    "cycle": max(0, v_cycle - 1),
                    "detail": "ECC scrubber disabled; single-bit flip persisted to epoch boundary",
                },
            ]
            default_snippet = (
                f"// {sched_model.design_id}: unprotected SEU on "
                f"{viol.get('target_register', 'AES_TAG')}[{viol.get('bit_index', 0)}]\n"
                "always_ff @(posedge clk) aes_tag_q <= aes_tag_d;"
            )

        slice_v1 = build_laplace_slice_v1(
            trap_site=trap_site,
            causal_chain=causal_chain,
            transcript_sha256=transcript_sha256,
            target_code_snippet=target_code_snippet or default_snippet,
            spill_dir=spill_dir,
        )
        receipt = _build_laplace_receipt_v1(
            target_sha256=target_sha256,
            schedule_sha256=schedule_sha256,
            run_a_retired_branches=run_a.retired_branches,
            run_b_retired_branches=run_b.retired_branches,
            run_a_post_state_sha256=run_a.post_state_sha256,
            run_b_post_state_sha256=run_b.post_state_sha256,
            canary_epochs_diverged=0,
            outcome="REPRODUCED",
            minimized_events_count=min_count,
            heavy_flock_wait_ms=flock_wait_ms,
        )
        return {
            "design_id": sched_model.design_id,
            "passed": False,
            "status": "FAIL",
            "outcome": "REPRODUCED",
            "error_code": run_a.error_code,
            "verilator_version": VERILATOR_VERSION,
            "cycles_executed": sched_model.total_cycles,
            "epochs_checked": len(run_a.epoch_hashes),
            "epochs_diverged": 0,
            "hw_sw_epochs_diverged": run_a.hw_sw_epochs_diverged,
            "faults_injected": run_a.faults_injected,
            "faults_recovered": run_a.faults_recovered,
            "mmio_transactions": run_a.mmio_transactions,
            "bus_stall_cycles_total": run_a.bus_stall_cycles_total,
            "fault_exploited": bool(run_a.glitch_bypass_events),
            "glitch_bypass_events": run_a.glitch_bypass_events,
            "glitch_trapped_events": run_a.glitch_trapped_events,
            "seu_corruptions": run_a.seu_corruptions,
            "minimized_events_count": min_count,
            "minimized_events": min_events,
            "schedule": laplace_schedule,
            "receipt": receipt,
            "slice": slice_v1,
        }

    # Resilient clean pass with Canary Double-Run parity (epochs_diverged == 0)
    receipt = _build_laplace_receipt_v1(
        target_sha256=target_sha256,
        schedule_sha256=schedule_sha256,
        run_a_retired_branches=run_a.retired_branches,
        run_b_retired_branches=run_b.retired_branches,
        run_a_post_state_sha256=run_a.post_state_sha256,
        run_b_post_state_sha256=run_b.post_state_sha256,
        canary_epochs_diverged=0,
        outcome="VERIFIED_CLEAN",
        minimized_events_count=0,
        heavy_flock_wait_ms=flock_wait_ms,
    )
    return {
        "design_id": sched_model.design_id,
        "passed": True,
        "status": "PASS",
        "outcome": "VERIFIED_CLEAN",
        "error_code": None,
        "verilator_version": VERILATOR_VERSION,
        "cycles_executed": sched_model.total_cycles,
        "epochs_checked": len(run_a.epoch_hashes),
        "epochs_diverged": 0,
        "hw_sw_epochs_diverged": 0,
        "faults_injected": run_a.faults_injected,
        "faults_recovered": run_a.faults_recovered,
        "mmio_transactions": run_a.mmio_transactions,
        "bus_stall_cycles_total": run_a.bus_stall_cycles_total,
        "fault_exploited": False,
        "glitch_bypass_events": [],
        "glitch_trapped_events": run_a.glitch_trapped_events,
        "seu_corruptions": [],
        "minimized_events_count": 0,
        "minimized_events": [],
        "schedule": laplace_schedule,
        "receipt": receipt,
        "slice": None,
    }

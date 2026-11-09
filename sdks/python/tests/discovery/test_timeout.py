"""The simulation wall-clock guard (improvement #19): compile, config, and the harness's scoring path."""

from __future__ import annotations

import math
import time

import numpy as np
import pytest

from autophys.discovery import grammar as grammar_module
from autophys.discovery import harness as harness_module
from autophys.discovery.config import DEFAULT_SCORE_TIMEOUT_S, DEFAULT_SIMULATION_TIMEOUT_S, DiscoveryConfig
from autophys.discovery.grammar import FormulaGrammar
from autophys.discovery.types import DiscoveryError
from autophys.simulator import SimulationBudgetExceeded, SimulationError, SimulationTimeout
from autophys.store import MemoryStore

from .test_harness import act, investigation

G = FormulaGrammar()

DECAY = """\
model decay
param k [1/s] 0.01..10
param a [m] 0.1..10
state x [m] = a
d x/dt = -k*x
observe x [m] = x
"""
PARAMS = {"k": 0.5, "a": 2.0}
EXPERIMENT = {"kind": "step", "duration": 10.0, "rate": 1.0}


class _Clock:
    """A ``time`` stand-in whose ``monotonic`` advances a whole second per call: every RHS call is 'slow'."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        self.now += 1.0
        return self.now


@pytest.fixture
def slow_clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(grammar_module, "time", clock)
    return clock


# --- (a)/(b) compile ---------------------------------------------------------

def test_a_slow_simulation_raises_a_timeout_naming_the_structure_and_the_limit(slow_clock):
    sim = G.compile(G.parse(DECAY), timeout_s=5.0)
    with pytest.raises(SimulationTimeout, match=r"decay: .*5 s wall-clock limit") as info:
        sim(PARAMS, EXPERIMENT)
    assert isinstance(info.value, SimulationError) and not isinstance(info.value, SimulationBudgetExceeded)
    assert sim.timeout_guard.timeouts == 1
    assert slow_clock.now < 20  # it stopped at the limit (start + ~6 RHS calls), not at the end of the run
    with pytest.raises(SimulationTimeout):  # not sticky by default: the next call integrates again
        sim(PARAMS, EXPERIMENT)
    assert sim.timeout_guard.timeouts == 2


def test_without_a_limit_the_same_spec_runs(slow_clock):
    sim = G.compile(G.parse(DECAY))
    out = sim(PARAMS, EXPERIMENT)
    assert sim.timeout_guard is None
    assert np.allclose(out["x"], 2.0 * np.exp(-0.5 * out["t"]), rtol=1e-4)
    assert slow_clock.now == 0.0  # the unguarded path never reads the clock


def test_a_generous_limit_changes_nothing_and_is_not_part_of_the_hash():
    plain, guarded = G.compile(G.parse(DECAY)), G.compile(G.parse(DECAY), timeout_s=60.0)
    assert plain.source_hash == guarded.source_hash
    a, b = plain(PARAMS, EXPERIMENT), guarded(PARAMS, EXPERIMENT)
    assert np.array_equal(a["x"], b["x"]) and guarded.timeout_guard.timeouts == 0


def test_sticky_guard_fails_every_later_call_at_once(slow_clock):
    sim = G.compile(G.parse(DECAY), timeout_s=3.0)
    sim.timeout_guard.sticky = True
    with pytest.raises(SimulationTimeout):
        sim(PARAMS, EXPERIMENT)
    before = slow_clock.now
    with pytest.raises(SimulationTimeout, match="earlier simulation .* 3 s limit"):
        sim(PARAMS, EXPERIMENT)
    assert slow_clock.now == before and sim.timeout_guard.timeouts == 1


def test_a_really_stiff_run_stops_on_the_real_clock():
    """No clock patch: a max_step that would take ~1e8 solver steps stops near the limit."""
    sim = G.compile(G.parse(DECAY + "solver max_step = 1e-6\n"), timeout_s=0.2)
    t0 = time.monotonic()
    with pytest.raises(SimulationTimeout, match="decay"):
        sim(PARAMS, {"kind": "step", "duration": 100.0, "rate": 1.0})
    assert time.monotonic() - t0 < 5.0


@pytest.mark.parametrize("bad", [0, 0.0, -1.0, math.inf, math.nan, True, "20"])
def test_compile_refuses_a_bad_limit(bad):
    with pytest.raises(DiscoveryError, match="timeout"):
        G.compile(G.parse(DECAY), timeout_s=bad)


# --- (c) config ---------------------------------------------------------------

def test_config_default_and_round_trip():
    cfg = DiscoveryConfig()
    assert cfg.simulation_timeout_s == DEFAULT_SIMULATION_TIMEOUT_S == 20.0
    assert "simulation_timeout_s" not in cfg.to_dict()  # configs recorded before the guard keep their hash
    assert DiscoveryConfig.from_dict(cfg.to_dict()) == cfg
    custom = DiscoveryConfig.from_dict({"simulation_timeout_s": 5})
    assert custom.simulation_timeout_s == 5.0 and isinstance(custom.simulation_timeout_s, float)
    assert custom.to_dict()["simulation_timeout_s"] == 5.0
    assert DiscoveryConfig.from_dict(custom.to_dict()) == custom


@pytest.mark.parametrize("bad", [0, 0.0, -1.0, math.inf, -math.inf, math.nan, None, True, "20"])
def test_config_refuses_a_missing_or_bad_limit(bad):
    with pytest.raises(DiscoveryError, match="simulation_timeout_s"):
        DiscoveryConfig(simulation_timeout_s=bad)
    with pytest.raises(DiscoveryError, match="simulation_timeout_s"):
        DiscoveryConfig.from_dict({"simulation_timeout_s": bad})


# --- (d) harness ------------------------------------------------------------------

def test_a_refinement_whose_fit_times_out_is_retired_not_raised(monkeypatch):
    inv = investigation(MemoryStore(), simulation_timeout_s=7.0)
    h = inv.discovery
    assert h.timeout_s == 7.0 and h.grammar.timeout_s == 7.0
    assert h.simulator(h.root_id).timeout_guard.limit == 7.0
    act(inv, "score_hypotheses")
    kids = act(inv, "propose_model", k=3)["proposed"]
    slow = next(k for k in kids if k["production"] == "add_offset")

    real_check = grammar_module._TimeoutGuard.check

    def check(self, deadline):  # only the add_offset child is "stiff": its deadline is always past
        return real_check(self, -math.inf if self.name == slow["name"] else deadline)

    monkeypatch.setattr(grammar_module._TimeoutGuard, "check", check)
    rows = {r["id"]: r for r in act(inv, "score_hypotheses")["scored"]}
    row = rows[slow["id"]]
    assert row["status"] == "retired" and row["timeouts"] == 1  # sticky: one timed-out call, the rest fail fast
    assert "scoring failed" in row["error"] and "7 s" in row["error"] and slow["name"] in row["error"]
    assert h.graph.node(slow["id"]).status == "retired"
    others = [r for i, r in rows.items() if i != slow["id"]]
    assert others and all("error" not in r and "timeouts" not in r for r in others)
    assert h.step_trace()["timeouts"] == 1  # the step record carries the count


# --- (e) the per-score wall budget (OQ-7, improvements #27) --------------------------

def test_score_budget_config_default_and_round_trip():
    cfg = DiscoveryConfig()
    assert cfg.score_timeout_s == DEFAULT_SCORE_TIMEOUT_S == 120.0
    assert "score_timeout_s" not in cfg.to_dict()  # recorded hashes are unchanged at the default
    assert DiscoveryConfig.from_dict(cfg.to_dict()) == cfg
    custom = DiscoveryConfig.from_dict({"score_timeout_s": 30})
    assert custom.score_timeout_s == 30.0 and isinstance(custom.score_timeout_s, float)
    assert custom.to_dict()["score_timeout_s"] == 30.0
    assert DiscoveryConfig.from_dict(custom.to_dict()) == custom


@pytest.mark.parametrize("bad", [0, 0.0, -1.0, math.inf, -math.inf, math.nan, None, True, "120"])
def test_score_budget_config_refuses_a_missing_or_bad_limit(bad):
    with pytest.raises(DiscoveryError, match="score_timeout_s"):
        DiscoveryConfig(score_timeout_s=bad)
    with pytest.raises(DiscoveryError, match="score_timeout_s"):
        DiscoveryConfig.from_dict({"score_timeout_s": bad})


def test_a_spent_score_budget_returns_partial_scores_and_leaves_the_rest_live(monkeypatch):
    inv = investigation(MemoryStore(), score_timeout_s=0.5)
    h = inv.discovery
    assert h.score_timeout_s == 0.5
    act(inv, "score_hypotheses")
    kids = act(inv, "propose_model", k=3)["proposed"]
    assert len(kids) >= 2
    # every structure "takes" a second: the first is scored, the budget is then spent, the rest wait
    clock = _Clock()
    monkeypatch.setattr(harness_module, "time", clock)
    out = act(inv, "score_hypotheses")
    assert out["score_timeout"] is True
    assert len(out["scored"]) == 1 and len(out["unscored"]) == len(kids) - 1
    assert out["up_to_date"] == len(h.graph.live()) - len(kids)
    scored = out["scored"][0]["id"]
    assert scored not in out["unscored"]
    for i in out["unscored"]:
        node = h.graph.node(i)
        assert node.status != "retired" and node.evidence is None  # unscored, not retired
    trace = h.step_trace()["score_timeout"]
    assert trace["limit_s"] == 0.5 and trace["scored"] == 1 and trace["unscored"] == len(kids) - 1
    assert trace["elapsed_s"] > 0.5
    # the next call, with a budget that cannot trip, scores what was left
    monkeypatch.setattr(harness_module, "time", time)
    h.score_timeout_s = math.inf
    again = act(inv, "score_hypotheses")
    assert "score_timeout" not in again and {r["id"] for r in again["scored"]} == set(out["unscored"])


"""Candidate generators and designers on the bundled thermal RC model."""

from __future__ import annotations

import numpy as np
import pytest

from autophys.data import Observation
from autophys.design import rank_experiments
from autophys.discovery.designer import (
    CatalogueCandidates,
    DecisionDesigner,
    DisagreementDesigner,
    EditedCandidates,
    FisherDesigner,
    RandomDesigner,
    belief_weights,
    incumbent,
)
from autophys.discovery.objective import NoObjective, ScalarObjective
from autophys.discovery.types import Belief, Candidate, DiscoveryError, MeasurementSpec, ObservableDecl
from autophys.models.thermal import CATALOG, thermal_rc
from autophys.simulator import Simulator, time_grid

from ._fakes_lane_d import FakeSnapshot, StubGrammar, node

C_TRUE, R_TRUE = 1.0e4, 1.0
NOISE = {"T": 0.1}
GRAMMAR = StubGrammar({"thermal": thermal_rc})


def observation(name: str, params=None, seed: int = 0, sigma: float = 0.1) -> Observation:
    params = params or {"C": C_TRUE, "R": R_TRUE}
    settings = dict(CATALOG[name])
    pred = thermal_rc(params, settings)
    rng = np.random.default_rng(seed)
    return Observation(name, settings, pred["t"], {"T": pred["T"] + sigma * rng.standard_normal(len(pred["t"]))},
                       {"T": sigma})


def catalogue_candidates() -> list[Candidate]:
    return CatalogueCandidates(thermal_rc.experiments).candidates(FakeSnapshot([]), {n: {} for n in CATALOG}, {})


def two_r_snapshot(b1: float = 0.5, b2: float = 0.5):
    nodes = [node("h1", status="scored", params={"C": C_TRUE, "R": 1.0}, model="thermal"),
             node("h2", status="scored", params={"C": C_TRUE, "R": 2.0}, model="thermal")]
    return FakeSnapshot(nodes), {"h1": Belief("h1", b1), "h2": Belief("h2", b2)}


# --------------------------------------------------------------------------
# generators


def test_catalogue_candidates_skip_exhausted_and_carry_cost():
    catalogue = {"step_short": {"max_runs": 2, "cost_hours": 0.5}, "step_long": {"max_runs": 1},
                 "pulse": {"settings": {"kind": "step", "power": 1.0, "duration": 10.0, "rate": 1.0}}}
    out = CatalogueCandidates(thermal_rc.experiments).candidates(FakeSnapshot([]), catalogue,
                                                                 {"step_short": 1, "step_long": 0, "pulse": None})
    assert [c.name for c in out] == ["pulse", "step_short"]
    assert out[0].settings["power"] == 1.0  # the entry's own settings win over the simulator's
    assert out[1].settings == CATALOG["step_short"] and out[1].cost_hours == 0.5


def test_catalogue_entry_without_settings_needs_experiments():
    with pytest.raises(DiscoveryError):
        CatalogueCandidates().candidates(FakeSnapshot([]), {"step_short": {}}, {})


def test_edited_candidates_grid_each_axis():
    catalogue = {"step_long": {"edit": {"power": [5.0, 15.0], "duration": [1000.0, 3000.0]}}, "pulse": {}}
    out = EditedCandidates(points=3, experiments=thermal_rc.experiments).candidates(FakeSnapshot([]), catalogue, {})
    names = [c.name for c in out]
    # base candidates first per entry; the value equal to the base setting is not duplicated
    assert names == ["pulse", "step_long", "step_long@duration=1000", "step_long@duration=2000",
                     "step_long@power=5", "step_long@power=15"]
    edited = {c.name: c for c in out}
    assert edited["step_long@power=5"].settings == {**CATALOG["step_long"], "power": 5.0}
    assert EditedCandidates(experiments=thermal_rc.experiments).candidates(
        FakeSnapshot([]), catalogue, {"step_long": 0}) == [c for c in out if c.name == "pulse"]


# --------------------------------------------------------------------------
# belief consumption (design rule 5)


def test_belief_weights_refuse_floats_and_default_uniform():
    snap, _ = two_r_snapshot()
    nodes = snap.nodes()
    with pytest.raises(TypeError):
        belief_weights(nodes, {"h1": 0.9})
    assert np.allclose(belief_weights(nodes, {}), [0.5, 0.5])
    assert np.allclose(belief_weights(nodes, {"h1": Belief("h1", 3.0), "h2": Belief("h2", 1.0)}), [0.75, 0.25])


def test_incumbent_prefers_adopted_then_belief():
    snap, beliefs = two_r_snapshot(0.2, 0.8)
    assert incumbent(snap, beliefs).id == "h2"
    snap.node("h1").status = "adopted"
    assert incumbent(snap, beliefs).id == "h1"
    with pytest.raises(DiscoveryError):
        incumbent(FakeSnapshot([node("x")]), {})


# --------------------------------------------------------------------------
# Fisher


def test_fisher_matches_rank_experiments_order():
    obs = [observation("step_short")]
    snap = FakeSnapshot([node("h", status="adopted", params={"C": C_TRUE, "R": R_TRUE}, model="thermal")])
    ranked = FisherDesigner(obs).rank(catalogue_candidates(), snap, {}, GRAMMAR, NOISE)
    reference = rank_experiments(thermal_rc, {"C": C_TRUE, "R": R_TRUE}, obs, NOISE)
    assert [r.candidate.name for r in ranked] == [c.experiment for c in reference]
    for r, c in zip(ranked, reference):
        assert r.score == pytest.approx(c.min_eig_gain, rel=1e-9)
        assert r.detail["d_opt"] == pytest.approx(c.d_opt, rel=1e-9)
        assert r.detail["min_eig"] == pytest.approx(c.min_eig, rel=1e-9)


def test_fisher_ranks_edited_candidates_outside_the_simulator_catalogue():
    snap = FakeSnapshot([node("h", status="scored", params={"C": C_TRUE, "R": R_TRUE}, model="thermal")])
    cands = [Candidate("long@power=20", {**CATALOG["step_long"], "power": 20.0}),
             Candidate("long", CATALOG["step_long"])]
    ranked = FisherDesigner([observation("step_short")]).rank(cands, snap, {}, GRAMMAR, NOISE)
    # twice the power doubles every sensitivity: more information
    assert ranked[0].candidate.name == "long@power=20"


# --------------------------------------------------------------------------
# Disagreement


def closed_form(R: float, settings: dict, C: float = C_TRUE) -> np.ndarray:
    t = time_grid(settings)
    return 20.0 + settings["power"] * R * (1.0 - np.exp(-t / (R * C)))


def test_disagreement_prefers_the_long_step_that_separates_r():
    snap, beliefs = two_r_snapshot()
    cands = [c for c in catalogue_candidates() if c.name in ("step_short", "step_long", "sine_fast")]
    ranked = DisagreementDesigner().rank(cands, snap, beliefs, GRAMMAR, NOISE)
    assert [r.candidate.name for r in ranked][0] == "step_long"
    assert ranked[-1].candidate.name == "step_short"
    best = ranked[0]
    assert best.discriminates == ("h1", "h2")
    # the analytic step response: score = b1 b2 mean(((T_1 - T_2)/sigma)^2)
    s = CATALOG["step_long"]
    expected = 0.25 * np.mean(((closed_form(1.0, s) - closed_form(2.0, s)) / 0.1) ** 2)
    assert best.score == pytest.approx(expected, rel=1e-4)
    assert best.detail["sep:h1|h2"] == pytest.approx(4 * expected, rel=1e-4)
    assert best.score > 100 * next(r.score for r in ranked if r.candidate.name == "step_short")


def test_disagreement_weights_by_belief_and_names_the_best_pair():
    nodes = [node("a", status="scored", params={"C": C_TRUE, "R": 1.0}, model="thermal"),
             node("b", status="scored", params={"C": C_TRUE, "R": 1.05}, model="thermal"),
             node("c", status="inadequate", params={"C": C_TRUE, "R": 3.0}, model="thermal"),
             node("d", status="proposed", model="thermal"),  # no evidence: skipped
             node("e", status="retired", params={"C": C_TRUE, "R": 50.0}, model="thermal")]  # not live
    snap = FakeSnapshot(nodes)
    cand = [Candidate("step_long", CATALOG["step_long"])]
    (r,) = DisagreementDesigner().rank(cand, snap, {}, GRAMMAR, NOISE)
    assert set(k for k in r.detail if k.startswith("sep:")) == {"sep:a|b", "sep:a|c", "sep:b|c"}
    assert r.discriminates == ("a", "c")
    w = 1.0 / 9.0
    assert r.score == pytest.approx(w * (r.detail["sep:a|b"] + r.detail["sep:a|c"] + r.detail["sep:b|c"]))
    # a near-zero belief on c moves the best weighted pair away from it
    (r2,) = DisagreementDesigner().rank(cand, snap, {"a": Belief("a", 1), "b": Belief("b", 1),
                                                     "c": Belief("c", 1e-9)}, GRAMMAR, NOISE)
    assert r2.discriminates == ("a", "b")


def test_disagreement_falls_back_to_fisher_with_one_hypothesis():
    obs = [observation("step_short")]
    snap = FakeSnapshot([node("h", status="scored", params={"C": C_TRUE, "R": R_TRUE}, model="thermal"),
                         node("p", model="thermal")])
    ranked = DisagreementDesigner(obs).rank(catalogue_candidates(), snap, {}, GRAMMAR, NOISE)
    fisher = FisherDesigner(obs).rank(catalogue_candidates(), snap, {}, GRAMMAR, NOISE)
    assert [r.candidate.name for r in ranked] == [r.candidate.name for r in fisher]
    assert all(r.detail["fallback"] == 1.0 for r in ranked)


def _with_double(spec, sim: Simulator) -> Simulator:
    """A stub grammar extension: an extra observable ``T2 = 2 (T - 20)``."""
    base = sim

    def fn(params, experiment, options=None):
        out = dict(base.fn(params, experiment, options=options))
        out["T2"] = 2.0 * (np.asarray(out["T"]) - 20.0)
        return out

    return Simulator(fn=fn, params=base.params, experiments=base.experiments, name=base.name + "+T2",
                     outputs=("T", "T2"))


def test_measurement_candidates_are_valued_with_cost_before_approval():
    snap, beliefs = two_r_snapshot()
    grammar = StubGrammar({"thermal": thermal_rc}, extend=_with_double)
    m = MeasurementSpec(ObservableDecl("T2", "2*(T-20)", "K", noise="0.1", cost_hours=4.0), CATALOG["step_short"])
    cands = [Candidate("step_short", CATALOG["step_short"]),
             Candidate("T2 on short", CATALOG["step_short"], cost_hours=4.0, measurement=m)]
    ranked = {r.candidate.name: r for r in DisagreementDesigner().rank(cands, snap, beliefs, grammar, NOISE)}
    meas = ranked["T2 on short"]
    assert meas.detail["cost_hours"] == 4.0
    assert meas.discriminates == ("h1", "h2")
    # the doubled channel separates four times as much in squared sigma units; averaged with T
    assert meas.score == pytest.approx(ranked["step_short"].score * (1 + 4) / 2, rel=1e-6)


# --------------------------------------------------------------------------
# Decision


def steady_state_objective(target: float = 40.0) -> ScalarObjective:
    """Choose the heater power that holds the block at ``target`` after a long hold (steady state P R = 20)."""
    hold = {"kind": "step", "power": 10.0, "duration": 1.0e6, "rate": 1.0e-5}
    return ScalarObjective(f"(pred.T.final - {target})^2", {"power": (2.0, 60.0)}, sign=-1, settings=hold)


def test_decision_designer_prefers_the_long_step_over_the_fast_sine():
    obs = [observation("step_short")]
    snap = FakeSnapshot([node("h", status="adopted", params={"C": C_TRUE, "R": R_TRUE}, model="thermal")])
    cands = [c for c in catalogue_candidates() if c.name in ("step_long", "sine_fast", "step_short")]
    designer = DecisionDesigner(steady_state_objective(), obs)
    ranked = designer.rank(cands, snap, {}, GRAMMAR, NOISE, seed=3)
    by = {r.candidate.name: r for r in ranked}
    assert ranked[0].candidate.name == "step_long"
    assert by["step_long"].detail["regret_now"] > 0
    now = by["step_long"].detail["regret_now"]
    # the long step reaches the thermal time scale and settles R: nothing left to regret
    assert by["step_long"].detail["regret_after"] < 1e-3 * now
    # the fast sine only rules out draws with a short time constant; material regret remains
    assert by["sine_fast"].detail["regret_after"] > 0.25 * now
    assert by["step_long"].score > by["sine_fast"].score > by["step_short"].score - 1e-9
    assert by["step_long"].detail["draws"] == 8.0
    again = designer.rank(cands, snap, {}, GRAMMAR, NOISE, seed=3)
    assert [(r.candidate.name, r.score) for r in again] == [(r.candidate.name, r.score) for r in ranked]


def test_decision_designer_without_objective_falls_back_to_disagreement():
    snap, beliefs = two_r_snapshot()
    cands = catalogue_candidates()
    ranked = DecisionDesigner(NoObjective()).rank(cands, snap, beliefs, GRAMMAR, NOISE)
    reference = DisagreementDesigner().rank(cands, snap, beliefs, GRAMMAR, NOISE)
    assert [r.candidate.name for r in ranked] == [r.candidate.name for r in reference]
    assert all(r.detail["fallback"] == 2.0 for r in ranked)


def test_decision_designer_refuses_three_axes():
    obj = ScalarObjective("a + b + c", {"a": (0, 1), "b": (0, 1), "c": (0, 1)})
    snap = FakeSnapshot([node("h", status="scored", params={"C": C_TRUE, "R": R_TRUE}, model="thermal")])
    with pytest.raises(DiscoveryError):
        DecisionDesigner(obj).rank(catalogue_candidates(), snap, {}, GRAMMAR, NOISE)


# --------------------------------------------------------------------------
# Random


def test_random_designer_is_deterministic_per_seed():
    snap, beliefs = two_r_snapshot()
    cands = catalogue_candidates()
    a = RandomDesigner(1).rank(cands, snap, beliefs, GRAMMAR, NOISE)
    b = RandomDesigner(1).rank(cands, snap, beliefs, GRAMMAR, NOISE)
    c = RandomDesigner(2).rank(cands, snap, beliefs, GRAMMAR, NOISE)
    assert [(r.candidate.name, r.score) for r in a] == [(r.candidate.name, r.score) for r in b]
    assert [r.score for r in a] != [r.score for r in c]
    assert all(0.0 <= r.score < 1.0 for r in a)

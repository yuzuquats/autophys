"""The ``discovery-scripted`` bench policy, driven by fake facts (no investigation, no simulation).

The facts dicts mimic ``Investigation.facts()``: the calibration keys ``ScriptedPolicy`` reads, plus a
``discovery`` section shaped like ``DiscoveryHarness.facts()`` when discovery is enabled. Each test plays
the investigation's part by editing the facts between decisions.
"""

from __future__ import annotations

import copy

import pytest

from autophys.agent import Decision, ScriptedPolicy
from autophys.synthetic import DEFAULT_POLICIES, POLICIES, DiscoveryScriptedPolicy

ROOT = "a" * 32
OFFSET = "b" * 32
EXPONENT = "c" * 32
TERM = "d" * 32
CATALOG = ["step_short", "step_long", "pulse", "sine_slow", "sine_fast"]


def node(nid, name, *, parent=None, status="proposed", belief=0.0, adequate=None, chi2=None):
    return {"id": nid, "name": name, "parent": parent, "status": status, "belief": belief, "cumulative_e": None,
            "adequacy_passed": adequate, "chi2_per_n": chi2, "n_children": 0}


def facts(*, discovery: bool = True, steps_left: int = 20) -> dict:
    f = {
        "model": {"name": "thermal_rc", "variant": "base", "variants": ["base"],
                  "params": [{"name": "C", "unit": "J/K", "lo": 10.0, "hi": 1e5},
                             {"name": "R", "unit": "K/W", "lo": 0.01, "hi": 100.0}]},
        "measurements": {"version": 2, "observations": [
            {"experiment": "step_short", "split": "train", "n": 121, "missing": 0, "sigma": {"T": 0.05}},
            {"experiment": "step_short_5W", "split": "validation", "n": 121, "missing": 0, "sigma": {"T": 0.05}}]},
        "budget": {"steps_left": steps_left, "simulations_left": 20000, "experiments_left": 3,
                   "experiments_requested": 0},
        "catalog": list(CATALOG), "fixed": {}, "noise_scale": 1.0, "compared": False, "rule": "rule",
        "history": [], "last_error": "", "fit": None, "sensitivity": None, "ranking": None, "validation": None,
    }
    if discovery:
        f["discovery"] = {
            "incumbent": {"id": ROOT, "name": "thermal_rc", "adopted": False},
            "nodes": [node(ROOT, "thermal_rc")], "structures": 1, "last_rejected": 0, "censored": 0,
            "budget": {}, "tier": "worker", "recall": [], "design": [],
        }
    return f


def check(decision: Decision) -> Decision:
    """Every decision is one ``Decision.parse`` accepts (the arguments the dispatcher expects)."""
    assert isinstance(decision, Decision)
    Decision.parse(decision.to_dict(), param_names=["C", "R", "off_T"], catalog=CATALOG)
    return decision


def decide(policy: DiscoveryScriptedPolicy, f: dict) -> Decision:
    d, trace = policy.decide(copy.deepcopy(f))
    assert trace["raw_output"] is None and "MODEL:" in trace["evidence_text"]
    return check(d)


def score_root(f: dict, *, adequate: bool | None, status: str | None = None) -> None:
    status = status or ("scored" if adequate else "inadequate")
    f["discovery"]["nodes"] = [node(ROOT, "thermal_rc", status=status, belief=1.0, adequate=adequate,
                                    chi2=1.0 if adequate else 9.0)]


def requested(f: dict, name: str) -> None:
    """The investigation's side of request_experiment: one more train run, one fewer experiment left."""
    f["measurements"]["observations"].append({"experiment": name, "split": "train", "n": 10, "missing": 0,
                                              "sigma": {"T": 0.05}})
    f["budget"]["experiments_left"] -= 1
    f["budget"]["experiments_requested"] += 1


CURRENT_FIT = {"current": True, "params": {"C": 500.0, "R": 2.0}, "chi2_per_n": 1.0, "converged": True,
               "nfev": 9, "at_bounds": [], "loss": "linear"}


def propose_and_score(f: dict, *, offset_status: str = "scored") -> None:
    nodes = f["discovery"]["nodes"]
    nodes[0]["n_children"] = 3
    nodes += [node(OFFSET, "thermal_rc.add_offset1", parent=ROOT, status=offset_status, belief=0.7,
                   adequate=True, chi2=1.0),
              node(EXPONENT, "thermal_rc.change_exponent1", parent=ROOT, status="scored", belief=0.2,
                   adequate=False, chi2=6.0),
              node(TERM, "thermal_rc.add_term1", parent=ROOT, status="inadequate", belief=0.9, adequate=False,
                   chi2=7.0)]
    f["discovery"]["structures"] = 4


def test_registered_without_changing_the_defaults():
    assert isinstance(POLICIES["discovery-scripted"](), DiscoveryScriptedPolicy)
    assert DEFAULT_POLICIES == ("scripted", "fake-reasoner")
    assert {"reason", "scripted", "fake-reasoner"} <= set(POLICIES)
    assert DiscoveryScriptedPolicy.name == "discovery-scripted" and DiscoveryScriptedPolicy.k == 4


class Driver:
    """Plays the investigation: applies each decision's effect on the fake facts and logs the actions."""

    def __init__(self, f: dict, *, root_after_data: str = "inadequate", children: bool = True,
                 offset_status: str = "scored") -> None:
        self.p, self.f, self.log = DiscoveryScriptedPolicy(), f, []
        self.root_after_data, self.children, self.offset_status = root_after_data, children, offset_status
        self.scores = 0

    def step(self) -> Decision:
        d = decide(self.p, self.f)
        self.log.append((d.action, d.arguments))
        f = self.f
        if d.action == "score_hypotheses" and len(f["discovery"]["nodes"]) == 1:
            self.scores += 1
            if self.scores > 1:  # the rescore after the data-first block
                score_root(f, adequate=self.root_after_data == "scored", status=self.root_after_data)
        elif d.action == "propose_model" and self.children:
            propose_and_score(f, offset_status=self.offset_status)
        elif d.action == "adopt":
            f["discovery"]["incumbent"] = {"id": d.arguments["node_id"], "name": "x", "adopted": True}
        elif d.action == "request_experiment":
            requested(f, d.arguments["experiment"])
        elif d.action == "rank_discriminating":
            f["discovery"]["design"] = [{"candidate": "pulse" if len(self.log) < 8 else "sine_slow",
                                         "score": 1.0, "discriminates": None, "cost_hours": 0.0}]
        return d

    def run(self, limit: int = 30) -> list:
        for _ in range(limit):
            if self.step().action == "stop":
                return self.log
        raise AssertionError("the policy did not stop")


def actions(log) -> list[str]:
    return [a for a, _ in log]


def test_inadequate_root_takes_data_first_then_discovers_and_claims_the_adopted_child():
    f = facts()
    drv = Driver(f)
    for expected in ("inspect_data", "optimize_parameters", "score_hypotheses"):
        assert drv.step().action == expected
    score_root(f, adequate=False)
    log = drv.run()
    assert actions(log) == [
        "inspect_data", "optimize_parameters", "score_hypotheses",
        "rank_discriminating", "request_experiment", "optimize_parameters", "score_hypotheses",  # data first
        "recall", "propose_model", "score_hypotheses", "adopt", "optimize_parameters",
        "rank_discriminating", "request_experiment", "test_claim", "optimize_parameters", "validate_predictions",
        "stop"]
    args = dict(zip(range(len(log)), (a for _, a in log)))
    assert args[4] == {"experiment": "pulse"} and args[13] == {"experiment": "sine_slow"}
    assert args[7]["query"].startswith("thermal_rc ") and args[8] == {"k": 4}  # OQ-10: one recall, then refine
    # highest belief among *scored* children: add_term has more belief but is inadequate (not adoptable)
    assert args[10] == {"node_id": OFFSET} and args[14] == {"node_id": OFFSET}
    assert log[-1] == ("stop", {"status": "validated", "summary": "discovery-scripted: claim the adopted structure",
                                "structure": OFFSET})
    assert f["budget"]["experiments_left"] == 1


def test_the_plan_does_not_read_the_claim_outcome():
    """Under ``null_claim`` the test never supports; the policy still claims and rule 9 demotes the stop."""
    def run(cumulative_e):
        f = facts()
        drv = Driver(f)
        for _ in range(3):
            drv.step()
        score_root(f, adequate=False)
        orig = drv.step

        def step():
            d = orig()
            if d.action == "test_claim":
                f["discovery"]["nodes"][1]["cumulative_e"] = cumulative_e
            return d
        drv.step = step
        return drv.run()

    assert run(0.0) == run(1e6)
    assert run(0.0)[-1][1]["structure"] == OFFSET


def test_a_clean_root_hands_over_to_the_calibration_script_at_once():
    f = facts()
    drv = Driver(f)
    for _ in range(3):
        drv.step()
    score_root(f, adequate=True)  # scored: adequate and identified
    f["fit"] = dict(CURRENT_FIT)
    mine = decide(drv.p, f)
    theirs, _ = ScriptedPolicy().decide(copy.deepcopy(f))
    assert mine.to_dict() == theirs.to_dict() and mine.action == "analyze_sensitivity"


def test_an_adequate_but_underdetermined_root_takes_data_then_the_calibration_script():
    f = facts()
    drv = Driver(f, root_after_data="scored")
    for _ in range(3):
        drv.step()
    score_root(f, adequate=True, status="underdetermined")
    for expected in ("rank_discriminating", "request_experiment", "optimize_parameters", "score_hypotheses"):
        assert drv.step().action == expected
    f["fit"] = dict(CURRENT_FIT)
    mine = decide(drv.p, f)
    theirs, _ = ScriptedPolicy().decide(copy.deepcopy(f))
    assert mine.to_dict() == theirs.to_dict()
    assert "propose_model" not in actions(drv.log)


def test_no_adequacy_verdict_is_not_a_pass_and_nothing_adoptable_takes_data_then_retries():
    """A root scored without an adequacy verdict goes to discovery; no adoptable child -> data, then adopt."""
    f = facts()
    drv = Driver(f, children=False)
    for _ in range(3):
        drv.step()
    score_root(f, adequate=None, status="scored")
    assert drv.step().action == "recall"
    assert drv.step().action == "propose_model"  # no data-first: the root is cleanly scored
    assert drv.step().action == "score_hypotheses"
    for expected in ("rank_discriminating", "request_experiment", "optimize_parameters"):
        assert drv.step().action == expected
    propose_and_score(f)  # the rescore on more data makes add_offset1 adoptable
    assert drv.step().action == "score_hypotheses"
    d = drv.step()
    assert d.action == "adopt" and d.arguments == {"node_id": OFFSET}
    assert actions(drv.run())[-1] == "stop" and drv.log[-1][1]["structure"] == OFFSET


def test_nothing_adoptable_after_the_data_block_ends_inconclusive():
    f = facts()
    drv = Driver(f, children=False)
    for _ in range(3):
        drv.step()
    score_root(f, adequate=False)
    log = drv.run()
    assert actions(log) == ["inspect_data", "optimize_parameters", "score_hypotheses", "rank_discriminating",
                            "request_experiment", "optimize_parameters", "score_hypotheses", "recall",
                            "propose_model", "score_hypotheses", "stop"]
    assert log[-1][1]["status"] == "inconclusive" and "structure" not in log[-1][1]


def test_one_experiment_left_skips_the_data_block():
    f = facts()
    f["budget"]["experiments_left"] = 1
    drv = Driver(f, children=False)
    for _ in range(3):
        drv.step()
    score_root(f, adequate=False)
    assert actions(drv.run())[3:] == ["recall", "propose_model", "score_hypotheses", "stop"]
    assert drv.log[-1][1]["status"] == "inconclusive"


def test_a_refused_adoption_ends_inconclusive():
    p, f = DiscoveryScriptedPolicy(), facts()
    f["budget"]["experiments_left"] = 1  # no data-first block
    for _ in range(3):
        decide(p, f)
    score_root(f, adequate=False)
    assert decide(p, f).action == "recall"
    decide(p, f)
    propose_and_score(f)
    decide(p, f)
    assert decide(p, f).action == "adopt"  # the investigation refuses: the incumbent stays the root
    d = decide(p, f)
    assert d.action == "stop" and d.arguments["status"] == "inconclusive"


def test_the_last_step_stops_inconclusive_instead_of_exhausting_the_budget():
    p = DiscoveryScriptedPolicy()
    d = decide(p, facts(steps_left=1))
    assert d.action == "stop" and d.arguments["status"] == "inconclusive"


@pytest.mark.parametrize("design, used, expected", [
    ([{"candidate": "sine_fast"}], [], "sine_fast"),
    ([{"candidate": "gone"}], [], "step_long"),  # not in the catalogue any more: fall back
    ([], ["step_long"], "pulse"),  # first unused in catalogue order (step_short is in the data)
])
def test_experiment_choice(design, used, expected):
    f = facts()
    f["discovery"]["design"] = design
    f["measurements"]["observations"] += [{"experiment": u, "split": "train", "n": 1, "missing": 0, "sigma": {}}
                                          for u in used]
    assert DiscoveryScriptedPolicy.experiment(f, f["discovery"]) == expected


def test_no_catalogue_skips_data_design_and_request():
    f = facts()
    f["catalog"] = []
    drv = Driver(f)
    for _ in range(3):
        drv.step()
    score_root(f, adequate=False)
    assert actions(drv.run())[3:] == ["recall", "propose_model", "score_hypotheses", "adopt", "optimize_parameters",
                                      "test_claim", "optimize_parameters", "validate_predictions", "stop"]


def test_without_discovery_it_is_the_calibration_script():
    """The bare arm: no discovery facts, so every decision is ScriptedPolicy's (detected from the facts)."""
    p, f = DiscoveryScriptedPolicy(), facts(discovery=False)
    for state in (dict(), dict(fit=dict(CURRENT_FIT))):
        f.update(state)
        mine, _ = p.decide(copy.deepcopy(f))
        theirs, _ = ScriptedPolicy().decide(copy.deepcopy(f))
        assert mine.to_dict() == theirs.to_dict()
    assert p.done == []

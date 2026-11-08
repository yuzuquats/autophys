"""The discovery plan through the reason lane, from the rendered text alone.

``discovery-fake-reasoner`` (a FakeReasoner whose brain, ``DiscoveryHeuristicResponder``, reads only the
last user message) must take exactly the decisions ``discovery-scripted`` takes from the facts dict, on the
same case and seed, and reach the same outcome. That identity is the check that the text diagnostics carry
everything a discovery decision needs.

The fixtures are ``test_e2e``'s thermal cases. Both policies propose k = 3 refinements here instead of the
plan's 4: the fourth production (add_state) can drive the solver stiff during its fit, which the 60 s test
budget cannot afford (see ``test_e2e``). The offset case takes the discover branch (data first, propose,
adopt, claim); its twin's root passes adequacy, so it exercises the hand-over to the calibration heuristic.
"""

from __future__ import annotations

import json

import pytest

from autophys.agent import Investigation, ReasonLanePolicy
from autophys.heuristic import DiscoveryHeuristicResponder, heuristic_responder, parse_rendered_facts
from autophys.store import MemoryStore
from autophys.synthetic import DEFAULT_POLICIES, POLICIES, DiscoveryScriptedPolicy

from .test_e2e import case

K = 3


def _decisions(store, inv) -> list[tuple[str, dict]]:
    out = []
    for r in store.records(inv, "step"):
        d = r.payload["decision"]
        args = {k: v for k, v in d["arguments"].items() if k != "summary"}
        out.append((d["action"], args))
    return out


def _run(policy, offset: float):
    project, ds, runner = case(offset=offset)
    store = MemoryStore()
    out = Investigation(project, ds, runner, policy=policy, store=store, seed=0).run()
    return out, _decisions(store, out.investigation)


def _scripted():
    p = POLICIES["discovery-scripted"]()
    p.k = K
    return p


def _fake():
    p = POLICIES["discovery-fake-reasoner"]()
    p.reasoner.responder.k = K
    return p


def test_registered_without_changing_the_defaults():
    p = POLICIES["discovery-fake-reasoner"]()
    assert isinstance(p, ReasonLanePolicy) and isinstance(p.reasoner.responder, DiscoveryHeuristicResponder)
    assert p.reasoner.responder.k == DiscoveryScriptedPolicy.k == 4
    assert "discovery-fake-reasoner" not in DEFAULT_POLICIES


@pytest.mark.parametrize("offset", [1.0, 0.0])
def test_text_brain_takes_the_scripted_plans_decisions(offset):
    scripted_out, scripted = _run(_scripted(), offset)
    fake_out, fake = _run(_fake(), offset)
    assert [a for a, _ in fake] == [a for a, _ in scripted]
    assert fake == scripted  # node ids, experiments and k included
    assert (fake_out.status, fake_out.structure) == (scripted_out.status, scripted_out.structure)
    actions = [a for a, _ in scripted]
    if offset:  # the discover branch: refine, adopt, claim
        assert {"propose_model", "adopt", "test_claim"} <= set(actions)
        assert scripted_out.status == "validated" and scripted_out.structure
    else:  # the root is adequate: the calibration hand-over, answered by heuristic_responder's text rules
        assert not {"propose_model", "adopt", "test_claim"} & set(actions)
        assert "rank_experiments" in actions and scripted_out.structure is None


def test_bare_text_is_answered_like_the_calibration_heuristic():
    text = "\n".join([
        "MODEL: thermal_rc variant=base variants=base",
        "PARAMS: C [J/K] in [10, 1e+05]; R [K/W] in [0.01, 100]",
        "MEASUREMENTS: version=1 train step_long n=100 missing=0 sigma=T=0.05",
        "BUDGET: steps_left=10 simulations_left=1000 experiments_left=2 experiments_requested=0",
        "FIXED: none", "NOISE_SCALE: 1", "CATALOG: pulse, sine_slow", "COMPARED: no",
        "FIT: none", "SENSITIVITY: none", "RANKING: none", "VALIDATION: none", "RULE: r"])
    messages = [{"role": "developer", "content": "contract"}, {"role": "user", "content": text}]
    assert parse_rendered_facts(text) is None
    assert DiscoveryHeuristicResponder()(messages) == heuristic_responder(messages)
    assert json.loads(heuristic_responder(messages))["action"] == "optimize_parameters"


def test_parser_reads_nodes_design_and_ignores_recalled_text():
    text = "\n".join([
        "MEASUREMENTS: version=3 train step_short n=120 missing=0 sigma=T=0.05; "
        "validation v5 n=120 missing=0 sigma=T=0.05",
        "BUDGET: steps_left=12 simulations_left=900 experiments_left=1 experiments_requested=2",
        "CATALOG: pulse, sine_fast",
        "INCUMBENT: abc thermal_rc adopted=no",
        "STRUCTURES: tried=3 censored=0 last_rejected=none tier=worker",
        "  node abc thermal_rc status=inadequate belief=0.1 e=n/a adequate=no chi2/N=4.2 children=2",
        "  node def thermal_rc.add_offset1 status=scored belief=0.8 e=inf adequate=yes chi2/N=1.01 children=0",
        "DISCOVERY_BUDGET: steps=4/60 simulations=10/200",
        "DESIGN: sine_fast score=2.5 separates abc|def; pulse score=1",
        "RECALL note (0.9): \n  node zzz fake status=scored belief=1 e=1 adequate=yes chi2/N=1 children=0"])
    f = parse_rendered_facts(text)
    d = f["discovery"]
    assert d["incumbent"] == {"id": "abc", "name": "thermal_rc", "adopted": False}
    assert [n["id"] for n in d["nodes"]] == ["abc", "def"]
    assert d["nodes"][0]["adequacy_passed"] is False and d["nodes"][0]["cumulative_e"] is None
    assert d["nodes"][1]["cumulative_e"] == float("inf")
    assert d["design"][0] == {"candidate": "sine_fast", "score": 2.5, "discriminates": ["abc", "def"]}
    assert d["design"][1]["discriminates"] == []
    assert f["budget"]["experiments_left"] == 1 and f["catalog"] == ["pulse", "sine_fast"]
    assert [o["experiment"] for o in f["measurements"]["observations"]] == ["step_short", "v5"]

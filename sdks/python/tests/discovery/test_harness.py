"""DiscoveryHarness through an Investigation that has not run: the rules it enforces, one at a time."""

from __future__ import annotations

import numpy as np
import pytest

from autophys.agent import Decision, Investigation, ScriptedPolicy, ToolError
from autophys.data import Dataset
from autophys.discovery.config import DiscoveryConfig
from autophys.discovery.grammar import PRODUCTION_COSTS
from autophys.discovery.harness import Refused
from autophys.models import thermal_rc
from autophys.project import Budgets, Project
from autophys.store import MemoryStore
from autophys.synthetic import NoiseModel, SyntheticRunner, observe
from autophys.workbook import WorkbookStore

TRUTH = {"C": 500.0, "R": 2.0}


def investigation(store, offset: float = 1.0, **cfg) -> Investigation:
    noise = NoiseModel({"T": 0.05}, bias={"T": offset} if offset else {})
    rng = np.random.default_rng([5, 1])
    ds = Dataset()
    ds.add(observe(thermal_rc, TRUTH, "step_long", noise, rng, split="train", name="step_long"))
    project = Project(name="h", simulator=thermal_rc, initial={"C": 300.0, "R": 1.0},
                      budgets=Budgets(max_experiments=2),
                      discovery=DiscoveryConfig(**{"score_starts": 1, **cfg}))
    inv = Investigation(project, ds, SyntheticRunner(thermal_rc, TRUTH, noise, seed=1), policy=ScriptedPolicy(),
                        store=store)
    for sim in inv.variants.values():
        sim.budget = inv.call_budget
    return inv


def act(inv: Investigation, action: str, **args):
    return inv._dispatch(Decision("h", [], action, args, "i"))


@pytest.fixture(params=["memory", "workbook"])
def store(request, tmp_path):
    if request.param == "memory":
        yield MemoryStore()
    else:
        with WorkbookStore(tmp_path / "wb.sqlite") as wb:
            yield wb


def test_root_is_registered_and_is_the_unadopted_working_model(store):
    inv = investigation(store)
    h = inv.discovery
    root = h.graph.node(h.root_id)
    assert root.status == "proposed" and root.alpha_share == pytest.approx(0.05)
    assert h.working_id() == h.root_id and h.graph.adopted() is None
    assert inv.model == h.model_key(h.root_id)
    events = [r.payload["event"] for r in store.records(inv.id, "hypothesis")]
    assert events[:2] == ["proposed", "registered"]
    f = inv.facts()["discovery"]
    assert f["incumbent"] == {"id": h.root_id, "name": "thermal_rc", "adopted": False}


def test_rules_in_order_score_propose_register_adopt_and_guard(store):
    inv = investigation(store)
    h = inv.discovery
    with pytest.raises(ToolError, match="score_hypotheses first"):
        act(inv, "propose_model", k=4)  # rule: the search policy scores before it expands
    scored = act(inv, "score_hypotheses")
    root = scored["scored"][0]
    assert root["status"] == "inadequate" and root["adequacy_passed"] is False  # rule 2
    with pytest.raises(ToolError, match="root"):
        act(inv, "test_claim", node_id=h.root_id)
    out = act(inv, "propose_model", k=3)  # k=4 adds add_state, whose fit can go stiff (slow)
    kids = out["proposed"]
    assert len(kids) == 3 and out["expanded"] == h.root_id
    assert {k["production"] for k in kids} == {"add_term", "change_exponent", "add_offset"}
    # rule 4: registered with a share of the parent's wealth before any scoring
    assert all(h.graph.node(k["id"]).status == "proposed" for k in kids)
    assert sum(k["alpha_share"] for k in kids) <= 0.05 + 1e-12
    assert h.budget.spent("openness") == 3
    with pytest.raises(ToolError, match="no score yet"):
        act(inv, "adopt", node_id=kids[0]["id"][:8])
    act(inv, "score_hypotheses")
    offset = next(k["id"] for k in kids if k["production"] == "add_offset")
    assert h.graph.node(offset).status == "scored"
    assert act(inv, "adopt", node_id=offset)["adopted"] == offset
    assert inv.model == h.model_key(offset) and "off_T" in inv.sim.params
    # rule 3: every train observation was seen while scoring: nothing is fresh for a claim
    with pytest.raises(ToolError, match="no observation is fresh"):
        act(inv, "test_claim", node_id=offset)
    # rule 9: adopted but never tested
    reasons = h.stop_reasons(offset, True)
    assert any("never tested" in r for r in reasons) and any("not supported" in r for r in reasons)
    assert not any("not the adopted" in r for r in reasons)
    assert any("not the adopted" in r for r in h.stop_reasons(h.root_id, True))
    # improvements #17: the proposed record carries each child's production cost, and a resume reads it back
    costs = {n.id: n.proposal.spec.production_cost for n in h.graph.nodes()}
    assert {k["id"]: costs[k["id"]] for k in kids} == {k["id"]: PRODUCTION_COSTS[k["production"]] for k in kids}
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy()).discovery
    assert {n.id: n.proposal.spec.production_cost for n in again.graph.nodes()} == costs


def test_outcome_names_the_structure_its_estimate_belongs_to(store):
    """OQ-8: an ``adopt`` without a refit leaves the previous structure's fit as the estimate, and the outcome says so."""
    import time as _time

    inv = investigation(store)
    h = inv.discovery
    act(inv, "optimize_parameters")
    act(inv, "score_hypotheses")
    kids = act(inv, "propose_model", k=3)["proposed"]
    act(inv, "score_hypotheses")
    offset = next(k["id"] for k in kids if k["production"] == "add_offset")
    before = inv._finish("inconclusive", ["probe"], _time.perf_counter())
    assert before.estimate_structure == h.root_id and before.estimate_current is True
    act(inv, "adopt", node_id=offset)
    stale = inv._finish("inconclusive", ["probe"], _time.perf_counter(), structure=offset)
    assert stale.estimate_structure == h.root_id and stale.estimate_current is False
    assert stale.model == h.model_key(offset) and "off_T" not in stale.estimate
    d = stale.to_dict()
    assert d["estimate_structure"] == h.root_id and d["estimate_current"] is False
    act(inv, "optimize_parameters")
    fresh = inv._finish("inconclusive", ["probe"], _time.perf_counter(), structure=offset)
    assert fresh.estimate_structure == offset and fresh.estimate_current is True and "off_T" in fresh.estimate


def test_fixed_openness_zero_refuses_structure_moves(store):
    inv = investigation(store, authorization="fixed:0")
    act(inv, "score_hypotheses")
    with pytest.raises(ToolError, match="structure move refused"):
        act(inv, "propose_model", k=2)
    adm = inv.discovery.step_trace()["admission"]
    assert adm["allowed"] is False and adm["move"] == "structure"


def test_measurement_becomes_a_pending_proposal(store):
    inv = investigation(store)
    out = act(inv, "propose_measurement", channel="Tcase", expression="0.5*T", unit="degC",
              settings={"kind": "step", "power": 10.0, "duration": 600.0, "rate": 0.2},
              description="case thermocouple")
    assert out["status"] == "proposed" and out["needs_approval"] is True
    assert inv.pending == out["proposal_id"] and inv.pending_experiment == "measurement:Tcase"
    rec = [r.payload for r in store.records(inv.id, "proposal")][-1]
    assert rec["experiment"] == "measurement:Tcase" and rec["settings"]["observable"]["channel"] == "Tcase"
    with pytest.raises(ToolError, match="already observed"):
        act(inv, "propose_measurement", channel="T", expression="T", unit="degC", settings={})


def test_escalate_recall_and_unknown_nodes(store):
    inv = investigation(store)
    esc = act(inv, "escalate", reason="stuck")
    assert esc["policy"] == "triggered" and esc["tier"] in ("worker", "supervisor")
    assert set(esc["triggers"]) >= {"adequacy_failed", "steps_without_belief_change"}
    assert inv.discovery.step_trace()["escalation"]["reason"] == "stuck"
    assert act(inv, "recall", query="offset")["notes"] == []
    with pytest.raises(ToolError, match="unknown node"):
        act(inv, "adopt", node_id="zzzzzzzz")


def test_memory_graph_cannot_resume():
    inv = investigation(MemoryStore(), graph="memory")
    assert inv.discovery.graph.__class__.__name__ == "MemoryGraph"
    with pytest.raises(Exception, match="cannot be resumed"):
        Investigation.resume(inv.project, inv.store, inv.id, policy=ScriptedPolicy())


def test_openness_meter_caps_the_batch_then_exhausts(store):
    from autophys.discovery.types import BudgetExhausted

    inv = investigation(store, limits={"openness": 2})
    act(inv, "score_hypotheses")
    assert len(act(inv, "propose_model", k=4)["proposed"]) == 2
    assert inv.discovery.budget.spent("openness") == 2
    with pytest.raises(BudgetExhausted, match="openness budget is spent"):
        act(inv, "propose_model", k=1)


def test_refused_is_a_discovery_error():
    from autophys.discovery.types import DiscoveryError

    assert issubclass(Refused, DiscoveryError)



def _scored_offset(inv):
    act(inv, "score_hypotheses")
    kids = act(inv, "propose_model", k=3)["proposed"]
    act(inv, "score_hypotheses")
    return next(k["id"] for k in kids if k["production"] == "add_offset")


@pytest.mark.parametrize("adopt", [False, True])
def test_comparing_models_exposes_fit_data(store, adopt):
    inv = investigation(store)
    offset = _scored_offset(inv)
    act(inv, "adopt", node_id=offset)
    act(inv, "request_experiment", experiment="pulse")
    act(inv, "compare_models", adopt=adopt)
    with pytest.raises(ToolError, match="no observation is fresh"):
        act(inv, "test_claim", node_id=offset)


def test_discovery_scoring_and_claim_prediction_use_fixed_parameters(store):
    from autophys.discovery.evidence import gaussian_log_likelihood

    truth = {"C": 500.0, "R": 1.0}
    noise = NoiseModel({"T": 0.05}, bias={"T": 1.0})
    data = Dataset([observe(thermal_rc, truth, "step_long", noise, np.random.default_rng(5), split="train")])
    project = Project(name="fixed discovery", simulator=thermal_rc, initial=truth,
                      discovery=DiscoveryConfig(score_starts=1))
    inv = Investigation(project, data, SyntheticRunner(thermal_rc, truth, noise, seed=1), free=["C"], store=store)
    h = inv.discovery
    offset = _scored_offset(inv)
    root, child = h.graph.node(h.root_id), h.graph.node(offset)
    assert root.evidence.n_params == 1 and set(root.evidence.params) == {"C"}
    assert child.evidence.n_params == 2 and set(child.evidence.params) == {"C", "off_T"}
    assert child.evidence.params["off_T"] == pytest.approx(1.0, abs=0.05)
    act(inv, "request_experiment", experiment="pulse")
    pulse = inv.dataset.split("train")[-1:]
    result = act(inv, "test_claim", node_id=offset)
    root_prediction = h.raw_grammar.compile(root.proposal.spec).with_fixed(**inv.fixed)
    child_prediction = h.raw_grammar.compile(child.proposal.spec).with_fixed(**inv.fixed)
    expected = gaussian_log_likelihood(child_prediction, child.evidence.params, pulse)
    expected -= gaussian_log_likelihood(root_prediction, root.evidence.params, pulse)
    assert result["e_value"] == pytest.approx(float(np.exp(np.clip(expected, -700, 700))))


def test_claim_alpha_replays_without_its_step_record(store):
    inv = investigation(store)
    offset = _scored_offset(inv)
    act(inv, "request_experiment", experiment="pulse")
    act(inv, "test_claim", node_id=offset)
    spent = inv.discovery.budget.spent("alpha")
    assert spent > 0
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    assert again.discovery.budget.spent("alpha") == spent


def test_failed_claim_write_leaves_alpha_available_for_retry(store, monkeypatch):
    from autophys.store import StoreError

    inv = investigation(store)
    offset = _scored_offset(inv)
    act(inv, "request_experiment", experiment="pulse")
    h = inv.discovery

    def reject(*args, **kwargs):
        raise StoreError("claim write rejected")

    with monkeypatch.context() as m:
        m.setattr(h.graph, "attach_claim", reject)
        with pytest.raises(StoreError, match="claim write rejected"):
            h.test_claim(offset, inv.dataset.split("train"), 0)
    assert h.budget.spent("alpha") == 0
    assert not h.graph.node(offset).claims
    assert act(inv, "test_claim", node_id=offset)["supported"]
    assert h.budget.spent("alpha") == pytest.approx(h.graph.node(offset).alpha_share)
    act(inv, "request_experiment", experiment="sine_fast")
    assert act(inv, "test_claim", node_id=offset)["supported"]
    assert [c.alpha_spent for c in h.graph.node(offset).claims] == [h.budget.spent("alpha"), 0]


@pytest.mark.parametrize(("search", "max_children"), [("linear", 1), ("best_first", 2)])
def test_proposal_batch_respects_remaining_child_capacity(search, max_children):
    inv = investigation(MemoryStore(), search=search, max_children=max_children)
    h = inv.discovery
    act(inv, "score_hypotheses")
    result = act(inv, "propose_model", k=4)
    assert len(result["proposed"]) == len(h.graph.children(h.root_id)) == max_children
    assert h.budget.spent("openness") == max_children


@pytest.mark.parametrize("free", [None, ["C"]])
def test_initial_working_model_has_the_simulation_timeout(free):
    inv = investigation(MemoryStore(), simulation_timeout_s=7)
    inv = Investigation(inv.project, inv.dataset, inv.runner, free=free)
    assert inv.sim.timeout_guard is not None
    assert inv.sim.timeout_guard.limit == 7
    assert inv.sim.budget is inv.call_budget


def test_retiring_a_scoring_failure_does_not_change_up_to_date_count(monkeypatch):
    from autophys.discovery.types import DiscoveryError

    inv = investigation(MemoryStore())
    h = inv.discovery
    act(inv, "score_hypotheses")
    child, = act(inv, "propose_model", k=1)["proposed"]
    compile_spec = h.grammar.compile

    def fail_child(spec, *args, **kwargs):
        if spec.name == child["name"]:
            raise DiscoveryError("child cannot be simulated")
        return compile_spec(spec, *args, **kwargs)

    monkeypatch.setattr(h.grammar, "compile", fail_child)
    result = act(inv, "score_hypotheses")
    assert result["scored"][0]["status"] == "retired"
    assert result["up_to_date"] == 1


def test_proposal_spend_survives_missing_step(store):
    from autophys.discovery.types import BudgetExhausted

    inv = investigation(store, limits={"openness": 3})
    act(inv, "score_hypotheses")
    batch = act(inv, "propose_model", k=3)["proposed"]
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    assert again.discovery.budget.spent("openness") == 3
    assert all(again.discovery.graph.node(item["id"]).null_id == inv.discovery.root_id for item in batch)
    with pytest.raises(BudgetExhausted, match="openness budget is spent"):
        act(again, "propose_model", k=3)


def test_proposal_registration_and_children_commit_together(store, monkeypatch):
    from autophys.store import StoreError

    inv = investigation(store)
    act(inv, "score_hypotheses")
    append = store.append_batch

    def interrupt(inv_id, items):
        if any(kind == "hypothesis" and p["event"] == "registered" for kind, p, *_ in items):
            raise StoreError("interrupted before registration")
        return append(inv_id, items)

    with monkeypatch.context() as m:
        m.setattr(store, "append_batch", interrupt)
        with pytest.raises(StoreError, match="interrupted before registration"):
            act(inv, "propose_model", k=3)
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    assert not again.discovery.graph.children(again.discovery.root_id)
    assert again.discovery.budget.spent("openness") == 0
    retried = act(again, "propose_model", k=3)["proposed"]
    assert [item["alpha_share"] for item in retried] == pytest.approx([0.05 / 12] * 3)


@pytest.mark.parametrize("action", ["inspect_data", "analyze_sensitivity", "rank_experiments",
                                   "proposal_outlook", "rank_discriminating", "propose_measurement"])
def test_tool_reads_block_claim_on_a_nonworking_node(store, action):
    inv = investigation(store)
    offset = _scored_offset(inv)
    # The working root owns the fit and the child is the prospective claimant.
    act(inv, "optimize_parameters")
    act(inv, "request_experiment", experiment="pulse")
    if action == "proposal_outlook":
        inv.proposal_outlook("pulse", inv.sim.experiment("pulse"))
    elif action == "propose_measurement":
        act(inv, action, channel="Tcase", expression="0.5*T", unit="degC",
            settings={"kind": "step", "power": 10.0, "duration": 600.0, "rate": 0.2})
    else:
        act(inv, action)
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    with pytest.raises(ToolError, match="no observation is fresh"):
        act(again, "test_claim", node_id=offset)


@pytest.mark.parametrize("action", ["optimize_parameters", "compare_models", "score_hypotheses"])
def test_interrupted_fit_exposes_observations_before_calling_scorer(store, action, monkeypatch):
    from autophys.simulator import SimulationBudgetExceeded

    inv = investigation(store)
    offset = _scored_offset(inv)
    act(inv, "request_experiment", experiment="pulse")

    def interrupt(*args, **kwargs):
        raise SimulationBudgetExceeded("interrupted after reading train")

    with monkeypatch.context() as m:
        m.setattr("autophys.agent.fit", interrupt)
        m.setattr(type(inv.discovery.scorer), "score", interrupt)
        with pytest.raises(SimulationBudgetExceeded, match="interrupted"):
            act(inv, action)
    with pytest.raises(ToolError, match="no observation is fresh"):
        act(inv, "test_claim", node_id=offset)


def test_partial_expansion_uses_the_next_unique_refinements():
    inv = investigation(MemoryStore(), max_children=4)
    h = inv.discovery
    act(inv, "score_hypotheses")
    first = act(inv, "propose_model", k=2)["proposed"]
    act(inv, "score_hypotheses")
    again = Investigation.resume(inv.project, inv.store, inv.id, policy=ScriptedPolicy())
    second = act(again, "propose_model", k=4)["proposed"]
    assert len(second) == 2
    assert {p["id"] for p in first}.isdisjoint(p["id"] for p in second)
    assert len(again.discovery.graph.children(h.root_id)) == 4


def test_adopted_handoff_drives_experiment_outlook(store, monkeypatch):
    from autophys.agent import ProposalRunner

    inv = investigation(store)
    act(inv, "optimize_parameters")
    act(inv, "analyze_sensitivity")
    offset = _scored_offset(inv)
    act(inv, "adopt", node_id=offset)
    again = Investigation.resume(inv.project, store, inv.id, runner=ProposalRunner(), policy=ScriptedPolicy())
    handoff = again.discovery.graph.handoff()
    from autophys import agent

    original = agent.outlook

    def check(sim, params, *args, **kwargs):
        assert params == handoff["params"]
        assert kwargs["J0"] is None
        return original(sim, params, *args, **kwargs)

    monkeypatch.setattr(agent, "outlook", check)
    assert act(again, "request_experiment", experiment="pulse")["status"] == "proposed"


def test_proposer_reasoner_error_records_step_and_outcome(store):
    from autophys.reasoner import ReasonerError

    inv = investigation(store)

    class FailingProposer:
        id = "reasoner"

        def propose(self, *args, **kwargs):
            raise ReasonerError("offline proposer failure")

    class Policy:
        def decide(self, facts):
            return Decision("h", [], "propose_model", {"k": 1}, "i"), {}

    act(inv, "score_hypotheses")
    inv.discovery.proposer = FailingProposer()
    inv.policy = Policy()
    out = inv.run()
    assert out.status == "failed"
    steps = inv.records("step")
    assert len(steps) == 1
    assert "offline proposer failure" in steps[0].payload["result"]["error"]
    assert inv.records("outcome")[-1].payload["status"] == "failed"


def test_interrupted_step_records_actual_simulations(store, monkeypatch):
    from autophys.store import StoreError

    inv = investigation(store)
    append = store.append

    class Policy:
        def decide(self, facts):
            return Decision("h", [], "optimize_parameters", {}, "i"), {}

    def interrupt(inv_id, kind, *args, **kwargs):
        if kind == "step":
            raise StoreError("interrupted before the step result")
        return append(inv_id, kind, *args, **kwargs)

    inv.policy = Policy()
    with monkeypatch.context() as m:
        m.setattr(store, "append", interrupt)
        with pytest.raises(StoreError, match="interrupted"):
            inv.run()
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    assert again.steps == again.discovery.budget.spent("steps") == 1
    assert again.simulations == again.discovery.budget.spent("simulations") == inv.simulations > 0


def test_attach_data_replays_cost_without_a_step(store):
    from dataclasses import replace
    from autophys.agent import ProposalRunner

    base = investigation(store)
    project = replace(base.project, catalog={"pulse": {"cost_hours": 2}, "step_long": {"cost_hours": 0}},
                      discovery=DiscoveryConfig(limits={"experiment_hours": 2}))
    inv = Investigation(project, base.dataset, ProposalRunner(), store=store, policy=ScriptedPolicy())
    proposal = act(inv, "request_experiment", experiment="pulse")["proposal_id"]
    inv.approve(proposal)
    inv.attach_data(proposal, base.runner.run("pulse"))
    again = Investigation.resume(project, store, inv.id, policy=ScriptedPolicy())
    assert again.test_hours_used == 2
    assert inv.discovery.budget.spent("experiment_hours") == again.discovery.budget.spent("experiment_hours") == 2
    assert "pulse" not in again.available_experiments()


def test_validation_and_sensitivity_use_the_adopted_handoff(store):
    inv = investigation(store)
    act(inv, "optimize_parameters")
    act(inv, "analyze_sensitivity")
    offset = _scored_offset(inv)
    act(inv, "adopt", node_id=offset)
    report = act(inv, "analyze_sensitivity")
    assert set(report["identified"] + report["non_identified"]) == set(inv.sim.params)
    assert "off_T" in inv.sim.param_names
    validation = inv.runner.run("pulse")
    validation.split = "validation"
    inv.dataset.add(validation)
    result = act(inv, "validate_predictions")
    assert result["available"] and result["rmse"] < 0.08
    # A handoff diagnostic must not satisfy the separate fit requirement.
    assert inv.validation_fit != inv.fit_id


def test_rank_right_after_adopt_uses_the_adopted_structure(store):
    """R4-1: adopting changes the model without a fit; the cached root Jacobian must not be reused."""
    inv = investigation(store)
    act(inv, "optimize_parameters", n_starts=1)
    act(inv, "analyze_sensitivity")
    offset = _scored_offset(inv)
    act(inv, "adopt", node_id=offset)
    result = act(inv, "rank_experiments")  # reused the root's 2-parameter Jacobian before R4-1
    assert result["ranking"]
    assert inv.jac.shape[1] == len(inv.sim.param_names) and inv.sens_model == inv.model
    assert inv._sensitivity_at_estimate() and inv.facts()["sensitivity"]["current"] is False  # a handoff, not a fit
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    assert again.sens_model == inv.sens_model and again._sensitivity_at_estimate()
    np.testing.assert_array_equal(again.jac, inv.jac)


def test_handle_continues_after_another_handle_attaches(store):
    """R4-2: after wait adopts another writer's attachment, the harness and the investigation share one Dataset."""
    from autophys.agent import ProposalRunner

    base = investigation(store)
    synth = base.runner
    inv = Investigation(base.project, base.dataset, ProposalRunner(), policy=ScriptedPolicy(), store=store)
    caller_dataset = inv.dataset
    _scored_offset(inv)
    act(inv, "optimize_parameters", n_starts=1)
    act(inv, "request_experiment", experiment="pulse")
    pid = inv.pending
    other = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    other.approve(pid)
    other.attach_data(pid, synth.run("pulse"))
    assert inv.wait_for_approval(timeout=1, interval=0, sleep=lambda s: None)["status"] == "data_attached"
    act(inv, "request_experiment", experiment="step_long")
    pid2 = inv.pending
    inv.approve(pid2)
    inv.attach_data(pid2, synth.run("step_long"))
    act(inv, "optimize_parameters", n_starts=1)
    act(inv, "analyze_sensitivity")
    assert inv.sens_version == inv.dataset.version
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())  # StoreError before R4-2
    assert again.sens_version == inv.dataset.version == again.dataset.version
    assert again.facts()["sensitivity"] == inv.facts()["sensitivity"]
    assert inv.dataset is caller_dataset and inv.discovery.dataset is inv.dataset


@pytest.mark.parametrize("action", ["validate_predictions", "optimize_parameters", "plot"])
def test_validation_curve_and_plot_reads_are_exposed(store, action):
    from autophys.discovery.types import observation_id

    inv = investigation(store)
    act(inv, "optimize_parameters")
    validation = inv.runner.run("pulse")
    validation.split = "validation"
    inv.dataset.add(validation)
    inv._record_measurement(validation)
    if action == "plot":
        inv.policy.render_images = True
        act(inv, "optimize_parameters")
        assert inv.plot_refs
    else:
        act(inv, action)
    h = inv.discovery
    assert observation_id(validation) in h.ledger.seen(h.root_id)


def test_claim_bank_is_shared_between_siblings(store):
    inv = investigation(store)
    act(inv, "score_hypotheses")
    kids = act(inv, "propose_model", k=3)["proposed"]
    act(inv, "score_hypotheses")
    offset = next(k["id"] for k in kids if k["production"] == "add_offset")
    other = next(k["id"] for k in kids if k["production"] != "add_offset")
    act(inv, "request_experiment", experiment="pulse")
    act(inv, "test_claim", node_id=offset)
    with pytest.raises(ToolError, match="no observation is fresh"):
        act(inv, "test_claim", node_id=other)


def test_score_interrupted_at_adequacy_does_not_commit_partial_assessment(store, monkeypatch):
    from autophys.simulator import SimulationBudgetExceeded

    inv = investigation(store)
    h = inv.discovery

    def interrupt(*args, **kwargs):
        raise SimulationBudgetExceeded("interrupted during adequacy")

    with monkeypatch.context() as m:
        m.setattr(type(h.adequacy), "check", interrupt)
        with pytest.raises(SimulationBudgetExceeded, match="interrupted"):
            act(inv, "score_hypotheses")
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    assert again.discovery.graph.node(h.root_id).evidence is None
    assert act(again, "score_hypotheses")["scored"][0]["status"] == "inadequate"


def test_claim_checks_alpha_before_reading_observations(store, monkeypatch):
    from autophys.discovery.types import BudgetExhausted

    inv = investigation(store, limits={"alpha": 0.00001})
    offset = _scored_offset(inv)
    act(inv, "request_experiment", experiment="pulse")
    h = inv.discovery

    def unexpected(*args, **kwargs):
        pytest.fail("claim read data after exhausting alpha")

    monkeypatch.setattr(type(h.claim), "_log_lr", unexpected)
    with pytest.raises(BudgetExhausted, match="alpha"):
        act(inv, "test_claim", node_id=offset)


def test_reasoner_batch_filters_known_and_repeated_structures_before_taking_k(store):
    from autophys.discovery.proposer import ReasonerProposer
    from autophys.reasoner import FakeReasoner

    inv = investigation(store)
    h = inv.discovery
    act(inv, "score_hypotheses")
    old, = act(inv, "propose_model", k=1)["proposed"]
    refinements = h.raw_grammar.refinements(h.root_spec)
    old_spec = h.graph.node(old["id"]).proposal.spec
    candidates = [s for s, _, _ in refinements if h.raw_grammar.canonical(s) != h.raw_grammar.canonical(old_spec)]
    reply = FakeReasoner(lambda _: {"proposals": [{"text": s.text}
                                                  for s in [old_spec, candidates[0], candidates[0], candidates[1]]]})
    proposer = ReasonerProposer(reply)
    picked, rejected, _ = proposer.propose(h.graph.snapshot(), h.root_id, None, 2, grammar=h.raw_grammar)
    assert [p.spec.text for p in picked] == [s.text for s in candidates[:2]]
    assert rejected == []


def test_claim_and_support_verdict_commit_together(store, monkeypatch):
    from autophys.store import StoreError

    inv = investigation(store)
    offset = _scored_offset(inv)
    act(inv, "request_experiment", experiment="pulse")
    append = store.append_batch

    def interrupt(inv_id, items):
        if any(kind == "hypothesis" and p["event"] == "verdict" for kind, p, *_ in items):
            raise StoreError("interrupted at supporting verdict")
        return append(inv_id, items)

    with monkeypatch.context() as m:
        m.setattr(store, "append_batch", interrupt)
        with pytest.raises(StoreError, match="interrupted"):
            act(inv, "test_claim", node_id=offset)
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    assert again.discovery.budget.spent("alpha") == 0
    assert not again.discovery.graph.node(offset).claims
    assert act(again, "test_claim", node_id=offset)["supported"]


def test_direct_measurement_preserves_requested_catalog_cost_on_resume(store):
    from dataclasses import replace

    base = investigation(store)
    project = replace(base.project, catalog={"pulse": {"cost_hours": 2, "max_runs": 1}},
                      discovery=DiscoveryConfig(limits={"experiment_hours": 2}))

    class LabRunner:
        def run(self, requested):
            obs = base.runner.run(requested)
            obs.experiment = "lab:run-17"
            return obs

    inv = Investigation(project, base.dataset, LabRunner(), store=store, policy=ScriptedPolicy())
    act(inv, "request_experiment", experiment="pulse")
    again = Investigation.resume(project, store, inv.id, policy=ScriptedPolicy())
    assert again.test_hours_used == again.discovery.budget.spent("experiment_hours") == 2
    assert again.runs_per_experiment == {"pulse": 1}
    assert "pulse" not in again.available_experiments()


@pytest.mark.parametrize("discovery_enabled", [False, True])
def test_provider_budget_refusal_finishes_without_escaping(store, discovery_enabled):
    from dataclasses import replace

    from autophys.agent import ReasonLanePolicy
    from autophys.reasoner import BudgetError

    base = investigation(store)

    class UnfundedReasoner:
        def complete(self, *args, **kwargs):
            raise BudgetError("provider refused with HTTP 402")

    project = base.project if discovery_enabled else replace(base.project, discovery=None)
    inv = Investigation(project, base.dataset, base.runner, store=store,
                        policy=ReasonLanePolicy(UnfundedReasoner()))
    assert inv.run().status == "failed"
    assert len(inv.records("step")) == 1
    assert "402" in inv.records("step")[0].payload["error"]
    assert inv.records("outcome")[-1].payload["status"] == "failed"


def test_resume_retains_an_already_recorded_openness_overrun(store):
    from autophys.discovery.types import BudgetExhausted

    inv = investigation(store, limits={"openness": 1})
    h = inv.discovery
    act(inv, "score_hypotheses")
    # A prior release could have registered more children after forgetting
    # earlier spend. Replay must recover what was committed before refusing more.
    snapshot = h.graph.snapshot()
    proposals, _, _ = h.proposer.propose(snapshot, h.root_id, None, 2, grammar=h.raw_grammar)
    committed = h.graph.add_batch([(p, h.raw_grammar.canonical(p.spec)) for p in proposals])
    for node_id in committed:
        h.graph.register(node_id, h.root_id, h.claim.register(node_id, h.root_id, len(committed)))
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    assert again.discovery.budget.spent("openness") == 2
    with pytest.raises(BudgetExhausted, match="openness budget is spent"):
        act(again, "propose_model", k=1)

def test_reimported_measurement_is_not_fresh(store):
    from dataclasses import replace

    inv = investigation(store)
    offset = _scored_offset(inv)
    act(inv, "request_experiment", experiment="pulse")
    act(inv, "inspect_data")
    pulse = inv.dataset.split("train")[-1]
    imported = replace(pulse, meta={"import_batch": ["new"]}, source="csv")
    inv.dataset.add(imported)
    inv._record_measurement(imported)
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    with pytest.raises(ToolError, match="no observation is fresh"):
        act(again, "test_claim", node_id=offset)


@pytest.mark.parametrize("action", [
    "analyze_sensitivity", "optimize_parameters", "compare_models",
    "rank_experiments", "validate_predictions", "rank_discriminating",
])
def test_later_measurement_preserves_recorded_diagnostics_and_claim_admission(store, action):
    from dataclasses import replace

    inv = investigation(store)
    inv.project.analysis = replace(inv.project.analysis, identify_every_fit=True)
    # Pin the option in the investigation record by starting a new investigation.
    inv = Investigation(inv.project, inv.dataset, inv.runner, policy=ScriptedPolicy(), store=store)
    offset = _scored_offset(inv)
    act(inv, "optimize_parameters", n_starts=1)
    act(inv, action)
    jac = inv.jac.copy()
    act(inv, "request_experiment", experiment="pulse")
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    assert np.array_equal(again.jac, jac)
    for key in ("fit", "sensitivity", "ranking", "validation"):
        assert again.facts()[key] == inv.facts()[key]
    assert again.facts()["discovery"]["design"] == inv.facts()["discovery"]["design"]
    train = inv.dataset.split("train")
    fresh = inv.discovery.ledger.fresh_for(offset, train)
    assert len(fresh) == 1
    from autophys.discovery.types import observation_id
    assert act(again, "test_claim", node_id=offset)["fresh"] == [observation_id(fresh[0])]


def test_cached_facts_and_record_views_do_not_alias_live_state(store):
    inv = investigation(store)
    act(inv, "optimize_parameters", n_starts=1)
    result = act(inv, "analyze_sensitivity")
    facts = inv.facts()
    before = inv.facts()
    facts["measurements"]["observations"][0]["sigma"]["T"] = 50
    facts["fit"]["at_bounds"].append("injected")
    facts["sensitivity"]["identified"].clear()
    result["non_identified"].append("injected")
    inv.records("measurement")[0].payload["observation"]["settings"]["power"] = 500
    assert inv.facts() == before
    assert store.verify(inv.id)


def test_replay_of_the_outcome_cannot_recompute_on_a_later_measurement(store):
    import time

    inv = investigation(store)
    offset = _scored_offset(inv)
    act(inv, "optimize_parameters", n_starts=1)
    act(inv, "analyze_sensitivity")
    jac = inv.jac.copy()
    act(inv, "request_experiment", experiment="pulse")
    inv._finish("inconclusive", [], time.perf_counter())
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    np.testing.assert_array_equal(again.jac, jac)
    assert again.sens_version < again.dataset.version
    assert act(again, "test_claim", node_id=offset)["supported"]


def test_replay_restores_handoff_diagnostics_without_using_the_root_fit(store):
    inv = investigation(store)
    offset = _scored_offset(inv)
    act(inv, "optimize_parameters", n_starts=1)
    act(inv, "adopt", node_id=offset)
    act(inv, "analyze_sensitivity")
    jac = inv.jac.copy()
    act(inv, "request_experiment", experiment="pulse")
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    assert again.model != again.fit_model
    np.testing.assert_array_equal(again.jac, jac)
    assert again.facts()["sensitivity"] == inv.facts()["sensitivity"]
    assert act(again, "test_claim", node_id=offset)["supported"]


def test_failed_diagnostic_write_does_not_lose_exposure_or_install_a_cache(store, monkeypatch):
    inv = investigation(store)
    offset = _scored_offset(inv)
    act(inv, "optimize_parameters", n_starts=1)
    act(inv, "analyze_sensitivity")
    old_jac = inv.jac.copy()
    act(inv, "request_experiment", experiment="pulse")

    def interrupt(*args, **kwargs):
        raise InterruptedError("diagnostic write interrupted")

    with monkeypatch.context() as m:
        m.setattr(inv.discovery.graph, "record_diagnostic", interrupt)
        with pytest.raises(InterruptedError):
            act(inv, "analyze_sensitivity")

    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    for current in (inv, again):
        np.testing.assert_array_equal(current.jac, old_jac)
        with pytest.raises(ToolError, match="no observation is fresh"):
            act(current, "test_claim", node_id=offset)


def test_mutating_every_investigation_view_leaves_the_record_intact(store):
    import time
    from autophys.agent import ProposalRunner
    from .test_graph import _mutate_tree

    inv = investigation(store)
    fit_result = act(inv, "optimize_parameters", n_starts=1)
    sensitivity = act(inv, "analyze_sensitivity")
    ranking = act(inv, "rank_experiments")
    validation = act(inv, "validate_predictions")
    inv.runner = ProposalRunner()
    pending = act(inv, "request_experiment", experiment="pulse")
    proposal = inv.proposal(pending["proposal_id"])
    outcome = inv._finish("awaiting_data", [], time.perf_counter())
    before = inv.facts()
    record_bytes = [r.to_dict() for r in inv.records()]
    for value in (fit_result, sensitivity, ranking, validation, proposal, outcome, inv.facts(), inv.records()):
        _mutate_tree(value)
        assert inv.facts() == before
        assert [r.to_dict() for r in inv.records()] == record_bytes
        assert inv.outcome.status == "awaiting_data"
        assert store.verify(inv.id) and inv.discovery.graph.verify()

def test_outlook_uses_the_same_rank_criterion_and_recorded_inputs_after_resume(store):
    from autophys.agent import ProposalRunner

    inv = investigation(store)
    act(inv, "optimize_parameters", n_starts=1)
    act(inv, "rank_experiments", criterion="d_opt")
    inv.runner = ProposalRunner()
    pending = act(inv, "request_experiment", experiment="pulse")
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    assert again.proposal(pending["proposal_id"]) == inv.proposal(pending["proposal_id"])
    assert again.ranking_criterion == inv.ranking_criterion == "d_opt"
    assert again.proposal_outlook("pulse", again.sim.experiment("pulse"))[:2] == inv.proposal_outlook(
        "pulse", inv.sim.experiment("pulse"))[:2]


def test_failed_adequacy_retries_and_blocks_stopping_live_and_after_resume(store, monkeypatch):
    from autophys.simulator import SimulationTimeout

    inv = investigation(store)
    offset = _scored_offset(inv)
    act(inv, "adopt", node_id=offset)
    act(inv, "request_experiment", experiment="pulse")
    assert act(inv, "test_claim", node_id=offset)["supported"]
    h = inv.discovery
    assert h.graph.node(offset).adequacy.passed

    def timeout(*args, **kwargs):
        raise SimulationTimeout("injected check timeout")

    with monkeypatch.context() as m:
        m.setattr(type(h.adequacy), "check", timeout)
        rows = act(inv, "score_hypotheses")["scored"]
        assert any(row["id"] == offset and row["adequacy_error"] for row in rows)
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    for current in (inv, again):
        h = current.discovery
        assert any("adequacy" in reason for reason in h.stop_reasons(offset, identified_ok=True))
    assert offset in {row["id"] for row in act(again, "score_hypotheses")["scored"]}


@pytest.mark.parametrize("event", ["scored", "adequacy", "verdict"])
@pytest.mark.parametrize("failure", ["SimulationTimeout", "BudgetExhausted", "KeyboardInterrupt"])
def test_interrupting_any_assessment_write_rolls_back_and_retries(store, monkeypatch, event, failure):
    from dataclasses import replace
    from autophys.discovery.harness import observation_id
    from autophys.discovery.types import Adequacy, BudgetExhausted
    from autophys.simulator import SimulationTimeout
    from .test_graph import evidence

    inv = investigation(store)
    h = inv.discovery
    root = h.root_id
    initial = evidence(root, tuple(observation_id(o) for o in inv.dataset))
    h.graph.attach_assessment(root, initial, Adequacy(root, True, 0.5, 0.5, "chi2", initial.observation_ids), None)
    before = h.graph.node(root)
    act(inv, "request_experiment", experiment="pulse")

    def score(spec, sim, train, **kwargs):
        return replace(initial, observation_ids=tuple(map(observation_id, train)), params={"C": 500.0, "R": 2.0})

    def check(spec, sim, params, train, **kwargs):
        return Adequacy(root, False, 1.0, 0.0, "chi2", tuple(map(observation_id, train)))

    monkeypatch.setattr(h.scorer, "score", score)
    monkeypatch.setattr(h.adequacy, "check", check)
    method = "_append_locked" if isinstance(store, MemoryStore) else "_append_tx"
    append = getattr(store, method)
    error = {"SimulationTimeout": SimulationTimeout, "BudgetExhausted": BudgetExhausted,
             "KeyboardInterrupt": KeyboardInterrupt}[failure]

    def interrupt(*args, **kwargs):
        record = append(*args, **kwargs)
        if record.kind == "hypothesis" and record.payload["event"] == event:
            raise error("interrupted after writing " + event)
        return record

    with monkeypatch.context() as m:
        m.setattr(store, method, interrupt)
        with pytest.raises(error):
            act(inv, "score_hypotheses")
    again = Investigation.resume(inv.project, store, inv.id, policy=ScriptedPolicy())
    for current in (inv, again):
        assert current.discovery.graph.node(root) == before
        assert current.discovery.graph.verify()
    monkeypatch.setattr(again.discovery.scorer, "score", score)
    monkeypatch.setattr(again.discovery.adequacy, "check", check)
    assert act(again, "score_hypotheses")["scored"][0]["status"] == "inadequate"

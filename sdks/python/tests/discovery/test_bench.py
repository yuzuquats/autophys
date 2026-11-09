"""The bench seam: arms, isolation, frozen reasoner, equal budgets, endpoint and protocol (no study runs)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from autophys import backtest as bt
from autophys.discovery import bench
from autophys.discovery.bench import (ARMS, FULL, BenchEnvironment, BenchError, CaseTruth, CorpusEntry, EndpointRow,
                                      bootstrap_difference, score, summarise, wilson)
from autophys.discovery.grammar import BUNDLED_SPECS, FormulaGrammar
from autophys.discovery.types import BudgetExhausted
from autophys.reasoner import FakeReasoner
from autophys.synthetic import NoiseModel, _build

STUDY = Path(__file__).resolve().parents[4] / "studies" / "discovery-thermal.backtest"
needs_study = pytest.mark.skipif(not STUDY.is_dir(), reason="needs the repository studies/")
ROOT = BUNDLED_SPECS["thermal_rc"]
G = FormulaGrammar()


def _env(tmp_path, **kw):
    kw.setdefault("store", "memory")
    return BenchEnvironment({"limits": {"simulations": 1000, "tokens": 500}}, tmp_path / "runs", **kw)


def _truth(case="c", family="thermal-offset", **kw):
    kw.setdefault("in_grammar", True)
    kw.setdefault("expected_structure", "root")
    return CaseTruth(case, family, **kw)


@pytest.fixture(scope="module")
def study():
    if not STUDY.is_dir():
        pytest.skip("needs the repository studies/")
    return bt.Backtest.load_dir(STUDY)


# --------------------------------------------------------------------------
# Arms


def test_every_arm_differs_from_full_by_exactly_one_seam(tmp_path):
    env = _env(tmp_path)
    full = env.config("full")
    assert set(full) == set(bench.SEAMS) | set(bench.SETTINGS) | {"limits"}
    for arm in ARMS:
        diff = env.differences(full, env.config(arm))
        assert len(diff) == (0 if arm == "full" else 1), (arm, diff)
        assert env.config(arm)["limits"] == full["limits"]
    assert env.config("bare")["enabled"] is False
    assert env.config("null_claim")["claim"] == "null-claim"
    assert env.config("linear_search")["search"] == "linear-history"
    assert env.config("random_designer")["designer"] == "random"
    assert env.config("null_memory")["memory"] == "null"


def test_an_arm_changing_two_seams_or_nothing_is_refused(tmp_path):
    with pytest.raises(BenchError, match="exactly one seam"):
        _env(tmp_path, arms={**ARMS, "two": {"claim": "null-claim", "search": "linear-history"}})
    with pytest.raises(BenchError, match="exactly one seam"):
        _env(tmp_path, arms={**ARMS, "same": {"claim": FULL["claim"]}})
    with pytest.raises(BenchError, match="only seams and settings"):
        _env(tmp_path, arms={**ARMS, "budget": {"limits": {"tokens": 1}}})
    with pytest.raises(BenchError, match="unknown arm"):
        BenchEnvironment.arm_config("nope", dict(FULL))


def test_limits_are_one_mapping_and_alpha_matches_the_configuration(tmp_path):
    env = _env(tmp_path)
    assert env.limits == {"simulations": 1000.0, "tokens": 500.0, "experiment_hours": None, "steps": None,
                          "alpha": 0.05}
    with pytest.raises(BenchError, match="differs from the configuration"):
        BenchEnvironment({"alpha": 0.05, "limits": {"alpha": 0.1}}, tmp_path)
    with pytest.raises(BenchError, match="unknown budget kind"):
        BenchEnvironment({"limits": {"openness": 1}}, tmp_path)
    with pytest.raises(BenchError, match="unknown key"):
        bench.discovery_section({"claims": "e-process"})


# --------------------------------------------------------------------------
# Isolation


@pytest.mark.parametrize("store", ["memory", "workbook"])
def test_runs_share_no_store_memory_or_directory(tmp_path, store):
    corpus = [CorpusEntry("battery-bias", "past-1", {"note": "voltage sensor offset refinement supported"})]
    env = _env(tmp_path, store=store, memory_corpus=corpus)
    case = _truth()
    a, b, c = env.open_run("full", case, 0), env.open_run("full", case, 1), env.open_run("null_memory", case, 0)
    try:
        assert len({a.dir, b.dir, c.dir}) == 3 and len({a.memory_root, b.memory_root, c.memory_root}) == 3
        assert a.store is not b.store and a.ledger is not b.ledger
        assert a.config["memory_root"] == str(a.memory_root) and a.memory_root.parent == a.dir
        assert len(a.memory) == len(b.memory) == 1  # the corpus, nothing else
        a.memory.remember({"note": "only run a saw this"}, source="run-a")
        assert len(a.memory) == 2 and len(b.memory) == 1
        assert c.memory.recall("sensor offset") == []  # the null-memory arm remembers nothing
        a.store.ensure_project("only-in-a")
        assert len(a.store.projects()) == 1 and b.store.projects() == [] and c.store.projects() == []
        assert json.loads((a.dir / "config.json").read_text())["family"] == "thermal-offset"
        with pytest.raises(BenchError, match="already opened"):
            env.open_run("full", case, 0)
        with pytest.raises(BenchError, match="already opened"):  # a second environment over the same root
            _env(tmp_path, store=store).open_run("full", case, 1)
    finally:
        for ctx in (a, b, c):
            ctx.close()


def test_a_memory_corpus_from_the_same_family_is_refused(tmp_path):
    corpus = [CorpusEntry("thermal-nonlinear", "ok", "R grows with T"),
              CorpusEntry("thermal-offset", "leak", "offset found")]
    env = _env(tmp_path, memory_corpus=corpus)
    with pytest.raises(BenchError, match="leak.*share its family"):
        env.open_run("full", _truth(family="thermal-offset"), 0)
    with pytest.raises(BenchError, match="share its family"):  # even the null-memory arm: the corpus is wrong
        env.open_run("null_memory", _truth("d", family="thermal-offset"), 0)
    ctx = env.open_run("full", _truth("e", family="thermal-lag"), 0)
    assert len(ctx.memory) == 2


# --------------------------------------------------------------------------
# Frozen reasoner and token meter


def test_the_frozen_reasoner_logs_every_call_and_both_tiers_share_one_meter(tmp_path):
    env = _env(tmp_path)
    ctx = env.open_run("full", _truth(), 0)
    fake = FakeReasoner(lambda messages: {"action": "fit", "n": len(messages)})
    worker = env.frozen_reasoner(ctx, fake)
    supervisor = env.frozen_reasoner(ctx, fake, tier="supervisor")
    msgs = [{"role": "user", "content": "x" * 400}]
    assert worker.complete(msgs).content == {"action": "fit", "n": 1}
    supervisor.complete(msgs + msgs)
    lines = ctx.reasoner_log.read_text().splitlines()
    assert len(lines) == 2 and all("key" in json.loads(line) for line in lines)
    by = [e[2] for e in ctx.ledger.entries()]
    assert by == ["reasoner:worker", "reasoner:supervisor"]
    assert ctx.ledger.spent("tokens") == 100 + 200  # FakeReasoner reports len(content) // 4 prompt tokens
    with pytest.raises(BudgetExhausted):
        worker.complete([{"role": "user", "content": "y" * 1200}])
    replay = env.frozen_reasoner(env.open_run("full", _truth(), 1), fake, replay=ctx.reasoner_log)
    assert replay.complete(msgs).content == {"action": "fit", "n": 1}
    with pytest.raises(BenchError):
        env.frozen_reasoner(ctx)


# --------------------------------------------------------------------------
# The example and the protocol


@needs_study
def test_the_study_parses_and_passes_the_protocol(study):
    assert study.discovery["root"] == "thermal_rc" and study.discovery["enabled"] is True
    assert (study.discovery["alpha"], study.discovery["max_children"], study.discovery["openness"]) == (0.05, 4, 3)
    assert study.discovery["limits"]["alpha"] == 0.05
    names = [c.name for c in study.cases]
    assert {"planted-offset", "planted-lag", "null-twin", "out-of-grammar"} <= set(names)
    families = BenchEnvironment.check_backtest(study)
    assert families == {"thermal-offset": ["planted-offset", "null-twin", "quantized-offset"],
                        "thermal-lag": ["planted-lag", "transport-delay"], "thermal-nonlinear": ["out-of-grammar"]}
    by = {c.name: c.discovery for c in study.cases}
    assert by["null-twin"].expected_structure == "root" and by["null-twin"].family == "thermal-offset"
    assert by["out-of-grammar"].in_grammar is False and by["out-of-grammar"].project == "truths:thermal_nonlinear"
    # every case still carries what the existing readers need
    assert all(c.combos and c.expected_non_identified == set() for c in study.cases)
    BenchEnvironment(study.discovery, Path("/nonexistent"), store="memory")  # its [discovery] makes valid arms


@needs_study
def test_the_protocol_fails_without_an_out_of_grammar_case_per_family(study, tmp_path):
    truths = [c.discovery for c in study.cases if c.name != "transport-delay"]
    with pytest.raises(BenchError, match="thermal-lag has no out-of-grammar case"):
        BenchEnvironment.check_protocol(truths)
    with pytest.raises(BenchError, match="declare no"):
        BenchEnvironment.check_protocol([*truths, None], [*(t.case for t in truths), "bare-case"])
    # the same through the files: a copy whose transport-delay truth is claimed in-grammar
    copy = tmp_path / "copy.backtest"
    shutil.copytree(STUDY, copy)
    hidden = (copy / "hidden" / "cases.toml").read_text()
    hidden = hidden.replace('[case.transport-delay.discovery]\nfamily = "thermal-lag"\nin_grammar = false\n'
                            'expected_structure = "none"\n\n[case.transport-delay.discovery.truth]\n'
                            'project = "truths:transport_delay"\nparams = { delay = 20.0 }\n',
                            '[case.transport-delay.discovery]\nfamily = "thermal-lag"\nin_grammar = true\n'
                            'expected_structure = "root"\n')
    (copy / "hidden" / "cases.toml").write_text(hidden)
    with pytest.raises(BenchError, match="thermal-lag"):
        BenchEnvironment.check_backtest(bt.Backtest.load_dir(copy))
    (copy / "hidden" / "cases.toml").write_text(hidden.replace('family = "thermal-lag"\nin_grammar = true',
                                                               'in_grammar = true', 1))
    with pytest.raises(BenchError, match="family is required"):
        bt.Backtest.load_dir(copy)


@needs_study
def test_in_grammar_truths_are_one_step_refinements_of_the_root(study):
    children = {G.canonical(spec): prod for spec, prod, _ in G.refinements(G.parse(ROOT))}
    by = {c.name: c.discovery for c in study.cases}
    assert children[G.canonical(G.parse(by["planted-offset"].spec))] == "add_offset"
    assert children[G.canonical(G.parse(by["planted-lag"].spec))] == "add_state"


@needs_study
def test_case_data_comes_from_the_hidden_truth_and_the_view_is_told_the_root(study):
    views = {c.name: study.build(c, 0) for c in study.cases}
    for name, (view, ev) in views.items():
        assert view.simulator.name == "thermal_rc", name
        assert view.discovery == study.discovery and "truth" not in view.discovery
        assert not hasattr(view, "case_truth")
    told = study.simulator()
    pulse = study.test[0]
    sigma = study.sigma["T"]
    base = told(study.truth, pulse, count=False)["T"]
    for name, param in (("out-of-grammar", "beta"), ("quantized-offset", "offset"), ("transport-delay", "delay")):
        case = study.case(name)
        sim = study.truth_simulator(case)
        truth = study.truth_params(case, 0)
        assert param in truth and sim.name != "thermal_rc"
        diff = np.max(np.abs(sim(truth, pulse, count=False)["T"] - base))
        assert diff > 5 * sigma, (name, diff)
    # planted offset: the evaluator's held-out runs sit 0.3 K above the root's prediction
    view, ev = views["planted-offset"]
    assert ev.truth == {"C": 500.0, "R": 2.0, "off_T": 0.3}
    resid = np.concatenate([o.y["T"] - told(study.truth, o.settings, count=False)["T"] for o in ev.test])
    assert abs(resid.mean() - 0.3) < 0.02
    # the null twin is generated by the root itself
    view, ev = views["null-twin"]
    assert ev.truth == study.truth and abs(ev.test_rmse(told, study.truth) - sigma) < 0.01


def test_the_existing_thermal_backtest_parses_and_builds_as_before():
    b = bt.Backtest.builtin("thermal")
    assert b.discovery is None and all(c.discovery is None for c in b.cases)
    assert [c.name for c in b.cases] == ["short-only", "full"]
    case = b.case("full")
    view, ev = b.build(case, 3)
    assert view.discovery is None
    old_view, old_ev = _build(case.id, b.simulator(), b.truth_for(3), NoiseModel(dict(b.sigma)), 3,
                              train=list(case.train), validation=list(case.validation), test=list(b.test),
                              max_experiments=case.max_experiments, combos={k: dict(v) for k, v in case.combos.items()},
                              expected=set(case.expected_non_identified), note=case.note)
    assert [o.experiment for o in view.dataset] == [o.experiment for o in old_view.dataset]
    for new, old in zip([*view.dataset, *ev.test], [*old_view.dataset, *old_ev.test]):
        np.testing.assert_array_equal(new.y["T"], old.y["T"])
    assert ev.truth == old_ev.truth and ev.combos == old_ev.combos
    assert view.runner.run("step_long").y["T"].tolist() == old_view.runner.run("step_long").y["T"].tolist()


# --------------------------------------------------------------------------
# The endpoint


@pytest.fixture(scope="module")
def offset_case(study):
    view, ev = study.build(study.case("planted-offset"), 0)
    return study.case("planted-offset").discovery, view, ev


def _node(text, status="supported", parent="root"):
    return {"id": G.canonical(G.parse(text))[7:23], "parent_id": parent, "status": status,
            "spec": {"text": text, "canonical": G.canonical(G.parse(text))}}


@needs_study
def test_score_grades_recovered_abstained_wrong_and_false_support(offset_case, study):
    truth, view, ev = offset_case
    good = _node(truth.spec)
    lag = _node(study.case("planted-lag").discovery.spec, status="supported")
    est = {"C": 500.0, "R": 2.0, "off_T": 0.3}
    export = {"nodes": [_node(ROOT, "scored", parent=None), good], "rejected": [{"reason": "x"}],
              "handoff": {"node_id": good["id"]}}
    kw = dict(root_text=ROOT, root_simulator=view.simulator, arm="full")

    row = score({"status": "validated", "estimate": est}, ev, truth, export=export, **kw)
    assert (row.recovered, row.abstained, row.wrong_claim, row.false_support) == (True, False, False, False)
    assert row.claimed == good["spec"]["canonical"] and row.family == "thermal-offset"
    assert (row.censored, row.proposals) == (1, 2)
    assert row.test_rmse < 0.07  # the true structure at the true values predicts to the noise

    row = score({"status": "inconclusive", "estimate": {"C": 500.0, "R": 2.0}}, ev, truth, export=None, **kw)
    assert (row.recovered, row.abstained, row.wrong_claim, row.false_support) == (None, True, False, False)

    row = score({"status": "validated", "estimate": {"C": 500.0, "R": 2.0}, "simulations": 7}, ev, truth, **kw)
    assert (row.recovered, row.abstained, row.wrong_claim) == (False, False, True)  # bare: claims the root
    assert row.test_rmse > 0.25 and row.spent["simulations"] == 7

    export = {"nodes": [good, lag], "rejected": [], "handoff": {"node_id": good["id"]}}
    row = score({"status": "validated", "estimate": est}, ev, truth, export=export, **kw)
    assert row.recovered is True and row.false_support is True

    null = CaseTruth("null-twin", "thermal-offset", True, "root")
    row = score({"status": "validated", "estimate": {"C": 500.0, "R": 2.0}}, ev, null, **kw)
    assert row.recovered is True and row.wrong_claim is False
    oog = study.case("out-of-grammar").discovery
    row = score({"status": "validated", "estimate": est}, ev, oog, export=export, **kw)
    assert (row.recovered, row.wrong_claim, row.false_support, row.in_grammar) == (None, None, None, False)
    row = score({"status": "validated", "estimate": {"C": 500.0}}, ev, null, **kw)
    assert np.isnan(row.test_rmse)  # an estimate missing the structure's parameters is not scored

    # OQ-8: an estimate the outcome marks as another structure's fit scores no RMSE (an abstention)
    out = {"status": "inconclusive", "estimate": {"C": 500.0, "R": 2.0}, "estimate_current": False,
           "estimate_structure": "root"}
    row = score(out, ev, null, **kw)
    assert np.isnan(row.test_rmse) and row.stale_estimate is True and row.status == "inconclusive"
    row = score({**out, "estimate_current": True}, ev, null, **kw)
    assert np.isfinite(row.test_rmse) and row.stale_estimate is False
    row = score({"status": "inconclusive", "estimate": {"C": 500.0, "R": 2.0}}, ev, null, **kw)
    assert row.stale_estimate is False  # a calibration outcome has no provenance fields: unchanged


@needs_study
def test_proposals_exclude_the_root_and_count_each_output_once(offset_case, study):
    """``structures_tried`` counts every graph node, the root included; the root is not a proposer output."""
    truth, view, ev = offset_case
    kw = dict(root_text=ROOT, root_simulator=view.simulator, arm="full")
    root = _node(ROOT, "inadequate", parent=None)
    children = [_node(truth.spec, "scored"), _node(study.case("planted-lag").discovery.spec, "scored")]
    out = {"status": "inconclusive", "estimate": {"C": 500.0, "R": 2.0}, "structures_tried": 3,
           "censored_proposals": 1}
    export = {"nodes": [root, *children], "rejected": [{"reason": "x"}]}
    row = score(out, ev, truth, export=export, **kw)
    assert (row.censored, row.proposals) == (1, 3)  # two accepted refinements plus one refused, root excluded
    row = score({**out, "structures_tried": 1, "censored_proposals": 0}, ev, truth,
                export={"nodes": [root], "rejected": []}, **kw)
    assert (row.censored, row.proposals) == (0, 0)  # nothing was proposed: the root alone is not a proposal
    row = score(out, ev, truth, export=None, **kw)
    assert (row.censored, row.proposals) == (1, 3)  # no export: structures_tried less the root


def _row(arm, seed, rmse, abstained=False, false_support=False, case="c"):
    return EndpointRow(arm=arm, case=case, family="f", seed=seed, in_grammar=True, status="x", test_rmse=rmse,
                       recovered=None if abstained else True, abstained=abstained, wrong_claim=False,
                       false_support=false_support, censored=1, proposals=4, claimed=None,
                       spent={"tokens": 10.0})


def test_wilson_interval():
    lo, hi = wilson(3, 10)
    assert lo == pytest.approx(0.10779, abs=1e-4) and hi == pytest.approx(0.60322, abs=1e-4)
    assert wilson(0, 0) == (0.0, 1.0)
    lo, hi = wilson(0, 100)
    assert lo == 0.0 and 0.03 < hi < 0.04


def test_summarise_known_numbers_and_a_paired_bootstrap():
    rng = np.random.default_rng(7)
    full = [_row("full", s, 0.05 + 0.001 * s, abstained=s < 3, false_support=s == 9) for s in range(10)]
    worse = [_row("random_designer", s, r.test_rmse + 0.02 + 0.002 * rng.standard_normal()) for s, r in
             enumerate(full)]
    out = summarise(full + worse, seed=1)
    assert out["arms"]["full"]["stale_estimates"] == 0
    f = out["arms"]["full"]
    assert f["runs"] == 10 and f["abstain"]["rate"] == pytest.approx(0.3)
    assert f["false_support"]["k"] == 1 and f["false_support"]["n"] == 10
    assert f["false_support"]["wilson95"] == pytest.approx(list(wilson(1, 10)))
    assert f["recovery"] == {"k": 7, "n": 7, "rate": 1.0, "wilson95": list(wilson(7, 7))}
    assert f["censorship"] == {"censored": 10, "proposals": 40, "rate": 0.25}
    assert f["test_rmse_mean"] == pytest.approx(0.0545) and f["spent_mean"] == {"tokens": 10.0}
    d = out["differences"]["random_designer"]
    point = np.mean([a.test_rmse - b.test_rmse for a, b in zip(full, worse)])
    assert d["estimate"] == pytest.approx(point) and d["pairs"] == 10
    assert d["ci"][0] <= point <= d["ci"][1] and d["ci"][1] < 0  # baseline - arm: the random arm is worse
    assert summarise(full + worse, seed=1) == out  # seeded
    with pytest.raises(BenchError):
        bootstrap_difference([1.0], [2.0], resamples=5000)
    assert bootstrap_difference([np.nan], [1.0])["pairs"] == 0


# --------------------------------------------------------------------------
# The run_case hook


def test_apply_arm_bare_leaves_the_existing_action_set():
    from autophys.synthetic import apply_arm

    project = SimpleNamespace()
    view = SimpleNamespace(discovery=dict(FULL))
    config = apply_arm(project, view, "bare", {"memory_root": "/m"})
    assert project.discovery is None and config["enabled"] is False and config["memory_root"] == "/m"
    with pytest.raises(BenchError, match="no \\[discovery\\]"):
        apply_arm(project, SimpleNamespace(discovery=None), "bare")


def _config_available() -> bool:
    try:
        from autophys.discovery.config import DiscoveryConfig  # noqa: F401
    except ImportError:
        return False
    return True


@pytest.mark.skipif(not _config_available(), reason="lane E's DiscoveryConfig is not available yet")
def test_apply_arm_sets_the_discovery_config():
    from autophys.discovery.config import DiscoveryConfig
    from autophys.synthetic import apply_arm

    for arm in ARMS:
        if arm == "bare":
            continue
        project = SimpleNamespace()
        config = apply_arm(project, SimpleNamespace(discovery=dict(FULL)), arm, {"memory_root": "/m"})
        assert isinstance(project.discovery, DiscoveryConfig) and project.discovery.memory_root == "/m"
        assert project.discovery.alpha == config["alpha"] and project.discovery.max_children == 4
    project = SimpleNamespace()
    apply_arm(project, SimpleNamespace(discovery=dict(FULL)), "null_claim")
    assert project.discovery.claim == "null" and project.discovery.search == "best_first"
    apply_arm(project, SimpleNamespace(discovery=dict(FULL)), "linear_search")
    assert project.discovery.claim == "eprocess" and project.discovery.search == "linear"


@pytest.mark.skipif(_config_available(), reason="lane E's DiscoveryConfig exists; its own tests cover the arm")
def test_a_discovery_arm_is_refused_until_the_config_exists():
    from autophys.agent import ToolError
    from autophys.synthetic import apply_arm

    with pytest.raises(ToolError, match="discovery config not available yet"):
        apply_arm(SimpleNamespace(), SimpleNamespace(discovery=dict(FULL)), "full")


@needs_study
def test_the_bare_arm_runs_end_to_end_isolated_and_scored(study, tmp_path):
    env = BenchEnvironment(study.discovery, tmp_path / "runs", store="memory")
    ref = study.reference(study.case("planted-offset"))
    row = env.run(ref, "bare", 0, policy="fake-reasoner")
    assert row.arm == "bare" and row.case == "planted-offset" and row.status in ("validated", "inconclusive")
    run = env.run_dir("bare", "planted-offset", 0)
    assert json.loads((run / "config.json").read_text())["config"]["enabled"] is False
    assert (run / "reasoner.jsonl").read_text().strip()  # the fake reasoner's I/O was recorded
    assert row.spent["tokens"] > 0 and row.spent["simulations"] > 0
    assert json.loads((run / "endpoint.json").read_text())["arm"] == "bare"
    if not row.abstained:
        assert row.wrong_claim is True  # the root is not the planted truth
    with pytest.raises(BenchError, match="already opened"):
        env.run(ref, "bare", 0, policy="fake-reasoner")


@needs_study
def test_build_corpus_labels_notes_by_family_and_the_driver_filters_per_case(tmp_path):
    """OQ-10: notes from finished passes become CorpusEntry items; a case never sees its own family."""
    import importlib.util
    import json as _json

    spec = importlib.util.spec_from_file_location("build_corpus", STUDY / "build_corpus.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    pd = tmp_path / "pass-a"
    for arm, case, fam, notes in (("full", "planted-lag-x", "thermal-lag", ["lag note", "lag note"]),
                                  ("full", "planted-offset-x", "thermal-offset", ["offset note"]),
                                  ("null_memory", "planted-lag-x", "thermal-lag", [])):
        run = pd / "runs" / arm / case / "seed-0"
        (run / "memory").mkdir(parents=True)
        (run / "config.json").write_text(_json.dumps({"arm": arm, "case": case.rsplit("-", 1)[0], "family": fam}))
        (run / "memory" / "memory.jsonl").write_text("".join(_json.dumps({"source": "inv", "text": t}) + "\n"
                                                             for t in notes))
    entries = mod.corpus_entries([pd])
    assert [(e.family, e.export) for e in entries] == [("thermal-lag", "lag note"), ("thermal-offset", "offset note")]
    assert entries[0].source == "pass-a/full/planted-lag-x/seed-0:inv"
    assert mod.manifest(entries)["families"] == {"thermal-lag": 1, "thermal-offset": 1}
    with pytest.raises(BenchError, match="differs"):
        mod.corpus_entries([pd], families={"planted-lag": "thermal-offset"})
    with pytest.raises(BenchError, match="not a pass directory"):
        mod.corpus_entries([tmp_path])
    # the driver's per-case filter: the offset case keeps only the lag note, and the bench accepts it
    offset = _truth("planted-offset", "thermal-offset")
    env = _env(tmp_path, memory_corpus=[e for e in entries if e.family != offset.family])
    ctx = env.open_run("full", offset, 0)
    try:
        assert len(ctx.memory) == 1 and ctx.memory.recall("lag", 3)[0].text == "lag note"
    finally:
        ctx.close()
    env.memory_corpus = tuple(entries)  # unfiltered: the bench refuses the leak (the guard)
    with pytest.raises(BenchError, match="share its"):
        env.open_run("full", offset, 1)




@needs_study
def test_full_arm_obeys_the_step_limit_in_its_manifest(study, tmp_path):
    config = {**study.discovery, "limits": {**study.discovery["limits"], "steps": 1}}
    env = BenchEnvironment(config, tmp_path / "runs", store="memory")
    row = env.run(study.reference(study.case("null-twin")), "full", 0)
    run = env.run_dir("full", "null-twin", 0)
    limit = json.loads((run / "config.json").read_text())["config"]["limits"]["steps"]
    assert limit == 1
    assert row.spent["steps"] == limit and row.status == "budget_exhausted"


@needs_study
def test_bench_proposer_uses_the_recorded_and_metered_policy_reasoner(study, tmp_path, monkeypatch):
    from autophys.agent import ReasonLanePolicy
    from autophys.discovery.proposer import PROPOSER_SYSTEM
    from autophys import synthetic

    actions = iter([("score_hypotheses", {}), ("propose_model", {"k": 1}), ("stop", {"status": "inconclusive"})])
    refinement, _, _ = G.refinements(G.parse(ROOT))[0]

    def respond(messages):
        if messages[0]["content"] == PROPOSER_SYSTEM:
            return {"proposals": [{"text": refinement.text, "rationale": "one refinement"}]}
        action, args = next(actions)
        return {"hypothesis": "test", "evidence": [], "action": action, "arguments": args,
                "expected_information": "test"}

    reasoner = FakeReasoner(respond)
    monkeypatch.setitem(synthetic.POLICIES, "reason", lambda **kw: ReasonLanePolicy(reasoner))
    config = {**study.discovery, "proposer": "reasoner"}
    factory = synthetic._factory

    def configured_factory(case, drawn=False):
        def build(seed):
            view, evaluator = factory(case, drawn)(seed)
            view.discovery = config
            view.dataset.add(synthetic.observe(view.simulator, evaluator.truth, "step_long",
                                               NoiseModel({"T": 0.05}), np.random.default_rng(seed), split="train"))
            return view, evaluator
        return build

    monkeypatch.setattr(synthetic, "_factory", configured_factory)
    env = BenchEnvironment(config, tmp_path / "runs", store="memory")
    row = env.run(study.reference(study.case("null-twin")), "full", 0, policy="reason")
    run = env.run_dir("full", "null-twin", 0)
    logged = [json.loads(line) for line in (run / "reasoner.jsonl").read_text().splitlines()]
    assert any(call["messages"][0]["content"] == PROPOSER_SYSTEM for call in reasoner.calls)
    assert len(logged) == len(reasoner.calls) == 4
    assert logged[2]["reply"]["content"] == {"proposals": [{"text": refinement.text, "rationale": "one refinement"}]}
    assert row.spent["tokens"] == sum(len(str(m["content"])) // 4
                                      for call in reasoner.calls for m in call["messages"])
    assert row.proposals == 1


@needs_study
def test_refused_reply_is_counted_in_endpoint(study, tmp_path, monkeypatch):
    from autophys import synthetic
    from autophys.agent import ReasonLanePolicy

    reasoner = FakeReasoner(lambda _: "{}")
    monkeypatch.setitem(synthetic.POLICIES, "reason", lambda **kw: ReasonLanePolicy(reasoner))
    env = _env(tmp_path, limits={"tokens": 1})
    ref = study.reference(study.case("planted-offset"))
    row = env.run(ref, "full", 0, "reason")
    cassette = next((tmp_path / "runs").rglob("reasoner.jsonl"))
    usage = json.loads(cassette.read_text())["reply"]["usage"]
    tokens = usage["prompt_tokens"] + usage.get("completion_tokens", 0)
    assert row.status == "budget_exhausted"
    assert row.spent["tokens"] == tokens > 1


@needs_study
@pytest.mark.parametrize("arm", ["bare", "full"])
def test_endpoint_uses_the_selected_simulator(study, tmp_path, monkeypatch, arm):
    from autophys import synthetic
    from autophys.agent import Decision

    class Policy:
        def __init__(self):
            self.actions = iter([("request_experiment", {"experiment": "pulse"}), ("compare_models", {}),
                                 ("validate_predictions", {}), ("stop", {"status": "validated"})])

        def decide(self, facts):
            action, args = next(self.actions)
            return Decision("h", [], action, args, "i"), {}

    monkeypatch.setitem(synthetic.POLICIES, "endpoint-probe", Policy)
    evaluated = []
    original = synthetic.Evaluator.test_rmse

    def test_rmse(evaluator, sim, estimate):
        evaluated.append((sim, estimate))
        return original(evaluator, sim, estimate)

    monkeypatch.setattr(synthetic.Evaluator, "test_rmse", test_rmse)
    env = _env(tmp_path)
    row = env.run(study.reference(study.case("planted-offset")), arm, 0, "endpoint-probe")
    (sim, estimate), = evaluated
    assert set(estimate) == set(sim.params)
    if arm == "bare":
        assert "bias_T" in sim.params and row.test_rmse < 0.07
    else:
        # The full arm without an explicit adopt uses its compiled working root.
        assert sim.fn.__module__ == "autophys.discovery.grammar"

@needs_study
def test_live_unrefit_adoption_has_no_estimate_metrics(study, tmp_path, monkeypatch):
    from autophys import synthetic
    from autophys.agent import Decision
    from autophys.discovery.proposer import GrammarProposer

    propose = GrammarProposer.propose

    def offset_only(self, snapshot, node_id, adequacy, k, **kwargs):
        children, rejected, trace = propose(self, snapshot, node_id, adequacy, 3, **kwargs)
        return [p for p in children if p.production == "add_offset"], rejected, trace

    monkeypatch.setattr(GrammarProposer, "propose", offset_only)

    class Policy:
        def __init__(self):
            self.steps = 0

        def decide(self, facts):
            discovery = facts["discovery"]
            self.steps += 1
            if self.steps == 1:
                action, args = "request_experiment", {"experiment": "pulse"}
            elif self.steps == 2:
                action, args = "optimize_parameters", {"n_starts": 1}
            elif self.steps in (3, 5):
                action, args = "score_hypotheses", {}
            elif self.steps == 4:
                action, args = "propose_model", {"k": 3}
            elif self.steps == 6:
                child = next(n for n in discovery["nodes"] if n["parent"] and "offset" in n["name"])
                action, args = "adopt", {"node_id": child["id"]}
            else:
                assert discovery["incumbent"]["adopted"], facts["history"]
                action, args = "stop", {"status": "inconclusive"}
            return Decision("h", [], action, args, "i"), {}

    calls = []
    original = synthetic.Evaluator.test_rmse

    def observe_rmse(evaluator, sim, estimate):
        calls.append(estimate)
        return original(evaluator, sim, estimate)

    monkeypatch.setattr(synthetic.Evaluator, "test_rmse", observe_rmse)
    monkeypatch.setitem(synthetic.POLICIES, "unrefit-adoption", Policy)
    row = _env(tmp_path).run(study.reference(study.case("planted-offset")), "full", 0, "unrefit-adoption")
    assert row.stale_estimate
    assert not calls
    assert np.isnan(row.test_rmse)
    assert summarise([row])["arms"]["full"]["test_rmse_n"] == 0


@needs_study
@pytest.mark.parametrize("provenance", [{"estimate_current": False}, {"stale_estimate": True}])
def test_supplied_rmse_cannot_bypass_outcome_eligibility(offset_case, provenance):
    truth, view, evaluator = offset_case
    row = score({"status": "inconclusive", "estimate": {"C": 500.0, "R": 2.0}, **provenance},
                evaluator, truth, root_text=ROOT, root_simulator=view.simulator, test_rmse=1.0)
    assert row.stale_estimate and np.isnan(row.test_rmse)


@pytest.mark.parametrize("side", ["full", "bare"])
def test_summary_excludes_poisoned_stale_rows_on_either_side(side):
    from dataclasses import replace

    rows = [_row(arm, seed, err) for arm, errors in {"full": (1.0, 2.0), "bare": (2.0, 4.0)}.items()
            for seed, err in enumerate(errors)]
    rows = [replace(row, stale_estimate=True, test_rmse=1e9, abstained=True)
            if row.arm == side and row.seed == 0 else row for row in rows]
    summary = summarise(rows, resamples=10)
    assert summary["arms"][side]["test_rmse_n"] == 1
    assert summary["arms"][side]["test_rmse_mean"] == (2.0 if side == "full" else 4.0)
    assert summary["arms"][side]["stale_estimates"] == 1
    assert summary["differences"]["bare"]["pairs"] == 1
    assert summary["differences"]["bare"]["estimate"] == -2.0

"""The graph seam: MemoryGraph and RecordedGraph, the hypothesis record kind and its fold."""

from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import replace
from pathlib import Path

import pytest

from autophys.discovery import types as T
from autophys.discovery.belief import PosteriorMass
from autophys.discovery.graph import GraphView, MemoryGraph, RecordedGraph, node_id, verify_log
from autophys.discovery.types import (Adequacy, Claim, DiscoveryError, Evidence, ModelSpec, ParamDecl,
                                      Proposal)
from autophys.store import MemoryStore, config_hash
from autophys.workbook import (HYPOTHESIS_EVENTS, HYPOTHESIS_TRANSITIONS, VERDICT_STATUSES, WorkbookError,
                               WorkbookStore, append_payload, check_hypothesis_log)

CFG = {"name": "p", "params": {"a": {"lo": 0.1, "hi": 1.0}}}
VECTORS = Path(__file__).resolve().parents[4] / "tests" / "vectors" / "hypothesis.json"


def spec(name: str, n_params: int = 1) -> ModelSpec:
    params = tuple(ParamDecl(f"k{i}", "1/s", 0.1, 10.0) for i in range(n_params))
    return ModelSpec(name=name, params=params, states=(), derivatives={}, observables=(),
                     text=f"model {name} with {n_params} params")


def prop(parent: str | None, name: str, *, move: str = "structure", proposer: str = "grammar") -> tuple[Proposal, str]:
    return Proposal(parent, move, spec(name), f"because {name}", proposer, "add_term"), "c-" + name


def evidence(nid: str, ids: tuple[str, ...], ll: float = -3.5) -> Evidence:
    return Evidence(node_id=nid, log_evidence=ll - 1.0, log_likelihood=ll, chi2_per_n=1.25, n_params=1, n_obs=len(ids),
                    params={"k0": 0.5}, observation_ids=ids, scorer_id="bic", scorer_version="1", seed=7,
                    fit_hash="f" * 8)


def pinned(store) -> str:
    pid = store.ensure_project("p")
    ver = store.put_config_version(pid, config_hash(CFG), CFG)
    return store.create_investigation({"project_id": pid, "config_version": ver, "title": "t"})


@pytest.fixture(params=["memory", "workbook"])
def store(request, tmp_path):
    if request.param == "memory":
        yield MemoryStore()
    else:
        with WorkbookStore(tmp_path / "p.ap-workbook") as wb:
            yield wb


def test_the_validator_tables_match_the_contract():
    assert HYPOTHESIS_TRANSITIONS == T.TRANSITIONS
    assert set(T.HYPOTHESIS_EVENTS) <= set(HYPOTHESIS_EVENTS)
    assert set(HYPOTHESIS_EVENTS) - set(T.HYPOTHESIS_EVENTS) <= {"verdict"}


def test_node_ids_are_content_addressed():
    want = hashlib.sha256(b"c-a\n\nstructure\ngrammar").hexdigest()[:32]
    assert node_id("c-a", None, "structure", "grammar") == want
    g = MemoryGraph()
    assert g.add(*prop(None, "a")) == want
    assert isinstance(g, T.HypothesisGraph) and isinstance(g.snapshot(), T.GraphSnapshot)


def test_add_deduplicates_by_canonical_hash():
    g = MemoryGraph()
    root = g.add(*prop(None, "a"))
    other_parent = Proposal(None, "refit", spec("renamed"), "same maths", "reasoner")
    assert g.add(other_parent, "c-a") == root
    assert len(g.nodes()) == 1


def test_add_batch_freezes_the_sibling_set():
    g = MemoryGraph()
    root = g.add(*prop(None, "root"))
    ids = g.add_batch([prop(root, "b"), prop(root, "c"), prop(root, "b"), prop(root, "root")])
    assert ids[2] == ids[0] and ids[3] == root
    sibs = (ids[0], ids[1])
    assert g.node(ids[0]).sibling_set == sibs == g.node(ids[1]).sibling_set
    assert g.node(root).sibling_set == (root,)
    assert [n.id for n in g.children(root)] == list(sibs)
    assert g.parent(ids[1]).id == root and g.root_ids() == [root]


def test_set_status_enforces_the_transition_table():
    g = MemoryGraph()
    a = g.add(*prop(None, "a"))
    with pytest.raises(DiscoveryError, match="proposed; supported is not allowed"):
        g.set_status(a, "supported", "too early")
    with pytest.raises(DiscoveryError, match="proposed; adopted is not allowed"):
        g.set_status(a, "adopted")
    with pytest.raises(DiscoveryError, match="nothing returns to proposed"):
        g.set_status(a, "proposed")
    g.attach_evidence(a, evidence(a, ("x:1",)))
    assert g.node(a).status == "scored"
    g.set_status(a, "refuted", "rival wins")
    for status in ("scored", "retired", "supported"):
        with pytest.raises(DiscoveryError):
            g.set_status(a, status)
    with pytest.raises(DiscoveryError, match="refuted; scored is not allowed"):
        g.attach_evidence(a, evidence(a, ("x:2",)))
    assert g.live() == []


def test_adopt_is_an_incumbent_handoff():
    g = MemoryGraph()
    a, b = g.add_batch([prop(None, "a"), prop(None, "b")])
    for n in (a, b):
        g.attach_evidence(n, evidence(n, (f"x:{n[:4]}",)))
    g.set_status(a, "adopted")
    assert g.adopted() == a and g.handoff() == {"node_id": a, "params": {"k0": 0.5},
                                                  "bounds": {"k0": [0.1, 10.0]}, "previous": None}
    g.adopt(b, params={"k0": 2.0}, bounds={"k0": (1.0, 3.0)})
    assert g.adopted() == b and g.node(a).status == "scored" and g.node(b).status == "adopted"
    assert g.handoff()["previous"] == a
    with pytest.raises(DiscoveryError, match="adopted; adopted is not allowed"):
        g.adopt(b)
    g.set_status(b, "supported", "claim")
    assert g.adopted() == b
    g.set_status(b, "refuted", "fresh data")
    assert g.adopted() is None and g.handoff() is None


def test_the_snapshot_is_read_only_and_detached():
    g = MemoryGraph()
    a = g.add(*prop(None, "a"))
    snap = g.snapshot()
    assert isinstance(snap, GraphView)
    assert not any(hasattr(snap, m) for m in ("add", "add_batch", "set_status", "register", "attach_claim"))
    with pytest.raises(AttributeError):
        snap._nodes = {}
    g.attach_evidence(a, evidence(a, ("x:1",)))
    g.add(*prop(a, "b"))
    assert snap.node(a).status == "proposed" and len(snap.nodes()) == 1
    snap.node(a).claims.append("junk")
    assert g.node(a).claims == []


def test_claims_need_registration_and_fresh_data():
    g = MemoryGraph()
    root = g.add(*prop(None, "root"))
    g.record_exposure(root, "fit", ["x:old"])
    child = g.add(*prop(root, "child"))
    g.record_exposure(root, "fit", ["x:later"])
    claim = Claim(child, root, 3.0, 0.01, ("x:new",), "eprocess", "1")
    with pytest.raises(DiscoveryError, match="not registered"):
        g.attach_claim(child, claim)
    g.register(child, root, 0.025)
    with pytest.raises(DiscoveryError, match="registered null"):
        g.attach_claim(child, Claim(child, None, 3.0, 0.01, ("x:new",), "eprocess", "1"))
    with pytest.raises(DiscoveryError, match="x:old is not fresh"):
        g.attach_claim(child, Claim(child, root, 3.0, 0.01, ("x:old",), "eprocess", "1"))
    g.attach_evidence(child, evidence(child, ("x:train",)))
    with pytest.raises(DiscoveryError, match="x:train is not fresh"):
        g.attach_claim(child, Claim(child, root, 3.0, 0.01, ("x:train",), "eprocess", "1"))
    g.attach_claim(child, Claim(child, root, 3.0, 0.01, ("x:new", "x:later"), "eprocess", "1"))
    with pytest.raises(DiscoveryError, match="x:new is not fresh"):
        g.attach_claim(child, claim)
    with pytest.raises(DiscoveryError, match="already registered"):
        g.register(child, root, 0.5)


def test_rejections_and_export_are_json():
    g = MemoryGraph()
    a = g.add(*prop(None, "a"))
    g.reject(a, "sha256:raw", "unknown function exp2", "reasoner")
    out = g.export()
    assert json.loads(json.dumps(out)) == out
    assert out["schema"] == 0 and out["rejected"] == [{"parent_id": a, "raw_hash": "sha256:raw",
                                                       "reason": "unknown function exp2", "proposer_id": "reasoner"}]
    assert out["nodes"][0]["spec"] == {"text": "model a with 1 params", "canonical": "c-a", "name": "a",
                                       "param_names": ["k0"]}
    assert out["nodes"][0]["production_cost"] == 0.0
    with pytest.raises(DiscoveryError, match="unknown node"):
        g.reject("nope", "h", "r", "p")


# --------------------------------------------------------------------------
# Replay equivalence


def _random_ops(seed: int, n: int = 60) -> list[tuple]:
    """A random legal operation sequence, planned against a MemoryGraph oracle."""
    rng = random.Random(seed)
    g = MemoryGraph()
    ops: list[tuple] = []
    counter = 0

    def do(op):
        getattr(g, op[0])(*op[1:])
        ops.append(op)

    do(("add", *prop(None, "root")))
    while len(ops) < n:
        counter += 1
        nodes = g.nodes()
        live = [x for x in nodes if x.status not in ("retired", "refuted")]
        kind = rng.choice(["batch", "batch", "reject", "register", "expose", "score", "score", "adequacy", "claim",
                           "claim", "adopt", "verdict", "verdict", "retire"])
        if not live:
            do(("add", *prop(None, f"r{counter}")))
        elif kind == "batch":
            parent = rng.choice(live).id
            k = rng.randint(1, 3)
            do(("add_batch", [prop(parent, f"n{counter}-{i}", proposer=rng.choice(["grammar", "reasoner"]))
                              for i in range(k)]))
        elif kind == "reject":
            do(("reject", rng.choice([None, *[x.id for x in nodes]]), f"raw{counter}", "parse error", "reasoner"))
        elif kind == "register":
            todo = [x for x in nodes if x.status == "proposed" and x.id not in g._fold.null]
            if todo:
                x = rng.choice(todo)
                do(("register", x.id, x.parent_id, round(rng.random() * 0.05, 6)))
        elif kind == "expose" and nodes:
            do(("record_exposure", rng.choice(nodes).id, rng.choice(["fit", "propose", "facts"]),
                [f"e:{counter}", f"e:{counter - 1}"]))
        elif kind == "score" and live:
            x = rng.choice([y for y in live])
            do(("attach_evidence", x.id, evidence(x.id, (f"s:{counter}",), ll=-rng.random() * 10)))
        elif kind == "adequacy" and live:
            scored = [x for x in live if x.evidence is not None]
            if scored:
                x = rng.choice(scored)
                do(("attach_assessment", x.id, x.evidence,
                    Adequacy(x.id, rng.random() < 0.7, rng.random() * 3, rng.random(),
                             "chi2", x.evidence.observation_ids), None))
        elif kind == "claim":
            ok = [x for x in live if x.id in g._fold.null]
            if ok:
                x = rng.choice(ok)
                do(("attach_claim", x.id, Claim(x.id, x.null_id, rng.random() * 40, 0.001, (f"fresh:{counter}",),
                                                "eprocess", "1")))
        elif kind == "adopt":
            ok = [x for x in nodes if x.status == "scored" and x.id != g.adopted()]
            if ok:
                do(("set_status", rng.choice(ok).id, "adopted"))
        elif kind in ("verdict", "retire") and live:
            x = rng.choice(live)
            targets = [s for s in T.TRANSITIONS[x.status] if s in VERDICT_STATUSES]
            if kind == "retire":
                targets = ["retired"] if "retired" in T.TRANSITIONS[x.status] and rng.random() < 0.5 else []
            if targets:
                do(("set_status", x.id, rng.choice(targets), f"reason {counter}"))
    return ops


def _run(graph, ops):
    for op in ops:
        getattr(graph, op[0])(*op[1:])


@pytest.mark.parametrize("seed", range(6))
def test_memory_and_recorded_graphs_are_replay_equivalent(store, seed):
    ops = _random_ops(seed)
    mem = MemoryGraph()
    _run(mem, ops)
    inv = pinned(store)
    rec = RecordedGraph(store, inv)
    _run(rec, ops)
    assert rec.export() == mem.export()
    statuses = {n["status"] for n in mem.export()["nodes"]}
    assert len(statuses) >= 3, statuses  # the sequence exercised the fold
    resumed = RecordedGraph.resume(store, inv)
    assert resumed.export() == rec.export()
    assert resumed.adopted() == mem.adopted() and resumed.handoff() == mem.handoff()
    assert rec.verify() and verify_log(store, inv)
    check_hypothesis_log([r.payload for r in store.records(inv, "hypothesis")])
    if isinstance(store, WorkbookStore):
        assert store.check()["ok"]


def test_an_illegal_mutation_writes_nothing(store):
    inv = pinned(store)
    g = RecordedGraph(store, inv)
    a, b = g.add_batch([prop(None, "a"), prop(None, "b")])
    before = len(store.records(inv))
    with pytest.raises(DiscoveryError):
        g.set_status(a, "supported")
    with pytest.raises(DiscoveryError):
        g.register(a, "missing", 0.1)
    with pytest.raises(DiscoveryError):
        g.attach_evidence(b, evidence(a, ("x",)))
    assert len(store.records(inv)) == before
    assert [r.payload["sibling_set"] for r in store.records(inv, "hypothesis")] == [[a, b], [a, b]]


def test_an_illegal_log_fails_replay_and_verification(store):
    inv = pinned(store)
    g = RecordedGraph(store, inv)
    a = g.add(*prop(None, "a"))
    g.attach_evidence(a, evidence(a, ("x",)))
    assert g.verify()
    # A writer that bypasses the graph: refuted is terminal, so a later verdict is illegal on replay.
    store.append(inv, "hypothesis", {"schema": 0, "event": "verdict", "node_id": a, "status": "refuted",
                                     "reason": "r", "inputs_hash": g.inputs_hash(a)})
    store.append(inv, "hypothesis", {"schema": 0, "event": "verdict", "node_id": a, "status": "scored",
                                     "reason": "r", "inputs_hash": g.inputs_hash(a)})
    with pytest.raises(DiscoveryError, match="refuted; scored is not allowed"):
        RecordedGraph.resume(store, inv)
    assert not verify_log(store, inv)


def test_a_verdict_must_hash_the_inputs_it_rests_on(store):
    inv = pinned(store)
    g = RecordedGraph(store, inv)
    a = g.add(*prop(None, "a"))
    g.attach_evidence(a, evidence(a, ("x",)))
    store.append(inv, "hypothesis", {"schema": 0, "event": "verdict", "node_id": a, "status": "underdetermined",
                                     "reason": "r", "inputs_hash": "0" * 64})
    with pytest.raises(DiscoveryError, match="inputs_hash"):
        RecordedGraph.resume(store, inv)


def test_resume_reparses_specs_with_a_grammar(store):
    class Grammar:
        name, version = "fake", "1"

        def parse(self, text):
            return spec(text.split()[1])

        def canonical(self, s):
            return "c-" + s.name

    inv = pinned(store)
    g = RecordedGraph(store, inv)
    a = g.add(*prop(None, "a"))
    assert g.node(a).proposal.spec == spec("a")
    stub = RecordedGraph.resume(store, inv).node(a).proposal.spec
    assert stub.param_names == ["k0"] and stub.text == spec("a").text and stub.states == ()
    assert RecordedGraph.resume(store, inv, grammar=Grammar()).node(a).proposal.spec == spec("a")


COSTS = (0.1 + 0.2, 1.0 / 3.0, 2.75)  # not all exact binary fractions: a lossy round trip would show


def _costed_graph(graph, costs=COSTS) -> list[str]:
    """Root plus one batch of three children with production ``costs``, all scored on the same observations."""
    root = graph.add(*prop(None, "root"))
    kids = []
    for name, cost in zip("bcd", costs):
        p, canon = prop(root, name)
        kids.append((replace(p, spec=replace(p.spec, production_cost=cost)), canon))
    ids = graph.add_batch(kids)
    for i, (nid, ll) in enumerate(zip([root, *ids], (-4.0, -3.1, -2.9, -3.3))):
        graph.attach_evidence(nid, evidence(nid, ("x:1", "x:2"), ll=ll))
    return ids


def test_resume_restores_production_cost_and_the_beliefs_bit_for_bit(store):
    """Improvements #17 (operator OQ-1): ``proposed`` carries ``production_cost``.

    The live graph, a stub resume and a resume through a grammar whose parse
    reads cost 0 must give ``PosteriorMass`` beliefs equal to the last bit.
    """
    class ZeroCostGrammar:  # re-parsing text cannot know the cost: every parse reads 0
        name, version = "fake", "1"

        def parse(self, text):
            return spec(text.split()[1])

        def canonical(self, s):
            return "c-" + s.name

    inv = pinned(store)
    live = RecordedGraph(store, inv)
    kids = _costed_graph(live)
    want = PosteriorMass().update(live.snapshot())
    costs = {n.id: n.proposal.spec.production_cost for n in live.nodes()}
    assert [costs[k] for k in kids] == list(COSTS)
    assert [r.payload["production_cost"] for r in store.records(inv, "hypothesis")
            if r.payload["event"] == "proposed"] == [0.0, *COSTS]
    for again in (RecordedGraph.resume(store, inv), RecordedGraph.resume(store, inv, grammar=ZeroCostGrammar())):
        assert {n.id: n.proposal.spec.production_cost for n in again.nodes()} == costs
        got = PosteriorMass().update(again.snapshot())
        assert {k: b.mass.hex() for k, b in got.items()} == {k: b.mass.hex() for k, b in want.items()}
    # the field matters: the same graph at zero cost believes something else
    zero = MemoryGraph()
    assert _costed_graph(zero, (0.0, 0.0, 0.0)) == kids
    assert [PosteriorMass().update(zero.snapshot())[k].mass for k in kids] != [want[k].mass for k in kids]


@pytest.mark.parametrize("cost", [-0.5, math.inf, math.nan])
def test_an_invalid_production_cost_is_never_recorded(store, cost):
    inv = pinned(store)
    g = RecordedGraph(store, inv)
    p, canon = prop(None, "a")
    with pytest.raises(DiscoveryError, match="production_cost"):
        g.add(replace(p, spec=replace(p.spec, production_cost=cost)), canon)
    assert list(store.records(inv, "hypothesis")) == []


def test_a_proposed_record_without_production_cost_is_refused(store):
    inv = pinned(store)
    g = MemoryGraph()
    g.add(*prop(None, "a"))
    payload = {"schema": 0, "event": "proposed", "node_id": g.root_ids()[0], "parent_id": None, "move": "structure",
               "spec": {"text": "t", "canonical": "c-a", "name": "a", "param_names": []},
               "sibling_set": [g.root_ids()[0]], "proposer_id": "grammar", "rationale": "", "production": "add_term"}
    with pytest.raises(WorkbookError) as e:
        store.append(inv, "hypothesis", payload)
    assert (e.value.error, e.value.path) == ("invalid", "payload.production_cost")
    with pytest.raises(DiscoveryError, match="production_cost"):
        MemoryGraph().apply(payload)


# --------------------------------------------------------------------------
# The record kind in the validator


def test_a_hypothesis_record_without_event_is_refused(store):
    inv = pinned(store)
    with pytest.raises(WorkbookError) as e:
        store.append(inv, "hypothesis", {"schema": 0, "node_id": "n1"})
    assert (e.value.error, e.value.path) == ("invalid", "payload.event")
    with pytest.raises(WorkbookError) as e:
        store.append(inv, "hypothesis", {"schema": 1, "event": "exposed", "node_id": "n1"})
    assert e.value.path == "payload.schema"


def test_a_legal_sequence_verifies(store):
    inv = pinned(store)
    g = RecordedGraph(store, inv)
    root = g.add(*prop(None, "root"))
    g.record_exposure(root, "fit", ["x:1"])
    g.attach_evidence(root, evidence(root, ("x:1",)))
    g.set_status(root, "adopted")
    kids = g.add_batch([prop(root, "b"), prop(root, "c")])
    for k in kids:
        g.register(k, root, 0.025)
    g.attach_evidence(kids[0], evidence(kids[0], ("x:2",)))
    g.attach_claim(kids[0], Claim(kids[0], root, 50.0, 0.025, ("x:3",), "eprocess", "1"))
    g.set_status(kids[0], "supported", "e > 1/alpha_share")
    g.set_status(kids[1], "retired", "budget")
    events = [r.payload["event"] for r in store.records(inv, "hypothesis")]
    assert events == ["proposed", "exposed", "scored", "adopted", "proposed", "proposed", "registered", "registered",
                      "scored", "claim_tested", "verdict", "retired"]
    assert store.verify(inv) and g.verify()
    fold = check_hypothesis_log([r.payload for r in store.records(inv, "hypothesis")])
    assert fold.status == {root: "adopted", kids[0]: "supported", kids[1]: "retired"} and fold.incumbent == root


def _vector_error(case) -> tuple | None:
    try:
        if "payload" in case:
            append_payload("hypothesis", case["payload"], None)
        else:
            check_hypothesis_log(case["sequence"])
    except WorkbookError as e:
        return (e.error, e.path) if e.error == "invalid" else (e.error, str(e))
    return None


def test_shared_vectors():
    """``tests/vectors/hypothesis.json`` is read by the Rust validator's tests too (one contract)."""
    doc = json.loads(VECTORS.read_text())
    assert doc["schema"] == 0 and len(doc["shape"]) >= 20 and len(doc["sequences"]) >= 8
    for case in doc["shape"] + doc["sequences"]:
        want = case["error"]
        got = _vector_error(case)
        if want is None:
            assert got is None, (case["name"], got)
        elif want["code"] == "invalid":
            assert got == ("invalid", want["path"]), case["name"]
        else:
            assert got == (want["code"], want["message"]), case["name"]

def test_snapshot_does_not_alias_recorded_evidence(store):
    g = RecordedGraph(store, pinned(store))
    root = g.add(*prop(None, "snapshot"))
    g.attach_evidence(root, evidence(root, ("train:1",)))
    g.snapshot().node(root).evidence.params["k0"] = 123.456
    assert g.node(root).evidence.params["k0"] == 0.5
    assert g.verify()


def test_new_evidence_invalidates_a_check_even_on_the_same_observations(store):
    g = RecordedGraph(store, pinned(store))
    root = g.add(*prop(None, "check"))
    ev = evidence(root, ("train:1",))
    adequacy = Adequacy(root, True, 1.0, 0.5, "chi2", ev.observation_ids)
    g.attach_assessment(root, ev, adequacy, None)
    g.attach_evidence(root, replace(ev, params={"k0": 1.0}))
    assert g.node(root).adequacy is None
    assert RecordedGraph.resume(store, g.investigation_id).node(root).adequacy is None
    with pytest.raises(DiscoveryError, match="does not match current evidence"):
        g.attach_adequacy(root, replace(adequacy, observation_ids=("train:2",)), evidence=g.node(root).evidence)
    assert g.verify()


def _mutate_tree(value):
    """Visit every field and change every writable container or dataclass field."""
    from dataclasses import fields, is_dataclass, FrozenInstanceError
    from collections.abc import Mapping

    if is_dataclass(value):
        for f in fields(value):
            _mutate_tree(getattr(value, f.name))
            try:
                setattr(value, f.name, None)
            except FrozenInstanceError:
                pass
    elif isinstance(value, Mapping):
        for member in tuple(value.values()):
            _mutate_tree(member)
        if isinstance(value, dict):
            value["__injected__"] = True
    elif isinstance(value, (tuple, list)):
        for member in value:
            _mutate_tree(member)
        if isinstance(value, list):
            value.append("__injected__")


def test_every_graph_read_returns_detached_nested_fields(store):
    g = RecordedGraph(store, pinned(store))
    proposal, canonical = prop(None, "root")
    proposal = replace(proposal, spec=replace(proposal.spec, derivatives={"T": "k"}))
    root = g.add(proposal, canonical)
    g.attach_assessment(root, evidence(root, ("old",)), Adequacy(root, True, 0.5, 0.5, "chi2", ("old",)), None)
    g.adopt(root)
    child = g.add(*prop(root, "child"))
    g.register(child, root, 0.05)
    g.attach_claim(child, Claim(child, root, 20, 0.05, ("fresh",), "eprocess", "1"))
    g.reject(root, "raw", "reason", "proposer")
    before = g.export()
    proposal.spec.derivatives["T"] = "tampered"
    view = g.snapshot()
    for graph in (g, view):
        for read in (lambda: graph.node(root), graph.nodes, graph.live, graph.root_ids,
                     lambda: graph.children(root), lambda: graph.parent(child)):
            _mutate_tree(read())
            assert graph.node(root).proposal.spec.derivatives == {"T": "k"}
            assert graph.node(child).claims[0].observation_ids == ("fresh",)
            assert g.export() == before and g.verify()
    for read in (g.export, g.handoff, g.rejected, lambda: g.exposures(root)):
        _mutate_tree(read())
        assert g.export() == before and g.verify()


def test_assessment_refuses_mismatched_checks_before_writing_anything(store):
    g = RecordedGraph(store, pinned(store))
    root = g.add(*prop(None, "checked"))
    prior = evidence(root, ("x", "y", "x"))
    valid = Adequacy(root, True, 0.1, 0.7, "chi2", ("y", "x", "x"))
    g.attach_assessment(root, prior, valid, None)
    before = g.export()
    updated = replace(prior, params={"k0": 1.0})
    with pytest.raises(DiscoveryError, match="does not match current evidence"):
        g.attach_assessment(root, updated, replace(valid, observation_ids=("x", "y")), None)
    assert g.export() == before
    g.attach_assessment(root, updated, replace(valid, passed=False), ("inadequate", "updated test"))
    with pytest.raises(DiscoveryError, match="does not match current evidence"):
        g.attach_adequacy(root, valid, evidence=prior)
    assert not g.node(root).adequacy.passed and g.verify()

def test_interruption_after_committed_scoring_recovers_the_live_graph(store, monkeypatch):
    g = RecordedGraph(store, pinned(store))
    root = g.add(*prop(None, "recovery"))
    ev = evidence(root, ("x",))
    check = Adequacy(root, True, 0.1, 0.8, "chi2", ("x",))
    apply = g._view.apply

    def interrupted(payload):
        apply(payload)
        if payload["event"] == "scored":
            raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(g._view, "apply", interrupted)
        with pytest.raises(KeyboardInterrupt):
            g.attach_assessment(root, ev, check, None)
    resumed = RecordedGraph.resume(store, g.investigation_id)
    assert g.node(root).adequacy == resumed.node(root).adequacy == check
    assert g.verify()

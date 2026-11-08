"""The exposure seam: observation ids, MemoryLedger and RecordedLedger, and freshness (design rule 3)."""

from __future__ import annotations

import numpy as np
import pytest

from autophys.data import Observation
from autophys.discovery import types as T
from autophys.discovery.exposure import MemoryLedger, RecordedLedger, observation_id
from autophys.discovery.graph import MemoryGraph, RecordedGraph
from autophys.discovery.types import Claim, DiscoveryError, ModelSpec, ParamDecl, Proposal
from autophys.store import MemoryStore, config_hash
from autophys.workbook import WorkbookStore

from .test_graph import evidence

CFG = {"name": "p", "params": {"a": {"lo": 0.1, "hi": 1.0}}}


def obs(i: int, experiment: str = "step") -> Observation:
    t = np.linspace(0.0, 1.0, 5)
    return Observation(experiment, {"amp": 1.0}, t, {"T": np.sin(t + i)}, {"T": 0.1})


def prop(parent, name):
    spec = ModelSpec(name=name, params=(ParamDecl("k", "1/s", 0.1, 10.0),), states=(), derivatives={},
                     observables=(), text=f"model {name}")
    return Proposal(parent, "structure", spec, "r", "grammar"), "c-" + name


def pinned(store) -> str:
    pid = store.ensure_project("p")
    ver = store.put_config_version(pid, config_hash(CFG), CFG)
    return store.create_investigation({"project_id": pid, "config_version": ver, "title": "t"})


@pytest.fixture(params=["memory", "recorded-memory", "recorded-workbook"])
def ledger(request, tmp_path):
    """``(graph, ledger, reopen)``; ``reopen()`` returns a ledger over the graph rebuilt from storage."""
    if request.param == "memory":
        g = MemoryGraph()
        yield g, MemoryLedger(g), None
        return
    store = MemoryStore() if request.param == "recorded-memory" else WorkbookStore(tmp_path / "p.ap-workbook")
    inv = pinned(store)
    g = RecordedGraph(store, inv)

    def reopen():
        again = RecordedGraph.resume(store, inv)
        return RecordedLedger(store, inv, again)

    yield g, RecordedLedger(store, inv, g), reopen
    if isinstance(store, WorkbookStore):
        store.close()


def test_observation_ids_are_content_addresses():
    a, b = obs(0), obs(0)
    assert observation_id(a) == observation_id(b)
    assert observation_id(a).startswith("step:")
    assert observation_id(obs(1)) != observation_id(a)
    assert observation_id(obs(0, "ramp")).startswith("ramp:")


def test_ledgers_satisfy_the_protocol(ledger):
    _g, led, _reopen = ledger
    assert isinstance(led, T.ExposureLedger)


def test_record_seen_and_exposures(ledger):
    g, led, reopen = ledger
    a = g.add(*prop(None, "a"))
    led.record(a, "fit", ["x:1", "x:2", "x:1"])
    led.record(a, "facts", [])
    led.record_observations(a, "design", [obs(3)])
    assert led.seen(a) == {"x:1", "x:2", observation_id(obs(3))}
    assert led.exposures(a) == [("fit", ("x:1", "x:2")), ("design", (observation_id(obs(3)),))]
    with pytest.raises(DiscoveryError, match="unknown node"):
        led.record("ghost", "fit", ["x"])
    with pytest.raises(DiscoveryError, match="payload.purpose"):
        led.record(a, "peek", ["x"])
    if reopen:
        again = reopen()
        assert again.exposures(a) == led.exposures(a) and again.seen(a) == led.seen(a)


def test_fresh_for_excludes_the_node_and_its_proposer_inputs(ledger):
    g, led, reopen = ledger
    data = [obs(i) for i in range(6)]
    ids = [observation_id(o) for o in data]
    root = g.add(*prop(None, "root"))
    led.record(root, "fit", ids[:2])
    led.record(root, "propose", ids[2:3])
    child = g.add(*prop(root, "child"))
    led.record(root, "fit", ids[3:4])  # seen by the parent after the child was proposed: still fresh for the child
    grandchild = g.add(*prop(child, "grandchild"))
    led.record(child, "score", ids[4:5])
    assert led.fresh_for(child, data) == [data[3], data[5]]
    assert led.fresh_for(grandchild, data) == data[4:]
    assert led.fresh_for(root, data) == data[4:]
    assert led.proposer_inputs(child) == set(ids[:3])
    if reopen:
        assert reopen().fresh_for(grandchild, data) == data[4:]


def test_scored_and_claimed_data_is_never_fresh_again(ledger):
    g, led, _reopen = ledger
    data = [obs(i) for i in range(4)]
    ids = [observation_id(o) for o in data]
    root = g.add(*prop(None, "root"))
    child = g.add(*prop(root, "child"))
    g.register(child, root, 0.05)
    g.attach_evidence(child, evidence(child, tuple(ids[:1])))
    fresh = led.fresh_for(child, data)
    assert fresh == data[1:]
    g.attach_claim(child, Claim(child, root, 4.0, 0.0, tuple(observation_id(o) for o in fresh[:2]), "eprocess", "1"))
    assert led.fresh_for(child, data) == data[3:]
    assert [p for p, _ in led.exposures(child)] == ["score", "claim"]
    with pytest.raises(DiscoveryError, match="not fresh"):
        g.attach_claim(child, Claim(child, root, 4.0, 0.0, (ids[1],), "eprocess", "1"))


def test_recorded_ledger_writes_exposed_events_through_the_graph(tmp_path):
    store = MemoryStore()
    inv = pinned(store)
    g = RecordedGraph(store, inv)
    led = RecordedLedger(store, inv, g)
    a = g.add(*prop(None, "a"))
    led.record(a, "claim", ["x:9"])
    rec = store.records(inv, "hypothesis")[-1].payload
    assert rec == {"schema": 0, "event": "exposed", "node_id": a, "purpose": "claim", "observation_ids": ["x:9"]}
    other = pinned(store)
    with pytest.raises(DiscoveryError, match="same store and investigation"):
        RecordedLedger(store, other, g)
    with pytest.raises(DiscoveryError, match="same store and investigation"):
        RecordedLedger(MemoryStore(), inv, g)
    with pytest.raises(DiscoveryError, match="MemoryGraph"):
        MemoryLedger(g)

@pytest.mark.parametrize("wrapper", ["provenance", "row_and_mapping_order"])
def test_measurement_identity_survives_reimport_and_reordering(ledger, wrapper):
    from dataclasses import replace

    graph, exposure, reopen = ledger
    root = graph.add(*prop(None, "stable"))
    sample = Observation("pulse", {"amp": 2.0, "nested": {"a": 1, "b": [2, 3]}},
                         np.array([0.0, 1.0]), {"T": np.array([4.0, 5.0]), "I": np.array([6.0, 7.0])},
                         {"T": 0.5, "I": 0.2})
    if wrapper == "provenance":
        imported = replace(sample, source="archive", split="validation", meta={"import_batch": [23]})
    else:
        imported = replace(sample, settings={"nested": {"b": [2, 3], "a": 1}, "amp": 2.0},
                           t=sample.t[::-1], y={ch: sample.y[ch][::-1] for ch in ("I", "T")})
    assert sample.digest() != imported.digest()
    assert observation_id(sample) == observation_id(imported)
    exposure.record_observations(root, "facts", [sample])
    assert (reopen() if reopen else exposure).fresh_for(root, [imported]) == []


@pytest.mark.parametrize("field", ["experiment", "settings", "t", "y", "sigma"])
def test_every_measured_component_changes_the_freshness_key(field):
    from dataclasses import replace

    a = obs(0)
    changes = {"experiment": "ramp", "settings": {"amp": 2.0}, "t": a.t[::-1],
               "y": {"T": a.y["T"][::-1]}, "sigma": {"T": 0.125}}
    assert observation_id(a) != observation_id(replace(a, **{field: changes[field]}))


def test_pulse_freshness_identity_matches_shared_record_vector():
    import json
    from .test_graph import VECTORS

    rows = json.loads(VECTORS.read_text())["sequences"]
    vector = next(row for row in rows if row["name"] == "the same pulse content cannot be claimed after shared inspection")
    sample = Observation("pulse", {"amp": 2.0}, np.array([0.0, 1.0]), {"T": np.array([4.0, 5.0])}, {"T": 0.5})
    for payload in vector["sequence"]:
        if "observation_ids" in payload:
            assert payload["observation_ids"] == [observation_id(sample)]

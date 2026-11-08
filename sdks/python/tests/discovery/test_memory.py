"""Memory: null and TF-IDF retrieval."""

from __future__ import annotations

from autophys.discovery.memory import NullMemory, RetrievalMemory, flatten, tokens
from autophys.discovery.types import Memory

THERMAL = {"nodes": [{"id": "n1", "spec": "thermal rc block heater", "status": "supported",
                      "rationale": "a second thermal mass explains the slow tail"}], "schema": 0}
OSCILLATOR = {"nodes": [{"id": "n2", "spec": "spring mass damper oscillator", "status": "refuted",
                         "rationale": "nonlinear spring stiffening at large amplitude"}]}
BATTERY = "battery equivalent circuit: an RC pair for diffusion, ohmic resistance, open circuit voltage"


def test_null_memory_recalls_nothing():
    mem = NullMemory()
    assert isinstance(mem, Memory)
    mem.remember(THERMAL, source="run-1")
    assert mem.recall("thermal") == []


def test_tokens_and_flatten():
    assert tokens("The Thermal-RC of a block_2!") == ["thermal", "rc", "block_2"]
    text = flatten(THERMAL)
    assert "rationale" in text and "slow tail" in text and "0" not in text.split()


def test_recall_ranks_the_relevant_document_first():
    mem = RetrievalMemory()
    assert isinstance(mem, Memory)
    for src, doc in (("thermal", THERMAL), ("osc", OSCILLATOR), ("battery", BATTERY)):
        mem.remember(doc, source=src)
    notes = mem.recall("spring stiffening oscillator", k=2)
    assert notes[0].source == "osc"
    assert len(notes) == 1  # no other document shares a term
    notes = mem.recall("thermal mass tail", k=5)
    assert notes[0].source == "thermal" and 0 < notes[0].score <= 1.0
    assert "thermal" in notes[0].text and len(notes[0].text) <= 500
    assert mem.recall("the of and") == []  # stopwords only
    assert mem.recall("unrelated words") == []


def test_snippets_are_bounded():
    mem = RetrievalMemory()
    mem.remember("filler " * 400 + "needle here " + "filler " * 400, source="long")
    (note,) = mem.recall("needle")
    assert len(note.text) <= 500 and "needle" in note.text


def test_persistence_round_trips(tmp_path):
    mem = RetrievalMemory(tmp_path / "mem")
    mem.remember(THERMAL, source="thermal")
    mem.remember(BATTERY, source="battery")
    assert (tmp_path / "mem" / "memory.jsonl").exists()
    again = RetrievalMemory(tmp_path / "mem")
    assert len(again) == 2
    assert again.recall("ohmic resistance")[0].source == "battery"
    assert [(n.source, n.score) for n in again.recall("thermal heater")] == \
           [(n.source, n.score) for n in mem.recall("thermal heater")]

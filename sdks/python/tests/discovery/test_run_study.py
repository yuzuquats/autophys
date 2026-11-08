"""The study driver ``studies/discovery-thermal.backtest/run_study.py``: one cheap run, and the live gate."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

STUDY = Path(__file__).resolve().parents[4] / "studies" / "discovery-thermal.backtest"


@pytest.fixture(scope="module")
def run_study():
    spec = importlib.util.spec_from_file_location("discovery_thermal_run_study", STUDY / "run_study.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_one_scripted_bare_run_writes_rows_and_summary(run_study, tmp_path):
    out = tmp_path / "pass"
    code = run_study.main(["--out", str(out), "--policy", "discovery-scripted", "--arms", "bare",
                           "--cases", "null-twin", "--seeds", "0"])
    assert code == 0
    rows = [json.loads(line) for line in (out / "rows.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["arm"] == "bare" and rows[0]["case"] == "null-twin"
    summary = json.loads((out / "summary.json").read_text())
    assert summary["pass"]["policy"] == "discovery-scripted" and summary["pass"]["runs"] == 1
    assert summary["pass"]["errors"] == 0 and summary["pass"]["seeds"] == [0]
    assert not (out / "errors.jsonl").exists()
    assert (out / "timing.csv").read_text().count("\n") == 2
    assert list((out / "runs" / "bare").glob("null-twin-*/seed-0/endpoint.json"))
    # a second pass into the same directory is refused: runs are never reused
    assert run_study.main(["--out", str(out), "--arms", "bare", "--cases", "null-twin"]) == 2


def test_reason_without_the_live_gate_exits_before_touching_anything(run_study, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("AUTOPHYS_ALLOW_LIVE_REASON", raising=False)
    out = tmp_path / "live"
    assert run_study.main(["--out", str(out), "--policy", "reason", "--model", "m"]) == 2
    assert not out.exists()
    assert "AUTOPHYS_ALLOW_LIVE_REASON=1" in capsys.readouterr().err


def test_unknown_arm_is_refused(run_study, tmp_path):
    assert run_study.main(["--out", str(tmp_path / "x"), "--arms", "nope"]) == 2
    assert not (tmp_path / "x").exists()


def test_reason_policy_options_reach_the_reasoner_offline(run_study, tmp_path, monkeypatch):
    """With the gate set but an empty cassette, the model spec reaches ``reason_policy`` and nothing is sent:
    every decision is a replay miss, so the run finishes ``failed`` and the pass records it as a row."""
    cassette = tmp_path / "empty.jsonl"
    cassette.write_text("")
    monkeypatch.setenv("AUTOPHYS_ALLOW_LIVE_REASON", "1")
    monkeypatch.setenv("AUTOPHYS_REASON_REPLAY", str(cassette))
    monkeypatch.setenv("AUTOPHYS_REASON_SYSTEM_ROLE", "developer")  # recorded, so the driver's write is undone
    out = tmp_path / "replay"
    code = run_study.main(["--out", str(out), "--policy", "reason", "--model", "glm-test", "--effort", "low",
                           "--arms", "bare", "--cases", "null-twin", "--tokens-limit", "1000",
                           "--system-role", "system"])
    assert code == 0
    rows = [json.loads(line) for line in (out / "rows.jsonl").read_text().splitlines()]
    assert [r["status"] for r in rows] == ["failed"]
    summary = json.loads((out / "summary.json").read_text())["pass"]
    assert summary["model"] == "glm-test" and summary["route"] == "baseten" and summary["tokens_limit"] == 1000
    config = next((out / "runs" / "bare").glob("null-twin-*/seed-0/config.json"))
    assert json.loads(config.read_text())["config"]["limits"]["tokens"] == 1000

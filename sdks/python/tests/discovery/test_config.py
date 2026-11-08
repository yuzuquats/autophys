"""DiscoveryConfig: the seam names, validation, the dict/TOML shape, the config hash and name resolution."""

from __future__ import annotations

import json

import pytest

from autophys.discovery.config import CHOICES, DiscoveryConfig, resolve, root_text
from autophys.discovery.grammar import BUNDLED_SPECS
from autophys.discovery.types import DiscoveryError
from autophys.models import thermal_rc
from autophys.project import Project


def test_defaults_round_trip_through_the_dict_shape():
    cfg = DiscoveryConfig()
    d = cfg.to_dict()
    assert d["enabled"] is True and d["graph"] == "recorded" and d["claim"] == "eprocess"
    assert "limits" not in d and "memory_root" not in d and "evidence_dir" not in d
    assert DiscoveryConfig.from_dict(d) == cfg
    json.dumps(d, allow_nan=False)


def test_every_implementation_name_resolves():
    for seam, names in CHOICES.items():
        for name in names:
            extra = {"objective": "R*C", "decision_space": {"power": [1.0, 20.0]}} if name == "decision" else {}
            cfg = DiscoveryConfig(**{seam: name, **extra})
            if seam == "graph":
                continue  # the graph needs a store; built by the harness
            seams = resolve(cfg, experiments=thermal_rc.experiments, seed=1)
            obj = seams["scorer" if seam == "evidence" else "generator" if seam == "generator" else seam]
            if seam == "designer":
                obj = obj([])
            assert obj is not None


@pytest.mark.parametrize("bad, message", [
    ({"claim": "bonferroni"}, "is not an implementation"),
    ({"alpha": 1.5}, "alpha"),
    ({"max_children": 0}, "max_children"),
    ({"authorization": "fixed:7"}, "level"),
    ({"authorization": "budgeted:-1"}, "openness budget"),
    ({"authorization": "open"}, "expected fixed"),
    ({"designer": "decision"}, "objective"),
    ({"decision_space": {"power": [1.0]}}, "lo, hi"),
    ({"limits": {"hours": 3}}, "unknown kind"),
    ({"score_starts": 0}, "score_starts"),
])
def test_invalid_values_are_refused(bad, message):
    with pytest.raises(DiscoveryError, match=message):
        DiscoveryConfig.from_dict(bad)


def test_unknown_keys_are_refused():
    with pytest.raises(DiscoveryError, match="unknown discovery keys"):
        DiscoveryConfig.from_dict({"proposr": "grammar"})


def test_bench_ids_and_key_names_are_accepted():
    cfg = DiscoveryConfig.from_dict({
        "belief": "posterior-mass", "claim": "e-process", "search": "best-first",
        "authorization": "fixed-openness", "candidates": "catalogue", "openness": 2, "objective": "none",
        "root": "thermal_rc", "memory_root": "/tmp/x", "evidence_dir": "/tmp/y",
        "limits": {"steps": 10, "tokens": None}})
    assert (cfg.belief, cfg.claim, cfg.search, cfg.authorization) == ("posterior", "eprocess", "best_first", "fixed")
    assert cfg.openness_level == 2 and cfg.objective is None and cfg.limits == {"steps": 10.0, "tokens": None}
    assert "memory_root" not in cfg.to_dict()
    assert root_text(cfg, "anything") == BUNDLED_SPECS["thermal_rc"]


def test_root_defaults_to_the_bundled_spec_and_fails_clearly():
    assert root_text(DiscoveryConfig(), "thermal_rc") == BUNDLED_SPECS["thermal_rc"]
    with pytest.raises(DiscoveryError, match="needs a root structure"):
        root_text(DiscoveryConfig(), "my_model")


def test_project_hash_is_unchanged_without_discovery():
    plain = Project(name="t", simulator=thermal_rc)
    assert "discovery" not in plain.config()
    with_cfg = Project(name="t", simulator=thermal_rc, discovery={"alpha": 0.1})
    assert isinstance(with_cfg.discovery, DiscoveryConfig) and with_cfg.discovery.alpha == 0.1
    assert with_cfg.config()["discovery"] == with_cfg.discovery.to_dict()
    assert with_cfg.config_version != plain.config_version
    # run-location keys never change the hash
    a = Project(name="t", simulator=thermal_rc, discovery={"memory_root": "/a"})
    b = Project(name="t", simulator=thermal_rc, discovery={"memory_root": "/b"})
    assert a.config_version == b.config_version


def test_project_refuses_a_non_config():
    with pytest.raises(ValueError, match="discovery must be"):
        Project(name="t", simulator=thermal_rc, discovery="yes")


def test_rust_actions_json_mirrors_python_actions():
    from pathlib import Path

    from autophys.agent import ACTIONS

    path = Path(__file__).resolve().parents[3] / "rust" / "src" / "agent" / "actions.json"
    assert json.loads(path.read_text()) == ACTIONS


def test_one_prompt_schema_and_playbook_list_every_action():
    import hashlib
    from pathlib import Path

    from autophys.agent import (ACTIONS, DECISION_SCHEMA, DISCOVERY_ACTIONS, ReasonLanePolicy, system_prompt)
    from autophys.reasoner import FakeReasoner

    prompt = system_prompt()
    # Pinned also by Rust tests/conformance.rs (PROMPT_SHA256); the shared cassette
    # tests/conformance/reasoner/spark-oscillator.jsonl is keyed by it (OQ-4, 2026-11-08).
    assert hashlib.sha256(prompt.encode()).hexdigest() == \
        "af96fdfa511021a7a2477072c7fdb1072acf6ae79e94d9eb0d3b390c8d22a595"
    assert DECISION_SCHEMA["properties"]["action"]["enum"] == list(ACTIONS) and len(ACTIONS) == 16
    assert all(f"- {a}:" in prompt for a in ACTIONS) and "structure (" in prompt and "## Discovery" in prompt
    assert set(DISCOVERY_ACTIONS) < set(ACTIONS)
    policy = ReasonLanePolicy(FakeReasoner(lambda m: {}))
    assert policy._system == prompt and policy.schema is DECISION_SCHEMA and policy.playbook.name == "default"
    rust = Path(__file__).resolve().parents[3] / "rust" / "src" / "agent" / "system-prompt.txt"
    assert prompt.split("\n\nStrategy:\n")[0] == rust.read_text()


@pytest.mark.parametrize("action, args, message", [
    ("propose_model", {}, "k"),
    ("propose_model", {"k": 9}, "1..8"),
    ("adopt", {"node_id": ""}, "node_id"),
    ("propose_measurement", {"channel": "2x", "expression": "T", "unit": "degC", "settings": {}}, "channel"),
    ("propose_measurement", {"channel": "x", "expression": "T", "unit": "degC", "settings": []}, "settings"),
    ("stop", {"status": "validated", "structure": 3}, "structure"),
])
def test_decision_parse_checks_discovery_arguments(action, args, message):
    from autophys.agent import Decision, DecisionError

    d = {"hypothesis": "h", "evidence": [], "action": action, "arguments": args, "expected_information": "i"}
    with pytest.raises(DecisionError, match=message):
        Decision.parse(d, param_names=["C", "R"], catalog=["pulse"])

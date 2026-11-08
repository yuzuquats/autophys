"""Offline decision brains for :class:`~autophys.reasoner.FakeReasoner` and the
typed playbook settings they read.

With them an investigation, the benchmark, research and the autoloop run end to
end without a model (the ``autophys`` CLI's ``fake-reasoner`` policy and
``heuristic`` researcher are the Rust counterparts, ``autophys::agent::heuristic``).
Formerly part of ``autophys.bench``.
"""

from __future__ import annotations

import json
import re


# Typed settings a playbook may state on lines such as `- compare_variants: never`.
# Only the offline fake reasoner reads them, so the research loop can be checked end
# to end without a model; a real model reads the playbook's prose. The first value is
# the default and reproduces the scripted baseline.
STRATEGY_SETTINGS = {
    "compare_variants": ("on_misfit", "never"),
    "experiments": ("as_needed", "none"),
}


def strategy_settings(system_prompt: str) -> dict:
    """The STRATEGY_SETTINGS stated in a system prompt's strategy part, with defaults."""
    found = {key: values[0] for key, values in STRATEGY_SETTINGS.items()}
    strategy = system_prompt.split("\nStrategy:\n", 1)[-1]
    for key, allowed in STRATEGY_SETTINGS.items():
        m = re.search(rf"^\s*-?\s*{key}:\s*(\S+)\s*$", strategy, re.M)
        if m:
            if m.group(1) not in allowed:
                raise ValueError(f"playbook setting {key}: {m.group(1)!r} is not one of {allowed}")
            found[key] = m.group(1)
    return found


def set_setting(text: str, key: str, value: str) -> str:
    """``text`` with the typed setting ``key`` (STRATEGY_SETTINGS) set to ``value``."""
    assert key in STRATEGY_SETTINGS and value in STRATEGY_SETTINGS[key]
    # Spaces and tabs only: \s would also match the line break and eat it.
    line = re.compile(rf"^([ \t]*-?[ \t]*){key}:[ \t]*\S+[ \t]*$", re.M)
    if line.search(text):
        return line.sub(lambda m: f"{m.group(1)}{key}: {value}", text, count=1)
    body = text.rstrip("\n")
    if not re.search(r"^Settings:\s*$", body, re.M):
        body += "\n\nSettings:"
    return body + f"\n- {key}: {value}\n"


def heuristic_responder(messages: list[dict]) -> str:
    """A FakeReasoner brain that reads the rendered diagnostics and the playbook settings.

    With default settings it mirrors the scripted baseline, so a benchmark with it
    checks that the text diagnostics carry everything a decision needs. Playbook
    settings (STRATEGY_SETTINGS) change its strategy the way an edit would steer a model.
    """
    text = messages[-1]["content"]
    settings = strategy_settings(messages[0]["content"]) if len(messages) > 1 else strategy_settings("")

    def line(tag: str) -> str:
        m = re.search(rf"^{tag}: (.*)$", text, re.M)
        return m.group(1) if m else ""

    def out(action, args, hyp):
        return json.dumps({"hypothesis": hyp, "evidence": [line("FIT")[:80]], "action": action, "arguments": args,
                           "expected_information": "see tool result"})

    fit, sens, rank, val, bud = line("FIT"), line("SENSITIVITY"), line("RANKING"), line("VALIDATION"), line("BUDGET")
    b = dict(kv.split("=") for kv in bud.split())
    if not fit.startswith("current"):
        return out("optimize_parameters", {}, "calibrate to the current measurements")
    chi = float(re.search(r"chi2/N=(\S+)", fit).group(1))
    if (settings["compare_variants"] == "on_misfit" and chi > 2 and line("COMPARED") == "no"
            and "," in line("MODEL").split("variants=")[-1]):
        return out("compare_models", {"adopt": True}, "misfit suggests a sensor offset")
    if not sens.startswith("current"):
        return out("analyze_sensitivity", {}, "check what the data determines")
    non = re.search(r"non_identified=(\S+)", sens).group(1)
    ident = re.search(r" identified=(\S+)", sens).group(1)
    catalog = line("CATALOG")
    need = settings["experiments"] != "none" and (non != "none" or b["experiments_requested"] == "0")
    if need and int(b["experiments_left"]) > 0 and not catalog.startswith("none"):
        if not rank.startswith("current"):
            return out("rank_experiments", {"criterion": "min_eig"}, "find the most informative experiment")
        best = re.search(r"top=(\S+)", rank).group(1)
        return out("request_experiment", {"experiment": best}, f"{best} resolves the weakest direction")
    if not val.startswith("current"):
        return out("validate_predictions", {}, "check predictions on the validation split")
    passed = "passed=yes" in val
    ids = [] if ident == "none" else ident.split(",")
    return out("stop", {"status": "validated" if passed and non == "none" else "inconclusive", "identified": ids,
                        "summary": "heuristic fake reasoner"}, "done")


def overclaiming_responder(messages: list[dict]) -> str:
    """A fake that follows the heuristic but claims every parameter identified at stop."""
    d = json.loads(heuristic_responder(messages))
    if d["action"] == "stop":
        params = re.search(r"^PARAMS: (.*)$", messages[-1]["content"], re.M).group(1)
        d["arguments"]["identified"] = [p.split(" ")[0] for p in params.split("; ")]
        d["arguments"]["status"] = "validated"
    return json.dumps(d)


# --------------------------------------------------------------------------
# Discovery: the scripted discovery plan, driven from the rendered text alone

_NODE_LINE = re.compile(r"^  node (\S+) (\S+) status=(\S+) belief=(\S+) e=(\S+) adequate=(yes|no|n/a) "
                        r"chi2/N=(\S+) children=(\d+)$")
_DESIGN_ROW = re.compile(r"^(\S+) score=(\S+)(?: separates (\S+))?$")


def _number(s: str) -> float | None:
    """A value as ``agent._fmt`` renders it: ``n/a`` is ``None``, ``inf`` is infinite."""
    if s in ("n/a", "None"):
        return None
    return float("inf") if s == "inf" else float(s)


def _budget_value(s: str):
    try:
        return int(s)
    except ValueError:
        return float(s)


def parse_rendered_facts(text: str) -> dict | None:
    """The part of the facts a discovery plan reads, recovered from ``agent.render_facts`` output.

    Returns ``None`` when the text has no discovery section (the ``bare`` arm). Each node's ``parent`` is
    unknown from the text (it is filled in by :class:`DiscoveryHeuristicResponder`). Only the lines between
    ``STRUCTURES:`` and ``DISCOVERY_BUDGET:`` are read as nodes, so recalled notes (free text) cannot
    impersonate a node.
    """
    lines = text.split("\n")

    def first(tag: str) -> str | None:
        prefix = tag + ": "
        return next((ln[len(prefix):] for ln in lines if ln.startswith(prefix)), None)

    inc = first("INCUMBENT")
    if inc is None:
        return None
    m = re.match(r"^(\S+) (\S+) adopted=(yes|no)$", inc)
    if not m:
        raise ValueError(f"unreadable INCUMBENT line: {inc!r}")
    incumbent = {"id": m.group(1), "name": m.group(2), "adopted": m.group(3) == "yes"}
    nodes, inside = [], False
    for ln in lines:
        if ln.startswith("STRUCTURES: "):
            inside = True
            continue
        if not inside:
            continue
        nm = _NODE_LINE.match(ln)
        if not nm:
            break
        nid, name, status, belief, e, adequate, chi2, children = nm.groups()
        nodes.append({"id": nid, "name": name, "status": status, "belief": _number(belief) or 0.0,
                      "cumulative_e": _number(e), "adequacy_passed": {"yes": True, "no": False, "n/a": None}[adequate],
                      "chi2_per_n": _number(chi2), "n_children": int(children), "parent": None})
    design = []
    row_text = first("DESIGN")
    for part in (row_text.split("; ") if row_text else []):
        dm = _DESIGN_ROW.match(part)
        if dm:
            design.append({"candidate": dm.group(1), "score": _number(dm.group(2)),
                           "discriminates": dm.group(3).split("|") if dm.group(3) else []})
    budget = {k: _budget_value(v) for k, v in (kv.split("=", 1) for kv in (first("BUDGET") or "").split())}
    catalog_text = first("CATALOG") or ""
    catalog = [] if catalog_text.startswith("none") or not catalog_text else catalog_text.split(", ")
    observations = []
    measured = re.sub(r"^version=\S+ ?", "", first("MEASUREMENTS") or "")
    for part in (measured.split("; ") if measured else []):
        tokens = part.split()
        if len(tokens) >= 2:
            observations.append({"split": tokens[0], "experiment": tokens[1]})
    return {"budget": budget, "catalog": catalog, "measurements": {"observations": observations},
            "discovery": {"incumbent": incumbent, "nodes": nodes, "design": design}}


class _TextCalibration:
    """The calibration plan the discovery plan hands over to, answered by :func:`heuristic_responder`."""

    def __init__(self, owner: "DiscoveryHeuristicResponder") -> None:
        self.owner = owner

    def _choose(self, f: dict):
        from .agent import Decision

        d = json.loads(heuristic_responder(self.owner.messages))
        return Decision(d["hypothesis"], d["evidence"], d["action"], d["arguments"], d["expected_information"])


class DiscoveryHeuristicResponder:
    """A FakeReasoner brain for discovery: :class:`~autophys.synthetic.DiscoveryScriptedPolicy`'s plan, read
    from the rendered diagnostics only.

    The plan object itself is reused, so the two cannot drift; what this class adds is that every fact the
    plan reads comes from the last user message (``agent.render_facts`` output): the INCUMBENT, the node
    lines, DESIGN, BUDGET, CATALOG and MEASUREMENTS. Where the plan hands over to the calibration sequence
    (the root passed adequacy), and on text without discovery lines (the ``bare`` arm), the decision is
    :func:`heuristic_responder`'s. Comparing a run under this brain with the same run under
    ``discovery-scripted`` checks that the text carries everything a discovery decision needs.

    Stateful: one instance per investigation. The text does not say which node is a refinement; the nodes
    present at the first discovery render are the roots and every later node is a refinement (the plan
    expands once, so depth never matters). ``k`` overrides the plan's refinements per proposal.
    """

    name = "discovery-fake-reasoner"

    def __init__(self, k: int | None = None) -> None:
        from .synthetic import DiscoveryScriptedPolicy

        self.plan = DiscoveryScriptedPolicy()
        self.plan.calibration = _TextCalibration(self)
        if k is not None:
            self.plan.k = k
        self.messages: list[dict] = []
        self.roots: set[str] | None = None

    @property
    def k(self) -> int:
        return self.plan.k

    @k.setter
    def k(self, value: int) -> None:
        self.plan.k = value

    def __call__(self, messages: list[dict]) -> str:
        self.messages = messages
        f = parse_rendered_facts(messages[-1]["content"])
        if f is None:
            return heuristic_responder(messages)
        nodes = f["discovery"]["nodes"]
        if self.roots is None:
            self.roots = {n["id"] for n in nodes}
        for n in nodes:
            n["parent"] = None if n["id"] in self.roots else "refinement"
        decision = self.plan._choose(f)
        args = dict(decision.arguments)
        if decision.action == "stop" and str(args.get("summary", "")).startswith("discovery-scripted:"):
            args["summary"] = "discovery-fake-reasoner:" + args["summary"][len("discovery-scripted:"):]
        return json.dumps({"hypothesis": decision.hypothesis, "evidence": list(decision.evidence),
                           "action": decision.action, "arguments": args,
                           "expected_information": decision.expected_information})

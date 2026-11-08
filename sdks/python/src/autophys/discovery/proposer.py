"""Proposers: where new model structures come from (design: proposer row; review R9/G10).

A proposer turns one node of the graph into up to ``k`` refinement
:class:`~autophys.discovery.types.Proposal` values (move ``structure``). It
never writes to the graph: the harness adds the batch, registers each child's
alpha share and records what the proposer saw. Output the grammar refused is
returned as ``(raw_hash, reason)`` rejections so the harness can record them
(``rejected`` events) and the censorship rate stays measurable (G10).

* :class:`GrammarProposer`: one-step productions of ``Grammar.refinements``,
  taken breadth-first across productions (cheapest production first, then
  round-robin), so ``k = 4`` tries one of each kind instead of four variants of
  the first. Deterministic; sees the structure only.
* :class:`ReasonerProposer`: asks a :class:`~autophys.reasoner.Reasoner` for
  grammar text given the parent's text, its adequacy and a residual summary.
  Every reply is parsed by the grammar (no ``eval``); refused texts become
  rejections. Every request and reply is returned in ``trace`` for the step record.

No proposer is in ``types.py`` (the design names ``ModelProposer.propose``);
the signature here adds the grammar and a context mapping, since a proposer
needs both and the snapshot carries neither.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Mapping

from .types import Adequacy, DiscoveryError, Grammar, GraphSnapshot, ModelSpec, Proposal

#: Proposal batches are capped here whatever ``k`` the caller asks for.
MAX_K = 8


def raw_hash(text: str) -> str:
    """sha256 of the raw proposer output, as the ``rejected`` event records it."""
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def unique_refinements(snapshot: GraphSnapshot, grammar: Grammar) -> Callable[[ModelSpec], bool]:
    """Return a filter over canonical structures, seeded with the graph's identities."""
    seen = {node.canonical for node in snapshot.nodes()}

    def novel(spec: ModelSpec) -> bool:
        key = grammar.canonical(spec)
        if key in seen:
            return False
        seen.add(key)
        return True

    return novel


class GrammarProposer:
    """One-step grammar refinements, breadth-first across productions."""

    id = "grammar"

    def propose(self, snapshot: GraphSnapshot, node_id: str, adequacy: Adequacy | None, k: int, *,
                grammar: Grammar, context: Mapping[str, Any] | None = None
                ) -> tuple[list[Proposal], list[tuple[str, str]], dict]:
        node = snapshot.node(node_id)
        novel = unique_refinements(snapshot, grammar)
        refinements = grammar.refinements(node.proposal.spec)
        kids = [child for child in refinements if novel(child[0])]
        by_production: dict[str, list] = {}
        for spec, production, cost in kids:
            by_production.setdefault(production, []).append((spec, production, cost))
        order = sorted(by_production, key=lambda p: (min(c for _s, _p, c in by_production[p]),
                                                     list(by_production).index(p)))
        picked: list = []
        depth = 0
        while len(picked) < k and any(depth < len(by_production[p]) for p in order):
            for p in order:
                if depth < len(by_production[p]) and len(picked) < k:
                    picked.append(by_production[p][depth])
            depth += 1
        why = "adequacy failed" if adequacy is not None and not adequacy.passed else "refine the structure"
        out = [Proposal(node_id, "structure", spec, f"{production}: {why}", self.id, production)
               for spec, production, _cost in picked]
        return out, [], {"available": len(kids), "picked": [s.name for s, _p, _c in picked],
                         "duplicates": len(refinements) - len(kids)}


PROPOSER_SYSTEM = """You propose refinements of a mechanistic model, written in the autophys formula grammar.
Reply with JSON only: {"proposals": [{"text": "<complete grammar text of one model>", "rationale": "<why>"}]}.
Each text must be a complete model (model, param, input, state, d X/dt, observe lines) that keeps the parent's
inputs and observables and changes the structure by one idea. Units are checked; unknown functions are refused."""


class ReasonerProposer:
    """A reasoner proposes inside the grammar; the parser rejects the rest."""

    id = "reasoner"

    def __init__(self, reasoner: Any = None, *, effort: str | None = "low", max_tokens: int = 4000) -> None:
        self.reasoner = reasoner
        self.effort = effort
        self.max_tokens = max_tokens

    def messages(self, parent_text: str, adequacy: Adequacy | None, k: int,
                 context: Mapping[str, Any] | None) -> list[dict]:
        lines = [f"Propose up to {k} refinements of this model:", parent_text.rstrip(), ""]
        if adequacy is not None:
            lines.append(f"Adequacy: passed={adequacy.passed} chi2={adequacy.statistic:.6g} "
                         f"p={adequacy.p_value:.3g} ({adequacy.checker_id})")
        for key, value in sorted((context or {}).items()):
            lines.append(f"{key}: {value}")
        return [{"role": "developer", "content": PROPOSER_SYSTEM}, {"role": "user", "content": "\n".join(lines)}]

    def propose(self, snapshot: GraphSnapshot, node_id: str, adequacy: Adequacy | None, k: int, *,
                grammar: Grammar, context: Mapping[str, Any] | None = None
                ) -> tuple[list[Proposal], list[tuple[str, str]], dict]:
        if self.reasoner is None:
            raise DiscoveryError("the reasoner proposer has no reasoner; pass one to discovery.config.build")
        from ..reasoner import parse_json_content

        node = snapshot.node(node_id)
        messages = self.messages(node.proposal.spec.text, adequacy, k, context)
        reply = self.reasoner.complete(messages, effort=self.effort, max_tokens=self.max_tokens)
        trace = {"messages": messages, "raw_output": reply.content, "model": getattr(reply, "model", None)}
        try:
            items = parse_json_content(reply.content).get("proposals")
        except Exception as e:  # the reply is the problem; record it as one rejection
            text = reply.content if isinstance(reply.content, str) else json.dumps(reply.content, sort_keys=True)
            return [], [(raw_hash(text), f"reply is not JSON: {e}")], trace
        if not isinstance(items, list):
            return [], [(raw_hash(json.dumps(items, sort_keys=True, default=str)), "proposals must be a list")], trace
        out: list[Proposal] = []
        rejected: list[tuple[str, str]] = []
        novel = unique_refinements(snapshot, grammar)
        trace["duplicates"] = 0
        for item in items:
            if len(out) == k:
                break
            text = item.get("text") if isinstance(item, dict) else None
            rationale = item.get("rationale", "") if isinstance(item, dict) else ""
            if not isinstance(text, str):
                rejected.append((raw_hash(json.dumps(item, sort_keys=True, default=str)), "proposal has no text"))
                continue
            try:
                spec = grammar.parse(text)
                problems = grammar.check_dimensions(spec)
            except DiscoveryError as e:
                rejected.append((raw_hash(text), str(e)[:500]))
                continue
            if problems:
                rejected.append((raw_hash(text), "; ".join(problems)[:500]))
                continue
            if not novel(spec):
                trace["duplicates"] += 1
                continue
            out.append(Proposal(node_id, "structure", spec, str(rationale)[:2000], self.id, "reasoner"))
        return out, rejected, trace


def proposals_needed(k: Any) -> int:
    """Validate and cap a requested batch size."""
    if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= MAX_K:
        raise DiscoveryError(f"k must be an integer in 1..{MAX_K}")
    return k


__all__ = ["GrammarProposer", "MAX_K", "ReasonerProposer", "proposals_needed", "raw_hash"]

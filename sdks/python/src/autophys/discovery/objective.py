"""Objectives: what a decision is for, so a designer can value information by the decision it changes.

An :class:`~autophys.discovery.types.Objective` maps a hypothesis (its fitted
parameters, its spec and its compiled simulator) and an *action* (a point in
``decision_space``) to a utility. :class:`DecisionDesigner` searches the
decision space per parameter draw; ``NoObjective`` is the null member that
makes the designer fall back to discrimination.

Contract note (lane D): ``types.Objective.utility(params, spec, sim)`` has no
action argument, yet a decision-theoretic designer must evaluate utility *at*
an action. The implementations here take an optional keyword
``decision: Mapping[str, float] | None``; ``None`` means the midpoint of every
decision axis, so a caller holding only the ``types`` contract still works.

``ScalarObjective`` evaluates a small arithmetic expression. Its evaluator is a
deliberately tiny recursive-descent parser (names, numbers, ``+ - * / ^``,
parentheses and ``min max abs log exp``; no ``eval``). It is **to be replaced
by the formula grammar's evaluator when lane A lands**, so objectives and
model formulas share one parser and one set of semantics.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping

import numpy as np

from ..simulator import Simulator
from .types import DiscoveryError, ModelSpec

#: Statistics ``pred.<channel>.<stat>`` may name.
PRED_STATS: dict[str, Callable[[np.ndarray], float]] = {
    "final": lambda y: float(y[-1]),
    "max": lambda y: float(np.max(y)),
    "mean": lambda y: float(np.mean(y)),
}


def _midpoint(space: Mapping[str, tuple[float, float]]) -> dict[str, float]:
    return {k: 0.5 * (float(lo) + float(hi)) for k, (lo, hi) in space.items()}


@dataclass(frozen=True)
class NoObjective:
    """No decision: utility 0 over an empty decision space (the null member)."""

    id: str = "none"

    def utility(self, params: Mapping[str, float], spec: ModelSpec, sim: Simulator,
                decision: Mapping[str, float] | None = None) -> float:
        return 0.0

    @property
    def decision_space(self) -> Mapping[str, tuple[float, float]]:
        return {}


# --------------------------------------------------------------------------
# A minimal safe expression evaluator (to be replaced by lane A's grammar evaluator)

_TOKEN = re.compile(r"\s*(?:(?P<num>(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
                    r"|(?P<name>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)"
                    r"|(?P<op>[-+*/^(),]))")
_FUNCS: dict[str, Callable[..., float]] = {
    "min": min, "max": max, "abs": abs, "log": math.log, "exp": math.exp,
}
_ARITY = {"abs": (1, 1), "log": (1, 1), "exp": (1, 1), "min": (1, 64), "max": (1, 64)}


def tokenize(text: str) -> list[tuple[str, str]]:
    out, pos = [], 0
    text = text.rstrip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise DiscoveryError(f"objective: unexpected character {text[pos:].lstrip()[:1]!r} at {pos}")
        kind = m.lastgroup
        out.append((kind, m.group(kind)))
        pos = m.end()
    return out


class _Parser:
    """``expr := term (('+'|'-') term)*``; ``term := unary (('*'|'/') unary)*``;
    ``unary := ('-'|'+') unary | power``; ``power := atom ('^' unary)?`` (right-assoc);
    ``atom := number | name | func '(' expr (',' expr)* ')' | '(' expr ')'``."""

    def __init__(self, tokens: list[tuple[str, str]]):
        self.toks, self.i = tokens, 0

    def peek(self) -> tuple[str, str] | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self, value: str | None = None) -> tuple[str, str]:
        tok = self.peek()
        if tok is None or (value is not None and tok[1] != value):
            raise DiscoveryError(f"objective: expected {value or 'a token'}, got {tok[1] if tok else 'end of input'}")
        self.i += 1
        return tok

    def parse(self) -> tuple:
        node = self.expr()
        if self.peek() is not None:
            raise DiscoveryError(f"objective: unexpected {self.peek()[1]!r}")
        return node

    def expr(self) -> tuple:
        node = self.term()
        while (tok := self.peek()) and tok[1] in "+-" and tok[0] == "op":
            self.take()
            node = (tok[1], node, self.term())
        return node

    def term(self) -> tuple:
        node = self.unary()
        while (tok := self.peek()) and tok[0] == "op" and tok[1] in "*/":
            self.take()
            node = (tok[1], node, self.unary())
        return node

    def unary(self) -> tuple:
        tok = self.peek()
        if tok and tok[0] == "op" and tok[1] in "+-":
            self.take()
            inner = self.unary()
            return ("neg", inner) if tok[1] == "-" else inner
        return self.power()

    def power(self) -> tuple:
        base = self.atom()
        tok = self.peek()
        if tok and tok == ("op", "^"):
            self.take()
            return ("^", base, self.unary())
        return base

    def atom(self) -> tuple:
        kind, value = self.take()
        if kind == "num":
            return ("num", float(value))
        if kind == "name":
            if self.peek() == ("op", "("):
                if value not in _FUNCS:
                    raise DiscoveryError(f"objective: unknown function {value!r}")
                self.take("(")
                args = [self.expr()]
                while self.peek() == ("op", ","):
                    self.take(",")
                    args.append(self.expr())
                self.take(")")
                lo, hi = _ARITY[value]
                if not lo <= len(args) <= hi:
                    raise DiscoveryError(f"objective: {value} takes {lo}..{hi} arguments, got {len(args)}")
                return ("call", value, tuple(args))
            return ("name", value)
        if value == "(":
            node = self.expr()
            self.take(")")
            return node
        raise DiscoveryError(f"objective: unexpected {value!r}")


def parse_expression(text: str) -> tuple:
    """Parse ``text`` into a small AST of tuples; raises ``DiscoveryError`` on anything else."""
    if not text.strip():
        raise DiscoveryError("objective: empty expression")
    return _Parser(tokenize(text)).parse()


def expression_names(node: tuple) -> set[str]:
    kind = node[0]
    if kind == "name":
        return {node[1]}
    if kind == "num":
        return set()
    if kind == "call":
        return set().union(*(expression_names(a) for a in node[2]))
    return set().union(*(expression_names(a) for a in node[1:]))


def evaluate(node: tuple, env: Mapping[str, float]) -> float:
    kind = node[0]
    if kind == "num":
        return node[1]
    if kind == "name":
        if node[1] not in env:
            raise DiscoveryError(f"objective: unknown name {node[1]!r}")
        return float(env[node[1]])
    if kind == "neg":
        return -evaluate(node[1], env)
    if kind == "call":
        try:
            return float(_FUNCS[node[1]](*(evaluate(a, env) for a in node[2])))
        except (ValueError, OverflowError) as exc:
            raise DiscoveryError(f"objective: {node[1]} failed: {exc}") from exc
    a, b = evaluate(node[1], env), evaluate(node[2], env)
    try:
        if kind == "+":
            return a + b
        if kind == "-":
            return a - b
        if kind == "*":
            return a * b
        if kind == "/":
            return a / b
        if kind == "^":
            return float(a ** b)
    except (ZeroDivisionError, OverflowError) as exc:
        raise DiscoveryError(f"objective: {kind} failed: {exc}") from exc
    raise DiscoveryError(f"objective: bad node {kind!r}")  # pragma: no cover - parser builds only the above


class ScalarObjective:
    """``sign * expression`` evaluated per hypothesis and action.

    The expression may reference parameter names, decision variables and
    ``pred.<channel>.<stat>`` (``stat`` in ``final | max | mean``). A ``pred``
    reference simulates the hypothesis once at ``settings`` with every decision
    variable written over the setting of the same name (so a decision variable
    ``power`` sets the experiment's ``power``); expressions without ``pred``
    never simulate. A decision variable may not share a name with a parameter.
    Use ``sign=-1`` to minimise.
    """

    id = "scalar"

    def __init__(self, expression: str, decision_space: Mapping[str, tuple[float, float]] | None = None,
                 sign: float = 1.0, settings: Mapping[str, Any] | None = None) -> None:
        if sign not in (1, -1):
            raise DiscoveryError("objective: sign must be +1 or -1")
        space = {str(k): (float(lo), float(hi)) for k, (lo, hi) in (decision_space or {}).items()}
        for k, (lo, hi) in space.items():
            if not (math.isfinite(lo) and math.isfinite(hi) and lo < hi):
                raise DiscoveryError(f"objective: decision axis {k!r} needs finite lo < hi")
        self.expression = expression
        self.sign = float(sign)
        self.settings = dict(settings or {})
        self._space = space
        self._ast = parse_expression(expression)
        preds = set()
        for n in expression_names(self._ast):
            if n.startswith("pred."):
                parts = n.split(".")
                if len(parts) != 3 or parts[2] not in PRED_STATS:
                    raise DiscoveryError(f"objective: {n!r} must be pred.<channel>.<{'|'.join(PRED_STATS)}>")
                preds.add((parts[1], parts[2]))
        self._preds = frozenset(preds)
        if preds and not self.settings:
            raise DiscoveryError("objective: pred.* needs base experiment settings")

    def __repr__(self) -> str:
        return f"ScalarObjective({self.expression!r}, {self._space!r}, sign={self.sign:g})"

    @property
    def decision_space(self) -> Mapping[str, tuple[float, float]]:
        return dict(self._space)

    def utility(self, params: Mapping[str, float], spec: ModelSpec, sim: Simulator,
                decision: Mapping[str, float] | None = None) -> float:
        decision = _midpoint(self._space) if decision is None else {k: float(v) for k, v in decision.items()}
        clash = set(decision) & set(params)
        if clash:
            raise DiscoveryError(f"objective: decision variable(s) {sorted(clash)} shadow parameters")
        env: dict[str, float] = {**{k: float(v) for k, v in params.items()}, **decision}
        if self._preds:
            pred = sim(params, {**self.settings, **decision})
            for ch, stat in sorted(self._preds):
                if ch not in pred:
                    raise DiscoveryError(f"objective: the simulation has no channel {ch!r}")
                env[f"pred.{ch}.{stat}"] = PRED_STATS[stat](np.asarray(pred[ch], dtype=float))
        return self.sign * evaluate(self._ast, env)

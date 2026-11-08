"""The formula grammar: model structures as parsed text, never as code.

Design: ``autophys.project.docs/content/discovery-harness.md``, the "model
structure" seam (decisions DH-2 and DH-8, review findings R4 and G5). A
proposer, human or reasoner, writes a model as line-oriented text; this module
parses it with a hand-written tokenizer and recursive-descent parser (there is
no ``eval``/``exec`` anywhere), checks its units, hashes a normalised form, and
compiles it into an ordinary :class:`~autophys.simulator.Simulator` that every
existing fit, sensitivity and design tool already consumes.

The text format, one declaration per line, ``#`` starts a comment::

    model thermal_rc
    param C [J/K] 10..1e5                 # lo..hi, optional prior: log-uniform | uniform
    param R [K/W] 0.01..100
    input kind                            # an experiment setting, read at simulation time
    input power [W]
    input on [s]
    input ambient [degC] = 20             # a default used when the setting is absent
    input J [N*s] from amplitude          # read setting `amplitude` under another name and unit
    table ocv [1 -> V] = 0:3.0, 0.5:3.7, 1:4.2      # for interp(ocv, x)
    let P [W] = power * select(kind, step: 1, pulse: pulse(t, on), _: 0)
    state T [degC] = ambient              # initial condition, an expression over params/inputs
    d T/dt = (P - (T - ambient)/R)/C
    observe T [degC] = T noise declared cost 0.5
    solver max_step = select(kind, pulse: on/4, _: inf)

Expressions: ``+ - * / ^`` (the exponent must be a numeric literal), unary
minus, parentheses, numbers, declared names, ``t``, ``pi``, ``inf`` and the
functions ``sin cos exp log sqrt abs tanh min max step(t, t0) pulse(t, on)
sine(t, period) train(t, on, off) interp(table, x)`` plus
``select(input, key: expr, ..., _: expr)``, which picks a branch by the string
value of a setting (the catalogues' ``kind`` switch). Only the chosen branch is
evaluated, so a setting a branch reads need exist only for experiments that
take that branch. A setting that is read but absent, with no default, raises
:class:`~autophys.simulator.SimulationError`.

:class:`~autophys.discovery.types.ModelSpec` is a projection of the parsed
text; the text is authoritative. ``canonical``, ``check_dimensions``,
``compile`` and ``refinements`` re-parse ``spec.text`` (cached) and refuse a
spec whose fields disagree with it, because the frozen contract has no room for
input units and defaults, lets, tables or solver options.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
import time
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import reduce
from typing import Any, Callable, Mapping

import numpy as np

from ..models._ode import integrate
from ..simulator import (FIT_OPTIONS, ParamSpec, SimOptions, SimulationError, SimulationTimeout, Simulator,
                         _validate_experiment, time_grid)
from .types import DiscoveryError, ModelSpec, ObservableDecl, ParamDecl, StateDecl

GRAMMAR_NAME = "formula"
GRAMMAR_VERSION = "1"

#: Production costs (design: proposer seam, "cost = production cost").
PRODUCTION_COSTS: dict[str, float] = {"add_term": 1.0, "change_exponent": 0.5, "add_offset": 0.5, "add_state": 2.0}
#: Per-production caps on ``refinements``; the total is at most 30 children.
PRODUCTION_CAPS: dict[str, int] = {"add_term": 16, "change_exponent": 6, "add_state": 4, "add_offset": 4}
#: Bounds given to parameters a refinement introduces (agent choice: wide and scale-free).
NEW_TERM_BOUNDS = (1e-6, 1e6)
NEW_TAU_BOUNDS = (1e-3, 1e5)
NEW_OFFSET_BOUNDS = (-10.0, 10.0)

#: Function name -> arity (negative: at least that many arguments).
_FUNCS: dict[str, int] = {"sin": 1, "cos": 1, "exp": 1, "log": 1, "sqrt": 1, "abs": 1, "tanh": 1,
                          "min": -2, "max": -2, "step": 2, "pulse": 2, "sine": 2, "train": 3}
_CONSTS = {"pi": math.pi, "inf": math.inf}
#: Parser limits: grammar text comes from reasoners, so pathological input fails as a DiscoveryError.
_MAX_DEPTH = 64
_MAX_TEXT = 64_000
_RESERVED = set(_FUNCS) | set(_CONSTS) | {"t", "select", "interp", "noise", "cost", "from"}


# --------------------------------------------------------------------------
# Units: dimensions as exponents over SI base units. Scale is not tracked:
# `h` and `s` are both time, so a value declared in hours must be converted in
# the formula (battery: 3600*capacity_ah).

_BASE = ("m", "kg", "s", "A", "K")
Dims = tuple  # five Fractions, one per _BASE entry
DIMLESS: Dims = (Fraction(0),) * 5
ANY = "any"  # the dimension of literal 0 and inf: compatible with every unit


def _d(m=0, kg=0, s=0, A=0, K=0) -> Dims:
    return tuple(Fraction(x) for x in (m, kg, s, A, K))


_UNITS: dict[str, Dims] = {
    "1": DIMLESS, "rad": DIMLESS, "m": _d(m=1), "kg": _d(kg=1), "s": _d(s=1), "A": _d(A=1), "K": _d(K=1),
    "degC": _d(K=1), "h": _d(s=1), "min": _d(s=1), "Hz": _d(s=-1), "N": _d(kg=1, m=1, s=-2),
    "J": _d(kg=1, m=2, s=-2), "W": _d(kg=1, m=2, s=-3), "C": _d(A=1, s=1), "V": _d(kg=1, m=2, s=-3, A=-1),
    "ohm": _d(kg=1, m=2, s=-3, A=-2), "Ohm": _d(kg=1, m=2, s=-3, A=-2), "F": _d(kg=-1, m=-2, s=4, A=2),
    "H": _d(kg=1, m=2, s=-2, A=-2), "S": _d(kg=-1, m=-2, s=3, A=2), "Pa": _d(kg=1, m=-1, s=-2),
}
_UNIT_TOKEN = re.compile(r"\s*(?:([A-Za-z]+)|(\d+)|([*/^()\-]))")


def _dmul(a: Dims, b: Dims, sign: int = 1) -> Dims:
    return tuple(x + sign * y for x, y in zip(a, b))


def _dpow(a: Dims, e) -> Dims:
    return tuple(x * Fraction(e) for x in a)


def parse_unit(text: str) -> Dims:
    """Dimensions of a unit string such as ``J/K``, ``N*s/m`` or ``m/s^2``; raises ``ValueError`` if unknown."""
    src = text.strip()
    if src in ("", "1"):
        return DIMLESS
    toks: list[tuple[str, str]] = []
    pos = 0
    while pos < len(src):
        m = _UNIT_TOKEN.match(src, pos)
        if not m or m.end() == pos:
            raise ValueError(f"cannot read unit {text!r} at {src[pos:]!r}")
        pos = m.end()
        if m.group(1):
            toks.append(("name", m.group(1)))
        elif m.group(2):
            toks.append(("int", m.group(2)))
        else:
            toks.append(("op", m.group(3)))
    i = 0

    def peek():
        return toks[i] if i < len(toks) else ("end", "")

    def atom() -> Dims:
        nonlocal i
        kind, val = peek()
        i += 1
        if kind == "name":
            if val not in _UNITS:
                raise ValueError(f"unknown unit {val!r} in {text!r}")
            return _UNITS[val]
        if kind == "int" and val == "1":
            return DIMLESS
        if (kind, val) == ("op", "("):
            d = product()
            if peek() != ("op", ")"):
                raise ValueError(f"unbalanced parentheses in unit {text!r}")
            i += 1
            return d
        raise ValueError(f"cannot read unit {text!r}")

    def factor() -> Dims:
        nonlocal i
        d = atom()
        if peek() == ("op", "^"):
            i += 1
            sign = 1
            if peek() == ("op", "-"):
                i += 1
                sign = -1
            kind, val = peek()
            if kind != "int":
                raise ValueError(f"unit exponent must be an integer in {text!r}")
            i += 1
            d = _dpow(d, sign * int(val))
        return d

    def product() -> Dims:
        nonlocal i
        d = factor()
        while peek() in (("op", "*"), ("op", "/")):
            op = peek()[1]
            i += 1
            d = _dmul(d, factor(), 1 if op == "*" else -1)
        return d

    d = product()
    if i != len(toks):
        raise ValueError(f"cannot read unit {text!r}")
    return d


def format_dims(d: Dims) -> str | None:
    """A unit string in base units that :func:`parse_unit` reads back; ``None`` for fractional exponents."""
    if any(x.denominator != 1 for x in d):
        return None
    num = [(b, int(x)) for b, x in zip(_BASE, d) if x > 0]
    den = [(b, -int(x)) for b, x in zip(_BASE, d) if x < 0]
    if not num and not den:
        return "1"

    def term(b, e):
        return b if e == 1 else f"{b}^{e}"

    head = "*".join(term(b, e) for b, e in num) if num else "1"
    return head + "".join("/" + term(b, e) for b, e in den)


def _show_dims(d) -> str:
    if d == ANY:
        return "any"
    parts = []
    for b, x in zip(_BASE, d):
        if x:
            parts.append(b if x == 1 else f"{b}^{x}")
    return "*".join(parts) if parts else "1"


# --------------------------------------------------------------------------
# Expressions. The AST is plain tuples so it compares and hashes structurally:
#   ("num", float) ("name", str) ("neg", x) ("bin", op, a, b) ("pow", base, float)
#   ("call", fn, (args,)) ("select", input, ((key | None, expr), ...)) ("interp", table, x)

_TOKEN = re.compile(
    r"\s*(?:(?P<num>(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?)|(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r'|(?P<str>"[^"\\]*")|(?P<op>[-+*/^(),:]))')


def _tokenize(src: str, where: str) -> list[tuple[str, str]]:
    toks = []
    pos = 0
    src = src.rstrip()
    while pos < len(src):
        m = _TOKEN.match(src, pos)
        if not m or m.end() == pos:
            raise DiscoveryError(f"{where}: unexpected character {src[pos:].strip()[:1]!r} in {src.strip()!r}")
        pos = m.end()
        kind = m.lastgroup
        val = m.group(kind)
        if kind == "name" and "__" in val:
            raise DiscoveryError(f"{where}: names containing '__' are not allowed ({val!r})")
        toks.append((kind, val))
    return toks


class _Parser:
    """Recursive descent: add := mul (+|- mul)*; mul := unary (*|/ unary)*; unary := -unary | power;
    power := atom (^ literal)?; atom := number | name | call | ( add )."""

    def __init__(self, src: str, where: str) -> None:
        self.toks = _tokenize(src, where)
        self.i = 0
        self.depth = 0
        self.where = where
        self.src = src.strip()

    def peek(self, k: int = 0):
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else ("end", "")

    def take(self):
        tok = self.peek()
        self.i += 1
        return tok

    def fail(self, msg: str):
        raise DiscoveryError(f"{self.where}: {msg} in {self.src!r}")

    def expect(self, op: str) -> None:
        if self.take() != ("op", op):
            self.fail(f"expected {op!r}")

    def full(self):
        node = self.expr()
        if self.peek()[0] != "end":
            self.fail(f"unexpected {self.peek()[1]!r}")
        return node

    def expr(self):
        node = self.mul()
        while self.peek() in (("op", "+"), ("op", "-")):
            op = self.take()[1]
            node = ("bin", op, node, self.mul())
        return node

    def mul(self):
        node = self.unary()
        while self.peek() in (("op", "*"), ("op", "/")):
            op = self.take()[1]
            node = ("bin", op, node, self.unary())
        return node

    def unary(self):
        self.depth += 1
        if self.depth > _MAX_DEPTH:
            self.fail(f"nesting deeper than {_MAX_DEPTH}")
        try:
            return self._unary()
        finally:
            self.depth -= 1

    def _unary(self):
        if self.peek() == ("op", "-"):
            self.take()
            return ("neg", self.unary())
        if self.peek() == ("op", "+"):
            self.take()
            return self.unary()
        return self.power()

    def power(self):
        base = self.atom()
        if self.peek() == ("op", "^"):
            self.take()
            paren = self.peek() == ("op", "(")
            if paren:
                self.take()
            sign = 1.0
            if self.peek() == ("op", "-"):
                self.take()
                sign = -1.0
            kind, val = self.take()
            if kind != "num" or (paren and self.peek() != ("op", ")")):
                self.fail("an exponent must be a numeric literal")
            if paren:
                self.expect(")")
            return ("pow", base, sign * float(val))
        return base

    def atom(self):
        kind, val = self.take()
        if kind == "num":
            return ("num", float(val))
        if kind == "op" and val == "(":
            node = self.expr()
            self.expect(")")
            return node
        if kind == "name":
            if self.peek() == ("op", "("):
                return self.call(val)
            return ("name", val)
        if kind == "end":
            self.fail("unexpected end of expression")
        self.fail(f"unexpected {val!r}")

    def call(self, fn: str):
        self.expect("(")
        if fn == "select":
            kind, sel = self.take()
            if kind != "name":
                self.fail("select needs an input name first")
            branches = []
            while self.peek() == ("op", ","):
                self.take()
                kind, key = self.take()
                if kind == "str":
                    key = key[1:-1]
                elif kind == "name":
                    key = None if key == "_" else key
                else:
                    self.fail("select keys are names or quoted strings")
                self.expect(":")
                branches.append((key, self.expr()))
            self.expect(")")
            if not branches:
                self.fail("select needs at least one branch")
            keys = [k for k, _ in branches]
            if len(set(keys)) != len(keys):
                self.fail("select has a repeated key")
            return ("select", sel, tuple(branches))
        if fn == "interp":
            kind, table = self.take()
            if kind != "name":
                self.fail("interp needs a table name first")
            self.expect(",")
            x = self.expr()
            self.expect(")")
            return ("interp", table, x)
        if fn not in _FUNCS:
            self.fail(f"unknown function {fn!r}")
        args = [] if self.peek() == ("op", ")") else [self.expr()]
        while self.peek() == ("op", ","):
            self.take()
            args.append(self.expr())
        self.expect(")")
        arity = _FUNCS[fn]
        if (arity >= 0 and len(args) != arity) or (arity < 0 and len(args) < -arity):
            self.fail(f"{fn} takes {abs(arity)}{'+' if arity < 0 else ''} arguments, got {len(args)}")
        return ("call", fn, tuple(args))


def parse_expression(src: str, where: str = "expression"):
    """Parse one expression into the tuple AST (no name resolution)."""
    return _Parser(src, where).full()


def _children(node) -> list[tuple[Any, tuple]]:
    k = node[0]
    if k == "neg" or k == "pow":
        return [(1, node[1])]
    if k == "bin":
        return [(2, node[2]), (3, node[3])]
    if k == "call":
        return [(("a", i), a) for i, a in enumerate(node[2])]
    if k == "select":
        return [(("b", i), e) for i, (_, e) in enumerate(node[2])]
    if k == "interp":
        return [(2, node[2])]
    return []


def _with_child(node, key, new):
    if isinstance(key, tuple):
        tag, i = key
        if tag == "a":
            args = list(node[2])
            args[i] = new
            return (node[0], node[1], tuple(args))
        br = list(node[2])
        br[i] = (br[i][0], new)
        return (node[0], node[1], tuple(br))
    parts = list(node)
    parts[key] = new
    return tuple(parts)


def _walk(node, path=()):
    yield path, node
    for key, child in _children(node):
        yield from _walk(child, path + (key,))


def _replace_at(node, path, new):
    if not path:
        return new
    key = path[0]
    child = dict(_children(node))[key]
    return _with_child(node, key, _replace_at(child, path[1:], new))


def _names(node) -> set[str]:
    return {n[1] for _, n in _walk(node) if n[0] == "name"}


def _fmt_num(v: float) -> str:
    if v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    return repr(float(v))


_IDENT = re.compile(r"[A-Za-z][A-Za-z0-9_]*\Z")


def _prec(node) -> int:
    k = node[0]
    if k == "bin":
        return 1 if node[1] in "+-" else 2
    if k == "neg" or (k == "num" and node[1] < 0):
        return 3
    if k == "pow":
        return 4
    return 5


def format_expression(node) -> str:
    """Print an AST back to grammar text with the fewest parentheses that re-parse to the same AST."""
    k = node[0]
    if k == "num":
        return _fmt_num(node[1])
    if k == "name":
        return node[1]
    if k == "neg":
        inner = format_expression(node[1])
        return "-" + (f"({inner})" if _prec(node[1]) < 3 else inner)
    if k == "bin":
        op, a, b = node[1], node[2], node[3]
        p = _prec(node)
        left = format_expression(a)
        right = format_expression(b)
        if _prec(a) < p:
            left = f"({left})"
        if _prec(b) < p or (_prec(b) == p and op in "-/"):
            right = f"({right})"
        sep = f" {op} " if p == 1 else op
        return left + sep + right
    if k == "pow":
        base = format_expression(node[1])
        if _prec(node[1]) <= 4:
            base = f"({base})"
        return f"{base}^{_fmt_num(node[2])}"
    if k == "call":
        return f"{node[1]}({', '.join(format_expression(a) for a in node[2])})"
    if k == "select":
        parts = []
        for key, e in node[2]:
            label = "_" if key is None else (key if _IDENT.match(key) and key != "_" else json.dumps(key))
            parts.append(f"{label}: {format_expression(e)}")
        return f"select({node[1]}, {', '.join(parts)})"
    if k == "interp":
        return f"interp({node[1]}, {format_expression(node[2])})"
    raise DiscoveryError(f"unknown node {node!r}")


# --------------------------------------------------------------------------
# Models


@dataclass(frozen=True)
class _Param:
    name: str
    unit: str
    lo: float
    hi: float
    prior: str


@dataclass(frozen=True)
class _Input:
    name: str
    unit: str | None
    setting: str
    default: tuple | None


@dataclass(frozen=True)
class _Table:
    name: str
    xunit: str
    yunit: str
    xs: tuple[float, ...]
    ys: tuple[float, ...]


@dataclass(frozen=True)
class _Let:
    name: str
    unit: str | None
    expr: tuple


@dataclass(frozen=True)
class _State:
    name: str
    unit: str
    initial: tuple


@dataclass(frozen=True)
class _Obs:
    channel: str
    unit: str
    expr: tuple
    noise: str = "declared"
    cost: float = 0.0


@dataclass(frozen=True)
class _Model:
    name: str
    params: tuple[_Param, ...]
    inputs: tuple[_Input, ...]
    tables: tuple[_Table, ...]
    lets: tuple[_Let, ...]
    states: tuple[_State, ...]
    derivs: tuple[tuple[str, tuple], ...]  # in state order
    observes: tuple[_Obs, ...]
    max_step: tuple | None = None

    def kinds(self) -> dict[str, str]:
        out = {}
        for kind, decls in (("param", self.params), ("input", self.inputs), ("table", self.tables),
                            ("let", self.lets), ("state", self.states)):
            for d in decls:
                out[d.name] = kind
        return out

    def expressions(self):
        """Every expression with a label, in declaration order."""
        for i in self.inputs:
            if i.default is not None:
                yield f"input {i.name} default", i.default
        for x in self.lets:
            yield f"let {x.name}", x.expr
        for s in self.states:
            yield f"state {s.name} initial", s.initial
        for name, e in self.derivs:
            yield f"d {name}/dt", e
        for o in self.observes:
            yield f"observe {o.channel}", o.expr
        if self.max_step is not None:
            yield "solver max_step", self.max_step


_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_NUM = r"[-+]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?"
_LINES = {
    "model": re.compile(r"model\s+([A-Za-z0-9_.+:\-]+)\Z"),
    "param": re.compile(rf"param\s+({_NAME})\s*\[([^\]]*)\]\s*({_NUM})\s*\.\.\s*({_NUM})"
                        r"(?:\s+(log-uniform|uniform))?\Z"),
    "input": re.compile(rf"input\s+({_NAME})(?:\s*\[([^\]]*)\])?(?:\s+from\s+({_NAME}))?(?:\s*=\s*(.+))?\Z"),
    "table": re.compile(rf"table\s+({_NAME})\s*\[([^\]]*?)\s*->\s*([^\]]*)\]\s*=\s*(.+)\Z"),
    "let": re.compile(rf"let\s+({_NAME})(?:\s*\[([^\]]*)\])?\s*=\s*(.+)\Z"),
    "state": re.compile(rf"state\s+({_NAME})\s*\[([^\]]*)\]\s*=\s*(.+)\Z"),
    "d": re.compile(rf"d\s*({_NAME})\s*/\s*dt\s*=\s*(.+)\Z"),
    "observe": re.compile(rf"observe\s+({_NAME})\s*\[([^\]]*)\]\s*=\s*(.+)\Z"),
    "solver": re.compile(r"solver\s+max_step\s*=\s*(.+)\Z"),
}
_PAIR = re.compile(rf"\s*({_NUM})\s*:\s*({_NUM})\s*\Z")


def _parse_observe(src: str, where: str):
    p = _Parser(src, where)
    expr = p.expr()
    noise, cost = "declared", 0.0
    while p.peek()[0] != "end":
        kind, word = p.take()
        if (kind, word) == ("name", "noise"):
            kind, val = p.take()
            if (kind, val) == ("name", "declared"):
                noise = "declared"
            elif kind == "num" and float(val) > 0:
                noise = repr(float(val))
            else:
                p.fail("noise is 'declared' or a positive sigma")
        elif (kind, word) == ("name", "cost"):
            kind, val = p.take()
            if kind != "num":
                p.fail("cost is a number of hours")
            cost = float(val)
        else:
            p.fail(f"unexpected {word!r}")
    return expr, noise, cost


def _parse_model(text: str) -> _Model:
    name = "model"
    params, inputs, tables, lets, states, observes = [], [], [], [], [], []
    derivs: dict[str, tuple] = {}
    max_step = None
    seen_model = False
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        where = f"line {lineno}"
        head = line.split(None, 1)[0]
        key = "d" if head == "d" or (head.startswith("d") and head not in _LINES and "/dt" in line) else head
        rx = _LINES.get(key)
        m = rx.match(line) if rx else None
        if not m:
            raise DiscoveryError(f"{where}: cannot read {line!r}")
        g = m.groups()
        if key == "model":
            if seen_model:
                raise DiscoveryError(f"{where}: a second model line")
            seen_model, name = True, g[0]
        elif key == "param":
            lo, hi = float(g[2]), float(g[3])
            prior = g[4] or ("log-uniform" if lo > 0 else "uniform")
            if not (math.isfinite(lo) and math.isfinite(hi) and lo < hi):
                raise DiscoveryError(f"{where}: param {g[0]} needs finite lo < hi")
            if prior == "log-uniform" and lo <= 0:
                raise DiscoveryError(f"{where}: param {g[0]} is log-uniform but lo <= 0")
            params.append(_Param(g[0], g[1].strip(), lo, hi, prior))
        elif key == "input":
            unit = g[1].strip() if g[1] is not None else None
            default = parse_expression(g[3], f"{where} (input {g[0]})") if g[3] else None
            inputs.append(_Input(g[0], unit, g[2] or g[0], default))
        elif key == "table":
            pairs = [_PAIR.match(p) for p in g[3].split(",")]
            if any(p is None for p in pairs) or len(pairs) < 2:
                raise DiscoveryError(f"{where}: table {g[0]} needs at least two x:y pairs")
            xs = tuple(float(p.group(1)) for p in pairs)
            ys = tuple(float(p.group(2)) for p in pairs)
            if any(b <= a for a, b in zip(xs, xs[1:])):
                raise DiscoveryError(f"{where}: table {g[0]} x values must increase")
            tables.append(_Table(g[0], g[1].strip(), g[2].strip(), xs, ys))
        elif key == "let":
            unit = g[1].strip() if g[1] is not None else None
            lets.append(_Let(g[0], unit, parse_expression(g[2], f"{where} (let {g[0]})")))
        elif key == "state":
            states.append(_State(g[0], g[1].strip(), parse_expression(g[2], f"{where} (state {g[0]})")))
        elif key == "d":
            if g[0] in derivs:
                raise DiscoveryError(f"{where}: a second derivative for {g[0]}")
            derivs[g[0]] = parse_expression(g[1], f"{where} (d {g[0]}/dt)")
        elif key == "observe":
            expr, noise, cost = _parse_observe(g[2], f"{where} (observe {g[0]})")
            observes.append(_Obs(g[0], g[1].strip(), expr, noise, cost))
        elif key == "solver":
            if max_step is not None:
                raise DiscoveryError(f"{where}: a second solver max_step")
            max_step = parse_expression(g[0], f"{where} (solver max_step)")
    state_names = [s.name for s in states]
    for s in derivs:
        if s not in state_names:
            raise DiscoveryError(f"derivative for undeclared state {s!r}")
    for s in state_names:
        if s not in derivs:
            raise DiscoveryError(f"state {s!r} has no 'd {s}/dt' line")
    if not observes:
        raise DiscoveryError("a model needs at least one observe line")
    model = _Model(name, tuple(params), tuple(inputs), tuple(tables), tuple(lets), tuple(states),
                   tuple((s, derivs[s]) for s in state_names), tuple(observes), max_step)
    _resolve(model)
    return model


def _resolve(model: _Model) -> None:
    """Every name is declared, used where its kind is allowed, and nothing is circular."""
    kinds: dict[str, str] = {}
    for kind, decls in (("param", model.params), ("input", model.inputs), ("table", model.tables),
                        ("let", model.lets), ("state", model.states)):
        for d in decls:
            if d.name in _RESERVED:
                raise DiscoveryError(f"{kind} {d.name!r}: the name is reserved")
            if d.name in kinds:
                raise DiscoveryError(f"{d.name!r} is declared twice")
            kinds[d.name] = kind
    channels = [o.channel for o in model.observes]
    if len(set(channels)) != len(channels):
        raise DiscoveryError("an observed channel is declared twice")
    if "t" in channels:
        raise DiscoveryError("'t' cannot be an observed channel")

    let_order = {x.name: i for i, x in enumerate(model.lets)}
    state_free: dict[str, bool] = {}

    def check(node, where: str, allowed: set[str], *, time: bool, before_let: int | None = None):
        for _, n in _walk(node):
            k = n[0]
            if k == "name":
                nm = n[1]
                if nm in _CONSTS:
                    continue
                if nm == "t":
                    if not time:
                        raise DiscoveryError(f"{where}: 't' is not available here")
                    continue
                kind = kinds.get(nm)
                if kind is None:
                    raise DiscoveryError(f"{where}: unknown name {nm!r}")
                if kind == "table":
                    raise DiscoveryError(f"{where}: table {nm!r} can only be read with interp({nm}, x)")
                if kind not in allowed and not (kind == "let" and "statefree-let" in allowed and state_free[nm]):
                    raise DiscoveryError(f"{where}: {kind} {nm!r} is not available here")
                if kind == "let" and before_let is not None and let_order[nm] >= before_let:
                    raise DiscoveryError(f"{where}: let {nm!r} must be declared before it is used")
            elif k == "select":
                if kinds.get(n[1]) != "input":
                    raise DiscoveryError(f"{where}: select reads an input, {n[1]!r} is not one")
            elif k == "interp":
                if kinds.get(n[1]) != "table":
                    raise DiscoveryError(f"{where}: interp reads a table, {n[1]!r} is not one")

    for i in model.inputs:
        if i.default is not None:
            check(i.default, f"input {i.name} default", {"input"}, time=False)
    graph = {i.name: _names(i.default) & {x.name for x in model.inputs} if i.default else set() for i in model.inputs}
    for n in model.inputs:
        if i_cycle := _cycle(graph, n.name):
            raise DiscoveryError(f"input defaults are circular: {' -> '.join(i_cycle)}")
    every = {"param", "input", "let", "state"}
    for idx, x in enumerate(model.lets):
        check(x.expr, f"let {x.name}", every, time=True, before_let=idx)
        refs = _names(x.expr)
        state_free[x.name] = not any(kinds.get(r) == "state" for r in refs) and all(
            state_free.get(r, True) for r in refs if kinds.get(r) == "let")
    for s in model.states:
        check(s.initial, f"state {s.name} initial", {"param", "input", "statefree-let"}, time=True)
    for name, e in model.derivs:
        check(e, f"d {name}/dt", every, time=True)
    for o in model.observes:
        check(o.expr, f"observe {o.channel}", every, time=True)
    if model.max_step is not None:
        check(model.max_step, "solver max_step", {"param", "input"}, time=False)


def _cycle(graph: Mapping[str, set[str]], start: str) -> list[str] | None:
    stack = [(start, [start])]
    while stack:
        node, path = stack.pop()
        for nxt in sorted(graph.get(node, ())):
            if nxt == start:
                return path + [nxt]
            if nxt not in path:
                stack.append((nxt, path + [nxt]))
    return None


def _print_model(m: _Model) -> str:
    out = [f"model {m.name}"]
    for p in m.params:
        out.append(f"param {p.name} [{p.unit}] {_fmt_num(p.lo)}..{_fmt_num(p.hi)} {p.prior}")
    for i in m.inputs:
        line = f"input {i.name}"
        if i.unit is not None:
            line += f" [{i.unit}]"
        if i.setting != i.name:
            line += f" from {i.setting}"
        if i.default is not None:
            line += f" = {format_expression(i.default)}"
        out.append(line)
    for tb in m.tables:
        pairs = ", ".join(f"{_fmt_num(x)}:{_fmt_num(y)}" for x, y in zip(tb.xs, tb.ys))
        out.append(f"table {tb.name} [{tb.xunit} -> {tb.yunit}] = {pairs}")
    for x in m.lets:
        unit = f" [{x.unit}]" if x.unit is not None else ""
        out.append(f"let {x.name}{unit} = {format_expression(x.expr)}")
    for s in m.states:
        out.append(f"state {s.name} [{s.unit}] = {format_expression(s.initial)}")
    for name, e in m.derivs:
        out.append(f"d {name}/dt = {format_expression(e)}")
    for o in m.observes:
        line = f"observe {o.channel} [{o.unit}] = {format_expression(o.expr)}"
        if o.noise != "declared":
            line += f" noise {o.noise}"
        if o.cost:
            line += f" cost {_fmt_num(o.cost)}"
        out.append(line)
    if m.max_step is not None:
        out.append(f"solver max_step = {format_expression(m.max_step)}")
    return "\n".join(out) + "\n"


def _project(m: _Model, text: str, production_cost: float = 0.0) -> ModelSpec:
    return ModelSpec(
        name=m.name,
        params=tuple(ParamDecl(p.name, p.unit, p.lo, p.hi, p.prior) for p in m.params),
        states=tuple(StateDecl(s.name, s.unit, format_expression(s.initial)) for s in m.states),
        derivatives={name: format_expression(e) for name, e in m.derivs},
        observables=tuple(ObservableDecl(o.channel, format_expression(o.expr), o.unit, o.noise, o.cost)
                          for o in m.observes),
        inputs=tuple(i.name for i in m.inputs),
        text=text,
        production_cost=production_cost,
    )


# --------------------------------------------------------------------------
# Dimensions


class _DimEnv:
    """Dimensions of every declared name; unknown units are recorded once as problems."""

    def __init__(self, m: _Model) -> None:
        self.problems: list[str] = []
        self.names: dict[str, Any] = {"t": _d(s=1), "pi": DIMLESS, "inf": ANY}
        self.tables: dict[str, tuple] = {}
        for p in m.params:
            self.names[p.name] = self.unit(p.unit, f"param {p.name}")
        for i in m.inputs:
            self.names[i.name] = DIMLESS if i.unit is None else self.unit(i.unit, f"input {i.name}")
        for s in m.states:
            self.names[s.name] = self.unit(s.unit, f"state {s.name}")
        for tb in m.tables:
            self.tables[tb.name] = (self.unit(tb.xunit, f"table {tb.name}"), self.unit(tb.yunit, f"table {tb.name}"))
        for x in m.lets:
            inferred = self.of(x.expr, f"let {x.name}")
            if x.unit is not None:
                declared = self.unit(x.unit, f"let {x.name}")
                self.expect(inferred, declared, f"let {x.name}", x.expr)
                self.names[x.name] = declared
            else:
                self.names[x.name] = inferred

    def unit(self, text: str, where: str):
        try:
            return parse_unit(text)
        except ValueError as exc:
            self.problems.append(f"{where}: {exc}")
            return None

    def expect(self, got, want, where: str, node=None) -> None:
        """Record a mismatch. A declaration value with no names at all (``= 20``, ``= 0.9``) is a
        literal in the declared unit, so it takes that unit (pass it as ``node``)."""
        if node is not None and not (_names(node) - set(_CONSTS)):
            return
        if got is None or want is None or got == ANY or got == want:
            return
        self.problems.append(f"{where}: has unit [{_show_dims(got)}] but must be [{_show_dims(want)}]")

    def _same(self, dims: list, where: str, node):
        known = [d for d in dims if d is not None and d != ANY]
        if any(d is None for d in dims):
            return None
        if not known:
            return ANY
        if any(d != known[0] for d in known):
            shown = ", ".join(f"[{_show_dims(d)}]" for d in known)
            self.problems.append(f"{where}: cannot add or compare {shown} in {format_expression(node)!r}")
            return None
        return known[0]

    def of(self, node, where: str):
        k = node[0]
        if k == "num":
            return ANY if node[1] == 0 or math.isinf(node[1]) else DIMLESS
        if k == "name":
            return self.names.get(node[1])
        if k == "neg":
            return self.of(node[1], where)
        if k == "bin":
            a, b = self.of(node[2], where), self.of(node[3], where)
            if node[1] in "+-":
                return self._same([a, b], where, node)
            if a is None or b is None:
                return None
            if a == ANY or b == ANY:
                return ANY
            return _dmul(a, b, 1 if node[1] == "*" else -1)
        if k == "pow":
            base = self.of(node[1], where)
            if base is None or base == ANY:
                return base
            e = node[2]
            if float(e).is_integer():
                return _dpow(base, int(e))
            if base != DIMLESS:
                self.problems.append(f"{where}: non-integer exponent {e} on [{_show_dims(base)}] in "
                                     f"{format_expression(node)!r}")
                return None
            return DIMLESS
        if k == "call":
            fn, args = node[1], [self.of(a, where) for a in node[2]]
            if fn in ("sin", "cos", "exp", "log", "tanh"):
                if args[0] is not None and args[0] not in (ANY, DIMLESS):
                    self.problems.append(f"{where}: the argument of {fn} must be dimensionless, got "
                                         f"[{_show_dims(args[0])}] in {format_expression(node)!r}")
                return DIMLESS
            if fn == "sqrt":
                return args[0] if args[0] in (None, ANY) else _dpow(args[0], Fraction(1, 2))
            if fn == "abs":
                return args[0]
            if fn in ("min", "max"):
                return self._same(args, where, node)
            for a in args:  # step, pulse, sine, train: every argument is a time
                self.expect(a, _d(s=1), f"{where}: {fn} argument")
            return DIMLESS
        if k == "select":
            return self._same([self.of(e, where) for _, e in node[2]], where, node)
        if k == "interp":
            xd, yd = self.tables.get(node[1], (None, None))
            self.expect(self.of(node[2], where), xd, f"{where}: interp({node[1]}, ...) argument")
            return yd
        return None


def _check_dimensions(m: _Model) -> list[str]:
    env = _DimEnv(m)
    for i in m.inputs:
        if i.default is not None:
            env.expect(env.of(i.default, f"input {i.name} default"), env.names.get(i.name), f"input {i.name} default",
                       i.default)
    for s in m.states:
        env.expect(env.of(s.initial, f"state {s.name} initial"), env.names.get(s.name), f"state {s.name} initial",
                   s.initial)
    for name, e in m.derivs:
        sd = env.names.get(name)
        want = None if sd is None else _dmul(sd, _d(s=1), -1)
        env.expect(env.of(e, f"d {name}/dt"), want, f"d {name}/dt")
    for o in m.observes:
        want = env.unit(o.unit, f"observe {o.channel}")
        env.expect(env.of(o.expr, f"observe {o.channel}"), want, f"observe {o.channel}")
    if m.max_step is not None:
        env.expect(env.of(m.max_step, "solver max_step"), _d(s=1), "solver max_step", m.max_step)
    return env.problems


# --------------------------------------------------------------------------
# Canonical form. Lets and tables are inlined, subtraction and division become
# sums and products with -1 coefficients and -1 exponents, products are
# multiplied out over sums (up to _MAX_EXPANSION terms), commutative operands
# are sorted, numbers folded (hashed at 12 significant digits), like terms and
# like factors merged, and states renamed by a name-free structural order.
# Params and settings keep their names: they are the scientific quantities.


def _cnum(v: float) -> str:
    if math.isinf(v):
        return "inf" if v > 0 else "-inf"
    s = format(v, ".12g")
    return "0" if s in ("-0", "0") else s


def _ser(n) -> str:
    k = n[0]
    if k == "n":
        return _cnum(n[1])
    if k == "s":
        return n[1]
    if k in "+*":
        return f"({k} {' '.join(_ser(x) for x in n[1])})"
    if k == "^":
        return f"(^ {_ser(n[1])} {_cnum(n[2])})"
    if k == "f":
        return f"({n[1]} {' '.join(_ser(x) for x in n[2])})"
    if k == "sel":
        return f"(select {n[1]} {' '.join(f'({key} {_ser(e)})' for key, e in n[2])})"
    if k == "ip":
        return f"(interp {n[1]} {_ser(n[2])})"
    raise DiscoveryError(f"bad canonical node {n!r}")


def _split_coef(n):
    if n[0] == "*" and n[1][0][0] == "n":
        rest = n[1][1:]
        return n[1][0][1], (rest[0] if len(rest) == 1 else ("*", rest))
    return 1.0, n


def _mk_add(items):
    flat = []
    for it in items:
        flat.extend(it[1] if it[0] == "+" else [it])
    const = 0.0
    groups: dict[str, list] = {}
    for it in flat:
        if it[0] == "n":
            const += it[1]
            continue
        c, rest = _split_coef(it)
        g = groups.setdefault(_ser(rest), [0.0, rest, 0.0])
        g[0] += c
        g[2] += abs(c)
    terms = [_mk_mul([("n", c), rest]) for c, rest, scale in groups.values() if abs(c) > 1e-12 * scale]
    if const != 0.0:
        terms.append(("n", const))
    if not terms:
        return ("n", 0.0)
    if len(terms) == 1:
        return terms[0]
    return ("+", tuple(sorted(terms, key=_ser)))


def _mk_mul(items):
    flat = []
    for it in items:
        flat.extend(it[1] if it[0] == "*" else [it])
    const = 1.0
    bases: dict[str, list] = {}
    for it in flat:
        if it[0] == "n":
            const *= it[1]
            continue
        base, e = (it[1], it[2]) if it[0] == "^" else (it, 1.0)
        g = bases.setdefault(_ser(base), [base, 0.0])
        g[1] += e
    if const == 0.0:
        return ("n", 0.0)
    factors = []
    for base, e in bases.values():
        if e != 0.0:
            f = _mk_pow(base, e)
            if f[0] == "n":
                const *= f[1]
            elif f[0] == "*":
                factors.extend(f[1])
            else:
                factors.append(f)
    if any(f[0] == "+" for f in factors):
        expanded = _distribute(factors, const)
        if expanded is not None:
            return expanded
    factors.sort(key=_ser)
    if not factors:
        return ("n", const)
    if const == 1.0 and len(factors) == 1:
        return factors[0]
    return ("*", ((("n", const),) if const != 1.0 else ()) + tuple(factors))


#: Expansion of products over sums stops beyond this many terms (the hash then sees the factored form).
_MAX_EXPANSION = 64


def _distribute(factors, const: float = 1.0):
    """Multiply out sums so ``k*(u - x)`` and ``k*u - k*x`` share a form; ``None`` when it would be too big."""
    sums = [f[1] for f in factors if f[0] == "+"]
    if math.prod(len(s) for s in sums) > _MAX_EXPANSION:
        return None
    rest = [f for f in factors if f[0] != "+"]
    terms = [_mk_mul([("n", const)] + rest)]
    for s in sums:
        terms = [_mk_mul([a, b]) for a in terms for b in s]
    return _mk_add(terms)


def _mk_pow(base, e: float):
    if e == 0.0:
        return ("n", 1.0)
    if e == 1.0:
        return base
    integer = float(e).is_integer()
    if base[0] == "n" and (integer or base[1] >= 0):
        try:
            return ("n", float(base[1]) ** e)
        except (OverflowError, ZeroDivisionError):
            return ("^", base, e)
    if base[0] == "^" and integer and float(base[2]).is_integer():
        return _mk_pow(base[1], base[2] * e)
    if base[0] == "*" and integer:
        return _mk_mul([_mk_pow(f, e) for f in base[1]])
    if base[0] == "+" and integer and 2 <= e <= 4:
        expanded = _distribute([base] * int(e))
        if expanded is not None:
            return expanded
    return ("^", base, e)


_FOLD: dict[str, Callable] = {}  # filled after the numeric implementations below


class _Canon:
    def __init__(self, m: _Model, rename: Mapping[str, str]) -> None:
        self.m = m
        self.kinds = m.kinds()
        self.rename = rename
        self.lets = {x.name: x.expr for x in m.lets}
        self.inputs = {i.name: i for i in m.inputs}
        self.tables = {tb.name: tb for tb in m.tables}
        self.memo: dict[str, tuple] = {}

    def input_sym(self, name: str) -> str:
        i = self.inputs[name]
        if i.default is None:
            return "$" + i.setting
        return f"${i.setting}={_ser(self.node(i.default))}"

    def node(self, n):
        k = n[0]
        if k == "num":
            return ("n", n[1])
        if k == "name":
            nm = n[1]
            if nm in _CONSTS:
                return ("n", _CONSTS[nm])
            kind = self.kinds.get(nm)
            if kind == "state":
                return ("s", self.rename[nm])
            if kind == "let":
                if nm not in self.memo:
                    self.memo[nm] = self.node(self.lets[nm])
                return self.memo[nm]
            if kind == "input":
                return ("s", self.input_sym(nm))
            return ("s", nm)
        if k == "neg":
            return _mk_mul([("n", -1.0), self.node(n[1])])
        if k == "bin":
            a, b = self.node(n[2]), self.node(n[3])
            op = n[1]
            if op == "+":
                return _mk_add([a, b])
            if op == "-":
                return _mk_add([a, _mk_mul([("n", -1.0), b])])
            if op == "*":
                return _mk_mul([a, b])
            return _mk_mul([a, _mk_pow(b, -1.0)])
        if k == "pow":
            return _mk_pow(self.node(n[1]), n[2])
        if k == "call":
            args = [self.node(a) for a in n[2]]
            if all(a[0] == "n" for a in args):
                try:
                    with np.errstate(all="ignore"):
                        v = float(_FOLD[n[1]](*[a[1] for a in args]))
                    if math.isfinite(v):
                        return ("n", v)
                except (ValueError, OverflowError, ZeroDivisionError):
                    pass
            if n[1] in ("min", "max"):
                args.sort(key=_ser)
            return ("f", n[1], tuple(args))
        if k == "select":
            sel = self.input_sym(n[1])
            branches = sorted(((("_" if key is None else json.dumps(key)), self.node(e)) for key, e in n[2]))
            return ("sel", sel, tuple(branches))
        if k == "interp":
            tb = self.tables[n[1]]
            data = json.dumps([[_cnum(x) for x in tb.xs], [_cnum(y) for y in tb.ys]])
            return ("ip", "table:" + hashlib.sha256(data.encode()).hexdigest()[:16], self.node(n[2]))
        raise DiscoveryError(f"unknown node {n!r}")


def _dims_key(unit: str) -> str:
    try:
        return _show_dims(parse_unit(unit))
    except ValueError:
        return "?" + unit


def _canonical(m: _Model) -> str:
    names = [s.name for s in m.states]
    hidden = {s: "§" for s in names}
    probe = _Canon(m, hidden)
    derivs = dict(m.derivs)
    sig = {s.name: (_ser(probe.node(derivs[s.name])), _ser(probe.node(s.initial)), _dims_key(s.unit)) for s in m.states}
    order = sorted(names, key=lambda s: (sig[s], names.index(s)))
    groups = [list(g) for _, g in itertools.groupby(order, key=lambda s: sig[s])]
    n_perm = math.prod(math.factorial(len(g)) for g in groups)
    choices = itertools.product(*(itertools.permutations(g) for g in groups)) if n_perm <= 720 else [tuple(groups)]

    def doc_for(arrangement) -> str:
        seq = [s for g in arrangement for s in g]
        rename = {s: f"x{i}" for i, s in enumerate(seq)}
        c = _Canon(m, rename)
        by = {s.name: s for s in m.states}
        doc = {
            "grammar": f"{GRAMMAR_NAME}/{GRAMMAR_VERSION}",
            "params": sorted([p.name, _dims_key(p.unit), _cnum(p.lo), _cnum(p.hi), p.prior] for p in m.params),
            "states": [[_dims_key(by[s].unit), _ser(c.node(by[s].initial)), _ser(c.node(derivs[s]))] for s in seq],
            "observables": sorted([o.channel, _dims_key(o.unit), _ser(c.node(o.expr)), o.noise, _cnum(o.cost)]
                                  for o in m.observes),
            "max_step": "inf" if m.max_step is None else _ser(c.node(m.max_step)),
        }
        return json.dumps(doc, sort_keys=True, separators=(",", ":"))

    best = min(doc_for(arr) for arr in choices)
    return "sha256:" + hashlib.sha256(best.encode()).hexdigest()


# --------------------------------------------------------------------------
# Numerics: scalar fast paths for the ODE right-hand side, arrays for observables.


def _step(t, t0):
    return np.where(np.asarray(t) >= t0, 1.0, 0.0) if np.ndim(t) else (1.0 if t >= t0 else 0.0)


def _pulse(t, on):
    return np.where(np.asarray(t) < on, 1.0, 0.0) if np.ndim(t) else (1.0 if t < on else 0.0)


def _sine(t, period):
    return np.sin(2.0 * np.pi * t / period)


def _train(t, on, off):
    if np.ndim(t):
        return np.where(np.mod(t, on + off) < on, 1.0, 0.0)
    return 1.0 if (t % (on + off)) < on else 0.0


_IMPL: dict[str, Callable] = {
    "sin": np.sin, "cos": np.cos, "exp": np.exp, "log": np.log, "sqrt": np.sqrt, "abs": np.abs, "tanh": np.tanh,
    "min": lambda *a: reduce(np.minimum, a), "max": lambda *a: reduce(np.maximum, a),
    "step": _step, "pulse": _pulse, "sine": _sine, "train": _train,
}
_FOLD.update(_IMPL)


class _Scope:
    """Values visible to one evaluation: time, states, params, inputs, and memoised lets."""

    __slots__ = ("t", "y", "p", "inp", "letfns", "cache")

    def __init__(self, t, y, p, inp, letfns) -> None:
        self.t, self.y, self.p, self.inp, self.letfns = t, y, p, inp, letfns
        self.cache: dict[str, Any] = {}

    def let(self, name: str):
        c = self.cache
        if name not in c:
            c[name] = self.letfns[name](self)
        return c[name]


class _Inputs:
    """Experiment settings, read lazily: a setting is needed only if an evaluated branch reads it."""

    def __init__(self, compiled: "_Compiled", experiment: Mapping[str, Any]) -> None:
        self.c = compiled
        self.experiment = experiment
        self.cache: dict[str, Any] = {}
        self.scope = _Scope(None, None, {}, self, {})

    def __call__(self, name: str):
        if name in self.cache:
            return self.cache[name]
        decl = self.c.inputs[name]
        if decl.setting in self.experiment:
            raw = self.experiment[decl.setting]
            value = raw if isinstance(raw, str) else float(raw)
        elif decl.default is not None:
            value = self.c.input_defaults[name](self.scope)
        else:
            raise SimulationError(f"{self.c.model.name}: the experiment has no setting {decl.setting!r} "
                                  f"(input {name}) and it has no default")
        self.cache[name] = value
        return value


class _TimeoutGuard:
    """The wall-clock limit of one compiled structure's simulations (improvement #19).

    ``check`` runs inside the ODE right-hand side, so a structure that drives the
    solver stiff raises :class:`SimulationTimeout` (a ``SimulationError``) out of
    scipy instead of running for minutes. ``timeouts`` counts the calls that hit
    the limit. ``sticky`` (off by default; the harness sets it while scoring) makes
    every later call fail at once: a fit makes hundreds of calls, and paying the
    limit on each would turn one stiff structure into hours of an unattended study.
    """

    __slots__ = ("name", "limit", "timeouts", "sticky")

    def __init__(self, name: str, limit: float) -> None:
        if not (isinstance(limit, (int, float)) and not isinstance(limit, bool) and math.isfinite(limit)
                and limit > 0):
            raise DiscoveryError(f"simulation timeout must be a finite number of seconds > 0, got {limit!r}")
        self.name, self.limit, self.timeouts, self.sticky = name, float(limit), 0, False

    def start(self) -> float:
        """The deadline of a simulation starting now."""
        if self.sticky and self.timeouts:
            raise SimulationTimeout(f"{self.name}: an earlier simulation of this structure exceeded the "
                                    f"{self.limit:g} s limit; not retrying it")
        return time.monotonic() + self.limit

    def check(self, deadline: float) -> None:
        if time.monotonic() > deadline:
            self.timeouts += 1
            raise SimulationTimeout(f"{self.name}: simulation exceeded the {self.limit:g} s wall-clock limit "
                                    "(the structure is probably stiff for the solver)")


class _Compiled:
    """Closures over the AST: evaluation walks nothing at run time but these functions."""

    def __init__(self, m: _Model) -> None:
        self.model = m
        self.kinds = m.kinds()
        self.inputs = {i.name: i for i in m.inputs}
        self.tables = {tb.name: (np.asarray(tb.xs), np.asarray(tb.ys)) for tb in m.tables}
        self.state_index = {s.name: i for i, s in enumerate(m.states)}
        self.input_defaults = {i.name: self.fn(i.default) for i in m.inputs if i.default is not None}
        self.letfns = {x.name: self.fn(x.expr) for x in m.lets}
        self.initial = [self.fn(s.initial) for s in m.states]
        self.derivs = [self.fn(e) for _, e in m.derivs]
        self.observes = [(o.channel, self.fn(o.expr)) for o in m.observes]
        self.max_step = self.fn(m.max_step) if m.max_step is not None else None

    def fn(self, n) -> Callable[[_Scope], Any]:
        k = n[0]
        if k == "num":
            v = n[1]
            return lambda s: v
        if k == "name":
            nm = n[1]
            if nm == "t":
                return lambda s: s.t
            if nm in _CONSTS:
                v = _CONSTS[nm]
                return lambda s: v
            kind = self.kinds[nm]
            if kind == "param":
                return lambda s: s.p[nm]
            if kind == "input":
                return lambda s: s.inp(nm)
            if kind == "let":
                return lambda s: s.let(nm)
            i = self.state_index[nm]
            return lambda s: s.y[i]
        if k == "neg":
            f = self.fn(n[1])
            return lambda s: -f(s)
        if k == "bin":
            a, b = self.fn(n[2]), self.fn(n[3])
            op = n[1]
            if op == "+":
                return lambda s: a(s) + b(s)
            if op == "-":
                return lambda s: a(s) - b(s)
            if op == "*":
                return lambda s: a(s) * b(s)
            return lambda s: a(s) / b(s)
        if k == "pow":
            f, e = self.fn(n[1]), n[2]
            if e == 2.0:
                return lambda s: (lambda v: v * v)(f(s))
            return lambda s: np.power(f(s), e)
        if k == "call":
            impl = _IMPL[n[1]]
            args = [self.fn(a) for a in n[2]]
            if len(args) == 1:
                a0 = args[0]
                return lambda s: impl(a0(s))
            return lambda s: impl(*[a(s) for a in args])
        if k == "select":
            sel = n[1]
            table = {key: self.fn(e) for key, e in n[2] if key is not None}
            default = next((self.fn(e) for key, e in n[2] if key is None), None)
            model = self.model.name

            def choose(s):
                v = s.inp(sel)
                f = table.get(v if isinstance(v, str) else _fmt_num(float(v)), default)
                if f is None:
                    raise SimulationError(f"{model}: select({sel}) has no branch for {v!r}")
                return f(s)

            return choose
        if k == "interp":
            xs, ys = self.tables[n[1]]
            f = self.fn(n[2])
            return lambda s: np.interp(f(s), xs, ys)
        raise DiscoveryError(f"unknown node {n!r}")

    def simulate(self, params: Mapping[str, float], experiment: Mapping[str, Any],
                 options: SimOptions = FIT_OPTIONS, guard: _TimeoutGuard | None = None) -> dict:
        deadline = guard.start() if guard is not None else None
        t = time_grid(experiment)
        inputs = _Inputs(self, experiment)
        letfns = self.letfns
        with np.errstate(all="ignore"):
            start = _Scope(float(t[0]), None, params, inputs, letfns)
            y0 = [float(f(start)) for f in self.initial]
            max_step = np.inf
            if self.max_step is not None:
                max_step = float(self.max_step(_Scope(None, None, params, inputs, letfns)))
                if not max_step > 0:
                    raise SimulationError(f"{self.model.name}: solver max_step must be positive, got {max_step}")
            derivs = self.derivs
            if derivs:
                def rhs(tt, y):
                    s = _Scope(tt, y, params, inputs, letfns)
                    return [f(s) for f in derivs]

                if guard is not None:
                    plain, check = rhs, guard.check

                    def rhs(tt, y):  # noqa: F811 - the guarded right-hand side
                        check(deadline)
                        return plain(tt, y)

                ys = integrate(rhs, y0, t, options, max_step=max_step)
            else:
                ys = np.zeros((0, t.size))
            final = _Scope(t, ys, params, inputs, letfns)
            out = {"t": t}
            for ch, f in self.observes:
                out[ch] = np.array(np.broadcast_to(np.asarray(f(final), dtype=float), t.shape))
        return out


# --------------------------------------------------------------------------
# The grammar


class FormulaGrammar:
    """The one grammar of the discovery harness (``types.Grammar``)."""

    name = GRAMMAR_NAME
    version = GRAMMAR_VERSION

    def __init__(self) -> None:
        self._cache: dict[str, _Model] = {}

    # --- parsing ----------------------------------------------------------
    def _model(self, text: str) -> _Model:
        m = self._cache.get(text)
        if m is None:
            m = _parse_model(text)
            if len(self._cache) > 1024:
                self._cache.clear()
            self._cache[text] = m
        return m

    def parse(self, text: str) -> ModelSpec:
        """Parse grammar text into a spec; raises ``DiscoveryError`` naming the line and the problem."""
        if not isinstance(text, str):
            raise DiscoveryError("grammar text must be a string")
        if len(text) > _MAX_TEXT:
            raise DiscoveryError(f"grammar text is longer than {_MAX_TEXT} characters")
        return _project(self._model(text), text)

    def _of(self, spec: ModelSpec) -> _Model:
        text = spec.text or _text_from_fields(spec)
        m = self._model(text)
        if spec.text:
            expect = _project(m, spec.text, spec.production_cost)
            if expect != spec:
                raise DiscoveryError(f"spec {spec.name!r}: its fields disagree with its text; build specs with "
                                     "FormulaGrammar.parse")
        return m

    def format(self, spec: ModelSpec) -> str:
        """The normalised text of ``spec`` (declaration order kept, spacing and parentheses normalised)."""
        return _print_model(self._of(spec))

    # --- seam -------------------------------------------------------------
    def canonical(self, spec: ModelSpec) -> str:
        return _canonical(self._of(spec))

    def check_dimensions(self, spec: ModelSpec) -> list[str]:
        return _check_dimensions(self._of(spec))

    def compile(self, spec: ModelSpec, catalogue: Mapping[str, Mapping[str, Any]] | None = None, *,
                timeout_s: float | None = None) -> Simulator:
        """A :class:`Simulator` for ``spec``. Its ``source_hash`` is a hash of the canonical form and the
        schema, so equivalent texts share it and no Python source is involved.

        ``timeout_s`` bounds each simulation's wall-clock time: past it the integration raises
        :class:`~autophys.simulator.SimulationTimeout` naming the structure and the limit. The guard is a
        runtime limit, not part of the structure, so it does not enter ``source_hash``; the simulator's
        ``timeout_guard`` attribute (``None`` without a limit) counts the timeouts.
        """
        m = self._of(spec)
        compiled = _Compiled(m)
        guard = _TimeoutGuard(m.name, timeout_s) if timeout_s is not None else None

        def simulate(params, experiment, options: SimOptions = FIT_OPTIONS):
            return compiled.simulate(params, experiment, options, guard)

        experiments = {n: _validate_experiment(n, s) for n, s in (catalogue or {}).items()}
        sim = Simulator(
            fn=simulate,
            params={p.name: ParamSpec(p.name, p.unit, p.lo, p.hi) for p in m.params},
            experiments=experiments,
            name=m.name,
            outputs=tuple(o.channel for o in m.observes),
            description=f"{m.name} (formula grammar {GRAMMAR_VERSION})",
        )
        blob = f"{GRAMMAR_NAME}/{GRAMMAR_VERSION}:{_canonical(m)}\n" + json.dumps(sim.schema(), sort_keys=True,
                                                                                 default=str)
        sim._hash = "sha256:" + hashlib.sha256(blob.encode()).hexdigest()
        sim.timeout_guard = guard
        return sim

    def refinements(self, spec: ModelSpec) -> list[tuple[ModelSpec, str, float]]:
        """One-step productions, deterministic, at most ``sum(PRODUCTION_CAPS.values())`` (30) children.

        Every child passes ``check_dimensions`` and has a canonical form different from the parent and from
        every earlier sibling. ``production_cost`` accumulates along the path.
        """
        m = self._of(spec)
        seen = {_canonical(m)}
        out: list[tuple[ModelSpec, str, float]] = []
        for production, generate in (("add_term", _add_terms), ("change_exponent", _change_exponents),
                                     ("add_state", _add_states), ("add_offset", _add_offsets)):
            kept = 0
            for child in generate(m):
                if kept >= PRODUCTION_CAPS[production]:
                    break
                child = replace(child, name=f"{m.name}.{production}{kept + 1}")
                text = _print_model(child)
                parsed = self._model(text)
                if _check_dimensions(parsed):
                    continue
                h = _canonical(parsed)
                if h in seen:
                    continue
                seen.add(h)
                kept += 1
                cost = PRODUCTION_COSTS[production]
                out.append((_project(parsed, text, spec.production_cost + cost), production, cost))
        return out


def _text_from_fields(spec: ModelSpec) -> str:
    """Grammar text for a spec built by hand from fields (inputs are dimensionless, no lets or tables)."""
    lines = [f"model {spec.name}"]
    lines += [f"param {p.name} [{p.unit}] {_fmt_num(float(p.lo))}..{_fmt_num(float(p.hi))} {p.prior}"
              for p in spec.params]
    lines += [f"input {n}" for n in spec.inputs]
    lines += [f"state {s.name} [{s.unit}] = {s.initial}" for s in spec.states]
    lines += [f"d {n}/dt = {e}" for n, e in spec.derivatives.items()]
    for o in spec.observables:
        extra = f" noise {o.noise}" if o.noise != "declared" else ""
        extra += f" cost {o.cost_hours}" if o.cost_hours else ""
        lines.append(f"observe {o.channel} [{o.unit}] = {o.expression}{extra}")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Productions


def _fresh(m: _Model, prefix: str) -> str:
    taken = set(m.kinds()) | _RESERVED
    i = 1
    while f"{prefix}{i}" in taken:
        i += 1
    return f"{prefix}{i}"


def _usage(m: _Model) -> dict[str, int]:
    counts: dict[str, int] = {}
    for _, e in m.expressions():
        for _, n in _walk(e):
            if n[0] == "name":
                counts[n[1]] = counts.get(n[1], 0) + 1
    return counts


def _add_terms(m: _Model):
    """``d s/dt += ±p_new * monomial`` for monomials of states, lets the derivatives read, and inputs."""
    env = _DimEnv(m)
    kinds = m.kinds()
    in_derivs = [n for _, e in m.derivs for _, n in _walk(e) if n[0] == "name"]
    lets = list(dict.fromkeys(n[1] for n in in_derivs if kinds.get(n[1]) == "let"))
    inputs = list(dict.fromkeys(n[1] for n in in_derivs if kinds.get(n[1]) == "input"))
    states = [s.name for s in m.states]
    monomials = [("name", s) for s in states] + [("name", x) for x in lets]
    for i, a in enumerate(states):
        for b in states[i:]:
            monomials.append(("pow", ("name", a), 2.0) if a == b else ("bin", "*", ("name", a), ("name", b)))
    monomials += [("name", u) for u in inputs]
    for mono in monomials:
        md = env.of(mono, "monomial")
        for target, expr in m.derivs:
            sd = env.names.get(target)
            if md is None or md == ANY or sd is None:
                continue
            unit = format_dims(_dmul(_dmul(sd, _d(s=1), -1), md, -1))
            if unit is None:
                continue
            for op in ("+", "-"):
                p = _fresh(m, "p")
                new = ("bin", op, expr, ("bin", "*", ("name", p), mono))
                yield replace(m, params=m.params + (_Param(p, unit, *NEW_TERM_BOUNDS, "log-uniform"),),
                              derivs=tuple((n, new if n == target else e) for n, e in m.derivs))


def _chain_factors(node, sign=1, path=()):
    if node[0] == "bin" and node[1] in "*/":
        yield from _chain_factors(node[2], sign, path + (2,))
        yield from _chain_factors(node[3], sign if node[1] == "*" else -sign, path + (3,))
    elif node[0] == "neg":
        yield from _chain_factors(node[1], sign, path + (1,))
    else:
        yield path, node, sign


def _change_exponents(m: _Model):
    """Raise a factor of a product to the power 1, 2 or 3 and re-unit the product's coefficient parameter.

    Eligible factors are a state or a difference of bare names that includes a state (``T - ambient``);
    the coefficient is a parameter factor of the same product used nowhere else, so its new unit cannot
    break another term. Its bounds widen by 1e3 each way (log-uniform) because the scale changes."""
    env = _DimEnv(m)
    kinds = m.kinds()
    usage = _usage(m)
    params = {p.name: p for p in m.params}

    def has_state(n):
        return any(kinds.get(x) == "state" for x in _names(n))

    def difference(n):  # (T - ambient), (x - x0 + d): sums of bare names and numbers only
        if n[0] == "bin" and n[1] in "+-":
            return all(c[0] in ("name", "num") or difference(c) for c in (n[2], n[3]))
        return False

    def simple(n):
        return (n[0] == "name" and kinds.get(n[1]) == "state") or (difference(n) and has_state(n))

    for target, expr in m.derivs:
        parents = {path: node for path, node in _walk(expr)}
        for path, node in _walk(expr):
            if not (node[0] == "bin" and node[1] in "*/"):
                continue
            parent = parents.get(path[:-1]) if path else None
            if parent is not None and (parent[0] == "neg" or (parent[0] == "bin" and parent[1] in "*/")):
                continue  # not a chain root
            factors = list(_chain_factors(node))
            coef = next(((fp, f, sg) for fp, f, sg in factors if f[0] == "name" and kinds.get(f[1]) == "param"
                         and usage.get(f[1]) == 1), None)
            if coef is None:
                continue
            _, cnode, csign = coef
            pdims = env.names.get(cnode[1])
            for fpath, f, fsign in factors:
                if f[0] == "pow" and float(f[2]) in (2.0, 3.0) and simple(f[1]):
                    base, e0 = f[1], int(f[2])
                elif simple(f):
                    base, e0 = f, 1
                else:
                    continue
                bdims = env.of(base, "factor")
                if bdims is None or bdims == ANY or pdims is None:
                    continue
                for e in (1, 2, 3):
                    if e == e0:
                        continue
                    unit = format_dims(_dmul(pdims, _dpow(bdims, -(e - e0) * fsign * csign)))
                    if unit is None:
                        continue
                    leaf = base if e == 1 else ("pow", base, float(e))
                    new_expr = _replace_at(expr, path + fpath, leaf)
                    old = params[cnode[1]]
                    lo, hi = (old.lo / 1e3, old.hi * 1e3) if old.lo > 0 else (old.lo, old.hi)
                    new_param = replace(old, unit=unit, lo=lo, hi=hi)
                    yield replace(m, params=tuple(new_param if p.name == old.name else p for p in m.params),
                                  derivs=tuple((n, new_expr if n == target else x) for n, x in m.derivs))


def _lag(m: _Model, source, unit: str, initial):
    z, tau = _fresh(m, "z"), _fresh(m, "tau")
    deriv = ("bin", "/", ("bin", "-", source, ("name", z)), ("name", tau))
    return z, replace(m, params=m.params + (_Param(tau, "s", *NEW_TAU_BOUNDS, "log-uniform"),),
                      states=m.states + (_State(z, unit, initial),), derivs=m.derivs + ((z, deriv),))


def _add_states(m: _Model):
    """A first-order lag ``d z/dt = (q - z)/tau`` of an existing quantity ``q`` that replaces it in one place:
    a state read by an observable (sensor lag), a state-free let the derivatives read (drive lag), or a state
    read by another state's derivative."""
    env = _DimEnv(m)
    kinds = m.kinds()
    states = {s.name: s for s in m.states}
    for oi, o in enumerate(m.observes):
        done = set()
        for path, n in _walk(o.expr):
            if n[0] == "name" and kinds.get(n[1]) == "state" and n[1] not in done:
                done.add(n[1])
                s = states[n[1]]
                z, child = _lag(m, n, s.unit, s.initial)
                obs = replace(o, expr=_replace_at(o.expr, path, ("name", z)))
                yield replace(child, observes=tuple(obs if i == oi else x for i, x in enumerate(m.observes)))
    used = list(dict.fromkeys(n[1] for _, e in m.derivs for _, n in _walk(e)
                              if n[0] == "name" and kinds.get(n[1]) == "let"))
    for name in used:
        let = next(x for x in m.lets if x.name == name)
        if any(kinds.get(r) == "state" for r in _names(let.expr)):
            continue
        unit = let.unit if let.unit is not None else format_dims(env.names.get(name) or DIMLESS)
        if unit is None or env.names.get(name) in (None, ANY):
            continue
        z, child = _lag(m, ("name", name), unit, ("num", 0.0))
        swap = {name: z}
        derivs = tuple((n, _rename(e, swap) if n != z else e) for n, e in child.derivs)
        yield replace(child, derivs=derivs)
    for target, expr in m.derivs:
        done = set()
        for path, n in _walk(expr):
            if n[0] == "name" and kinds.get(n[1]) == "state" and n[1] != target and n[1] not in done:
                done.add(n[1])
                s = states[n[1]]
                z, child = _lag(m, n, s.unit, s.initial)
                new = _replace_at(expr, path, ("name", z))
                yield replace(child, derivs=tuple((k, new if k == target else e) for k, e in child.derivs))


def _rename(node, mapping: Mapping[str, str]):
    if node[0] == "name":
        return ("name", mapping.get(node[1], node[1]))
    out = node
    for key, child in _children(node):
        out = _with_child(out, key, _rename(child, mapping))
    return out


def _add_offsets(m: _Model):
    """A constant offset parameter on one observable (a sensor bias in the channel's unit)."""
    for oi, o in enumerate(m.observes):
        name = f"off_{o.channel}"
        if name in m.kinds() or name in _RESERVED:
            name = _fresh(m, f"off_{o.channel}_")
        obs = replace(o, expr=("bin", "+", o.expr, ("name", name)))
        yield replace(m, params=m.params + (_Param(name, o.unit, *NEW_OFFSET_BOUNDS, "uniform"),),
                      observes=tuple(obs if i == oi else x for i, x in enumerate(m.observes)))


# --------------------------------------------------------------------------
# The bundled models as grammar text: the closure gate (G5, DH-8) and graph roots.

_THERMAL = """\
model thermal_rc
param C [J/K] 10..1e5
param R [K/W] 0.01..100
input kind
input power [W]
input on [s]
input period [s]
input ambient [degC] = 20
input T0 [degC] = ambient
let P [W] = power * select(kind, step: 1, pulse: pulse(t, on), sine: 0.5*(1 - cos(2*pi*t/period)))
state T [degC] = T0
d T/dt = (P - (T - ambient)/R)/C
observe T [degC] = T
solver max_step = select(kind, pulse: on/4, _: inf)
"""

_OSCILLATOR = """\
model oscillator
param m [kg] 0.1..20
param c [N*s/m] 0.01..10
param k [N/m] 0.5..100
input kind
input amplitude [N] = 0
input J [N*s] from amplitude   # the ideal impulse: momentum, applied as an initial velocity
input freq [Hz]
input x0 [m] = 0
input v0 [m/s] = 0
let F [N] = select(kind, step: amplitude, sine: amplitude*sin(2*pi*freq*t), _: 0)
state x [m] = x0
state v [m/s] = v0 + select(kind, impulse: J/m, _: 0)
d x/dt = v
d v/dt = (F - c*v - k*x)/m
observe x [m] = x
"""

_BATTERY = """\
model battery_ecm
param R0 [ohm] 0.001..0.5
param R1 [ohm] 0.001..0.5
param C1 [F] 10..1e5
input kind
input current [A]
input duration [s]
input on [s] = duration
input off [s]
input capacity_ah [A*h] = 2.5   # units carry dimension, not scale: 3600 converts hours below
input soc0 [1] = 0.9
table ocv [1 -> V] = {ocv}
let i [A] = current * select(kind, constant: 1, pulse: pulse(t, on), pulse_train: train(t, on, off))
state soc [1] = soc0
state V1 [V] = 0
d soc/dt = -i/(3600*capacity_ah)
d V1/dt = -V1/(R1*C1) + i/C1
observe v [V] = interp(ocv, soc) - V1 - i*R0
solver max_step = on/4
"""
#: The bundled OCV table (``models/battery.py`` OCV_SOC, OCV_V), written as grammar pairs.
_OCV_PAIRS = ((0.0, 3.00), (0.05, 3.30), (0.1, 3.45), (0.2, 3.56), (0.3, 3.62), (0.4, 3.67), (0.5, 3.72),
              (0.6, 3.79), (0.7, 3.88), (0.8, 3.97), (0.9, 4.06), (0.95, 4.12), (1.0, 4.20))
_BATTERY = _BATTERY.replace("{ocv}", ", ".join(f"{_fmt_num(x)}:{_fmt_num(y)}" for x, y in _OCV_PAIRS))

#: Grammar texts of the three bundled models (graph roots; the closure gate compares them to ``autophys.models``).
BUNDLED_SPECS: dict[str, str] = {"thermal_rc": _THERMAL, "oscillator": _OSCILLATOR, "battery_ecm": _BATTERY}


def bundled_catalogue(name: str) -> dict[str, dict]:
    """The experiment catalogue of a bundled model, for ``FormulaGrammar.compile(spec, catalogue=...)``."""
    from ..models.battery import CATALOG as battery
    from ..models.oscillator import CATALOG as oscillator
    from ..models.thermal import CATALOG as thermal

    catalogues = {"thermal_rc": thermal, "oscillator": oscillator, "battery_ecm": battery}
    return {k: dict(v) for k, v in catalogues[name].items()}


def compile_bundled(name: str, grammar: FormulaGrammar | None = None) -> Simulator:
    """The grammar version of a bundled model with its catalogue attached."""
    g = grammar or FormulaGrammar()
    return g.compile(g.parse(BUNDLED_SPECS[name]), catalogue=bundled_catalogue(name))


__all__ = ["FormulaGrammar", "BUNDLED_SPECS", "PRODUCTION_COSTS", "PRODUCTION_CAPS", "bundled_catalogue",
           "compile_bundled", "format_dims", "format_expression", "parse_expression", "parse_unit"]

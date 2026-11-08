"""The formula grammar (design rule "model structure", R4, G5, DH-2, DH-8)."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from autophys import models
from autophys.discovery import types
from autophys.discovery.grammar import (
    BUNDLED_SPECS,
    PRODUCTION_CAPS,
    PRODUCTION_COSTS,
    FormulaGrammar,
    bundled_catalogue,
    compile_bundled,
    format_dims,
    format_expression,
    parse_expression,
    parse_unit,
)
from autophys.discovery.types import DiscoveryError
from autophys.fit import fit
from autophys.simulator import SimulationError
from autophys.synthetic import NoiseModel, observe

G = FormulaGrammar()

DECAY = """\
model decay
param k [1/s] 0.01..10
param a [m] 0.1..10
state x [m] = a
d x/dt = -k*x
observe x [m] = x
"""


def model(body: str) -> str:
    """A small valid model with ``body`` lines appended (or substituted for the derivative)."""
    return "model probe\nparam k [1/s] 0.01..10\ninput u [m] = 1\nstate x [m] = 1\n" + body


# --------------------------------------------------------------------------
# Parsing


def test_the_grammar_satisfies_the_protocol():
    assert isinstance(G, types.Grammar)
    assert G.name == "formula" and G.version


@pytest.mark.parametrize("name", sorted(BUNDLED_SPECS))
def test_bundled_texts_parse_into_the_spec_projection(name):
    spec = G.parse(BUNDLED_SPECS[name])
    sim = getattr(models, name)
    assert spec.name == name
    assert spec.param_names == list(sim.params)
    for p in spec.params:
        assert (p.unit, p.lo, p.hi, p.prior) == (sim.params[p.name].unit, sim.params[p.name].lo,
                                                 sim.params[p.name].hi, "log-uniform")
    assert [o.channel for o in spec.observables] == list(sim.outputs)
    assert set(spec.derivatives) == {s.name for s in spec.states}
    assert spec.text == BUNDLED_SPECS[name]


@pytest.mark.parametrize("name", sorted(BUNDLED_SPECS))
def test_format_round_trips(name):
    spec = G.parse(BUNDLED_SPECS[name])
    text = G.format(spec)
    again = G.parse(text)
    assert G.format(again) == text
    assert G.canonical(again) == G.canonical(spec)
    assert replace(again, text="") == replace(spec, text="")


@pytest.mark.parametrize("src", [
    "-x^2", "a - (b - c)", "a/(b*c)", "(a + b)^2", "a*-b", "x^-1", "(-x)^3", "a - -b", "2^0.5",
    "select(kind, step: 1, \"odd key\": a, _: 0)", "interp(tbl, x + 1)", "min(a, b, c)", "1e-06*x",
])
def test_expressions_print_back_to_the_same_tree(src):
    tree = parse_expression(src)
    assert parse_expression(format_expression(tree)) == tree


def test_observe_trailers_and_priors_parse():
    spec = G.parse(model("d x/dt = -k*x\nparam b [m] -1..1\nobserve x [m] = x + b noise 0.05 cost 2.5\n"))
    assert spec.observables[0].noise == "0.05" and spec.observables[0].cost_hours == 2.5
    assert {p.name: p.prior for p in spec.params} == {"k": "log-uniform", "b": "uniform"}


@pytest.mark.parametrize("bad, fragment", [
    ("d x/dt = __import__(\"os\")", "'__'"),
    ("d x/dt = x.real", "unexpected"),
    ("d x/dt = os.system(x)", "unexpected"),
    ("d x/dt = eval(x)", "unknown function"),
    ("d x/dt = getattr(x, k)", "unknown function"),
    ("d x/dt = -k*y", "unknown name"),
    ("d x/dt = -k*x^k", "numeric literal"),
    ("d x/dt = -k*x^(1+1)", "numeric literal"),
    ("d x/dt = lambda", "unknown name"),
    ("d x/dt = x[0]", "unexpected"),
    ("d x/dt = \"x\"", "unexpected"),
    ("d x/dt = x; import os", "unexpected"),
    ("d x/dt = sin(x, x)", "takes 1"),
])
def test_eval_like_input_is_rejected(bad, fragment):
    with pytest.raises(DiscoveryError, match=fragment):
        G.parse(model(bad + "\nobserve x [m] = x\n"))


@pytest.mark.parametrize("text, fragment", [
    (model("observe x [m] = x\n"), "has no 'd x/dt'"),
    (model("d x/dt = -k*x\n"), "at least one observe"),
    (model("d x/dt = -k*x\nd y/dt = 0\nobserve x [m] = x\n"), "undeclared state"),
    (model("d x/dt = -k*x\nparam k [1/s] 1..2\nobserve x [m] = x\n"), "declared twice"),
    (model("d x/dt = -k*x\nparam pi [1] 1..2\nobserve x [m] = x\n"), "reserved"),
    (model("d x/dt = -k*x\nstate y [m] = x\nd y/dt = 0\nobserve x [m] = x\n"), "not available"),
    (model("d x/dt = -k*x\ninput w [s] = t\nobserve x [m] = x\n"), "'t' is not available"),
    (model("d x/dt = -k*x\ninput p = q\ninput q = p\nobserve x [m] = x\n"), "circular"),
    (model("d x/dt = -k*select(k, a: 1)\nobserve x [m] = x\n"), "select reads an input"),
    (model("table tb [1 -> 1] = 0:1, 1:2\nd x/dt = -k*tb\nobserve x [m] = x\n"), "interp"),
    (model("table tb [1 -> 1] = 1:1, 0:2\nd x/dt = -k*x\nobserve x [m] = x\n"), "must increase"),
    (model("d x/dt = -k*x\nparam z [1] 0..1 log-uniform\nobserve x [m] = x\n"), "log-uniform"),
    (model("d x/dt = -k*x\nlet a = b\nlet b = 1\nobserve x [m] = x\n"), "declared before"),
    (model("d x/dt = -k*x\nfrobnicate\nobserve x [m] = x\n"), "cannot read"),
])
def test_structural_errors_name_the_problem(text, fragment):
    with pytest.raises(DiscoveryError, match=fragment):
        G.parse(text)


def test_a_spec_whose_fields_disagree_with_its_text_is_refused():
    spec = G.parse(DECAY)
    forged = replace(spec, derivatives={"x": "k*x"})
    with pytest.raises(DiscoveryError, match="disagree"):
        G.compile(forged)


def test_a_spec_built_from_fields_without_text_still_works():
    spec = G.parse(DECAY)
    bare = replace(spec, text="")
    assert G.canonical(bare) == G.canonical(spec)
    assert G.check_dimensions(bare) == []


# --------------------------------------------------------------------------
# Canonical form


def canonical(text: str) -> str:
    return G.canonical(G.parse(text))


EQUIVALENT = [
    ("d x/dt = -k*x", "d x/dt = -(x*k)"),
    ("d x/dt = -k*x", "d x/dt = 0 - k*x + 0"),
    ("d x/dt = u*k - k*x", "d x/dt = -x*k + k*u"),
    ("d x/dt = -k*x", "d x/dt = -k*x/1"),
    ("d x/dt = k*(u - x)", "d x/dt = -(k*(x - u))"),
    ("d x/dt = -k*x/2", "d x/dt = -k*x*0.5"),
    ("d x/dt = -k*x*2*pi", "d x/dt = -(pi*2)*x*k"),
    ("d x/dt = -k*x + k*x - k*x", "d x/dt = -k*x"),
    ("d x/dt = -k*x*x", "d x/dt = -k*x^2"),
    ("d x/dt = -x/(1/k)", "d x/dt = -k*x"),
]


@pytest.mark.parametrize("a, b", EQUIVALENT)
def test_equivalent_derivatives_hash_equal(a, b):
    assert canonical(model(a + "\nobserve x [m] = x\n")) == canonical(model(b + "\nobserve x [m] = x\n"))


def test_lets_states_whitespace_and_comments_do_not_change_the_hash():
    plain = DECAY
    with_let = DECAY.replace("d x/dt = -k*x", "let r [m/s] = k*x\nd x/dt = -r")
    renamed = DECAY.replace("x", "q").replace("observe q [m]", "observe x [m]")
    noisy = DECAY.replace("d x/dt = -k*x", "d   x / dt =   -k  *  x    # first-order decay\n\n# end")
    hashes = {canonical(t) for t in (plain, with_let, renamed, noisy)}
    assert len(hashes) == 1


def test_reordered_states_hash_equal():
    a = ("model two\nparam k [1/s] 0.1..10\nparam j [1/s] 0.1..10\nstate x [m] = 1\nstate y [m] = 0\n"
         "d x/dt = -k*x\nd y/dt = k*x - j*y\nobserve y [m] = y\n")
    b = ("model two\nparam j [1/s] 0.1..10\nparam k [1/s] 0.1..10\nstate b [m] = 0\nstate a [m] = 1\n"
         "d b/dt = k*a - j*b\nd a/dt = -k*a\nobserve y [m] = b\n")
    assert canonical(a) == canonical(b)


@pytest.mark.parametrize("change", [
    ("d x/dt = -k*x", "d x/dt = -k*x^2"),
    ("d x/dt = -k*x", "d x/dt = k*x"),
    ("d x/dt = -k*x", "d x/dt = -k*(x - a)"),
    ("state x [m] = a", "state x [m] = 2*a"),
    ("observe x [m] = x", "observe x [m] = 2*x"),
    ("param k [1/s] 0.01..10", "param k [1/s] 0.01..100"),
])
def test_different_structures_hash_differently(change):
    assert canonical(DECAY) != canonical(DECAY.replace(*change))


def test_the_bundled_models_hash_apart():
    assert len({canonical(t) for t in BUNDLED_SPECS.values()}) == 3


# --------------------------------------------------------------------------
# Units


def test_unit_algebra():
    assert parse_unit("N*s/m") == parse_unit("kg/s")
    assert parse_unit("J/K") == parse_unit("kg*m^2/s^2/K")
    assert parse_unit("ohm*F") == parse_unit("s")
    assert parse_unit("W") == parse_unit("V*A")
    assert parse_unit("1") == parse_unit("") == parse_unit("rad")
    assert parse_unit(format_dims(parse_unit("N*s/m"))) == parse_unit("N*s/m")
    with pytest.raises(ValueError):
        parse_unit("furlong")


@pytest.mark.parametrize("name", sorted(BUNDLED_SPECS))
def test_bundled_models_are_dimensionally_consistent(name):
    assert G.check_dimensions(G.parse(BUNDLED_SPECS[name])) == []


@pytest.mark.parametrize("change, fragment", [
    (("d x/dt = -k*x", "d x/dt = -k*x + x"), "cannot add"),
    (("d x/dt = -k*x", "d x/dt = -k"), "d x/dt: has unit"),
    (("observe x [m] = x", "observe x [m] = k*x"), "observe x: has unit"),
    (("observe x [m] = x", "observe x [m/s] = x"), "observe x: has unit"),
    (("d x/dt = -k*x", "d x/dt = -k*x*exp(x)"), "argument of exp"),
    (("d x/dt = -k*x", "d x/dt = -k*sin(t)*x"), "argument of sin"),
    (("d x/dt = -k*x", "d x/dt = -k*x^0.5*a^0.5"), "non-integer exponent"),
    (("d x/dt = -k*x", "d x/dt = -k*x*step(t, a)"), "step argument"),
    (("state x [m] = a", "state x [m] = k"), "state x initial"),
    (("param k [1/s]", "param k [1/fortnight]"), "unknown unit"),
])
def test_each_dimension_failure_class_is_reported(change, fragment):
    problems = G.check_dimensions(G.parse(DECAY.replace(*change)))
    assert any(fragment in p for p in problems), problems


def test_select_interp_and_literals_are_checked():
    base = ("model m\nparam k [1/s] 0.1..10\ninput kind\ninput u [m] = 3\ntable tb [m -> m] = 0:0, 1:1\n"
            "state x [m] = 0.5\n")
    ok = base + "d x/dt = k*(select(kind, a: u, _: 0) - interp(tb, x))\nobserve x [m] = x\n"
    assert G.check_dimensions(G.parse(ok)) == []
    mixed = base + "d x/dt = k*select(kind, a: u, b: 1)\nobserve x [m] = x\n"
    assert any("cannot add or compare" in p for p in G.check_dimensions(G.parse(mixed)))
    wrong_x = base + "d x/dt = k*interp(tb, k)\nobserve x [m] = x\n"
    assert any("interp(tb" in p for p in G.check_dimensions(G.parse(wrong_x)))


# --------------------------------------------------------------------------
# Compilation and the closure gate (G5, DH-8)


def points(sim, n=3):
    """Three parameter points inside the bounds, mixing low, middle and high in log space."""
    fractions = (0.2, 0.5, 0.8)
    out = []
    for k in range(n):
        p = {}
        for j, (name, spec) in enumerate(sim.params.items()):
            f = fractions[(k + j) % 3]
            p[name] = float(np.exp(np.log(spec.lo) + f * (np.log(spec.hi) - np.log(spec.lo))))
        out.append(p)
    return out


@pytest.mark.parametrize("name", sorted(BUNDLED_SPECS))
def test_closure_gate_grammar_reproduces_the_bundled_simulator(name):
    reference = getattr(models, name)
    compiled = compile_bundled(name)
    assert compiled.params == reference.params
    assert compiled.experiments == reference.experiments
    assert compiled.outputs == reference.outputs
    for params in points(reference):
        for experiment in reference.experiments:
            want = reference(params, experiment, count=False)
            got = compiled(params, experiment, count=False)
            np.testing.assert_array_equal(got["t"], want["t"])
            for ch in reference.outputs:
                np.testing.assert_allclose(got[ch], want[ch], rtol=1e-6, atol=1e-9,
                                           err_msg=f"{name} {experiment} {params}")


def test_source_hash_comes_from_the_canonical_form():
    a = compile_bundled("thermal_rc")
    b = compile_bundled("thermal_rc", FormulaGrammar())
    assert a.source_hash == b.source_hash
    reworded = BUNDLED_SPECS["thermal_rc"].replace("(P - (T - ambient)/R)/C", "(P + (ambient - T)/R)/C")
    c = G.compile(G.parse(reworded), catalogue=bundled_catalogue("thermal_rc"))
    assert c.source_hash == a.source_hash
    assert compile_bundled("oscillator").source_hash != a.source_hash
    changed = G.compile(G.parse(reworded.replace("(ambient - T)/R", "(ambient - T)^3/R")),
                        catalogue=bundled_catalogue("thermal_rc"))
    assert changed.source_hash != a.source_hash
    assert a.with_bias("T", -1, 1).source_hash != a.source_hash


def test_settings_are_read_lazily_and_missing_ones_raise():
    sim = G.compile(G.parse(BUNDLED_SPECS["thermal_rc"]))
    params = {"C": 100.0, "R": 1.0}
    out = sim(params, {"kind": "step", "power": 5.0, "duration": 10.0, "rate": 1.0})  # needs no 'on'
    assert out["T"].shape == (11,)
    with pytest.raises(SimulationError, match="'on'"):
        sim(params, {"kind": "pulse", "power": 5.0, "duration": 10.0, "rate": 1.0})
    with pytest.raises(SimulationError, match="no branch"):
        sim(params, {"kind": "ramp", "power": 5.0, "duration": 10.0, "rate": 1.0})


def test_a_compiled_simulator_fits_data_from_the_bundled_model():
    truth = {"C": 800.0, "R": 2.5}
    rng = np.random.default_rng(7)
    obs = observe(models.thermal_rc, truth, "step_long", NoiseModel(sigma={"T": 0.05}), rng)
    compiled = compile_bundled("thermal_rc")
    result = fit(compiled, [obs], seed=0)
    for k, v in truth.items():
        assert result.params[k] == pytest.approx(v, rel=0.05)


# --------------------------------------------------------------------------
# Refinements


@pytest.mark.parametrize("name", sorted(BUNDLED_SPECS))
def test_refinements_are_valid_bounded_and_deterministic(name):
    spec = G.parse(BUNDLED_SPECS[name])
    children = G.refinements(spec)
    assert 0 < len(children) <= sum(PRODUCTION_CAPS.values()) == 30
    hashes = [G.canonical(c) for c, _, _ in children]
    assert len(set(hashes)) == len(hashes) and G.canonical(spec) not in hashes
    for child, production, cost in children:
        assert production in PRODUCTION_COSTS and cost == PRODUCTION_COSTS[production]
        assert child.production_cost == pytest.approx(spec.production_cost + cost)
        assert G.check_dimensions(child) == [], (production, child.text)
        assert G.parse(child.text) == replace(child, production_cost=0.0)
    for production, cap in PRODUCTION_CAPS.items():
        assert sum(p == production for _, p, _ in children) <= cap
    again = G.refinements(G.parse(BUNDLED_SPECS[name]))
    assert [(G.canonical(c), p, k) for c, p, k in again] == [(h, p, k) for h, (_, p, k) in zip(hashes, children)]


def test_oscillator_refinements_cover_every_production_and_include_duffing():
    children = G.refinements(G.parse(BUNDLED_SPECS["oscillator"]))
    assert {p for _, p, _ in children} == set(PRODUCTION_COSTS)
    duffing = [c for c, p, _ in children if p == "change_exponent" and "k*x^3" in c.derivatives["v"]]
    assert len(duffing) == 1
    k = next(p for p in duffing[0].params if p.name == "k")
    assert parse_unit(k.unit) == parse_unit("N/m^3")
    sim = G.compile(duffing[0], catalogue=bundled_catalogue("oscillator"))
    out = sim({"m": 1.0, "c": 0.5, "k": 10.0}, "step_2N", count=False)
    assert np.all(np.isfinite(out["x"]))


def test_thermal_refinements_include_sensor_lag_drive_lag_and_offset():
    children = G.refinements(G.parse(BUNDLED_SPECS["thermal_rc"]))
    lagged = [c for c, p, _ in children if p == "add_state"]
    assert any(o.expression == "z1" for c in lagged for o in c.observables)  # sensor lag
    assert any("z1" in c.derivatives["T"] for c in lagged)  # lagged drive
    offset = [c for c, p, _ in children if p == "add_offset"]
    assert [o.expression for o in offset[0].observables] == ["T + off_T"]
    sim = G.compile(lagged[0], catalogue=bundled_catalogue("thermal_rc"))
    out = sim({"C": 1000.0, "R": 2.0, "tau1": 30.0}, "pulse", count=False)
    assert np.all(np.isfinite(out["T"]))


def test_refinement_costs_accumulate_along_a_path():
    child, production, cost = G.refinements(G.parse(BUNDLED_SPECS["battery_ecm"]))[0]
    grandchild, production2, cost2 = G.refinements(child)[0]
    assert grandchild.production_cost == pytest.approx(cost + cost2)
    assert G.check_dimensions(grandchild) == []


def test_pathological_text_fails_as_a_discovery_error():
    deep = "(" * 500 + "x" + ")" * 500
    with pytest.raises(DiscoveryError, match="nesting"):
        G.parse(model(f"d x/dt = -k*{deep}\nobserve x [m] = x\n"))
    with pytest.raises(DiscoveryError, match="longer"):
        G.parse(model("# " + "x" * 70_000 + "\nd x/dt = -k*x\nobserve x [m] = x\n"))

"""Objectives and the interim expression evaluator."""

from __future__ import annotations

import math

import pytest

from autophys.discovery.objective import NoObjective, ScalarObjective, evaluate, parse_expression
from autophys.discovery.types import DiscoveryError, Objective
from autophys.models.thermal import thermal_rc

from ._fakes_lane_d import spec

SPEC = spec("thermal")
HOLD = {"kind": "step", "power": 10.0, "duration": 1.0e5, "rate": 1.0e-4}


def test_no_objective_is_empty():
    obj = NoObjective()
    assert isinstance(obj, Objective)
    assert obj.utility({"C": 1.0, "R": 1.0}, SPEC, thermal_rc) == 0.0
    assert obj.decision_space == {}


@pytest.mark.parametrize("text, env, want", [
    ("1 + 2 * 3", {}, 7.0),
    ("(1 + 2) * 3", {}, 9.0),
    ("2 ^ 3 ^ 2", {}, 512.0),  # right-associative
    ("-2 ^ 2", {}, -4.0),  # unary minus binds looser than ^
    ("a / b - 1", {"a": 6.0, "b": 3.0}, 1.0),
    ("max(a, b, 4) + min(1, 2) + abs(-3)", {"a": 1.0, "b": 2.0}, 8.0),
    ("log(exp(2.5))", {}, 2.5),
    ("1.5e1 + .5", {}, 15.5),
    ("pred.T.final - 20", {"pred.T.final": 25.0}, 5.0),
])
def test_evaluator(text, env, want):
    assert evaluate(parse_expression(text), env) == pytest.approx(want)


@pytest.mark.parametrize("text", ["", "1 +", "(1", "foo(1)", "1 $ 2", "abs(1, 2)", "1 2", "__import__('os')"])
def test_evaluator_rejects(text):
    with pytest.raises(DiscoveryError):
        parse_expression(text)


def test_evaluator_errors_are_discovery_errors():
    with pytest.raises(DiscoveryError):
        evaluate(parse_expression("1 / x"), {"x": 0.0})
    with pytest.raises(DiscoveryError):
        evaluate(parse_expression("log(x)"), {"x": -1.0})
    with pytest.raises(DiscoveryError):
        evaluate(parse_expression("y"), {})


def test_scalar_objective_over_parameters_and_decisions():
    obj = ScalarObjective("-(power * R - 20)^2", {"power": (0.0, 40.0)})
    assert isinstance(obj, Objective)
    assert obj.decision_space == {"power": (0.0, 40.0)}
    assert obj.utility({"C": 1e4, "R": 2.0}, SPEC, thermal_rc, decision={"power": 10.0}) == 0.0
    # without a decision the midpoint of each axis is used
    assert obj.utility({"C": 1e4, "R": 2.0}, SPEC, thermal_rc) == -(20 * 2 - 20) ** 2


def test_scalar_objective_reads_predictions_at_decision_settings():
    obj = ScalarObjective("(pred.T.final - 40)^2", {"power": (1.0, 40.0)}, sign=-1, settings=HOLD)
    params = {"C": 100.0, "R": 2.0}  # tau = 200 s, the hold is 500 tau: steady state T = 20 + P R
    assert obj.utility(params, SPEC, thermal_rc, decision={"power": 10.0}) == pytest.approx(0.0, abs=1e-5)
    assert obj.utility(params, SPEC, thermal_rc, decision={"power": 5.0}) == pytest.approx(-100.0, rel=1e-5)
    mean = ScalarObjective("pred.T.mean", settings=HOLD).utility(params, SPEC, thermal_rc)
    peak = ScalarObjective("pred.T.max", settings=HOLD).utility(params, SPEC, thermal_rc)
    assert 20.0 < mean < peak == pytest.approx(40.0, rel=1e-6)


def test_scalar_objective_validation():
    with pytest.raises(DiscoveryError):
        ScalarObjective("pred.T.median", settings=HOLD)
    with pytest.raises(DiscoveryError):
        ScalarObjective("pred.T.final")  # needs base settings
    with pytest.raises(DiscoveryError):
        ScalarObjective("R", {"R": (0.0, 1.0)}).utility({"C": 100.0, "R": 1.0}, SPEC, thermal_rc)  # shadows a param
    with pytest.raises(DiscoveryError):
        ScalarObjective("x", sign=2)
    with pytest.raises(DiscoveryError):
        ScalarObjective("x", {"x": (1.0, 1.0)})
    with pytest.raises(DiscoveryError):
        ScalarObjective("pred.Q.final", settings=HOLD).utility({"C": 100.0, "R": 1.0}, SPEC, thermal_rc)
    assert math.isfinite(ScalarObjective("C * R").utility({"C": 2.0, "R": 3.0}, SPEC, thermal_rc))

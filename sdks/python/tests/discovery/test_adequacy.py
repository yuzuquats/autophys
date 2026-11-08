"""Adequacy checkers: pass a correctly specified model, fail a misspecified one, stay calibrated."""

import numpy as np
import pytest

import autophys as ml
from autophys.discovery.adequacy import Chi2Adequacy, PosteriorPredictiveAdequacy
from autophys.discovery.evidence import observation_id
from autophys.discovery.types import AdequacyChecker, DiscoveryError, ModelSpec
from autophys.fit import fit
from autophys.models import thermal_rc
from autophys.simulator import time_grid
from autophys.synthetic import NoiseModel, observe

TRUTH = {"C": 200.0, "R": 5.0}
SIGMA = 0.2
EXPERIMENTS = [
    {"kind": "step", "power": 10.0, "duration": 3000.0, "rate": 0.02},
    {"kind": "step", "power": 20.0, "duration": 1500.0, "rate": 0.02, "T0": 30.0},
]
SPEC = ModelSpec("thermal", (), (), {}, ())
CHECKERS = (Chi2Adequacy(), PosteriorPredictiveAdequacy())


@ml.simulator(params={"R1": ("K/W", 0.1, 50.0), "R2": ("K/W", 0.1, 50.0), "tau1": ("s", 1.0, 1e4),
                      "tau2": ("s", 1.0, 1e5)}, outputs=("T",), name="two_time_constants")
def two_tau(params, experiment):
    """A step response with two thermal time constants: outside thermal_rc's structure."""
    t = time_grid(experiment)
    p, t0 = float(experiment["power"]), float(experiment.get("T0", 20.0))
    rise = p * (params["R1"] * (1 - np.exp(-t / params["tau1"])) + params["R2"] * (1 - np.exp(-t / params["tau2"])))
    return {"t": t, "T": t0 + rise}


def thermal_data(seed):
    rng = np.random.default_rng(seed)
    return [observe(thermal_rc, TRUTH, e, NoiseModel(sigma={"T": SIGMA}), rng) for e in EXPERIMENTS]


def test_checkers_satisfy_the_protocol():
    for c in CHECKERS:
        assert isinstance(c, AdequacyChecker)
    assert {c.id for c in CHECKERS} == {"chi2", "posterior-predictive"}


def test_the_true_structure_passes_on_correctly_specified_data():
    obs = thermal_data(1)
    params = fit(thermal_rc, obs, seed=0).params
    for c in CHECKERS:
        a = c.check(SPEC, thermal_rc, params, obs, seed=0, node_id="n")
        assert a.passed and a.p_value > 0.2, (c.id, a)
        assert a.node_id == "n" and a.checker_id == c.id
        assert a.observation_ids == tuple(observation_id(o) for o in obs)
    chi2 = CHECKERS[0].check(SPEC, thermal_rc, params, obs)
    ppc = CHECKERS[1].check(SPEC, thermal_rc, params, obs)
    assert chi2.statistic == pytest.approx(ppc.statistic)


def test_a_misspecified_structure_fails_both_checkers():
    rng = np.random.default_rng(2)
    hidden = {"R1": 2.0, "tau1": 60.0, "R2": 3.0, "tau2": 1500.0}
    obs = [observe(two_tau, hidden, e, NoiseModel(sigma={"T": SIGMA}), rng) for e in EXPERIMENTS]
    params = fit(thermal_rc, obs, seed=0).params
    for c in CHECKERS:
        a = c.check(SPEC, thermal_rc, params, obs, seed=0)
        assert not a.passed and a.p_value < 0.01, (c.id, a)
    # and the true (wider) structure passes on the same data
    assert Chi2Adequacy().check(SPEC, two_tau, fit(two_tau, obs, seed=0, n_starts=8).params, obs).passed


def test_chi2_adequacy_rejects_a_correct_model_at_about_alpha():
    """Calibration: over 200 independent datasets the true structure is rejected at roughly alpha."""
    reps, alpha = 200, 0.1
    checker = Chi2Adequacy(alpha=alpha)
    p_values = []
    for seed in range(reps):
        obs = thermal_data(100 + seed)
        params = fit(thermal_rc, obs, initial=TRUTH, n_starts=0).params
        p_values.append(checker.check(SPEC, thermal_rc, params, obs).p_value)
    rate = float(np.mean(np.array(p_values) < alpha))
    sd = np.sqrt(alpha * (1 - alpha) / reps)
    assert abs(rate - alpha) <= 3 * sd, rate
    assert 0.35 < float(np.mean(p_values)) < 0.65  # p-values look uniform


def test_posterior_predictive_is_seeded_and_never_exactly_zero():
    obs = thermal_data(1)
    params = dict(TRUTH)
    ppc = PosteriorPredictiveAdequacy(replicates=50)
    assert ppc.check(SPEC, thermal_rc, params, obs, seed=7) == ppc.check(SPEC, thermal_rc, params, obs, seed=7)
    wrong = {"C": 400.0, "R": 3.0}
    a = ppc.check(SPEC, thermal_rc, wrong, obs, seed=7)
    assert a.p_value == pytest.approx(1 / 51) and not a.passed


def test_no_information_is_refused():
    obs = thermal_data(1)
    with pytest.raises(DiscoveryError):
        Chi2Adequacy().check(SPEC, thermal_rc, TRUTH, [])
    with pytest.raises(DiscoveryError):
        PosteriorPredictiveAdequacy().check(SPEC, thermal_rc, TRUTH, [])
    tiny = observe(thermal_rc, TRUTH, {"kind": "step", "power": 10.0, "duration": 10.0, "rate": 0.1},
                   NoiseModel(sigma={"T": SIGMA}), np.random.default_rng(0))
    assert tiny.n_samples == 2
    with pytest.raises(DiscoveryError, match="cannot check"):
        Chi2Adequacy().check(SPEC, thermal_rc, TRUTH, [tiny])
    with pytest.raises(ValueError):
        Chi2Adequacy(alpha=0)

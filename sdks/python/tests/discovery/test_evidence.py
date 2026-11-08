"""Evidence scorers: fields, priors, model preference, Laplace/SMC agreement, determinism and budget."""

import dataclasses
import math

import numpy as np
import pytest

import autophys as ml
from autophys.discovery.evidence import (
    BicScorer, LaplaceScorer, SmcScorer, fit_hash, gaussian_log_likelihood, observation_id, prior,
)
from autophys.discovery.types import DiscoveryError, EvidenceScorer, ModelSpec, ParamDecl
from autophys.models import thermal_rc
from autophys.simulator import ParamSpec
from autophys.synthetic import NoiseModel, observe

TRUTH = {"C": 200.0, "R": 5.0}  # tau = 1000 s
SIGMA = 0.2
#: Cheap step experiments (a step costs ~1 ms to simulate; pulses and sines cost several).
EXPERIMENTS = [
    {"kind": "step", "power": 10.0, "duration": 3000.0, "rate": 0.02},
    {"kind": "step", "power": 20.0, "duration": 1500.0, "rate": 0.02, "T0": 30.0},
]
#: thermal_rc's dynamics in a bounded box: the full box has stiff corners (C=10, R=0.01) that cost
#: ~0.4 s per simulation, which prior draws would hit; the box keeps SMC under a few seconds.
BOX = dataclasses.replace(
    thermal_rc, params={"C": ParamSpec("C", "J/K", 50.0, 2000.0), "R": ParamSpec("R", "K/W", 1.0, 20.0)}, _hash="")
SPEC = ModelSpec("thermal", (ParamDecl("C", "J/K", 50.0, 2000.0), ParamDecl("R", "K/W", 1.0, 20.0)), (), {}, ())


def data(seed=1):
    rng = np.random.default_rng(seed)
    return [observe(thermal_rc, TRUTH, e, NoiseModel(sigma={"T": SIGMA}), rng) for e in EXPERIMENTS]


@pytest.fixture(scope="module")
def obs():
    return data()


def test_scorers_satisfy_the_protocol():
    for s in (BicScorer(), LaplaceScorer(), SmcScorer()):
        assert isinstance(s, EvidenceScorer) and s.version == "1"
    assert {BicScorer.id, LaplaceScorer.id, SmcScorer.id} == {"bic", "laplace", "smc"}


def test_evidence_fields_follow_the_contract(obs):
    ev = BicScorer().score(SPEC, thermal_rc, obs, seed=3, node_id="n1")
    n = sum(o.n_samples for o in obs)
    assert ev.node_id == "n1" and ev.n_params == 2 and ev.n_obs == n and ev.seed == 3
    assert ev.observation_ids == tuple(observation_id(o) for o in obs)
    assert ev.scorer_id == "bic" and ev.scorer_version == "1"
    assert ev.fit_hash == fit_hash(ev.params) and ev.fit_hash.startswith("sha256:")
    # the Gaussian log-likelihood at the fit, written out by hand
    r = np.concatenate([(o.y["T"] - thermal_rc(ev.params, o.settings)["T"]) / SIGMA for o in obs])
    by_hand = -0.5 * float(r @ r) - n * math.log(SIGMA * math.sqrt(2 * math.pi))
    assert ev.log_likelihood == pytest.approx(by_hand, abs=1e-6)
    assert ev.log_likelihood == pytest.approx(gaussian_log_likelihood(thermal_rc, ev.params, obs), abs=1e-9)
    assert ev.chi2_per_n == pytest.approx(float(r @ r) / n, rel=1e-6)
    assert ev.log_evidence == pytest.approx(ev.log_likelihood - 0.5 * 2 * math.log(n))
    for k, v in TRUTH.items():
        assert ev.params[k] == pytest.approx(v, rel=0.05)


def test_prior_in_fitting_coordinates():
    rng = np.random.default_rng(0)
    p = prior(SPEC, BOX)
    x = p.sample(rng, 2000)
    assert np.all((x >= p.lo) & (x <= p.hi))
    dens = p.log_density(x)
    widths = np.log([2000 / 50, 20 / 1])
    assert np.allclose(dens, -np.sum(np.log(widths)))
    assert p.log_density(np.array([p.hi + 1.0]))[0] == -np.inf
    # a uniform prior on a positive parameter is not uniform in log coordinates: mean of theta is mid-range
    uniform = ModelSpec("t", (ParamDecl("C", "J/K", 50, 2000, "uniform"), ParamDecl("R", "K/W", 1, 20)), (), {}, ())
    pu = prior(uniform, BOX)
    theta = np.exp(pu.sample(rng, 20000)[:, 0])
    assert theta.mean() == pytest.approx(1025, rel=0.03)
    # its density integrates to 1 over the box in x coordinates
    grid = np.linspace(np.log(50), np.log(2000), 20001)
    xs = np.column_stack([grid, np.zeros_like(grid)])
    integral = np.trapezoid(np.exp(pu.log_density(xs) + math.log(widths[1])), grid)
    assert integral == pytest.approx(1.0, rel=1e-4)
    # a bias parameter (not declared, straddles zero) gets a uniform prior; a bad prior is refused
    assert np.all(np.isfinite(prior(SPEC, BOX.with_bias("T", -1, 1)).log_density(np.zeros((1, 3)) + [6, 1.5, 0])))
    with pytest.raises(DiscoveryError, match="prior"):
        prior(ModelSpec("t", (ParamDecl("C", "J/K", 50, 2000, "normal"),), (), {}, ()), BOX)
    with pytest.raises(DiscoveryError, match="log-uniform"):
        prior(ModelSpec("t", (ParamDecl("bias_T", "K", -1, 1, "log-uniform"),), (), {}, ()), BOX.with_bias("T", -1, 1))


def test_every_scorer_prefers_the_true_structure_and_laplace_agrees_with_smc(obs):
    biased = BOX.with_bias("T", -2.0, 2.0)
    scorers = [BicScorer(), LaplaceScorer(), SmcScorer(particles=256, steps=8)]
    for scorer in scorers:
        true = scorer.score(SPEC, BOX, obs, seed=0)
        spurious = scorer.score(SPEC, biased, obs, seed=0)
        # the extra bias barely raises the maximum likelihood, so evidence must prefer the true structure
        assert spurious.log_likelihood >= true.log_likelihood - 1e-6
        assert true.log_evidence > spurious.log_evidence + 1.0, scorer.id
        if scorer.id == "laplace":
            laplace = true.log_evidence
        if scorer.id == "smc":
            # well-conditioned case: two identified log parameters, posterior well inside the box
            assert true.log_evidence == pytest.approx(laplace, abs=3.0)
    # the same preference on thermal_rc's own (full) box for the cheap scorers
    for scorer in scorers[:2]:
        assert (scorer.score(SPEC, thermal_rc, obs).log_evidence
                > scorer.score(SPEC, thermal_rc.with_bias("T", -2.0, 2.0), obs).log_evidence + 1.0)


def test_scores_are_deterministic_per_seed(obs):
    for scorer in (BicScorer(), LaplaceScorer(), SmcScorer(particles=32, steps=4)):
        a = scorer.score(SPEC, BOX, obs, seed=5)
        b = scorer.score(SPEC, BOX, obs, seed=5)
        assert a == b, scorer.id
    smc = SmcScorer(particles=32, steps=4)
    assert smc.estimate(SPEC, BOX, obs, seed=1) != smc.estimate(SPEC, BOX, obs, seed=2)


def test_smc_stays_within_its_simulation_budget(obs):
    smc = SmcScorer(particles=32, steps=3)
    before = BOX.calls
    log_z, used, stages = smc.estimate(SPEC, BOX, obs, seed=0)
    assert used <= smc.max_evaluations == 32 * 4 * 2
    assert BOX.calls - before == used * len(obs)  # every evaluation is counted by the simulator
    assert math.isfinite(log_z) and stages >= 1


def test_laplace_never_exceeds_the_maximum_likelihood_on_a_ridge():
    @ml.simulator(params={"a": ("1", 0.1, 10.0), "b": ("1", 0.1, 10.0)}, outputs=("y",), name="ridge")
    def ridge(params, experiment):
        t = np.linspace(0.0, 1.0, 21)
        return {"t": t, "y": params["a"] * params["b"] * t}

    rng = np.random.default_rng(0)
    obs = [observe(ridge, {"a": 2.0, "b": 1.5}, {"kind": "line"}, NoiseModel(sigma={"y": 0.05}), rng)]
    ev = LaplaceScorer().score(ModelSpec("ridge", (), (), {}, ()), ridge, obs)
    assert math.isfinite(ev.log_evidence) and ev.log_evidence <= ev.log_likelihood


def test_scoring_nothing_is_refused():
    with pytest.raises(DiscoveryError):
        BicScorer().score(SPEC, BOX, [])


def test_observation_id_has_one_definition_across_discovery_seams():
    from autophys.discovery import evidence, exposure, types

    assert evidence.observation_id is exposure.observation_id is types.observation_id

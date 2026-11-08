"""Evidence scorers: how well a model structure explains the data it has seen.

Every scorer fits the compiled simulator to the *seen* observations with
:func:`autophys.fit.fit` (review G4: evidence uses training data only) and
returns an :class:`~autophys.discovery.types.Evidence` whose
``log_likelihood`` is the Gaussian log-likelihood at the fitted parameters
under each observation's declared sigma::

    log L(theta) = -0.5 * sum(r_i ** 2) - sum(log(sigma_i * sqrt(2 pi)))

over every finite sample, with ``r = (y - f(theta)) / sigma``. The claim
rule's plug-in parameters come from ``Evidence.params`` (review G3).

``log_evidence`` is the scorer-specific approximation of the marginal
likelihood ``log Z = log integral L(theta) prior(theta) d theta``:

* :class:`BicScorer`: ``log L(theta_hat) - 0.5 k log n`` (Schwarz). Prior-free.
* :class:`LaplaceScorer`: a Gaussian around the fit in fitting coordinates
  ``x`` (``log theta`` for positive parameters, ``theta / (hi - lo)``
  otherwise, :class:`~autophys.simulator.ParamSpec`), with the Gauss-Newton
  Hessian ``J^T J`` of the weighted residuals and the declared prior.
* :class:`SmcScorer`: a bounded, seeded sequential Monte Carlo estimate that
  tempers from the prior to the posterior over the bounded box.

Priors come from the spec's :class:`~autophys.discovery.types.ParamDecl`:
``log-uniform`` over ``[lo, hi]`` (uniform in ``x = log theta``, density
``1 / log(hi / lo)``) or ``uniform`` over ``[lo, hi]``. A simulator parameter
the spec does not declare (``with_bias`` adds one) gets ``log-uniform`` when
its lower bound is positive and ``uniform`` otherwise. The box is always the
simulator's declared bounds, because that is what the fit searches.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Callable, Mapping, Sequence

import numpy as np

from ..data import Observation
from ..fit import FitResult, fit, n_residuals, residuals
from ..sensitivity import jacobian
from ..simulator import FIT_OPTIONS, SimulationError, Simulator
from ..store import canonical
from .types import DiscoveryError, Evidence, ModelSpec, observation_id

LOG_2PI = math.log(2.0 * math.pi)


# --------------------------------------------------------------------------
# Shared pieces (the claim rule and the adequacy checkers use these too)


def log_norm(observations: Sequence[Observation]) -> float:
    """``-sum(log(sigma * sqrt(2 pi)))`` over every finite sample: the Gaussian normalising constant."""
    total = 0.0
    for obs in observations:
        for ch, y in obs.y.items():
            n = int(np.isfinite(y).sum())
            total -= n * (math.log(obs.sigma[ch]) + 0.5 * LOG_2PI)
    return total


def gaussian_log_likelihood(sim: Simulator, params: Mapping[str, float], observations: Sequence[Observation]) -> float:
    """Gaussian log-likelihood of ``observations`` at ``params`` with each observation's declared sigma.

    Raises :class:`~autophys.simulator.SimulationError` when the simulator fails;
    callers decide what a failure means (a failed alternative is evidence of
    nothing, a failed null is a contract problem).
    """
    r = residuals(sim, params, observations)
    return float(-0.5 * np.dot(r, r) + log_norm(observations))


def observation_ids(observations: Sequence[Observation]) -> tuple[str, ...]:
    """Stable ids in input order."""
    return tuple(observation_id(o) for o in observations)


def fit_hash(params: Mapping[str, float]) -> str:
    """sha256 of the canonical JSON of the fitted parameters."""
    return "sha256:" + hashlib.sha256(canonical({k: float(v) for k, v in params.items()}).encode()).hexdigest()


@dataclass(frozen=True)
class _Prior:
    """The declared prior in fitting coordinates: a log-density and an exact sampler over the box."""

    lo: np.ndarray
    hi: np.ndarray
    log_density: Callable[[np.ndarray], np.ndarray]  # (n, k) -> (n,), -inf outside the box
    sample: Callable[[np.random.Generator, int], np.ndarray]  # -> (n, k)


def prior_kinds(spec: ModelSpec, sim: Simulator) -> dict[str, str]:
    """The prior kind per simulator parameter (declared, or the default for undeclared ones)."""
    declared = {p.name: p.prior for p in spec.params}
    out = {}
    for name, ps in sim.params.items():
        kind = declared.get(name, "log-uniform" if ps.lo > 0 else "uniform")
        if kind not in ("log-uniform", "uniform"):
            raise DiscoveryError(f"{spec.name}: parameter {name!r} has prior {kind!r}; scorers accept "
                                 f"'log-uniform' or 'uniform'")
        if kind == "log-uniform" and not ps.lo > 0:
            raise DiscoveryError(f"{spec.name}: parameter {name!r} is log-uniform but its lower bound {ps.lo} is "
                                 f"not positive")
        out[name] = kind
    return out


def prior(spec: ModelSpec, sim: Simulator) -> _Prior:
    """The prior over the simulator's box in its fitting coordinates."""
    kinds = prior_kinds(spec, sim)
    specs = list(sim.params.values())
    lo, hi = sim.x_bounds()
    # For each coordinate: log p(x) = const + slope * x, where slope = 1 only for a
    # uniform-in-theta prior on a log coordinate (theta = e^x, d theta / d x = theta).
    const = np.empty(len(specs))
    slope = np.zeros(len(specs))
    for j, ps in enumerate(specs):
        if kinds[ps.name] == "log-uniform" or not ps.log:
            # uniform in x: log-uniform on a log coordinate, or uniform on a range-scaled linear one
            const[j] = -math.log(hi[j] - lo[j])
        else:
            const[j] = -math.log(ps.hi - ps.lo)
            slope[j] = 1.0
    log_c = float(const.sum())

    def log_density(x: np.ndarray) -> np.ndarray:
        x = np.atleast_2d(x)
        inside = np.all((x >= lo) & (x <= hi), axis=1)
        out = np.full(x.shape[0], -np.inf)
        out[inside] = log_c + x[inside] @ slope
        return out

    def sample(rng: np.random.Generator, n: int) -> np.ndarray:
        u = rng.random((n, len(specs)))
        x = lo + u * (hi - lo)
        for j, ps in enumerate(specs):
            if slope[j]:
                x[:, j] = np.log(ps.lo + u[:, j] * (ps.hi - ps.lo))
        return x

    return _Prior(lo, hi, log_density, sample)


# --------------------------------------------------------------------------
# Scorers


@dataclass
class _Fitted:
    result: FitResult
    log_likelihood: float
    n_obs: int


class _FitScorer:
    """Fitting and the shared ``Evidence`` fields; subclasses supply ``log_evidence``."""

    id = "fit"
    version = "1"

    def __init__(self, *, n_starts: int = 4, max_nfev: int = 200) -> None:
        self.n_starts = n_starts
        self.max_nfev = max_nfev

    def _fit(self, sim: Simulator, observations: Sequence[Observation], seed: int,
             initial: Mapping[str, float] | None) -> _Fitted:
        if not observations:
            raise DiscoveryError("scoring needs at least one seen observation")
        result = fit(sim, observations, initial=initial, n_starts=self.n_starts, seed=seed, max_nfev=self.max_nfev)
        ll = -0.5 * result.loss + log_norm(observations)
        return _Fitted(result, float(ll), n_residuals(observations))

    def _log_evidence(self, spec: ModelSpec, sim: Simulator, observations: Sequence[Observation],
                      fitted: _Fitted, seed: int) -> float:
        raise NotImplementedError

    def score(self, spec: ModelSpec, sim: Simulator, observations: Sequence[Observation], *, seed: int = 0,
              initial: Mapping[str, float] | None = None, node_id: str = "") -> Evidence:
        """Fit on ``observations`` and score. ``initial`` adds a start to the seeded multistart;
        ``node_id`` fills ``Evidence.node_id`` (the Protocol's ``score`` has no node id)."""
        fitted = self._fit(sim, observations, seed, initial)
        log_evidence = self._log_evidence(spec, sim, observations, fitted, seed)
        params = {k: float(v) for k, v in fitted.result.params.items()}
        return Evidence(
            node_id=node_id,
            log_evidence=float(log_evidence),
            log_likelihood=fitted.log_likelihood,
            chi2_per_n=float(fitted.result.chi2_per_n),
            n_params=len(sim.param_names),
            n_obs=fitted.n_obs,
            params=params,
            observation_ids=observation_ids(observations),
            scorer_id=self.id,
            scorer_version=self.version,
            seed=seed,
            fit_hash=fit_hash(params),
        )


class BicScorer(_FitScorer):
    """``log Z ~ log L(theta_hat) - 0.5 k log n``: consistent, prior-free, crude for small n."""

    id = "bic"

    def _log_evidence(self, spec, sim, observations, fitted, seed):
        return fitted.log_likelihood - 0.5 * len(sim.param_names) * math.log(fitted.n_obs)


class LaplaceScorer(_FitScorer):
    """Gaussian approximation around the fit in fitting coordinates::

        log Z ~ log L(x_hat) + log p(x_hat) + 0.5 k log(2 pi) - 0.5 log det(J^T J)

    ``J`` is :func:`autophys.sensitivity.jacobian` (weighted residuals, fitting
    coordinates), so ``J^T J`` is the Gauss-Newton Hessian of ``-log L``. A
    relative ridge (``ridge * trace / k``) keeps a singular Hessian finite.
    The approximation ignores truncation by the box, so a poorly identified
    direction can push it above ``log L(theta_hat)``; it is capped there,
    because a normalised prior cannot make the evidence exceed the maximum
    likelihood. An optimum on a bound is treated as interior (overstates the
    evidence by at most ``log 2`` per bound-hugging direction).
    """

    id = "laplace"

    def __init__(self, *, n_starts: int = 4, max_nfev: int = 200, ridge: float = 1e-9) -> None:
        super().__init__(n_starts=n_starts, max_nfev=max_nfev)
        self.ridge = ridge

    def _log_evidence(self, spec, sim, observations, fitted, seed):
        params = fitted.result.params
        k = len(sim.param_names)
        p = prior(spec, sim)
        log_p = float(p.log_density(sim.to_x(params))[0])
        J = jacobian(sim, params, observations)
        H = J.T @ J
        scale = max(float(np.trace(H)) / max(k, 1), 1e-300)
        sign, logdet = np.linalg.slogdet(H + self.ridge * scale * np.eye(k))
        if sign <= 0:
            return fitted.log_likelihood
        z = fitted.log_likelihood + log_p + 0.5 * k * LOG_2PI - 0.5 * logdet
        return min(z, fitted.log_likelihood)


class SmcScorer(_FitScorer):
    """Bounded, seeded SMC (annealed importance sampling with resample-move) over the prior box.

    Targets ``pi_b(x) ~ p(x) L(x) ** b`` for ``0 = b_0 < b_1 < ... < b_S = 1``:

    1. Draw ``particles`` points exactly from the prior (fitting coordinates).
    2. Choose the next temperature by bisection so the effective sample size of
       the incremental weights ``L ** (b' - b)`` is ``ess * particles``; add
       ``log mean(L ** (b' - b))`` to ``log Z``; resample (systematic).
    3. Move every particle with ``moves`` random-walk Metropolis sweeps targeting
       ``pi_b'`` with covariance ``2.38**2 / k`` times the particle covariance.

    The estimate of ``Z`` is unbiased for any invariant move kernel; poor mixing
    costs variance, not validity (one sweep per stage under-estimated ``log Z``
    by about 2 nats on the thermal test case; two matched Laplace to 0.3).
    **Budget:** at most ``particles * (steps + 1) * 2`` likelihood evaluations
    after the fit, so with the default two sweeps about ``steps`` tempering
    stages. Each evaluation is one simulation per observation, counted by the
    simulator. When the next stage's sweeps would cross the budget, the final
    stage jumps straight to ``b = 1`` (higher variance, still bounded).
    Proposals outside the box are rejected without simulating. A simulator
    failure is a zero likelihood. Deterministic per ``seed``.
    """

    id = "smc"

    def __init__(self, particles: int = 256, steps: int = 8, *, moves: int = 2, ess: float = 0.5,
                 n_starts: int = 4, max_nfev: int = 200) -> None:
        super().__init__(n_starts=n_starts, max_nfev=max_nfev)
        if particles < 2 or steps < 0 or moves < 1 or not 0 < ess < 1:
            raise ValueError("SmcScorer needs particles >= 2, steps >= 0, moves >= 1 and 0 < ess < 1")
        self.particles = particles
        self.steps = steps
        self.moves = moves
        self.ess = ess

    @property
    def max_evaluations(self) -> int:
        return self.particles * (self.steps + 1) * 2

    def _log_evidence(self, spec, sim, observations, fitted, seed):
        return self.estimate(spec, sim, observations, seed=seed)[0]

    def estimate(self, spec: ModelSpec, sim: Simulator, observations: Sequence[Observation], *,
                 seed: int = 0) -> tuple[float, int, int]:
        """``(log Z, likelihood evaluations, tempering stages)`` without fitting."""
        rng = np.random.default_rng(seed)
        pr = prior(spec, sim)
        n = self.particles
        k = len(sim.param_names)
        const = log_norm(observations)
        used = 0

        def loglik(x: np.ndarray) -> float:
            try:
                r = residuals(sim, sim.from_x(x), observations, FIT_OPTIONS)
            except SimulationError:
                return -np.inf
            return float(-0.5 * np.dot(r, r) + const)

        x = pr.sample(rng, n)
        lp = pr.log_density(x)
        ll = np.array([loglik(xi) for xi in x])
        used += n
        beta, log_z, stages = 0.0, 0.0, 0
        width = pr.hi - pr.lo
        while beta < 1.0:
            sweep_fits = used + self.moves * n <= self.max_evaluations
            nxt = self._next_beta(ll, beta) if sweep_fits else 1.0
            delta = nxt - beta
            if not np.any(np.isfinite(ll)):
                return -np.inf, used, stages
            inc = np.where(np.isfinite(ll), delta * ll, -np.inf)
            m = float(np.max(inc))
            w = np.exp(inc - m)
            log_z += m + math.log(float(np.mean(w)))
            beta = nxt
            stages += 1
            idx = _systematic(rng, w / w.sum())
            x, lp, ll = x[idx], lp[idx], ll[idx]
            if beta >= 1.0:
                break
            # random-walk Metropolis sweeps targeting p(x) L(x)^beta, scaled from the particle cloud
            cov = np.atleast_2d(np.cov(x, rowvar=False)) * (2.38**2 / k)
            cov += np.diag((1e-6 * width) ** 2)
            chol = np.linalg.cholesky(cov)
            for _ in range(self.moves):
                prop = x + rng.standard_normal((n, k)) @ chol.T
                lp_prop = pr.log_density(prop)
                u = np.log(rng.random(n))
                for i in range(n):
                    if not np.isfinite(lp_prop[i]):
                        continue
                    ll_i = loglik(prop[i])
                    used += 1
                    cur = lp[i] + (beta * ll[i] if np.isfinite(ll[i]) else -np.inf)
                    new = lp_prop[i] + (beta * ll_i if np.isfinite(ll_i) else -np.inf)
                    if np.isfinite(new) and (not np.isfinite(cur) or u[i] < new - cur):
                        x[i], lp[i], ll[i] = prop[i], lp_prop[i], ll_i
        return float(log_z), used, stages

    def _next_beta(self, ll: np.ndarray, beta: float) -> float:
        target = self.ess * len(ll)
        finite = np.isfinite(ll)

        def ess(b: float) -> float:
            inc = np.where(finite, (b - beta) * ll, -np.inf)
            w = np.exp(inc - np.max(inc))
            return float(w.sum() ** 2 / np.dot(w, w))

        if ess(1.0) >= target:
            return 1.0
        lo, hi = beta, 1.0
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if ess(mid) >= target:
                lo = mid
            else:
                hi = mid
        return max(lo, beta + 1e-12)


def _systematic(rng: np.random.Generator, w: np.ndarray) -> np.ndarray:
    n = len(w)
    positions = (rng.random() + np.arange(n)) / n
    c = np.cumsum(w)
    c[-1] = 1.0
    return np.searchsorted(c, positions)

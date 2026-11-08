"""Adequacy checkers: is a model consistent with the data at all? (review R5, design rule 2)

Belief is relative: the best of several wrong structures still gets most of
the mass. Adequacy is absolute: it asks whether the residuals at the fitted
parameters look like the declared measurement noise. A node that fails is
``inadequate`` whatever its sibling ranking, which makes "every model is
wrong" a detectable state.

Both checkers use the same discrepancy, the weighted residual sum of squares
``chi2 = sum(((y - f(theta_hat)) / sigma) ** 2)`` over every finite sample,
and the declared sigma is taken as known (no rescaling: that is the point).
"""

from __future__ import annotations

from typing import Mapping, Sequence

import numpy as np
from scipy.stats import chi2 as chi2_dist

from ..data import Observation
from ..fit import residuals
from ..simulator import FIT_OPTIONS, Simulator, aligned_prediction, describe_observation
from .evidence import observation_ids
from .types import Adequacy, DiscoveryError, ModelSpec


def _chi2(sim: Simulator, params: Mapping[str, float], observations: Sequence[Observation]) -> tuple[float, int]:
    if not observations:
        raise DiscoveryError("an adequacy check needs at least one observation")
    r = residuals(sim, params, observations)
    return float(np.dot(r, r)), int(r.size)


class Chi2Adequacy:
    """Classical goodness of fit: ``p = P(chi2_{n - k} >= chi2)`` and ``passed = p >= alpha``.

    ``n - k`` degrees of freedom is exact for a linear model with known sigma and
    the usual approximation otherwise. With ``n <= k`` the check has no
    information and refuses (``DiscoveryError``) instead of passing.
    """

    id = "chi2"

    def __init__(self, alpha: float = 0.05) -> None:
        if not 0 < alpha < 1:
            raise ValueError("alpha must be in (0, 1)")
        self.alpha = alpha

    def check(self, spec: ModelSpec, sim: Simulator, params: Mapping[str, float], observations: Sequence[Observation],
              *, seed: int = 0, node_id: str = "") -> Adequacy:
        stat, n = _chi2(sim, params, observations)
        dof = n - len(sim.param_names)
        if dof <= 0:
            raise DiscoveryError(f"{spec.name}: {n} samples cannot check {len(sim.param_names)} parameters")
        p = float(chi2_dist.sf(stat, dof))
        return Adequacy(node_id, p >= self.alpha, stat, p, self.id, observation_ids(observations))


class PosteriorPredictiveAdequacy:
    """Plug-in posterior predictive check with the chi2 discrepancy.

    ``replicates`` datasets are drawn from the fitted model at ``params`` with
    the declared sigma on the observed sample mask (seeded), and
    ``p = (1 + #{chi2_rep >= chi2_obs}) / (1 + replicates)`` (the +1 keeps the
    Monte Carlo p-value valid and never exactly 0). It is a *plug-in* check:
    replicates are not refitted, so the replicate discrepancy is chi2 with
    ``n`` (not ``n - k``) degrees of freedom and the check is conservative
    (it passes slightly more often than ``Chi2Adequacy``), as posterior
    predictive p-values are known to be. It costs one simulation per
    observation, not one per replicate.
    """

    id = "posterior-predictive"

    def __init__(self, replicates: int = 200, alpha: float = 0.05) -> None:
        if replicates < 1 or not 0 < alpha < 1:
            raise ValueError("need replicates >= 1 and alpha in (0, 1)")
        self.replicates = replicates
        self.alpha = alpha

    def check(self, spec: ModelSpec, sim: Simulator, params: Mapping[str, float], observations: Sequence[Observation],
              *, seed: int = 0, node_id: str = "") -> Adequacy:
        if not observations:
            raise DiscoveryError("an adequacy check needs at least one observation")
        rng = np.random.default_rng(seed)
        stat = 0.0
        rep = np.zeros(self.replicates)
        for i, obs in enumerate(observations):
            obs.validate()
            pred = sim(params, obs.settings, options=FIT_OPTIONS)
            for ch, y in obs.y.items():
                m = np.isfinite(y)
                f = aligned_prediction(pred, obs, ch, describe_observation(obs, i, len(observations)))[m]
                sigma = obs.sigma[ch]
                stat += float(np.sum(((y[m] - f) / sigma) ** 2))
                # a replicate y_rep = f + sigma * z has weighted residual z against f
                z = rng.standard_normal((self.replicates, int(m.sum())))
                rep += np.sum(z * z, axis=1)
        exceed = int(np.sum(rep >= stat))
        p = (1 + exceed) / (1 + self.replicates)
        return Adequacy(node_id, p >= self.alpha, stat, float(p), self.id, observation_ids(observations))

"""Candidate generators and designers: what to run next, valued against the live hypotheses.

Generators turn the project catalogue into :class:`~autophys.discovery.types.Candidate`
values; designers rank them. Four designers share one contract so a study can
swap them by name (design: ``discovery-harness.md``, designer row):

* :class:`FisherDesigner`: today's ranking, :func:`autophys.design.rank_experiments`
  around the incumbent (E-optimal gain in the smallest Fisher eigenvalue).
* :class:`DisagreementDesigner`: belief-weighted expected discrimination between
  live hypotheses; names the pair a candidate separates best (review G9).
* :class:`DecisionDesigner`: expected reduction in decision regret under an
  :class:`~autophys.discovery.types.Objective` (a Monte Carlo preposterior analysis).
* :class:`RandomDesigner`: seeded uniform scores, the control arm.

Belief is consumed here only as a weight (design rule 5): a designer reads
``Belief.mass`` and never a ``Claim``; :func:`belief_weights` refuses bare floats
so a confidence of the wrong kind cannot slip in.

Measurement candidates (``Candidate.measurement``) are valued like catalogue
ones before any human sees them (design rule 7, review G9): each hypothesis
spec is extended with the proposed observable and recompiled through the
grammar, the observable's literal noise (or the declared channel noise) sets
sigma, and ``detail["cost_hours"]`` carries the cost. Authorisation, not the
designer, makes the human approval mandatory (``policy.py``).

Designers see only ``grammar.compile(spec) -> Simulator``; any object with that
method works, so this module does not depend on the grammar implementation.
"""

from __future__ import annotations

import dataclasses
import inspect
import itertools
from typing import Any, Mapping, Sequence

import numpy as np

from ..data import Observation
from ..design import rank_experiments
from ..sensitivity import jacobian
from ..simulator import BoundsError, SimulationError, Simulator
from .objective import NoObjective
from .types import Belief, Candidate, DiscoveryError, GraphSnapshot, ModelSpec, Node, Ranked

# --------------------------------------------------------------------------
# Candidate generators


def _base_settings(name: str, entry: Mapping[str, Any], experiments: Mapping[str, dict] | None) -> dict:
    if "settings" in entry and entry["settings"] is not None:
        return dict(entry["settings"])
    if experiments is not None and name in experiments:
        return dict(experiments[name])
    raise DiscoveryError(f"catalogue entry {name!r} has no settings and no simulator experiment of that name")


def _exhausted(name: str, limits: Mapping[str, int | None]) -> bool:
    remaining = limits.get(name)
    return remaining is not None and remaining <= 0


class CatalogueCandidates:
    """One candidate per catalogue entry with runs left.

    ``catalogue[name]`` is the project's catalogue entry (``max_runs``,
    ``cost_hours``, ``edit``, optionally ``settings``); settings come from the
    entry or, failing that, from ``experiments[name]`` (pass the simulator's
    catalogue). ``limits[name]`` is the number of runs *remaining* (``None`` or
    absent = unlimited; 0 = exhausted, skipped).
    """

    id = "catalogue"

    def __init__(self, experiments: Mapping[str, dict] | None = None) -> None:
        self.experiments = experiments

    def candidates(self, snapshot: GraphSnapshot, catalogue: Mapping[str, dict],
                   limits: Mapping[str, int | None]) -> list[Candidate]:
        out = []
        for name in sorted(catalogue):
            if _exhausted(name, limits):
                continue
            entry = catalogue[name] or {}
            out.append(Candidate(name, _base_settings(name, entry, self.experiments),
                                 float(entry.get("cost_hours", 0.0) or 0.0)))
        return out


class EditedCandidates(CatalogueCandidates):
    """The catalogue candidates plus edited variants along each entry's ``edit`` axes.

    For an entry with ``edit = {setting: [lo, hi]}`` (the shape
    ``Project._check_edit`` validates and ``design.outlook`` grids), each
    editable setting is varied alone over ``points`` evenly spaced values in
    ``[lo, hi]``, the others held at the entry's settings. Values equal to the
    entry's own setting are skipped (that is the base candidate). Names are
    ``f"{name}@{setting}={value:g}"``. Variants share the entry's run limit and cost.
    """

    id = "edited"

    def __init__(self, points: int = 3, experiments: Mapping[str, dict] | None = None) -> None:
        if points < 2:
            raise DiscoveryError("EditedCandidates needs at least 2 points per axis")
        super().__init__(experiments)
        self.points = points

    def candidates(self, snapshot: GraphSnapshot, catalogue: Mapping[str, dict],
                   limits: Mapping[str, int | None]) -> list[Candidate]:
        out = []
        for base in super().candidates(snapshot, catalogue, limits):
            out.append(base)
            edit = (catalogue[base.name] or {}).get("edit") or {}
            for setting in sorted(edit):
                lo, hi = (float(x) for x in edit[setting])
                if not lo < hi:
                    raise DiscoveryError(f"{base.name}: edit limits for {setting!r} must satisfy lo < hi")
                current = base.settings.get(setting)
                for value in np.linspace(lo, hi, self.points):
                    value = float(value)
                    if current is not None and np.isclose(value, float(current), rtol=1e-12, atol=0.0):
                        continue
                    out.append(Candidate(f"{base.name}@{setting}={value:g}", {**base.settings, setting: value},
                                         base.cost_hours))
        return out


# --------------------------------------------------------------------------
# Shared helpers


def belief_weights(nodes: Sequence[Node], beliefs: Mapping[str, Belief]) -> np.ndarray:
    """Normalised ``Belief.mass`` over ``nodes``; uniform when no node has positive mass.

    Raises ``TypeError`` on a bare float: steering consumes ``Belief`` values only (rule 5).
    """
    mass = []
    for n in nodes:
        b = beliefs.get(n.id)
        if b is None:
            mass.append(0.0)
            continue
        if not isinstance(b, Belief):
            raise TypeError(f"beliefs[{n.id!r}] must be a Belief, got {type(b).__name__} (design rule 5)")
        mass.append(max(float(b.mass), 0.0))
    w = np.asarray(mass, dtype=float)
    if not len(w):
        return w
    total = w.sum()
    return w / total if total > 0 else np.full(len(w), 1.0 / len(w))


def scored_live(snapshot: GraphSnapshot) -> list[Node]:
    """Live nodes with evidence (fitted parameters), in id order for determinism."""
    return sorted((n for n in snapshot.live() if n.evidence is not None), key=lambda n: n.id)


def incumbent(snapshot: GraphSnapshot, beliefs: Mapping[str, Belief]) -> Node:
    """The adopted live node, else the highest-belief live node with evidence (ties by id)."""
    live = scored_live(snapshot)
    adopted = [n for n in live if n.status == "adopted"]
    if adopted:
        return adopted[0]
    if not live:
        raise DiscoveryError("no live hypothesis with evidence to design around")
    w = belief_weights(live, beliefs)
    return live[int(np.argmax(w))]  # argmax returns the first maximum: id order breaks ties


def _literal_noise(text: str) -> float | None:
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if np.isfinite(v) and v > 0 else None


def compile_for(grammar: Any, spec: ModelSpec, candidate: Candidate,
                noise: Mapping[str, float]) -> tuple[Simulator, dict[str, float]]:
    """The simulator to value ``candidate`` with, and the noise map to use.

    A measurement candidate extends ``spec`` with its observable before compiling,
    and its literal sigma (``ObservableDecl.noise`` as a number) joins the noise map.
    """
    noise = dict(noise)
    if candidate.measurement is None:
        return grammar.compile(spec), noise
    obs = candidate.measurement.observable
    if obs.channel not in {o.channel for o in spec.observables}:
        spec = dataclasses.replace(spec, observables=tuple(spec.observables) + (obs,))
    sigma = _literal_noise(obs.noise)
    if sigma is not None:
        noise[obs.channel] = sigma
    return grammar.compile(spec), noise


class _Compiled:
    """Per-rank cache of ``compile_for``: one compile per (hypothesis, measurement) pair."""

    def __init__(self, grammar: Any, noise: Mapping[str, float]) -> None:
        self.grammar, self.noise, self._cache = grammar, noise, {}

    def __call__(self, node: Node, candidate: Candidate) -> tuple[Simulator, dict[str, float]]:
        key = (node.id, None if candidate.measurement is None else repr(candidate.measurement))
        if key not in self._cache:
            self._cache[key] = compile_for(self.grammar, node.proposal.spec, candidate, self.noise)
        return self._cache[key]


def _channels(pred: Mapping[str, Any], noise: Mapping[str, float], where: str) -> list[str]:
    chans = sorted(k for k in pred if k != "t")
    missing = [c for c in chans if c not in noise]
    if missing:
        raise DiscoveryError(f"{where}: no declared sigma for channel(s) {missing}")
    return chans


def _standardised(pred: Mapping[str, Any], noise: Mapping[str, float], chans: Sequence[str]) -> np.ndarray:
    return np.concatenate([np.asarray(pred[c], dtype=float) / float(noise[c]) for c in chans])


def _sort(ranked: list[Ranked]) -> list[Ranked]:
    return sorted(ranked, key=lambda r: (-r.score, r.candidate.name))


# --------------------------------------------------------------------------
# Designers


class FisherDesigner:
    """:func:`autophys.design.rank_experiments` around the incumbent.

    ``score = min_eig_gain`` (E-optimal); ``detail`` carries ``min_eig``,
    ``d_opt`` and ``cost_hours``. ``observations`` is the information already
    in hand (``F0``); the ``Designer.rank`` contract does not carry data, so the
    runner constructs the designer with its training observations. Candidates
    that are not simulator catalogue entries (edited or measurement candidates)
    are ranked by the same function on a copy of the simulator whose catalogue
    holds just that candidate.
    """

    id = "fisher"

    def __init__(self, observations: Sequence[Observation] = (), criterion: str = "min_eig") -> None:
        self.observations = list(observations)
        self.criterion = criterion

    def rank(self, candidates: Sequence[Candidate], snapshot: GraphSnapshot, beliefs: Mapping[str, Belief],
             grammar: Any, noise: Mapping[str, float], *, seed: int = 0) -> list[Ranked]:
        node = incumbent(snapshot, beliefs)
        params = dict(node.evidence.params)
        base = grammar.compile(node.proposal.spec)
        J0 = jacobian(base, params, self.observations) if self.observations else np.zeros((0, len(base.params)))
        out = []
        for cand in candidates:
            sim, nmap = compile_for(grammar, node.proposal.spec, cand, noise)
            one = dataclasses.replace(sim, experiments={cand.name: dict(cand.settings)}, calls=0)
            (r,) = rank_experiments(one, params, self.observations, nmap, candidates=[cand.name],
                                    criterion=self.criterion, J0=J0)
            score = r.min_eig_gain if self.criterion == "min_eig" else r.d_opt
            out.append(Ranked(cand, float(score), {"min_eig": r.min_eig, "d_opt": r.d_opt,
                                                   "min_eig_gain": r.min_eig_gain, "cost_hours": cand.cost_hours}))
        return _sort(out)


class DisagreementDesigner:
    """Belief-weighted expected discrimination between live hypotheses.

    For each candidate, every live hypothesis with evidence is simulated at its
    fitted parameters; the separation of a pair is the mean over channels and
    samples of ``((y_i - y_j) / sigma)^2`` and the score is
    ``sum_{i<j} b_i b_j sep_ij`` with ``b`` the normalised beliefs.
    ``discriminates`` is the pair with the largest weighted separation and
    ``detail["sep:<i>|<j>"]`` each pair's unweighted separation. A hypothesis
    that cannot simulate a candidate (bounds or solver failure) is left out of
    that candidate and counted in ``detail["failed"]``. With fewer than two
    scored live hypotheses the Fisher ranking is returned with
    ``detail["fallback"] = 1.0``.
    """

    id = "disagreement"

    def __init__(self, observations: Sequence[Observation] = ()) -> None:
        self.observations = list(observations)

    def rank(self, candidates: Sequence[Candidate], snapshot: GraphSnapshot, beliefs: Mapping[str, Belief],
             grammar: Any, noise: Mapping[str, float], *, seed: int = 0) -> list[Ranked]:
        nodes = scored_live(snapshot)
        if len(nodes) < 2:
            ranked = FisherDesigner(self.observations).rank(candidates, snapshot, beliefs, grammar, noise, seed=seed)
            return [dataclasses.replace(r, detail={**r.detail, "fallback": 1.0}) for r in ranked]
        weights = dict(zip((n.id for n in nodes), belief_weights(nodes, beliefs)))
        compiled = _Compiled(grammar, noise)
        out = []
        for cand in candidates:
            preds: dict[str, np.ndarray] = {}
            failed = 0
            chans: list[str] | None = None
            for n in nodes:
                sim, nmap = compiled(n, cand)
                try:
                    pred = sim(dict(n.evidence.params), dict(cand.settings))
                except (SimulationError, BoundsError):
                    failed += 1
                    continue
                cs = _channels(pred, nmap, cand.name)
                chans = cs if chans is None else [c for c in chans if c in cs]
                preds[n.id] = (pred, nmap)
            detail: dict[str, float] = {"cost_hours": cand.cost_hours, "failed": float(failed)}
            score, best, best_w = 0.0, None, -1.0
            ids = sorted(preds)
            for a, b in itertools.combinations(ids, 2):
                ya = _standardised(preds[a][0], preds[a][1], chans or [])
                yb = _standardised(preds[b][0], preds[b][1], chans or [])
                if ya.shape != yb.shape or not ya.size:
                    raise DiscoveryError(f"{cand.name}: hypotheses {a} and {b} predict on different grids")
                sep = float(np.mean((ya - yb) ** 2))
                weighted = weights[a] * weights[b] * sep
                detail[f"sep:{a}|{b}"] = sep
                score += weighted
                if weighted > best_w:
                    best, best_w = (a, b), weighted
            out.append(Ranked(cand, score, detail, best))
        return _sort(out)


class DecisionDesigner:
    """Expected reduction in decision regret: a Monte Carlo preposterior analysis.

    1. **Draws.** For each scored live hypothesis ``h`` (belief ``b_h``), ``m``
       parameter draws from a Gaussian in fitting coordinates (log for positive
       parameters) around ``evidence.params``, covariance
       ``(J^T J + P)^-1``: ``J`` the weighted Jacobian of ``observations`` (the
       Laplace approximation) and ``P`` the precision of a Gaussian prior with
       one-sigma = a quarter of each parameter's fitting-coordinate range, so the
       covariance is proper without data. Each draw has prior weight ``b_h / m``.
    2. **Actions.** A grid of ``grid`` points per decision axis (at most 2 axes).
       ``U[d, a]`` is ``objective.utility`` of draw ``d`` at action ``a``.
    3. **Current regret.** ``a0 = argmax_a sum_d w_d U[d, a]``;
       ``R0 = sum_d w_d (max_a U[d, a] - U[d, a0])``: the expected loss of acting now.
    4. **Expected posterior regret per candidate.** Each draw ``t`` generates one
       noisy dataset at the candidate's settings; every draw ``d`` is reweighted
       by its likelihood of that dataset (importance-weighted posterior), the
       action re-chosen and the regret recomputed under the posterior;
       ``R1 = sum_t w_t R(t)``.
    5. ``score = R0 - R1`` (``detail``: ``regret_now``, ``regret_after``, ``draws``).

    Simulation count, bounded and documented: ``D = m * H`` draws (``H`` scored
    live hypotheses, at most ``max_hypotheses``), ``D * A`` utility evaluations
    (``A = grid^axes`` actions; one simulation each when the objective reads
    ``pred``), ``D`` simulations per candidate, plus ``2 p`` per hypothesis for the
    Jacobian when observations are given. Deterministic for a given ``seed``.
    With :class:`NoObjective` it returns the Disagreement ranking with
    ``detail["fallback"] = 2.0``.
    """

    id = "decision"

    def __init__(self, objective: Any, observations: Sequence[Observation] = (), *, m: int = 8, grid: int = 9,
                 max_hypotheses: int = 8, prior_fraction: float = 0.25) -> None:
        if m < 1 or grid < 1:
            raise DiscoveryError("DecisionDesigner needs m >= 1 and grid >= 1")
        self.objective = objective
        self.observations = list(observations)
        self.m, self.grid, self.max_hypotheses, self.prior_fraction = m, grid, max_hypotheses, prior_fraction
        try:
            self._takes_decision = "decision" in inspect.signature(objective.utility).parameters
        except (TypeError, ValueError):
            self._takes_decision = False

    # -- pieces ------------------------------------------------------------
    def _actions(self) -> list[dict[str, float]]:
        space = dict(self.objective.decision_space)
        if len(space) > 2:
            raise DiscoveryError(f"DecisionDesigner grids at most 2 decision axes, got {len(space)}")
        names = sorted(space)
        axes = [np.linspace(float(space[n][0]), float(space[n][1]), self.grid) for n in names]
        return [dict(zip(names, (float(v) for v in combo))) for combo in itertools.product(*axes)]

    def _draws(self, node: Node, sim: Simulator, rng: np.random.Generator) -> list[dict[str, float]]:
        params = dict(node.evidence.params)
        x0 = sim.to_x(params)
        lo, hi = sim.x_bounds()
        prior_sd = np.maximum(self.prior_fraction * (hi - lo), 1e-12)
        precision = np.diag(1.0 / prior_sd ** 2)
        if self.observations:
            J = jacobian(sim, params, self.observations)
            precision = precision + J.T @ J
        cov = np.linalg.inv(precision)
        cov = 0.5 * (cov + cov.T)
        L = np.linalg.cholesky(cov + 1e-15 * np.eye(len(x0)))
        return [sim.from_x(x0 + L @ rng.standard_normal(len(x0))) for _ in range(self.m)]

    def _utility(self, params: Mapping[str, float], spec: ModelSpec, sim: Simulator,
                 action: Mapping[str, float]) -> float:
        if self._takes_decision:
            return float(self.objective.utility(params, spec, sim, decision=action))
        # an Objective written against the bare ``types`` contract: utility cannot depend on the action
        return float(self.objective.utility(params, spec, sim))

    @staticmethod
    def _regret(w: np.ndarray, U: np.ndarray, best: np.ndarray) -> float:
        a = int(np.argmax(w @ U))
        return float(w @ (best - U[:, a]))

    def rank(self, candidates: Sequence[Candidate], snapshot: GraphSnapshot, beliefs: Mapping[str, Belief],
             grammar: Any, noise: Mapping[str, float], *, seed: int = 0) -> list[Ranked]:
        if isinstance(self.objective, NoObjective) or getattr(self.objective, "id", "") == "none":
            ranked = DisagreementDesigner(self.observations).rank(candidates, snapshot, beliefs, grammar, noise,
                                                                  seed=seed)
            return [dataclasses.replace(r, detail={**r.detail, "fallback": 2.0}) for r in ranked]
        nodes = scored_live(snapshot)
        if not nodes:
            raise DiscoveryError("no live hypothesis with evidence to design around")
        w_h = belief_weights(nodes, beliefs)
        keep = sorted(np.argsort(-w_h, kind="stable")[: self.max_hypotheses])
        nodes = [nodes[i] for i in keep]
        w_h = w_h[keep] / w_h[keep].sum()
        rng = np.random.default_rng(seed)
        actions = self._actions()
        draws: list[tuple[Node, dict[str, float]]] = []
        weights: list[float] = []
        sims: dict[str, Simulator] = {}
        for node, wh in zip(nodes, w_h):
            sims[node.id] = grammar.compile(node.proposal.spec)
            for p in self._draws(node, sims[node.id], rng):
                draws.append((node, p))
                weights.append(wh / self.m)
        w0 = np.asarray(weights)
        U = np.array([[self._utility(p, n.proposal.spec, sims[n.id], a) for a in actions] for n, p in draws])
        best = U.max(axis=1)
        r0 = self._regret(w0, U, best)
        compiled = _Compiled(grammar, noise)
        out = []
        for ci, cand in enumerate(candidates):
            raw = []
            chans: list[str] | None = None
            for n, p in draws:
                sim, nmap = compiled(n, cand)
                pred = sim(p, dict(cand.settings))
                cs = _channels(pred, nmap, cand.name)
                chans = cs if chans is None else [c for c in chans if c in cs]
                raw.append((pred, nmap))
            if not chans:
                raise DiscoveryError(f"{cand.name}: the hypotheses share no observed channel")
            F = np.vstack([_standardised(pred, nmap, chans) for pred, nmap in raw])  # D x samples, sigma units
            noise_rng = np.random.default_rng((seed, ci))
            r1 = 0.0
            for t in range(len(draws)):
                y = F[t] + noise_rng.standard_normal(F.shape[1])
                loglik = -0.5 * np.sum((y[None, :] - F) ** 2, axis=1)
                logw = np.log(np.maximum(w0, 1e-300)) + loglik
                post = np.exp(logw - logw.max())
                post /= post.sum()
                r1 += w0[t] * self._regret(post, U, best)
            out.append(Ranked(cand, float(r0 - r1), {"regret_now": r0, "regret_after": float(r1),
                                                      "draws": float(len(draws)), "cost_hours": cand.cost_hours}))
        return _sort(out)


class RandomDesigner:
    """Uniform random scores in ``[0, 1)``: the control arm.

    Deterministic per ``(self.seed, seed)``; a different constructor seed gives a different order.
    """

    id = "random"

    def __init__(self, seed: int = 0) -> None:
        self.seed = seed

    def rank(self, candidates: Sequence[Candidate], snapshot: GraphSnapshot, beliefs: Mapping[str, Belief],
             grammar: Any, noise: Mapping[str, float], *, seed: int = 0) -> list[Ranked]:
        rng = np.random.default_rng((self.seed, seed))
        scores = rng.random(len(candidates))
        return _sort([Ranked(c, float(s), {"cost_hours": c.cost_hours}) for c, s in zip(candidates, scores)])

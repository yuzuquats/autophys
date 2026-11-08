"""Claim rules: alpha wealth, the plug-in prequential e-value, support, and the false-support simulation.

The false-support simulation is the test that matters most (design "Validation
of the build"): under a true parent, spurious refinements that share the
parent's data (G3) must almost never be ``supported``, whatever the branching.
"""

import math
import os

import numpy as np
import pytest

from autophys.discovery.adequacy import Chi2Adequacy
from autophys.discovery.claim import EProcessRule, NullClaim
from autophys.discovery.evidence import BicScorer, gaussian_log_likelihood, observation_id
from autophys.discovery.types import Claim, ClaimRule, DiscoveryError, ModelSpec, Node, Proposal
from autophys.models import thermal_rc
from autophys.synthetic import NoiseModel, observe

TRUTH = {"C": 200.0, "R": 5.0}  # tau = 1000 s
SIGMA = 0.2
ALPHA = 0.05
#: Small step grids (31-61 samples, ~1 ms per simulation) so hundreds of repetitions stay fast.
SEEN = [
    {"kind": "step", "power": 10.0, "duration": 3000.0, "rate": 0.01},
    {"kind": "step", "power": 20.0, "duration": 1500.0, "rate": 0.02, "T0": 30.0},
]
FRESH = [  # two sequential fresh batches of one experiment each
    {"kind": "step", "power": 15.0, "duration": 2000.0, "rate": 0.01},
    {"kind": "step", "power": 5.0, "duration": 3000.0, "rate": 0.01, "T0": 25.0},
]

C_OFF, R_OFF = 1.15 * TRUTH["C"], 1.1 * TRUTH["R"]
SIMS = {
    "parent": thermal_rc,
    # spurious refinements of a true parent: extra sensor offsets with different bounds, and a wrong C plus an offset
    "bias_1": thermal_rc.with_bias("T", -1.0, 1.0),
    "bias_3": thermal_rc.with_bias("T", -3.0, 3.0),
    "bias_skew": thermal_rc.with_bias("T", -0.5, 2.0),
    "wrong_c_bias": thermal_rc.with_fixed(C=C_OFF).with_bias("T", -1.0, 1.0),
    # grandchildren for the adaptive expansion
    "bias_half": thermal_rc.with_bias("T", -0.5, 0.5),
    "bias_5": thermal_rc.with_bias("T", -5.0, 5.0),
    # misspecified-null children for the power test
    "wrong_c": thermal_rc.with_fixed(C=C_OFF),
    "wrong_r": thermal_rc.with_fixed(R=R_OFF),
}


def initial(name):
    sim = SIMS[name]
    return {k: (0.0 if k.startswith("bias_") else TRUTH[k]) for k in sim.params}


class StubGrammar:
    """Only ``compile`` matters to the claim rule: spec name -> bundled simulator variant."""

    name, version = "stub", "0"

    def compile(self, spec, catalogue=None):
        return SIMS[spec.name]


GRAMMAR = StubGrammar()
SCORER = BicScorer(n_starts=0)  # one start at the truth-shaped initial point: fast and at the MLE
ADEQUACY = Chi2Adequacy()


def make_node(node_id, model, parent, siblings, seen, rule, *, register=True):
    spec = ModelSpec(model, (), (), {}, ())
    n = Node(node_id, Proposal(parent, "structure", spec, "", "test"), node_id, sibling_set=tuple(siblings))
    if register:
        n.alpha_share = rule.register(node_id, parent, max(len(siblings), 1))
        n.null_id = parent
    sim = SIMS[model]
    n.evidence = SCORER.score(spec, sim, seen, initial=initial(model), node_id=node_id)
    n.adequacy = ADEQUACY.check(spec, sim, n.evidence.params, seen, node_id=node_id)
    return n


def draw(rng, bias=0.0):
    noise = NoiseModel(sigma={"T": SIGMA}, bias={"T": bias} if bias else {})
    seen = [observe(thermal_rc, TRUTH, e, noise, rng) for e in SEEN]
    fresh = [[observe(thermal_rc, TRUTH, e, noise, rng)] for e in FRESH]
    return seen, fresh


def false_support(reps, seed=0):
    """Repetitions where any spurious refinement is supported (or crosses its threshold ignoring rivals)."""
    supported = crossed = 0
    log_e = []
    for rep in range(reps):
        rng = np.random.default_rng(seed * 100_003 + rep)
        seen, fresh = draw(rng)
        rule = EProcessRule(alpha=ALPHA)
        root = make_node("root", "parent", None, (), seen, rule)
        ids = ("bias_1", "bias_3", "bias_skew", "wrong_c_bias")
        kids = [make_node(i, i, "root", ids, seen, rule) for i in ids]
        live = list(kids)
        hit_s = hit_c = False
        for batch_no, batch in enumerate(fresh):
            for node in live:
                null = root if node.null_id == "root" else next(k for k in kids if k.id == node.null_id)
                node.claims.append(rule.test(node, null, GRAMMAR, batch))
            if batch_no == 0:
                log_e.extend(rule.cumulative_log_e(k) for k in kids)
                # adaptive expansion: refine the child that looked best on the first fresh batch; its
                # children are tested on the second batch only (the first informed the proposal)
                best = max(kids, key=rule.cumulative_log_e)
                gids = (f"{best.id}/half", f"{best.id}/five")
                grand = [make_node(g, m, best.id, gids, seen, rule) for g, m in zip(gids, ("bias_half", "bias_5"))]
                kids = kids + grand
                live = list(kids)
            for group in (kids[:4], kids[4:]):
                hit_s |= any(rule.supported(n, group) for n in group)
                hit_c |= any(rule.cumulative_log_e(n) >= math.log(1 / n.alpha_share) for n in group)
        supported += hit_s
        crossed += hit_c
    return supported / reps, crossed / reps, np.array(log_e)


def power(reps, bias, seed=0):
    """Repetitions where the true refinement is supported within two fresh batches against a biased-null parent."""
    wins = 0
    for rep in range(reps):
        rng = np.random.default_rng(seed * 100_003 + rep)
        seen, fresh = draw(rng, bias=bias)
        rule = EProcessRule(alpha=ALPHA)
        root = make_node("root", "parent", None, (), seen, rule)
        ids = ("bias_1", "wrong_c", "wrong_r", "wrong_c_bias")
        kids = [make_node(i, i, "root", ids, seen, rule) for i in ids]
        for batch in fresh:
            for node in kids:
                node.claims.append(rule.test(node, root, GRAMMAR, batch))
            if rule.supported(kids[0], kids):
                wins += 1
                break
    return wins / reps


def binomial_bound(reps):
    return ALPHA + 3 * math.sqrt(ALPHA * (1 - ALPHA) / reps)


def test_false_support_rate_stays_under_alpha():
    reps = 100
    rate, crossed, log_e = false_support(reps)
    print(f"\nfalse support over {reps} reps: supported {rate:.3f}, threshold crossed {crossed:.3f}, "
          f"mean e {np.mean(np.exp(log_e)):.3f}, max log e {log_e.max():.2f}")
    assert rate <= binomial_bound(reps)
    assert crossed <= binomial_bound(reps)
    # the plug-in e-values behave like e-values under the null: mean about 1, never near the threshold
    assert np.mean(np.exp(log_e)) < 1.5


@pytest.mark.skipif(not os.environ.get("AUTOPHYS_SLOW"), reason="set AUTOPHYS_SLOW=1 for the 300-repetition run")
def test_false_support_rate_stays_under_alpha_300_reps():
    reps = 300
    rate, crossed, log_e = false_support(reps, seed=1)
    print(f"\nfalse support over {reps} reps: supported {rate:.3f}, threshold crossed {crossed:.3f}, "
          f"mean e {np.mean(np.exp(log_e)):.3f}, max log e {log_e.max():.2f}")
    assert rate <= binomial_bound(reps) and crossed <= binomial_bound(reps)


def test_power_a_true_refinement_is_supported_against_a_misspecified_parent():
    reps = 30
    rate = power(reps, bias=0.25)
    print(f"\npower over {reps} reps at a 0.25 K offset (sigma 0.2 K): {rate:.3f}")
    assert rate >= 0.5


# --------------------------------------------------------------------------
# Unit tests: wealth, the e-value, support


def test_rules_satisfy_the_protocol():
    assert isinstance(EProcessRule(), ClaimRule) and isinstance(NullClaim(), ClaimRule)


def test_alpha_wealth_is_split_and_never_overspent():
    rule = EProcessRule(alpha=0.05)
    assert rule.register("root", None, 1) == 0.05
    assert rule.register("root", None, 1) == 0.05  # idempotent
    first = [rule.register(f"a{i}", "root", 4) for i in range(4)]
    assert first == [pytest.approx(0.05 * 0.5 / 4 * 0.5)] * 4
    second = [rule.register(f"b{i}", "root", 2) for i in range(2)]
    assert second == [pytest.approx(0.05 * 0.25 / 2 * 0.5)] * 2
    grand = [rule.register(f"a0/{i}", "a0", 3) for i in range(3)]
    assert grand == [pytest.approx(0.05 * 0.5 / 4 * 0.5 * 0.5 / 3 * 0.5)] * 3
    for i in range(50):  # however many batches follow, the tests' levels sum to less than alpha
        rule.register(f"c{i}", "root", 1)
    assert sum(r.alpha_share for k, r in rule._reg.items() if r.null_id is not None) < 0.05
    with pytest.raises(DiscoveryError, match="before its children"):
        rule.register("x", "nobody", 1)
    rule.register("d0", "a1", 2)
    with pytest.raises(DiscoveryError, match="open batch"):
        rule.register("e0", "a1", 3)
    with pytest.raises(DiscoveryError, match="already registered"):
        rule.register("d0", "a2", 2)


def _family(bias=0.0, seed=3):
    rng = np.random.default_rng(seed)
    seen, fresh = draw(rng, bias=bias)
    rule = EProcessRule(alpha=ALPHA)
    root = make_node("root", "parent", None, (), seen, rule)
    kid = make_node("bias_1", "bias_1", "root", ("bias_1", "wrong_c"), seen, rule)
    other = make_node("wrong_c", "wrong_c", "root", ("bias_1", "wrong_c"), seen, rule)
    return rule, root, kid, other, seen, fresh


def test_the_e_value_is_the_fresh_likelihood_ratio_at_seen_data_params():
    rule, root, kid, _, seen, fresh = _family(bias=0.15)
    claim = rule.test(kid, root, GRAMMAR, fresh[0])
    ll_kid = gaussian_log_likelihood(SIMS["bias_1"], kid.evidence.params, fresh[0])
    ll_root = gaussian_log_likelihood(thermal_rc, root.evidence.params, fresh[0])
    assert math.log(claim.e_value) == pytest.approx(ll_kid - ll_root, rel=1e-9)
    assert claim.node_id == "bias_1" and claim.null_id == "root" and claim.alpha_spent == kid.alpha_share
    assert claim.observation_ids == (observation_id(fresh[0][0]),)
    assert claim.rule_id == "e-process" and claim.rule_version == "1"
    kid.claims.append(claim)
    second = rule.test(kid, root, GRAMMAR, fresh[1])
    kid.claims.append(second)
    assert rule.cumulative_e(kid) == pytest.approx(claim.e_value * second.e_value, rel=1e-9)
    assert rule.pairwise_e(kid, root, GRAMMAR, fresh[1]) == pytest.approx(second.e_value)


def test_claims_refuse_roots_unscored_nodes_and_stale_data():
    rule, root, kid, other, seen, fresh = _family()
    with pytest.raises(DiscoveryError, match="root hypothesis has no null"):
        rule.test(root, None, GRAMMAR, fresh[0])
    with pytest.raises(DiscoveryError, match="pass that node as the null"):
        rule.test(kid, other, GRAMMAR, fresh[0])
    with pytest.raises(DiscoveryError, match="not fresh"):
        rule.test(kid, root, GRAMMAR, seen[:1])
    kid.claims.append(rule.test(kid, root, GRAMMAR, fresh[0]))
    with pytest.raises(DiscoveryError, match="not fresh"):
        rule.test(kid, root, GRAMMAR, fresh[0])  # a batch is spent once per node
    unscored = Node("u", Proposal("root", "structure", ModelSpec("bias_1", (), (), {}, ()), "", "t"), "u",
                    null_id="root", alpha_share=0.01)
    with pytest.raises(DiscoveryError, match="score on seen data first"):
        rule.test(unscored, root, GRAMMAR, fresh[1])
    with pytest.raises(DiscoveryError, match="fresh observations"):
        rule.test(kid, root, GRAMMAR, [])
    # reusing observations across claims is caught even if a caller bypasses test()
    kid.claims.append(kid.claims[0])
    with pytest.raises(DiscoveryError, match="share observations"):
        rule.cumulative_e(kid)


def test_support_needs_the_threshold_adequacy_status_and_no_stronger_rival():
    rule, root, kid, other, _, _ = _family()

    def claim(node, e, obs):
        return Claim(node.id, "root", e, node.alpha_share, (obs,), rule.id, rule.version)

    threshold = 1 / kid.alpha_share
    kid.claims = [claim(kid, threshold * 0.9, "f:1")]
    assert not rule.supported(kid, [kid, other])
    kid.claims.append(claim(kid, 1.2, "f:2"))
    assert rule.supported(kid, [kid, other])
    other.claims = [claim(other, threshold * 2, "f:1")]
    assert not rule.supported(kid, [kid, other])  # a live rival with more evidence blocks support
    other.status = "retired"
    assert rule.supported(kid, [kid, other])
    kid.adequacy = None
    assert not rule.supported(kid, [])  # rule 2: adequacy must have been checked and passed
    assert EProcessRule(alpha=ALPHA, require_adequacy=False).cumulative_e(kid) == pytest.approx(threshold * 1.08)
    kid.adequacy = ADEQUACY.check(ModelSpec("bias_1", (), (), {}, ()), SIMS["bias_1"], kid.evidence.params,
                                  [observe(thermal_rc, TRUTH, SEEN[0], NoiseModel(sigma={"T": SIGMA}),
                                           np.random.default_rng(0))])
    for status in ("underdetermined", "inadequate", "refuted"):
        kid.status = status
        assert not rule.supported(kid, [])
    kid.status = "scored"
    assert rule.supported(kid, [])
    # claims from another rule or version do not count
    kid.claims.append(Claim(kid.id, "root", 1e-9, 0.0, ("f:3",), "other-rule", "1"))
    assert rule.supported(kid, [])
    assert rule.combined_e([kid, other]) == pytest.approx((threshold * 1.08 + threshold * 2) / 2)


def test_null_claim_never_supports():
    rule, root, kid, _, _, fresh = _family(bias=0.5)
    null = NullClaim()
    assert null.register("x", "root", 4) == 0.0
    c = null.test(kid, root, GRAMMAR, fresh[0])
    kid.claims = [c]
    assert c.e_value == 1.0 and c.alpha_spent == 0.0
    assert null.cumulative_e(kid) == 1.0 and not null.supported(kid, [])



def test_duplicate_observations_are_rejected_before_likelihood(monkeypatch):
    rule, root, kid, _, _, fresh = _family(bias=0.15)

    def unexpected_likelihood(*args):
        pytest.fail("computed a likelihood for a batch containing duplicate observations")

    monkeypatch.setattr("autophys.discovery.claim.gaussian_log_likelihood", unexpected_likelihood)
    with pytest.raises(DiscoveryError, match="duplicate observation"):
        rule.test(kid, root, GRAMMAR, fresh[0] * 2)

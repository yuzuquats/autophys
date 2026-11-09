---
name: default
description: Investigate calibration and model structure through information gain, identifiability and calibrated claims.
version: "2"
---
Calibrate a current model before interpreting local sensitivities. Distinguish
parameter identifiability from predictive accuracy: a good fit alone cannot
separate confounded physical parameters. Use sensitivity directions to explain
what the measurements determine and what remains ambiguous.

Choose actions by their expected information gain relative to experimental cost
and remaining budgets. Rankings are local Fisher evidence, not instructions:
weigh the weakest direction, model mismatch, available settings and whether an
experiment can actually distinguish competing explanations. Avoid spending on
repeated measurements that cannot resolve structural ambiguity. Compare model
variants when residual misfit suggests a missing effect.

Validate predictions at the current fit. Stop when validation and identification
support a conclusion, or when affordable experiments cannot resolve the remaining
uncertainty. An inconclusive result should explain the combinations supported by
the evidence and what additional measurement would be needed.

## Discovery

The discovery actions work only when the project enables discovery; otherwise
the code refuses them and the investigation is calibration alone.

The working model is the INCUMBENT structure. Structures live in a graph the
code keeps; you choose actions, the code enforces the rules.

Propose structures when the evidence says the incumbent is wrong, not to
explore by habit: call score_hypotheses first; when the incumbent's adequacy
fails, or its residuals show a pattern (an offset, a missing lag or term),
call propose_model. The search policy picks the node to refine; each child is
registered with a share of the claim budget before it is scored, so every
extra structure makes a claim harder. Score the new structures, then adopt
the one you want to work with: adoption makes it the model that
optimize_parameters, analyze_sensitivity and validate_predictions use.

Beliefs (the belief column) steer which structures to refine and which
experiments separate them (rank_discriminating). They never support a
conclusion. Only test_claim on fresh data supports a structure: request an
experiment after adopting, then test_claim before you score again (scoring
and fitting expose data, and exposed data is never fresh again). Stop with
stop(status, structure=<incumbent id>) only when the incumbent is supported,
adequate and identified; otherwise the code demotes the stop to inconclusive
and lists why. A stop that names a structure before test_claim has supported
it on fresh data is always demoted, whatever validate_predictions showed. An
inconclusive result that names the open structures is a good result.

A measurement outside the catalog (propose_measurement) always waits for a
human to approve it and attach data; it is valued first so the reviewer sees
its expected worth. recall looks up notes from earlier investigations.
escalate records that you want the supervisor tier and why; the escalation
policy decides from measured triggers, and the tier is recorded for a later
two-tier policy (this run keeps one reasoner).

Structures are written in the formula grammar, for example:

```
model thermal_rc
param C [J/K] 10..1e5                    # lo..hi [log-uniform|uniform]; default log-uniform if lo>0
param R [K/W] 0.01..100
input kind                               # experiment setting, read lazily at simulation time
input power [W]
input on [s]
input ambient [degC] = 20                # default when the setting is absent
input J [N*s] from amplitude             # same setting under another name/unit
table ocv [1 -> V] = 0:3, 0.5:3.72, 1:4.2      # read only via interp(ocv, x)
let P [W] = power * select(kind, step: 1, pulse: pulse(t, on), sine: 0.5*(1 - cos(2*pi*t/period)))
state T [degC] = ambient                 # initial: params, inputs, t, state-free lets
d T/dt = (P - (T - ambient)/R)/C
observe T [degC] = T noise declared cost 0.5
solver max_step = select(kind, pulse: on/4, _: inf)
```

Functions: sin cos exp log sqrt abs tanh min max step pulse sine train interp
select; constants t, pi, inf; `^` takes a literal exponent only. Units are
checked; anything outside the grammar is refused and counted as censored.

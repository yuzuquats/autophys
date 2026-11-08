"""Hidden truths outside the formula grammar's refinements, for the discovery bench (``hidden/cases.toml``).

Each is the bundled thermal RC with one mechanism the grammar's one-step refinements of ``thermal_rc``
cannot produce, so grammar closure cannot favour the harness arm (pre-registered protocol, review G10):

* ``thermal_nonlinear``: a temperature-dependent resistance ``R(T) = R * (1 + beta * (T - Ta))``.
* ``quantized_offset``: a sensor offset read through a quantising converter (``round`` is not a grammar function).
* ``transport_delay``: the sensor sees ``T(t - delay)``, a pure delay (the grammar has ODE states, not delays).

A trusted lab module, imported by the backtest reader from this folder (EX-6). Never shown to a policy.
"""

from __future__ import annotations

import numpy as np

from autophys.models._ode import integrate
from autophys.models.thermal import AMBIENT, CATALOG, power
from autophys.simulator import FIT_OPTIONS, SimOptions, simulator, time_grid

#: Converter resolution of ``quantized_offset`` (K): about four noise sigmas, so its error is near the noise.
QUANTUM = 0.2


def _thermal(experiment, options, C, R_of):
    ta = float(experiment.get("ambient", AMBIENT))
    t = time_grid(experiment)
    p = power(experiment)
    max_step = float(experiment["on"]) / 4 if experiment["kind"] == "pulse" else np.inf

    def rhs(tt, y):
        return ((p(tt) - (y[0] - ta) / R_of(y[0] - ta)) / C,)

    return t, integrate(rhs, (float(experiment.get("T0", ta)),), t, options, max_step=max_step)[0]


@simulator(params={"C": ("J/K", 10.0, 1e5), "R": ("K/W", 0.01, 100.0), "beta": ("1/K", -0.1, 0.1)},
           experiments=CATALOG, outputs=("T",), name="thermal_nonlinear")
def thermal_nonlinear(params, experiment, options: SimOptions = FIT_OPTIONS):
    """Thermal RC whose resistance grows linearly with the temperature rise."""
    R, beta = params["R"], params["beta"]
    t, T = _thermal(experiment, options, params["C"], lambda dT: R * max(1e-6, 1.0 + beta * dT))
    return {"t": t, "T": T}


@simulator(params={"C": ("J/K", 10.0, 1e5), "R": ("K/W", 0.01, 100.0), "offset": ("K", -10.0, 10.0)},
           experiments=CATALOG, outputs=("T",), name="quantized_offset")
def quantized_offset(params, experiment, options: SimOptions = FIT_OPTIONS):
    """Thermal RC read by a sensor with an offset and a ``QUANTUM`` K converter."""
    R = params["R"]
    t, T = _thermal(experiment, options, params["C"], lambda dT: R)
    return {"t": t, "T": QUANTUM * np.round((T + params["offset"]) / QUANTUM)}


@simulator(params={"C": ("J/K", 10.0, 1e5), "R": ("K/W", 0.01, 100.0), "delay": ("s", 0.0, 600.0)},
           experiments=CATALOG, outputs=("T",), name="transport_delay")
def transport_delay(params, experiment, options: SimOptions = FIT_OPTIONS):
    """Thermal RC seen through a pure transport delay (the reading before ``delay`` is the initial one)."""
    R = params["R"]
    t, T = _thermal(experiment, options, params["C"], lambda dT: R)
    return {"t": t, "T": np.interp(t - params["delay"], t, T, left=T[0])}

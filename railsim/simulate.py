"""Minimum-time run over an alignment.

Speed limit at each point = min(train max, line speed, curve speed), where the
curve speed comes from the balance of cant and cant deficiency:

    v^2 = R * g * (E + D) / G      (E actual cant, D cant deficiency, G = 1500 mm)

and a limit applies to the whole train: the train may only speed up once its
rear has cleared a restriction. The profile is the minimum of a forward pass
(tractive effort, Davis resistance, grade and curve resistance) and a backward
pass at the train's service braking rate.
"""
import hashlib
import math
import threading
from collections import OrderedDict
from dataclasses import dataclass

import numpy as np

G = 9.80665
GAUGE_MM = 1500.0  # rail-centre distance for standard gauge


@dataclass
class Result:
    train: object
    v: np.ndarray            # m/s
    t: np.ndarray            # s (cumulative, includes dwell)
    vlim: np.ndarray         # m/s, effective limit used
    vcurve: np.ndarray       # m/s, curve speed from radius alone
    total_time_s: float
    run_time_s: float
    dwell_s: float
    energy_kwh: float
    stalled_at: list
    time_lost_curves_s: float = 0.0
    passes_run: int = 0       # leg passes actually computed (the rest came from the cache)
    passes_total: int = 0


def curve_speed(al, train):
    return np.sqrt(al.radius * G * (al.cant_mm + train.max_cant_deficiency_mm) / GAUGE_MM)


def train_length_min(vlim, ds, length_m):
    """Limit seen by the head of the train = min over the train's length behind it."""
    k = int(round(length_m / ds))
    out = vlim.copy()
    for j in range(1, k + 1):
        out[j:] = np.minimum(out[j:], vlim[:-j])
    return out


def curve_resistance_n(radius, mass_kg):
    # Röckl's formula, N per kN of train weight
    if not math.isfinite(radius) or radius > 30000:
        return 0.0
    w = 650.0 / (radius - 55.0) if radius >= 300 else 500.0 / max(radius - 30.0, 10.0)
    return w / 1000.0 * mass_kg * G


# Per-leg pass cache. The forward pass over a leg depends only on that leg's data and the speed it is
# entered at; the braking pass only on the leg's data and the speed it must be left at. So after a
# waypoint moves, only the changed legs are re-run, plus following legs while the entry speed into
# them differs from last time (and preceding legs while the exit speed differs, for braking).
_PASS_CACHE = OrderedDict()
_PASS_CACHE_MAX = 20000
_PASS_LOCK = threading.Lock()


def _digest(*arrays):
    h = hashlib.blake2b(digest_size=16)
    for a in arrays:
        h.update(np.ascontiguousarray(np.round(np.asarray(a, float), 6)).tobytes())
    return h.hexdigest()


def _cached(key, fn):
    with _PASS_LOCK:
        hit = _PASS_CACHE.get(key)
        if hit is not None:
            _PASS_CACHE.move_to_end(key)
            return hit, False
    val = fn()
    with _PASS_LOCK:
        _PASS_CACHE[key] = val
        while len(_PASS_CACHE) > _PASS_CACHE_MAX:
            _PASS_CACHE.popitem(last=False)
    return val, True


def _forward(v0, vlim, grade, curve_res, ds, train):
    """Accelerate as hard as traction allows from v0. Returns (v, local stall indices)."""
    m, me = train.mass_kg, train.effective_mass_kg
    n = len(vlim)
    vf = np.zeros(n)
    vf[0] = v0
    stalled = []
    for i in range(n - 1):
        v = vf[i]
        f = train.tractive_effort_n(v) - train.resistance_n(v) - m * G * grade[i] - curve_res[i]
        v2 = v * v + 2 * f / me * ds[i]
        if v2 <= 0 and vlim[i + 1] > 0:
            if not stalled or i - stalled[-1] > 100:
                stalled.append(i)
            v2 = 1.0  # crawl at 1 m/s so the run can continue; reported as a stall
        vf[i + 1] = min(math.sqrt(max(v2, 0.0)), vlim[i + 1])
    return vf, stalled


def _backward(v1, vlim, ds, b):
    """Braking curves into every restriction, ending at v1."""
    n = len(vlim)
    vb = np.zeros(n)
    vb[-1] = v1
    for i in range(n - 2, -1, -1):
        vb[i] = min(vlim[i], math.sqrt(vb[i + 1] ** 2 + 2 * b * ds[i]))
    return vb


def run(al, train, use_design_speed=False, ignore_curves=False):
    n = len(al.s)
    ds = np.linalg.norm(np.diff(al.xyz, axis=0), axis=1)
    vmax = (train.max_design_kmh if use_design_speed else train.max_operating_kmh) / 3.6
    vcurve = curve_speed(al, train)
    vlim = np.minimum(vmax, al.line_speed_kmh / 3.6)
    if not ignore_curves:
        vlim = np.minimum(vlim, vcurve)
    vlim = train_length_min(vlim, float(np.mean(ds)), train.length_m)
    stop_idx = {i for i, _, _ in al.stops}
    for i in stop_idx:
        vlim[i] = 0.0
    vlim[0] = vlim[-1] = 0.0

    m, me = train.mass_kg, train.effective_mass_kg
    grade = al.grade
    radius = al.radius if not ignore_curves else np.full(n, np.inf)
    curve_res = np.array([curve_resistance_n(r, m) for r in radius])

    legs = list(al.legs) if getattr(al, "legs", None) else [0, n - 1]
    if legs[0] != 0:
        legs.insert(0, 0)
    if legs[-1] != n - 1:
        legs.append(n - 1)
    tkey = hashlib.blake2b(repr(train).encode(), digest_size=16).hexdigest()
    digests = [_digest(vlim[a:b + 1], grade[a:b + 1], curve_res[a:b + 1], ds[a:b])
               for a, b in zip(legs[:-1], legs[1:])]
    recomputed = 0

    # forward pass, leg by leg in order (entry speed = exit speed of the previous leg)
    vf = np.zeros(n)
    stalled = []
    for (a, b), dg in zip(zip(legs[:-1], legs[1:]), digests):
        v0 = vf[a]
        (seg, st), new = _cached((tkey, "f", dg, round(float(v0), 6)), lambda: _forward(
            v0, vlim[a:b + 1], grade[a:b + 1], curve_res[a:b + 1], ds[a:b], train))
        recomputed += new
        vf[a:b + 1] = seg
        stalled += [a + i for i in st if not stalled or a + i - stalled[-1] > 100]

    # braking pass, leg by leg in reverse (exit speed = entry speed of the next leg)
    vb = np.zeros(n)
    bdec = train.service_decel_ms2
    for (a, b), dg in reversed(list(zip(zip(legs[:-1], legs[1:]), digests))):
        v1 = vb[b]
        seg, new = _cached((tkey, "b", bdec, dg, round(float(v1), 6)),
                           lambda: _backward(v1, vlim[a:b + 1], ds[a:b], bdec))
        recomputed += new
        vb[a:b + 1] = seg

    v = np.minimum(vf, vb)
    vavg = (v[:-1] + v[1:]) / 2
    dt = ds / np.maximum(vavg, 0.05)
    t = np.concatenate([[0.0], np.cumsum(dt)])
    dwell = 0.0
    for i, d, _ in al.stops:
        t[i + 1:] += d
        dwell += d

    # traction energy (no regeneration credited)
    acc = (v[1:] ** 2 - v[:-1] ** 2) / (2 * ds)
    need = (me * acc + np.array([train.resistance_n(x) for x in vavg])
            + m * G * grade[:-1] + curve_res[:-1])
    avail = np.array([train.tractive_effort_n(x) for x in vavg])
    energy_kwh = float(np.sum(np.clip(need, 0, avail) * ds) / 3.6e6)

    res = Result(train, v, t, vlim, vcurve, float(t[-1]), float(t[-1] - dwell), dwell,
                 energy_kwh, stalled)
    res.passes_run, res.passes_total = recomputed, 2 * len(digests)
    return res


def simulate(al, train, use_design_speed=False):
    res = run(al, train, use_design_speed)
    ideal = run(al, train, use_design_speed, ignore_curves=True)
    res.time_lost_curves_s = res.total_time_s - ideal.total_time_s
    res.passes_run += ideal.passes_run
    res.passes_total += ideal.passes_total
    return res

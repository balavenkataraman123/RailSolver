"""Loco-hauled consists: a list of catalog vehicles (trains/vehicles/*.xml) turned into a Train.

Running resistance is summed per vehicle with the Davis (1926) formula, in US units:

    R [lbf] = 1.3 W + 29 n + b W V + C A V^2      (W short tons, n axles, V mph, A frontal area ft^2)

with b = 0.03, C = 0.0024 for the leading vehicle and 0.00034 for every trailing one (passenger cars).
Power at the rail = sum over locomotives of (engine power - its share of HEP) x efficiency.
"""
import xml.etree.ElementTree as ET
from pathlib import Path

from .train import Train

VEHICLE_DIR = Path(__file__).parent.parent / "trains" / "vehicles"

LBF = 4.4482216e-3     # kN
MPH = 1.609344         # km/h
SHORT_TON = 0.90718474  # t
FT2 = 10.7639

DAVIS_B = 0.03
DAVIS_C_LEAD = 0.0024
DAVIS_C_TRAIL = 0.00034
ROT_LOCO, ROT_COACH = 1.10, 1.04


def _fl(el, k, d=0.0):
    return float(el.get(k)) if el is not None and el.get(k) not in (None, "") else d


def load_catalog():
    out = {}
    for f in sorted(VEHICLE_DIR.glob("*.xml")):
        for v in ET.parse(f).getroot().iterfind("vehicle"):
            g = v.find
            tr, pax = g("traction"), g("passengers")
            d = {
                "id": v.get("id"), "kind": v.get("kind"), "name": v.get("name"),
                "traction": v.get("traction", ""), "level": v.get("level", ""),
                "notes": " ".join((g("notes").text or "").split()) if g("notes") is not None else "",
                "length_m": _fl(g("dimensions"), "length_m"), "axles": int(_fl(g("dimensions"), "axles", 4)),
                "frontal_area_m2": _fl(g("dimensions"), "frontal_area_m2", 10.0),
                "tare_t": _fl(g("mass"), "tare_t"), "max_kmh": _fl(g("speed"), "max_kmh"),
                "max_cant_deficiency_mm": _fl(g("curving"), "max_cant_deficiency_mm", 76),
                "appearance": dict(g("appearance").attrib) if g("appearance") is not None else {},
                "file": f.name,
            }
            if tr is not None:
                rated = _fl(tr, "rated_power_kw")
                d["diesel"] = "diesel" in d["traction"]
                d["sfc_g_per_kwh"] = _fl(tr, "sfc_g_per_kwh", 215.0)
                d.update(rated_power_kw=rated, hep_mode_power_kw=_fl(tr, "hep_mode_power_kw", rated),
                         efficiency=_fl(tr, "efficiency", 0.82),
                         max_tractive_effort_kn=_fl(tr, "max_tractive_effort_kn"),
                         hep_from_prime_mover=tr.get("hep_from_prime_mover", "false") == "true",
                         hep_capacity_kw=_fl(tr, "hep_capacity_kw"))
            if pax is not None:
                d.update(seats=int(_fl(pax, "seats")), hep_kw=_fl(pax, "hep_kw"))
            out[d["id"]] = d
    return out


def derive(consist, catalog, settings):
    """consist = {id, name, vehicles: [{ref, reversed}], service_decel_ms2?, load_factor?, passenger_mass_kg?}
    -> (train dict, breakdown dict). Raises ValueError for an unusable consist."""
    refs = consist.get("vehicles") or []
    vs = []
    for i, r in enumerate(refs):
        v = catalog.get(r.get("ref"))
        if v is None:
            raise ValueError(f"vehicle {r.get('ref')!r} (position {i + 1}) is not in the catalog")
        vs.append((v, bool(r.get("reversed"))))
    locos = [v for v, _ in vs if v["kind"] == "locomotive"]
    if not locos:
        raise ValueError("a consist needs at least one locomotive")
    lf = float(consist.get("load_factor") or settings.get("load_factor") or 1.0)
    pm = float(consist.get("passenger_mass_kg") or settings.get("passenger_mass_kg") or 80)

    seats = sum(v.get("seats", 0) for v, _ in vs)
    payload = seats * lf * pm / 1000
    tare = sum(v["tare_t"] for v, _ in vs)
    hep = sum(v.get("hep_kw", 0) for v, _ in vs)
    hep_locos = [v for v in locos if v["hep_from_prime_mover"]]
    hep_share = hep / len(hep_locos) if hep_locos else 0.0

    rows, power, te, A, B, C = [], 0.0, 0.0, 0.0, 0.0, 0.0
    rot_mass = 0.0
    for i, (v, rev) in enumerate(vs):
        w = v["tare_t"] / SHORT_TON
        if v.get("seats"):
            w += v["seats"] * lf * pm / 1000 / SHORT_TON
        a_lbf = 1.3 * w + 29 * v["axles"]
        b_lbf = DAVIS_B * w
        c_lbf = (DAVIS_C_LEAD if i == 0 else DAVIS_C_TRAIL) * v["frontal_area_m2"] * FT2
        A += a_lbf * LBF
        B += b_lbf * LBF / MPH
        C += c_lbf * LBF / MPH ** 2
        p = 0.0
        if v["kind"] == "locomotive":
            if v["hep_from_prime_mover"] and hep:
                p = max(v["hep_mode_power_kw"] - hep_share, 0.0) * v["efficiency"]
            else:
                p = v["rated_power_kw"] * v["efficiency"]
            power += p
            te += v["max_tractive_effort_kn"]
        mt = v["tare_t"] + (v.get("seats", 0) * lf * pm / 1000)
        rot_mass += mt * (ROT_LOCO if v["kind"] == "locomotive" else ROT_COACH)
        rows.append({"ref": v["id"], "name": v["name"], "kind": v["kind"], "reversed": rev,
                     "length_m": v["length_m"], "tare_t": v["tare_t"], "seats": v.get("seats", 0),
                     "rail_power_kw": round(p), "max_kmh": v["max_kmh"],
                     "davis_kn_at_100mph": round((a_lbf + b_lbf * 100 + c_lbf * 100 ** 2) * LBF, 2),
                     "lead": i == 0})
    mass = tare + payload
    vmax = min(v["max_kmh"] for v, _ in vs)
    cdef = min(v["max_cant_deficiency_mm"] for v, _ in vs)
    # steepest grade the consist can start on and still accelerate at 0.05 m/s^2 (informational)
    rest30 = A + B * 30 + C * 900
    ruling = max(0.0, (te - rest30) / (mass * 9.80665) - 0.05 / 9.80665) * 100

    warnings = []
    if hep and not hep_locos and not any(v["hep_capacity_kw"] for v in locos):
        warnings.append("no locomotive supplies head-end power")
    cap = sum(v["hep_capacity_kw"] for v in locos)
    if cap and hep > cap:
        warnings.append(f"coaches need {hep:.0f} kW of head-end power; the locomotives supply {cap:.0f} kW")
    slowest = min(vs, key=lambda x: x[0]["max_kmh"])[0]
    if vs[0][0]["kind"] != "locomotive":
        warnings.append("leading vehicle is a coach: treated as a cab car (push-pull) for drag")

    # fuel: a consist is diesel if any locomotive is (mixed consists are rare; the electric share is then
    # counted as diesel too). Efficiency and fuel consumption are power-weighted over the diesel locomotives.
    diesels = [v for v in locos if v.get("diesel")]
    if diesels:
        wsum = sum(v["rated_power_kw"] for v in diesels) or 1.0
        t_eff = sum(v["efficiency"] * v["rated_power_kw"] for v in diesels) / wsum
        sfc = sum(v["sfc_g_per_kwh"] * v["rated_power_kw"] for v in diesels) / wsum
        if len(diesels) < len(locos):
            warnings.append("mixed electric and diesel locomotives: energy is reported as diesel fuel for the whole train")
    else:
        t_eff, sfc = 0.82, 215.0

    cid = consist.get("id") or "consist"
    train = Train(
        id=cid, name=consist.get("name") or cid, length_m=round(sum(v["length_m"] for v, _ in vs), 2),
        tare_t=round(tare, 2), payload_t=round(payload, 2), rotational_factor=round(rot_mass / mass, 4),
        max_operating_kmh=vmax, max_design_kmh=vmax, power_kw=round(power, 1),
        max_tractive_effort_kn=te, service_decel_ms2=float(consist.get("service_decel_ms2") or
                                                           settings.get("consist_decel_ms2") or 0.5),
        davis_a_kn=round(A, 4), davis_b_kn_per_kmh=round(B, 6), davis_c_kn_per_kmh2=round(C, 8),
        max_cant_deficiency_mm=cdef, tilting=False, max_grade_percent=round(min(ruling, 4.0), 2),
        source=f"Consist built from the vehicle catalog: {', '.join(r['name'] for r in rows)}. "
               f"Davis resistance summed per vehicle; see railsim/consist.py.",
        cars=len(vs), seats=seats, power_source="diesel" if diesels else "electric",
        transmission_efficiency=round(t_eff, 3), sfc_g_per_kwh=round(sfc, 1), hep_kw=hep if diesels else 0.0,
        appearance={"vehicles": [dict(v["appearance"], reversed=rev, kind=v["kind"]) for v, rev in vs]},
    )
    breakdown = {"rows": rows, "hep_load_kw": hep, "hep_capacity_kw": cap, "warnings": warnings,
                 "limited_by": slowest["name"], "power_to_weight_kw_t": round(power / mass, 2),
                 "ruling_grade_percent": round(ruling, 2), "load_factor": lf, "passenger_mass_kg": pm}
    return train, breakdown

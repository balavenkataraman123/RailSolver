"""Text summary, CSV profile, GeoJSON alignment and plots."""
import csv
import json
import math

import numpy as np


def fmt_time(sec):
    sec = int(round(sec))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def restrictions(al, res, merge_m=300.0, top=10):
    """Curves whose speed limit is below what the train/line would otherwise allow."""
    tr = res.train
    cap = np.minimum(tr.max_operating_kmh / 3.6, al.line_speed_kmh / 3.6)
    mask = res.vcurve < cap * 0.995
    runs, i, n = [], 0, len(mask)
    while i < n:
        if mask[i]:
            j = i
            while j + 1 < n and mask[j + 1]:
                j += 1
            if runs and al.s[i] - al.s[runs[-1][1]] < merge_m:
                runs[-1][1] = j
            else:
                runs.append([i, j])
            i = j + 1
        else:
            i += 1
    out = []
    for a, b in runs:
        k = a + int(np.argmin(res.vcurve[a:b + 1]))
        out.append(dict(km=al.s[a] / 1000, length_m=al.s[b] - al.s[a], min_radius_m=al.radius[k],
                        limit_kmh=res.vcurve[k] * 3.6, lat=al.lat[k], lon=al.lon[k]))
    return len(out), sorted(out, key=lambda r: r["limit_kmh"])[:top]


def summary(al, res, name):
    tr = res.train
    km = al.s[-1] / 1000
    steep = np.abs(al.grade) > tr.max_grade_percent / 100
    n_restr, worst = restrictions(al, res)
    lines = [
        f"== {tr.name} on {name} ==",
        f"  distance           {km:9.1f} km ({km / 1.609344:.1f} mi)",
        f"  trip time          {fmt_time(res.total_time_s):>9}  (running {fmt_time(res.run_time_s)}, "
        f"dwell {fmt_time(res.dwell_s)}, {len(al.stops)} intermediate stops)",
        f"  average speed      {km / (res.run_time_s / 3600):9.1f} km/h running "
        f"({km / (res.run_time_s / 3600) / 1.609344:.0f} mph)",
        f"  top speed reached  {res.v.max() * 3.6:9.1f} km/h (train limit {tr.max_operating_kmh:.0f})",
        f"  time at >= 95% of max speed: {100 * np.mean(res.v >= 0.95 * res.v.max()):.0f}% of distance",
        f"  time lost to curves {fmt_time(res.time_lost_curves_s):>8}  ({n_restr} curve restrictions)",
        f"  sharpest curve     {np.min(al.radius):9.0f} m radius",
        f"  steepest grade     {100 * np.max(np.abs(al.grade)):9.2f} %  "
        f"({np.diff(al.s)[steep[:-1]].sum() / 1000:.1f} km steeper than the train's {tr.max_grade_percent:.1f}% rating)",
        f"  traction energy    {res.energy_kwh:9.0f} kWh ({res.energy_kwh / km:.1f} kWh/km, no regen credit)",
    ]
    if tr.is_diesel:
        fuel = float(tr.diesel_litres(res.energy_kwh, res.total_time_s))
        lines.append(f"  diesel fuel        {fuel:9.0f} L   ({fuel / km:.2f} L/km; traction at "
                     f"{tr.transmission_efficiency:.0%} engine-to-wheel, {tr.hep_kw:.0f} kW head-end power, "
                     f"{tr.sfc_g_per_kwh:.0f} g/kWh)")
    if res.stalled_at:
        locs = ", ".join(f"km {al.s[i] / 1000:.1f}" for i in res.stalled_at[:5])
        lines.append(f"  WARNING: train cannot climb the grade at {locs} (modelled as 1 m/s crawl)")
    if worst:
        lines.append("  most restrictive curves:")
        lines.append("      km   length   radius   limit      lat         lon")
        for r in worst:
            lines.append(f"  {r['km']:7.1f} {r['length_m']:6.0f} m {r['min_radius_m']:6.0f} m "
                         f"{r['limit_kmh']:5.0f} km/h  {r['lat']:.5f}  {r['lon']:.5f}")
    for i, d, nm in al.stops:
        lines.append(f"  stop {nm or '(unnamed)':<20} km {al.s[i] / 1000:7.1f}  "
                     f"arrive {fmt_time(res.t[i])}  dwell {d:.0f} s")
    return "\n".join(lines)


def write_csv(path, al, res, every=5):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["km", "lat", "lon", "elev_m", "grade_pct", "radius_m", "curve_limit_kmh",
                    "limit_kmh", "speed_kmh", "time_s"])
        for i in list(range(0, len(al.s), every)) + [len(al.s) - 1]:
            r = al.radius[i]
            w.writerow([f"{al.s[i] / 1000:.3f}", f"{al.lat[i]:.6f}", f"{al.lon[i]:.6f}", f"{al.z[i]:.1f}",
                        f"{100 * al.grade[i]:.2f}", "" if not math.isfinite(r) else f"{r:.0f}",
                        f"{min(res.vcurve[i] * 3.6, 9999):.0f}", f"{res.vlim[i] * 3.6:.0f}",
                        f"{res.v[i] * 3.6:.1f}", f"{res.t[i]:.1f}"])


def write_geojson(path, al, results, every=5):
    """Alignment split into 1 km pieces carrying each train's speed, plus restriction points."""
    feats = []
    step = max(1, int(round(1000 / np.mean(np.diff(al.s)))))
    for a in range(0, len(al.s) - 1, step):
        b = min(a + step, len(al.s) - 1)
        idx = list(range(a, b, every)) + [b]
        props = {"km": round(al.s[a] / 1000, 1), "radius_min_m": float(np.min(al.radius[a:b + 1])),
                 "elev_m": round(float(al.z[a]), 1), "grade_pct": round(100 * float(al.grade[a]), 2)}
        for r in results:
            props[f"speed_kmh_{r.train.id}"] = round(float(np.mean(r.v[a:b + 1])) * 3.6, 1)
        feats.append({"type": "Feature", "properties": props, "geometry": {
            "type": "LineString", "coordinates": [[round(al.lon[i], 6), round(al.lat[i], 6)] for i in idx]}})
    for r in results[:1]:
        for x in restrictions(al, r, top=1000)[1]:
            feats.append({"type": "Feature", "properties": {"type": "curve_restriction", **{
                k: round(v, 1) for k, v in x.items() if k not in ("lat", "lon")}},
                "geometry": {"type": "Point", "coordinates": [x["lon"], x["lat"]]}})
    with open(path, "w") as f:
        json.dump({"type": "FeatureCollection", "features": feats}, f)


def plot(path, al, results, name):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    km = al.s / 1000
    fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(14, 9), sharex=True,
                                        gridspec_kw={"height_ratios": [3, 1, 1]})
    for r in results:
        line, = ax1.plot(km, r.v * 3.6, lw=1.4,
                         label=f"{r.train.name}: {fmt_time(r.total_time_s)}")
        ax1.plot(km, r.vlim * 3.6, lw=0.6, ls="--", color=line.get_color(), alpha=0.6)
    for i, _, nm in al.stops:
        ax1.axvline(km[i], color="grey", lw=0.6)
        ax1.text(km[i], 5, f" {nm}", fontsize=8, rotation=90, va="bottom", color="grey")
    ax1.set_ylabel("speed (km/h)\n(dashed = limit)")
    ax1.set_ylim(bottom=0)
    ax1.legend(loc="lower center")
    ax1.set_title(name)
    ax1.grid(alpha=0.3)
    ax2.plot(km, al.z, color="saddlebrown", lw=1)
    ax2.set_ylabel("elevation (m)")
    ax2.grid(alpha=0.3)
    ax3.semilogy(km, np.where(np.isfinite(al.radius), al.radius, np.nan), color="slategray", lw=0.6)
    ax3.set_ylim(100, 50000)
    ax3.set_ylabel("curve radius (m)")
    ax3.set_xlabel("distance (km)")
    ax3.grid(alpha=0.3, which="both")
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    plt.close(fig)

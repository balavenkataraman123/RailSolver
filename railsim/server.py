"""Local web interface: python -m railsim.server [--port 8765]

Pages (railsim/web/)
  /                           corridor: place and build the line
  /trains.html                trains and simulation: pick trains, adjust them, detailed results
  /consist.html               consist maker: locomotives + coaches from trains/vehicles/*.xml
  /custom.html                custom train editor

Endpoints
  GET  /api/trains            built-in trains (trains/*.xml), full parameters
  GET  /api/general           general.xml: settings, parameter overrides, consists, custom trains
  POST /api/general           merge an update into general.xml
  GET  /api/vehicles          vehicle catalog for the consist maker
  POST /api/consist/derive    consist -> train parameters (+ per-vehicle breakdown)
  POST /api/train/xml         train parameters -> trains/*.xml text
  GET  /api/snap?lat&lon      nearest existing rail line (OpenRailwayMap/OSM data) with its name and top speed
  POST /api/run               build (and optionally simulate) a route; returns a job id
  POST /api/simulate          simulate trains (parameter dicts) on a route; reuses the built corridor
  GET  /api/job/<id>          job status, progress log and result
"""
import argparse
import hashlib
import json
import math
import pickle
import re
import threading
import time
import traceback
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

from . import consist as consist_mod
from . import general, geo, report
from .alignment import Config, Route, Segment, Stop, build_alignment
from .net import CACHE_DIR, Cancelled, check_cancel, set_cancel_check
from . import regions
from .railgraph import parse_maxspeed
from .simulate import G, GAUGE_MM, curve_resistance_n, simulate
from .sources import overpass
from .train import load_train, train_from_dict, train_to_xml

WEB_DIR = Path(__file__).parent / "web"
TRAIN_DIR = Path(__file__).parent.parent / "trains"
JOBS: dict[str, dict] = {}


ALIGN_DIR = CACHE_DIR / "alignments"
_ALIGN_MEM = {}          # corridor key -> (Alignment, route name)
_ALIGN_LOCK = threading.Lock()
# request settings that change the built corridor (the rest only affect simulation)
ALIGN_SETTINGS = ("cant_mm", "vertical", "design_radius_m", "design_speed_kmh", "design_cant_deficiency_mm",
                  "max_grade", "smooth_m", "rail_buffer_km", "rail_types", "max_turn_deg", "remove_loops",
                  "loop_tolerance_m")


def list_trains():
    out = []
    for f in sorted(TRAIN_DIR.glob("*.xml")):
        try:
            t = load_train(f)
            d = t.to_dict()
            d.update(file=f.name, key=f"builtin:{t.id}", kind="builtin", category=t.category or "hsr", max_kmh=t.max_operating_kmh,
                     design_kmh=t.max_design_kmh)
            out.append(d)
        except Exception as e:  # show broken files rather than hiding them
            out.append({"file": f.name, "id": f.stem, "key": f"builtin:{f.stem}", "kind": "builtin", "category": "hsr",
                        "name": f"{f.name} (error: {e})", "error": True})
    return out


def snap_to_rail(lat, lon, radius_m=1500, types="rail"):
    """Nearest point on an existing railway near (lat, lon), with the line's tags."""
    type_list = tuple(t.strip() for t in types.split(",") if t.strip())
    candidates = regions.ways_near(lat, lon, radius_m, type_list)  # local cache first
    source = "cache"
    if candidates is None:
        source = "overpass"
        q = (f'[out:json][timeout:25];way(around:{int(radius_m)},{lat:.5f},{lon:.5f})'
             f'["railway"~"^({"|".join(type_list)})$"];out geom;')
        candidates = overpass(q, retries=1, timeout=30).get("elements", [])
    p = geo.to_xyz(lat, lon)
    best = None
    for way in candidates:
        g = way.get("geometry")
        if not g or len(g) < 2:
            continue
        xyz = geo.to_xyz([n["lat"] for n in g], [n["lon"] for n in g])
        a, b = xyz[:-1], xyz[1:]
        ab = b - a
        t = np.clip(np.einsum("ij,ij->i", p - a, ab) / np.maximum(np.einsum("ij,ij->i", ab, ab), 1e-9), 0, 1)
        proj = a + ab * t[:, None]
        d = np.linalg.norm(proj - p, axis=1)
        k = int(np.argmin(d))
        if best is None or d[k] < best[0]:
            best = (float(d[k]), proj[k], way.get("tags", {}))
    if best is None or best[0] > radius_m:
        return {"found": False, "source": source}
    d, pt, tags = best
    plat, plon = geo.to_latlon(pt)
    vmax = parse_maxspeed(tags)
    return {"found": True, "lat": float(plat), "lon": float(plon), "dist_m": round(d),
            "name": tags.get("name") or tags.get("ref") or "", "operator": tags.get("operator", ""),
            "usage": tags.get("usage", ""), "railway": tags.get("railway", ""),
            "maxspeed_kmh": None if math.isnan(vmax) else round(vmax),
            "maxspeed_raw": tags.get("maxspeed", ""), "electrified": tags.get("electrified", ""),
            "source": source}


def _num(x):
    return None if x in (None, "") else float(x)


def route_from_json(req):
    """UI route (points + one leg per gap) -> Route. Consecutive legs with identical settings merge,
    so a new line through several waypoints gets proper curves at each interior corner."""
    pts, legs = req["points"], req["legs"]
    if len(pts) < 2 or len(legs) != len(pts) - 1:
        raise ValueError("need at least two points, and one leg between each pair")
    segs, prev_key = [], None
    for i, leg in enumerate(legs):
        key = json.dumps(leg, sort_keys=True)
        b = (float(pts[i + 1]["lat"]), float(pts[i + 1]["lon"]))
        if key == prev_key and not pts[i].get("stop"):
            segs[-1].points.append(b)
        else:
            a = (float(pts[i]["lat"]), float(pts[i]["lon"]))
            segs.append(Segment(leg["mode"], [a, b], _num(leg.get("cant_mm")), _num(leg.get("line_speed_kmh")),
                                _num(leg.get("design_radius_m")), None, bool(leg.get("existing_speeds", True)),
                                _num(leg.get("unknown_speed_kmh"))))
        prev_key = key
    stops = [Stop(float(p["lat"]), float(p["lon"]), float(p.get("dwell_s") or 120), p.get("name", ""))
             for p in pts[1:-1] if p.get("stop")]
    return Route(req.get("name") or "route", segs, stops)


def run_region_job(job, req):
    def log(msg):
        job["log"].append(msg)

    limit = _num(req.get("time_limit_s"))
    deadline = time.time() + limit if limit else None
    set_cancel_check(lambda: "cancelled by user" if job["cancel"].is_set() else
                     (f"stopped: exceeded the {limit:.0f} s time limit" if deadline and time.time() > deadline else None))
    try:
        types = tuple(t.strip() for t in str(req.get("types") or "rail").split(",") if t.strip())
        if req.get("bbox"):
            meta = regions.download_bbox(str(req.get("name") or ""), req["bbox"], types, log=log)
        else:
            meta = regions.download(req["name"], types, log=log)
        job["result"] = {"region": meta}
        job["result"]["region"].pop("covered_tiles", None)
        job["status"] = "done"
    except Cancelled as e:
        job["status"], job["error"] = "cancelled", str(e)
        log(f"Stopped: {e} (tiles already fetched are cached; downloading again resumes quickly)")
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e) if isinstance(e, (RuntimeError, ValueError)) else f"{type(e).__name__}: {e}"
        log(f"ERROR: {job['error']}")
        traceback.print_exc()


def config_from_settings(st, trains):
    """UI settings dict -> Config (the same defaults the web page uses)."""
    use_design = bool(st.get("use_design_speed"))
    cant = float(st.get("cant_mm") or 160)
    if _num(st.get("design_speed_kmh")):   # the web UI: corridor geometry does not depend on the trains
        vtop = float(st["design_speed_kmh"]) / 3.6
        dmin = _num(st.get("design_cant_deficiency_mm")) or 90.0
    elif trains:
        vtop = max((t.max_design_kmh if use_design else t.max_operating_kmh) for t in trains) / 3.6
        dmin = min(t.max_cant_deficiency_mm for t in trains)
    else:
        vtop, dmin = 350 / 3.6, 90.0
    design_radius = vtop ** 2 * GAUGE_MM / (G * (cant + dmin))
    return Config(cant_mm=cant, design_radius_m=_num(st.get("design_radius_m")) or design_radius,
                  vertical=st.get("vertical", "dem"), smooth_m=float(st.get("smooth_m") or 150),
                  max_grade_percent=_num(st.get("max_grade")) or (
                      min(t.max_grade_percent for t in trains) if trains else 3.0),
                  rail_buffer_m=float(st.get("rail_buffer_km") or 10) * 1000,
                  rail_types=tuple(str(st.get("rail_types") or "rail").split(",")),
                  max_turn_deg=float(st.get("max_turn_deg") or 35),
                  remove_loops=st.get("remove_loops", True) is not False,
                  loop_tolerance_m=float(st.get("loop_tolerance_m") or 100))


def sample_index(al):
    n = len(al.s)
    k = max(1, n // 6000)
    return np.unique(np.concatenate([np.arange(0, n, k), [n - 1], [i for i, _, _ in al.stops]])).astype(int)


def _arr(a, idx, nd=1):
    return [None if not math.isfinite(x) else round(float(x), nd) for x in np.asarray(a, float)[idx]]


def corridor_json(al, idx):
    return {
        "km": _arr(al.s / 1000, idx, 3), "lat": _arr(al.lat, idx, 6), "lon": _arr(al.lon, idx, 6),
        "z": _arr(al.z, idx), "grade": _arr(al.grade * 100, idx, 2), "radius": _arr(np.minimum(al.radius, 1e6), idx, 0),
        "posted": _arr(al.posted_speed, idx, 0), "cant": _arr(al.cant_mm, idx, 0),
        "segments": [{"mode": m, "i0": int(np.searchsorted(idx, a)), "i1": int(np.searchsorted(idx, b))}
                     for m, a, b in al.segments],
        "stops": [{"i": int(np.searchsorted(idx, i)), "name": nm, "dwell_s": d} for i, d, nm in al.stops],
        "runs": [],
    }


def run_json(al, res, route_name, idx):
    t = res.train
    _, worst = report.restrictions(al, res, top=200)
    return {
        "id": t.id, "name": t.name, "summary": report.summary(al, res, route_name),
        "total_time_s": res.total_time_s, "run_time_s": res.run_time_s,
        "time_lost_curves_s": res.time_lost_curves_s, "energy_kwh": res.energy_kwh,
        "max_kmh": float(res.v.max() * 3.6),
        "avg_kmh": al.s[-1] / 1000 / (res.run_time_s / 3600),
        "v": _arr(res.v * 3.6, idx), "vlim": _arr(res.vlim * 3.6, idx), "vcurve": _arr(np.minimum(res.vcurve * 3.6, 999), idx),
        "t": _arr(res.t, idx, 0), "stalled_km": [round(al.s[i] / 1000, 2) for i in res.stalled_at],
        "restrictions": [{k2: (round(v, 5) if k2 in ("lat", "lon") else round(v, 1)) for k2, v in r.items()}
                         for r in worst],
    }


def run_detail(al, res, idx):
    """Extra per-run data for the trains page: power, energy, regimes, station times, performance curves."""
    tr = res.train
    v, s = res.v, al.s
    ds = np.maximum(np.diff(s), 1e-6)
    vavg = (v[:-1] + v[1:]) / 2
    acc = (v[1:] ** 2 - v[:-1] ** 2) / (2 * ds)
    m, me = tr.mass_kg, tr.effective_mass_kg
    curve_res = np.array([curve_resistance_n(r, m) for r in al.radius[:-1]])
    res_n = np.array([tr.resistance_n(x) for x in vavg])
    force = me * acc + res_n + m * G * al.grade[:-1] + curve_res      # wheel force needed (N), <0 = braking
    avail = np.array([tr.tractive_effort_n(x) for x in vavg])
    trac = np.clip(force, 0, avail)
    power_kw = np.append(np.where(force > 0, trac, force) * vavg / 1000, 0.0)
    energy = np.concatenate([[0.0], np.cumsum(trac * ds) / 3.6e6])
    dt = ds / np.maximum(vavg, 0.05)

    # driving regimes by time (dwell excluded)
    vmax = float(v.max()) or 1.0
    braking = (acc < -0.02) & (force < 0)
    accel = (acc > 0.02) & ~braking
    cruise = ~braking & ~accel & (vavg > 0.2)
    regimes = {"accelerating": float(dt[accel].sum()), "cruising": float(dt[cruise].sum()),
               "braking": float(dt[braking].sum()),
               "near_top_speed": float(dt[vavg >= 0.95 * vmax].sum())}

    stations = [{"name": "Origin", "km": 0.0, "arrive_s": None, "depart_s": 0.0, "dwell_s": 0}]
    for i, d, nm in al.stops:
        stations.append({"name": nm or f"Stop at km {s[i] / 1000:.1f}", "km": round(s[i] / 1000, 3),
                         "arrive_s": round(float(res.t[i]), 1), "depart_s": round(float(res.t[i]) + d, 1),
                         "dwell_s": d})
    stations.append({"name": "Destination", "km": round(s[-1] / 1000, 3), "arrive_s": round(res.total_time_s, 1),
                     "depart_s": None, "dwell_s": 0})

    top = max(tr.max_design_kmh, tr.max_operating_kmh) + 20
    vk = np.arange(0, top + 1, 2.0)
    g_up = float(np.nanmax(al.grade)) if len(al.grade) else 0.0
    perf = {"v_kmh": vk.tolist(),
            "te_kn": [round(tr.tractive_effort_n(x / 3.6) / 1000, 2) for x in vk],
            "res_kn": [round(tr.resistance_n(x / 3.6) / 1000, 2) for x in vk],
            "res_grade_kn": [round((tr.resistance_n(x / 3.6) + m * G * g_up) / 1000, 2) for x in vk],
            "steepest_grade_percent": round(g_up * 100, 2)}
    km = s[-1] / 1000
    out = {"a": _arr(np.append(acc, 0.0), idx, 3), "power_kw": _arr(power_kw, idx, 0),
           "energy_kwh_cum": _arr(energy, idx, 1), "regimes": regimes, "stations": stations, "perf": perf,
           "kwh_per_km": res.energy_kwh / km, "seats": tr.seats,
           "kwh_per_seat_100km": (res.energy_kwh / km * 100 / tr.seats) if tr.seats else None,
           "peak_power_kw": float(np.max(power_kw)), "mass_t": m / 1000, "power_source": tr.power_source}
    if tr.is_diesel:   # litres: traction work through the transmission, plus head-end power for the whole trip
        fuel = tr.diesel_litres(energy, res.t)
        total = float(fuel[-1])
        out.update(fuel_l_cum=_arr(fuel, idx, 1), fuel_l=total,
                   fuel_hep_l=float(tr.diesel_litres(0.0, res.total_time_s)), fuel_l_per_km=total / km,
                   fuel_l_per_seat_100km=(total / km * 100 / tr.seats) if tr.seats else None)
    return out


def build_result(route, cfg, trains, use_design=False, log=print, al=None):
    """Build the alignment, simulate each train and return the JSON the web page draws
    (also what Export XML / railsim.embed store inside a route file)."""
    if al is None:
        log(f"Building alignment ({len(route.segments)} segments; new-line radius {cfg.design_radius_m:.0f} m)")
        al = build_alignment(route, cfg, log=log)
    log(f"Alignment: {al.s[-1] / 1000:.1f} km")
    idx = sample_index(al)
    result = corridor_json(al, idx)
    for t in trains:
        log(f"Simulating {t.name}")
        res = simulate(al, t, use_design)
        log(f"  re-simulated {res.passes_run} of {res.passes_total} leg passes "
            f"({len(al.legs) - 1} legs; the rest unchanged, reused)")
        result["runs"].append(run_json(al, res, route.name, idx))
    return result


def corridor_key(req):
    st = req.get("settings") or {}
    key = {"points": [[round(float(p["lat"]), 7), round(float(p["lon"]), 7), p.get("name") or "",
                       bool(p.get("stop")), float(p.get("dwell_s") or 120)] for p in req.get("points", [])],
           "legs": req.get("legs", []),
           "settings": {k: (None if st.get(k) in (None, "") else str(st.get(k))) for k in ALIGN_SETTINGS}}
    return hashlib.blake2b(json.dumps(key, sort_keys=True).encode(), digest_size=12).hexdigest()


def get_alignment(req, log, force=False):
    """Built corridor for a route request: from memory, the disk cache, or built now."""
    key = corridor_key(req)
    route = route_from_json(req)
    path = ALIGN_DIR / f"{key}.pkl"
    if not force:
        with _ALIGN_LOCK:
            al = _ALIGN_MEM.get(key)
        if al is None and path.exists():
            try:
                al = pickle.loads(path.read_bytes())
                log("Corridor loaded from the cache of built corridors")
            except Exception:
                al = None
        if al is not None:
            with _ALIGN_LOCK:
                _ALIGN_MEM[key] = al
            return al, route, key
    cfg = config_from_settings(req.get("settings") or {}, [])
    log(f"Building alignment ({len(route.segments)} segments; new-line radius {cfg.design_radius_m:.0f} m)")
    al = build_alignment(route, cfg, log=log)
    with _ALIGN_LOCK:
        _ALIGN_MEM[key] = al
        while len(_ALIGN_MEM) > 12:
            _ALIGN_MEM.pop(next(iter(_ALIGN_MEM)))
    try:
        ALIGN_DIR.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pickle.dumps(al))
        for old in sorted(ALIGN_DIR.glob("*.pkl"), key=lambda f: f.stat().st_mtime)[:-40]:
            old.unlink()
    except OSError as e:
        log(f"(could not cache the built corridor on disk: {e})")
    return al, route, key


def run_job(job, req):
    st = req.get("settings", {})
    limit = _num(st.get("time_limit_s"))
    deadline = time.time() + limit if limit else None

    def stop_reason():
        if job["cancel"].is_set():
            return "cancelled by user"
        if deadline and time.time() > deadline:
            return f"stopped: build took longer than the {limit:.0f} s time limit"
        return None

    set_cancel_check(stop_reason)

    def log(msg):
        check_cancel()
        job["log"].append(msg)

    try:
        if job.get("kind") == "simulate":
            result = simulate_request(req, log)
        else:
            trains = [load_train(TRAIN_DIR / Path(f).name) for f in req.get("trains", [])]
            if req.get("simulate", False) and not trains:
                raise ValueError("select at least one train")
            al, route, key = get_alignment(req, log, force=bool(req.get("rebuild")))
            cfg = config_from_settings(st, trains)
            result = build_result(route, cfg, trains, bool(st.get("use_design_speed")), log, al=al)
            result["corridor_key"] = key
        job["result"] = result
        job["status"] = "done"
        log("Done.")
    except Cancelled as e:
        job["status"] = "cancelled"
        job["error"] = str(e)
        job["log"].append(f"Stopped: {e}")
    except Exception as e:
        job["status"] = "error"
        msg = str(e) or "(no message)"
        job["error"] = msg if isinstance(e, (RuntimeError, ValueError)) else f"{type(e).__name__}: {msg}"
        e = job["error"]
        job["log"].append(f"ERROR: {e}")
        traceback.print_exc()


def simulate_request(req, log):
    """{points, legs, settings, name, trains: [train dicts with 'key'], use_design_speed} -> corridor + detailed runs."""
    specs = req.get("trains") or []
    if not specs:
        raise ValueError("pick at least one train")
    trains = [train_from_dict(d) for d in specs]
    al, route, key = get_alignment(req, log)
    idx = sample_index(al)
    result = corridor_json(al, idx)
    result["corridor_key"] = key
    result["name"] = route.name
    use_design = bool(req.get("use_design_speed"))
    for d, t in zip(specs, trains):
        log(f"Simulating {t.name}")
        res = simulate(al, t, use_design)
        run = run_json(al, res, route.name, idx)
        run.update(run_detail(al, res, idx))
        run["key"] = d.get("key") or t.id
        result["runs"].append(run)
    return result


STATIC = re.compile(r"^[\w-]+\.(html|js|css|svg)$")
CTYPES = {"html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8",
          "css": "text/css; charset=utf-8", "svg": "image/svg+xml"}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        if "/api/job/" not in self.path:
            super().log_message(fmt, *args)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            name = "index.html" if u.path == "/" else u.path.lstrip("/")
            if name in ("trains", "consist", "custom"):
                name += ".html"
            if STATIC.match(name) and (WEB_DIR / name).is_file():
                return self._send(200, (WEB_DIR / name).read_bytes(), CTYPES[name.rsplit(".", 1)[1]])
            if u.path == "/api/trains":
                return self._send(200, list_trains())
            if u.path == "/api/general":
                return self._send(200, general.get())
            if u.path == "/api/vehicles":
                return self._send(200, list(consist_mod.load_catalog().values()))
            if u.path == "/api/regions":
                return self._send(200, regions.list_regions(with_tiles=q.get("tiles") == "1"))
            if u.path == "/api/regions/plan":
                plan = regions.plan_bbox([q["s"], q["w"], q["n"], q["e"]])
                plan.pop("_chunks")
                return self._send(200, plan)
            if u.path == "/api/snap":
                limit = 25
                deadline = time.time() + limit
                set_cancel_check(lambda: "timeout" if time.time() > deadline else None)
                try:
                    return self._send(200, snap_to_rail(float(q["lat"]), float(q["lon"]),
                                                        float(q.get("radius", 1500)), q.get("types", "rail")))
                except Cancelled:
                    return self._send(504, {"error": f"the OpenRailwayMap/OSM data servers (Overpass) did not "
                                                     f"answer within {limit} s; they are often overloaded"})
                finally:
                    set_cancel_check(None)
            if u.path.startswith("/api/job/"):
                job = JOBS.get(u.path.rsplit("/", 1)[-1])
                if not job:
                    return self._send(404, {"error": "This build is no longer on the server (the server was "
                                                     "probably restarted). Run it again."})
                since = int(q.get("since", 0))
                out = {"status": job["status"], "log": job["log"][since:], "error": job.get("error")}
                if job["status"] == "done":
                    out["result"] = job["result"]
                return self._send(200, out)
            self._send(404, {"error": "not found"})
        except KeyError as e:
            self._send(400, {"error": f"missing parameter {e}"})
        except Exception as e:
            traceback.print_exc()
            self._send(500, {"error": str(e) if isinstance(e, (RuntimeError, ValueError))
                             else f"{type(e).__name__}: {e}"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path.startswith("/api/cancel/"):
            job = JOBS.get(path.rsplit("/", 1)[-1])
            if not job:
                return self._send(404, {"error": "no such job"})
            job["cancel"].set()
            return self._send(200, {"ok": True})
        if path not in ("/api/run", "/api/simulate", "/api/regions/download", "/api/regions/delete",
                        "/api/general", "/api/consist/derive", "/api/train/xml"):
            return self._send(404, {"error": "not found"})
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        except ValueError as e:
            return self._send(400, {"error": f"request body was not valid JSON: {e}"})
        if path == "/api/regions/delete":
            regions.delete(str(req.get("slug", "")))
            return self._send(200, {"ok": True})
        try:
            if path == "/api/general":
                return self._send(200, general.update(req))
            if path == "/api/consist/derive":
                st = general.get()["settings"]
                train, info = consist_mod.derive(req, consist_mod.load_catalog(), st)
                return self._send(200, {"train": train.to_dict(), "breakdown": info})
            if path == "/api/train/xml":
                return self._send(200, {"xml": train_to_xml(train_from_dict(req))})
        except (ValueError, KeyError, TypeError) as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})
        jid = uuid.uuid4().hex[:12]
        JOBS[jid] = {"status": "running", "log": [], "cancel": threading.Event(),
                     "kind": "simulate" if path == "/api/simulate" else "run"}
        target = run_region_job if path == "/api/regions/download" else run_job
        threading.Thread(target=target, args=(JOBS[jid], req), daemon=True).start()
        self._send(200, {"job": jid})


def main(argv=None):
    p = argparse.ArgumentParser(prog="railsim.server", description="railsim web interface")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true")
    a = p.parse_args(argv)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    url = f"http://{a.host}:{a.port}/"
    print(f"railsim web interface on {url}  (Ctrl+C to stop)")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

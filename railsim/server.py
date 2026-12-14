"""Local web interface: python -m railsim.server [--port 8765]

Endpoints
  GET  /                      the map UI (railsim/web/index.html)
  GET  /api/trains            train XML files found in the trains directory
  GET  /api/snap?lat&lon      nearest existing rail line (OpenRailwayMap/OSM data) with its name and top speed
  POST /api/run               build (and optionally simulate) a route; returns a job id
  GET  /api/job/<id>          job status, progress log and result
"""
import argparse
import json
import math
import threading
import time
import traceback
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

from . import geo, report
from .alignment import Config, Route, Segment, Stop, build_alignment
from .net import Cancelled, check_cancel, set_cancel_check
from . import regions
from .railgraph import parse_maxspeed
from .simulate import G, GAUGE_MM, simulate
from .sources import overpass
from .train import load_train

WEB_DIR = Path(__file__).parent / "web"
TRAIN_DIR = Path(__file__).parent.parent / "trains"
JOBS: dict[str, dict] = {}


def list_trains():
    out = []
    for f in sorted(TRAIN_DIR.glob("*.xml")):
        try:
            t = load_train(f)
            out.append({"file": f.name, "id": t.id, "name": t.name, "max_kmh": t.max_operating_kmh,
                        "design_kmh": t.max_design_kmh, "tilting": t.tilting})
        except Exception as e:  # show broken files rather than hiding them
            out.append({"file": f.name, "id": f.stem, "name": f"{f.name} (error: {e})", "error": True})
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
    if trains:
        vtop = max((t.max_design_kmh if use_design else t.max_operating_kmh) for t in trains) / 3.6
        dmin = min(t.max_cant_deficiency_mm for t in trains)
        design_radius = vtop ** 2 * GAUGE_MM / (G * (cant + dmin))
    else:
        design_radius = 7000.0
    return Config(cant_mm=cant, design_radius_m=_num(st.get("design_radius_m")) or design_radius,
                  vertical=st.get("vertical", "dem"), smooth_m=float(st.get("smooth_m") or 150),
                  max_grade_percent=_num(st.get("max_grade")) or (
                      min(t.max_grade_percent for t in trains) if trains else 3.5),
                  rail_buffer_m=float(st.get("rail_buffer_km") or 10) * 1000,
                  rail_types=tuple(str(st.get("rail_types") or "rail").split(",")),
                  max_turn_deg=float(st.get("max_turn_deg") or 35),
                  remove_loops=st.get("remove_loops", True) is not False,
                  loop_tolerance_m=float(st.get("loop_tolerance_m") or 100))


def build_result(route, cfg, trains, use_design=False, log=print):
    """Build the alignment, simulate each train and return the JSON the web page draws
    (also what Export XML / railsim.embed store inside a route file)."""
    log(f"Building alignment ({len(route.segments)} segments; new-line radius {cfg.design_radius_m:.0f} m)")
    al = build_alignment(route, cfg, log=log)
    log(f"Alignment: {al.s[-1] / 1000:.1f} km")
    n = len(al.s)
    k = max(1, n // 6000)
    idx = np.unique(np.concatenate([np.arange(0, n, k), [n - 1], [i for i, _, _ in al.stops]])).astype(int)

    def arr(a, nd=1):
        return [None if not math.isfinite(x) else round(float(x), nd) for x in a[idx]]

    result = {
        "km": arr(al.s / 1000, 3), "lat": arr(al.lat, 6), "lon": arr(al.lon, 6), "z": arr(al.z),
        "grade": arr(al.grade * 100, 2), "radius": arr(np.minimum(al.radius, 1e6), 0),
        "posted": arr(al.posted_speed, 0),
        "segments": [{"mode": m, "i0": int(np.searchsorted(idx, a)), "i1": int(np.searchsorted(idx, b))}
                     for m, a, b in al.segments],
        "stops": [{"i": int(np.searchsorted(idx, i)), "name": nm, "dwell_s": d} for i, d, nm in al.stops],
        "runs": [],
    }
    for t in trains:
        log(f"Simulating {t.name}")
        res = simulate(al, t, use_design)
        log(f"  re-simulated {res.passes_run} of {res.passes_total} leg passes "
            f"({len(al.legs) - 1} legs; the rest unchanged, reused)")
        _, worst = report.restrictions(al, res, top=200)
        result["runs"].append({
            "id": t.id, "name": t.name, "summary": report.summary(al, res, route.name),
            "total_time_s": res.total_time_s, "run_time_s": res.run_time_s,
            "time_lost_curves_s": res.time_lost_curves_s, "energy_kwh": res.energy_kwh,
            "max_kmh": float(res.v.max() * 3.6),
            "avg_kmh": al.s[-1] / 1000 / (res.run_time_s / 3600),
            "v": arr(res.v * 3.6), "vlim": arr(res.vlim * 3.6), "vcurve": arr(np.minimum(res.vcurve * 3.6, 999)),
            "t": arr(res.t, 0), "stalled_km": [round(al.s[i] / 1000, 2) for i in res.stalled_at],
            "restrictions": [{k2: (round(v, 5) if k2 in ("lat", "lon") else round(v, 1)) for k2, v in r.items()}
                             for r in worst],
        })
    return result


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
        trains = [load_train(TRAIN_DIR / Path(f).name) for f in req.get("trains", [])]
        if req.get("simulate", True) and not trains:
            raise ValueError("select at least one train")
        use_design = bool(st.get("use_design_speed"))
        cfg = config_from_settings(st, trains)
        route = route_from_json(req)
        result = build_result(route, cfg, trains, use_design, log)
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
            if u.path in ("/", "/index.html"):
                return self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            if u.path == "/api/trains":
                return self._send(200, list_trains())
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
        if path not in ("/api/run", "/api/regions/download", "/api/regions/delete"):
            return self._send(404, {"error": "not found"})
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        except ValueError as e:
            return self._send(400, {"error": f"request body was not valid JSON: {e}"})
        if path == "/api/regions/delete":
            regions.delete(str(req.get("slug", "")))
            return self._send(200, {"ok": True})
        jid = uuid.uuid4().hex[:12]
        JOBS[jid] = {"status": "running", "log": [], "cancel": threading.Event()}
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

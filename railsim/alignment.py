"""Build a rail alignment (centreline + elevation + curvature) from a route description.

Segment modes
  median : average of the driving routes A->B and B->A (the freeway median)
  rail   : shortest turn-constrained path over existing OSM railway lines
  new    : straight lines through waypoints with circular curves at each corner
  file   : a LineString read from a GeoJSON file
"""
import json
import math
import os
import threading
from collections import OrderedDict
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import numpy as np
from scipy.ndimage import gaussian_filter1d
from scipy.spatial import cKDTree

from . import geo
from .railgraph import rail_route
from .sources import driving_route, elevations_cached

MODES = ("median", "rail", "new", "file")


@dataclass
class Segment:
    mode: str
    points: list                      # [(lat, lon), ...]: start, vias..., end
    cant_mm: float | None = None      # actual (installed) cant used for curve speeds
    line_speed_kmh: float | None = None
    design_radius_m: float | None = None
    file: str | None = None
    existing_speeds: bool = True      # rail mode: obey the line's posted top speed (OSM/OpenRailwayMap maxspeed)
    unknown_speed_kmh: float | None = None  # rail mode: limit where the line has no maxspeed tag (None = geometry only)


@dataclass
class Stop:
    lat: float
    lon: float
    dwell_s: float = 120.0
    name: str = ""


@dataclass
class Route:
    name: str
    segments: list
    stops: list = field(default_factory=list)


@dataclass
class Config:
    ds: float = 10.0                 # simulation grid spacing (m)
    smooth_m: float = 150.0          # gaussian smoothing of the final centreline (m)
    curvature_span_m: float = 100.0  # half-chord used to measure curve radius (m)
    median_max_offset_m: float = 150.0
    median_offset_smooth_m: float = 500.0
    cant_mm: float = 160.0
    line_speed_kmh: float = math.inf
    design_radius_m: float = 7000.0
    vertical: str = "dem"            # dem | flat | capped
    max_grade_percent: float = 3.5   # used by vertical=capped
    elevation_step_m: float = 200.0
    profile_smooth_m: float = 300.0
    rail_buffer_m: float = 25_000.0
    rail_types: tuple = ("rail",)
    max_turn_deg: float = 35.0
    remove_loops: bool = True        # median legs: cut ramp loops / out-and-back detours
    loop_tolerance_m: float = 100.0  # the line returning this close to itself closes a loop
    loop_min_length_m: float = 400.0 # ...after travelling at least this far


@dataclass
class Alignment:
    s: np.ndarray
    xyz: np.ndarray
    lat: np.ndarray
    lon: np.ndarray
    z: np.ndarray
    grade: np.ndarray        # rise/run (0.01 = 1 %)
    radius: np.ndarray       # m, inf on straight track
    cant_mm: np.ndarray
    line_speed_kmh: np.ndarray
    stops: list              # [(index, dwell_s, name)]
    segments: list           # [(mode, start_index, end_index)]
    posted_speed: np.ndarray = None  # km/h, existing-line maxspeed (nan elsewhere)
    legs: list = None                # point index of every waypoint (simulation is cached per leg)

    @property
    def ds(self):
        return np.diff(self.s)


# ----------------------------------------------------------------------------- route parsing

def load_route(path):
    root = ET.parse(path).getroot()
    if root.tag != "route":
        raise ValueError(f"{path}: root element must be <route>")
    segs, prev_end = [], None

    def opt(el, attr):
        return float(el.get(attr)) if el.get(attr) not in (None, "") else None

    for el in root.iterfind("segment"):
        mode = el.get("mode", "median")
        if mode not in MODES:
            raise ValueError(f"unknown segment mode {mode!r}; use one of {MODES}")
        pts = [(float(p.get("lat")), float(p.get("lon"))) for p in el.iterfind("point")]
        if prev_end is not None and mode != "file" and (not pts or pts[0] != prev_end):
            pts.insert(0, prev_end)  # segments chain: each starts where the last ended
        if mode != "file" and len(pts) < 2:
            raise ValueError(f"segment {len(segs) + 1} ({mode}) needs at least two points")
        segs.append(Segment(mode, pts, opt(el, "cant_mm"), opt(el, "line_speed_kmh"),
                            opt(el, "design_radius_m"), el.get("file"),
                            el.get("existing_speeds", "true").lower() == "true",
                            opt(el, "unknown_speed_kmh")))
        prev_end = pts[-1] if pts else None
    stops = [Stop(float(e.get("lat")), float(e.get("lon")), float(e.get("dwell_s", 120)), e.get("name", ""))
             for e in root.iterfind("stop")]
    return Route(root.get("name", "route"), segs, stops)


# ----------------------------------------------------------------------------- segment geometry

def remove_loops(xyz, tol=100.0, min_loop=400.0):
    """Cut loops out of one polyline.

    A loop is where the line comes back within `tol` of an earlier point after travelling
    at least `min_loop` (and at least 4x the gap) - a cloverleaf ramp, or a detour that goes
    the wrong way, turns round and passes back. Everything between the two points is
    removed. Returns (xyz, number of loops, metres removed).
    """
    pts = geo.resample(xyz, 10.0)
    s = geo.cumdist(pts)
    near = cKDTree(pts).query_ball_point(pts, tol)
    keep, i, n, count, removed = [], 0, len(pts), 0, 0.0
    while i < n:
        keep.append(i)
        ahead = [k for k in near[i] if k > i and
                 s[k] - s[i] > max(min_loop, 4 * np.linalg.norm(pts[k] - pts[i]))]
        if ahead:
            j = max(ahead)  # farthest return point: removes the whole loop at once
            count += 1
            removed += s[j] - s[i]
            i = j
        else:
            i += 1
    return pts[keep], count, removed


def median_line(fwd_xyz, rev_xyz, cfg, log=print):
    """Centreline between the two carriageways.

    For every point on the A->B route, find the nearest point on the B->A route;
    the median lies halfway between. The half-offset is capped (where the
    carriageways split far apart, e.g. at interchanges or one-way pairs) and
    smoothed along the route so it never introduces kinks of its own.
    """
    fwd = geo.resample(fwd_xyz, 10.0)
    rev = geo.resample(rev_xyz, 5.0)
    dist, idx = cKDTree(rev).query(fwd)
    off = (rev[idx] - fwd) / 2
    mag = np.linalg.norm(off, axis=1)
    capped = mag > cfg.median_max_offset_m
    off[capped] *= (cfg.median_max_offset_m / mag[capped])[:, None]
    off = gaussian_filter1d(off, cfg.median_offset_smooth_m / 10.0, axis=0, mode="nearest")
    off[0] = off[-1] = 0
    log(f"    carriageway separation: median {np.median(dist):.0f} m, "
        f"95th pct {np.percentile(dist, 95):.0f} m; split > {2 * cfg.median_max_offset_m:.0f} m "
        f"on {100 * capped.mean():.1f}% of route")
    return geo.to_sphere(fwd + off)


def fillet_line(points, radius, step=20.0, log=print):
    """Polyline through `points` with a circular curve of `radius` at every corner."""
    v = geo.to_xyz(*np.array(points).T)
    out = [v[:1]]
    lengths = geo.seg_lengths(v)
    for i in range(1, len(v) - 1):
        n = v[i] / np.linalg.norm(v[i])

        def tangent(d):
            d = d - np.dot(d, n) * n
            return d / np.linalg.norm(d)

        u_in, u_out = tangent(v[i - 1] - v[i]), tangent(v[i + 1] - v[i])
        phi = math.acos(float(np.clip(np.dot(u_in, u_out), -1, 1)))  # interior angle
        deflection = math.pi - phi
        if deflection < 1e-5:
            out.append(v[i:i + 1])
            continue
        avail_in = lengths[i - 1] * (0.95 if i == 1 else 0.5)
        avail_out = lengths[i] * (0.95 if i == len(v) - 2 else 0.5)
        r = radius
        t = r * math.tan(deflection / 2)
        if t > min(avail_in, avail_out):
            t = min(avail_in, avail_out)
            r = t / math.tan(deflection / 2)
            log(f"    warning: corner {i} ({points[i][0]:.4f},{points[i][1]:.4f}) only fits a "
                f"{r:.0f} m radius (deflection {math.degrees(deflection):.1f} deg); add waypoints further apart")
        t1, t2 = v[i] + u_in * t, v[i] + u_out * t
        centre = v[i] + (u_in + u_out) / np.linalg.norm(u_in + u_out) * (r / math.sin(phi / 2))
        a1, a2 = t1 - centre, t2 - centre
        m = max(2, int(math.ceil(r * deflection / step)))
        w = np.linspace(0, 1, m + 1)[:, None]
        arc = np.sin((1 - w) * deflection) * a1 + np.sin(w * deflection) * a2  # slerp
        arc = centre + arc / math.sin(deflection)
        out.append(arc)
    out.append(v[-1:])
    return geo.densify(geo.to_sphere(np.vstack(out)), step)


def read_geojson_line(path):
    data = json.loads(open(path).read())
    geoms = []

    def walk(o):
        t = o.get("type")
        if t == "FeatureCollection":
            for f in o["features"]:
                walk(f)
        elif t == "Feature":
            walk(o["geometry"])
        elif t == "LineString":
            geoms.append(o["coordinates"])
        elif t == "MultiLineString":
            geoms.extend(o["coordinates"])

    walk(data)
    if not geoms:
        raise ValueError(f"{path}: no LineString found")
    c = np.array([p[:2] for g in geoms for p in g], float)
    return geo.to_xyz(c[:, 1], c[:, 0])


def segment_geometry(seg, cfg, log=print):
    """Returns (xyz, per-point posted speed in km/h or None). speed[i] applies from point i to i+1."""
    if seg.mode == "median":
        fwd = geo.to_xyz(*driving_route(seg.points))
        rev = geo.to_xyz(*driving_route(seg.points[::-1]))
        if not cfg.remove_loops:
            return median_line(fwd, rev, cfg, log), None
        cut = []
        fwd, c1, r1 = remove_loops(fwd, cfg.loop_tolerance_m, cfg.loop_min_length_m)
        rev, c2, r2 = remove_loops(rev, cfg.loop_tolerance_m, cfg.loop_min_length_m)
        line, c3, r3 = remove_loops(median_line(fwd, rev, cfg, log), cfg.loop_tolerance_m, cfg.loop_min_length_m)
        for name, c, r in (("A->B route", c1, r1), ("B->A route", c2, r2), ("median line", c3, r3)):
            if c:
                cut.append(f"{c} from the {name} ({r / 1000:.2f} km)")
        if cut:
            log("    cut loops: " + "; ".join(cut))
        return line, None
    if seg.mode == "rail":
        xyz, speed = rail_route(geo.to_xyz(*np.array(seg.points).T), cfg.rail_buffer_m,
                                cfg.rail_types, cfg.max_turn_deg, log)
        if not seg.existing_speeds:
            return xyz, None
        if seg.unknown_speed_kmh is not None:
            speed = np.where(np.isfinite(speed), speed, seg.unknown_speed_kmh)
        return xyz, speed
    if seg.mode == "new":
        return fillet_line(seg.points, seg.design_radius_m or cfg.design_radius_m, log=log), None
    if seg.mode == "file":
        return read_geojson_line(seg.file), None
    raise ValueError(seg.mode)


# ----------------------------------------------------------------------------- vertical profile

def capped_profile(z, ds, max_grade):
    """Lowest and highest grade-limited profiles that stay below/above the ground,
    averaged: a cut-and-fill (or tunnel-and-viaduct) line that never exceeds max_grade."""
    lo, hi = z.copy(), z.copy()
    step = max_grade * ds
    for i in range(1, len(z)):
        lo[i] = min(lo[i], lo[i - 1] + step[i - 1])
        hi[i] = max(hi[i], hi[i - 1] - step[i - 1])
    for i in range(len(z) - 2, -1, -1):
        lo[i] = min(lo[i], lo[i + 1] + step[i])
        hi[i] = max(hi[i], hi[i + 1] - step[i])
    return (lo + hi) / 2


# ----------------------------------------------------------------------------- assembly
#
# The line is assembled from "legs" (waypoint to waypoint). Each leg is resampled from its own
# start, so an unchanged leg gives exactly the same points however its neighbours change; legs
# are cached in memory, elevation is cached per point (sources.elevations_cached), and the
# simulator caches its passes per leg (simulate.run). Moving one waypoint therefore only
# re-routes and re-simulates the legs it touches.

_GEOM_CACHE = OrderedDict()
_GEOM_CACHE_MAX = 300
_GEOM_LOCK = threading.Lock()


def _geom_key(seg, cfg):
    if seg.mode == "file":
        try:
            mtime = os.path.getmtime(seg.file)
        except OSError:
            mtime = None
        extra = [seg.file, mtime]
    else:
        extra = []
    return json.dumps([seg.mode, seg.points, seg.design_radius_m or cfg.design_radius_m, seg.existing_speeds,
                       seg.unknown_speed_kmh, cfg.ds, cfg.median_max_offset_m, cfg.median_offset_smooth_m,
                       cfg.remove_loops, cfg.loop_tolerance_m, cfg.loop_min_length_m, cfg.rail_buffer_m,
                       list(cfg.rail_types), cfg.max_turn_deg] + extra, default=str)


def _split_at_waypoints(xyz, points):
    """Indices into xyz nearest each interior waypoint (increasing), plus both ends."""
    cuts = [0]
    if len(points) > 2:
        for w in geo.to_xyz(*np.array(points[1:-1]).T):
            lo = cuts[-1] + 1
            if lo >= len(xyz) - 1:
                break
            cuts.append(lo + int(np.argmin(np.linalg.norm(xyz[lo:-1] - w, axis=1))))
    cuts.append(len(xyz) - 1)
    return cuts


def _resample_anchored(xyz, step):
    """Points every `step` m measured from the start (last step shorter), so a change near the
    end of a leg leaves the points before it exactly where they were."""
    xyz = geo.densify(xyz, 1000.0)
    s = geo.cumdist(xyz)
    t = np.arange(0.0, s[-1], step)
    if len(t) > 1 and s[-1] - t[-1] < 0.3 * step:
        t = t[:-1]
    t = np.append(t, s[-1])
    return geo.to_sphere(np.stack([np.interp(t, s, xyz[:, k]) for k in range(3)], axis=1))


def leg_pieces(seg, cfg, log=print):
    """[(xyz resampled every cfg.ds, posted km/h per point or None), ...], one per waypoint-to-waypoint leg."""
    key = _geom_key(seg, cfg)
    with _GEOM_LOCK:
        hit = _GEOM_CACHE.get(key)
        if hit is not None:
            _GEOM_CACHE.move_to_end(key)
    if hit is not None:
        log("    unchanged: reused")
        return hit
    xyz, posted = segment_geometry(seg, cfg, log)
    d_raw = geo.cumdist(xyz)
    dense = geo.dedupe(geo.densify(xyz, 50.0))
    d = geo.cumdist(dense)
    cuts = _split_at_waypoints(dense, seg.points if seg.mode != "file" else [])
    pieces = []
    for a, b in zip(cuts[:-1], cuts[1:]):
        if b <= a or d[b] - d[a] < 1.0:
            continue
        p = _resample_anchored(dense[a:b + 1], cfg.ds)
        sp = None
        if posted is not None:
            t = np.linspace(d[a], d[b], len(p)) * (d_raw[-1] / d[-1] if d[-1] > 0 else 1.0)
            k = np.clip(np.searchsorted(d_raw, t, side="right") - 1, 0, len(posted) - 1)
            sp = np.asarray(posted, float)[k]
        pieces.append((p, sp))
    if not pieces:
        raise ValueError("segment has zero length")
    with _GEOM_LOCK:
        _GEOM_CACHE[key] = pieces
        while len(_GEOM_CACHE) > _GEOM_CACHE_MAX:
            _GEOM_CACHE.popitem(last=False)
    return pieces


def build_alignment(route, cfg, log=print):
    xyz_parts, cant_parts, ls_parts, posted_parts = [], [], [], []
    legs = [0]          # point index at every waypoint (leg boundaries; consecutive legs share it)
    segments = []
    count = 0
    for k, seg in enumerate(route.segments, 1):
        log(f"  segment {k}/{len(route.segments)}: {seg.mode}")
        try:
            pieces = leg_pieces(seg, cfg, log)
        except (RuntimeError, ValueError, OSError) as e:
            where = " -> ".join(f"{a:.4f},{b:.4f}" for a, b in seg.points[:1] + seg.points[-1:])
            raise RuntimeError(f"segment {k} ({seg.mode}, {where}): {e}") from e
        seg_start = max(count - 1, 0)
        cant = seg.cant_mm if seg.cant_mm is not None else cfg.cant_mm
        lspeed = seg.line_speed_kmh if seg.line_speed_kmh is not None else cfg.line_speed_kmh
        for p, sp in pieces:
            sp = np.full(len(p), np.nan) if sp is None else sp
            if xyz_parts:
                prev = xyz_parts[-1][-1]
                gap = float(np.linalg.norm(p[0] - prev))
                if gap > 500:
                    log(f"    warning: {gap / 1000:.1f} km gap from previous segment (joined with a straight line)")
                if gap < 1.0:
                    p, sp = p[1:], sp[1:]
                else:
                    join = geo.resample(np.vstack([prev, p[0]]), cfg.ds)[1:-1]
                    p = np.vstack([join, p])
                    sp = np.concatenate([np.full(len(join), np.nan), sp])
            if not len(p):
                continue
            xyz_parts.append(p)
            posted_parts.append(sp)
            cant_parts.append(np.full(len(p), float(cant)))
            ls_parts.append(np.fmin(np.full(len(p), float(lspeed)), np.where(np.isfinite(sp), sp, np.inf)))
            count += len(p)
            legs.append(count - 1)
        segments.append((seg.mode, int(seg_start), int(count - 1)))

    xyz = geo.smooth(np.vstack(xyz_parts), cfg.smooth_m / cfg.ds)
    cant = np.concatenate(cant_parts)
    line_speed = np.concatenate(ls_parts)
    posted_speed = np.concatenate(posted_parts)
    legs = sorted(set(legs))
    n = len(xyz)
    ds = geo.seg_lengths(xyz)
    s = np.concatenate([[0.0], np.cumsum(ds)])
    lat, lon = geo.to_latlon(xyz)
    radius = geo.curve_radius(xyz, max(1, round(cfg.curvature_span_m / cfg.ds)))

    if cfg.vertical == "flat":
        z = np.zeros(n)
    else:
        idx = [np.round(np.linspace(a, b, max(2, int(math.ceil((s[b] - s[a]) / cfg.elevation_step_m)) + 1)))
               for a, b in zip(legs[:-1], legs[1:])]
        idx = np.unique(np.concatenate(idx).astype(int))
        try:
            ze = elevations_cached(lat[idx], lon[idx], log=log)
        except RuntimeError as e:
            raise RuntimeError(f"elevation lookup: {e}. Tip: set the vertical profile to 'flat' "
                               f"to skip elevation.") from e
        z = np.interp(np.arange(n), idx, ze)
        z = gaussian_filter1d(z, cfg.profile_smooth_m / cfg.ds, mode="nearest")
        if cfg.vertical == "capped":
            z = capped_profile(z, ds, cfg.max_grade_percent / 100)
    grade = np.empty(n)
    if n > 2:
        grade[1:-1] = (z[2:] - z[:-2]) / (ds[:-1] + ds[1:])
    grade[0] = (z[1] - z[0]) / ds[0]
    grade[-1] = (z[-1] - z[-2]) / ds[-1]

    tree = cKDTree(xyz)
    leg_arr = np.array(legs)
    stops = []
    for st in route.stops:
        d, i = tree.query(geo.to_xyz(st.lat, st.lon))
        if d > 2000:
            log(f"  warning: stop {st.name or (st.lat, st.lon)} is {d / 1000:.1f} km from the line")
        j = leg_arr[np.argmin(np.abs(s[leg_arr] - s[i]))]
        if abs(s[j] - s[i]) < 300:
            i = j  # stops sit on waypoints: use the leg boundary exactly
        if 0 < i < n - 1:
            stops.append((int(i), st.dwell_s, st.name))
    stops.sort()
    return Alignment(s, xyz, lat, lon, z, grade, radius, cant, line_speed, stops, segments, posted_speed,
                     legs=legs)

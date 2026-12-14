"""Map data sources: OSRM (driving directions), Open-Meteo (elevation), Overpass (OSM rail).

All endpoints are public and keyless; override with environment variables to use
your own servers (e.g. a local OSRM instance for heavy use).
"""
import os
import threading

import numpy as np
from scipy.spatial import cKDTree

from . import geo
from .net import CACHE_DIR, fetch_json

OSRM_URL = os.environ.get("RAILSIM_OSRM", "https://router.project-osrm.org")
ELEVATION_URL = os.environ.get("RAILSIM_ELEVATION", "https://api.open-meteo.com/v1/elevation")
FALLBACK_ELEVATION_URL = os.environ.get("RAILSIM_ELEVATION_FALLBACK", "https://api.opentopodata.org/v1/srtm90m")
OVERPASS_URLS = os.environ.get(
    "RAILSIM_OVERPASS",
    "https://overpass-api.de/api/interpreter,"
    "https://overpass.private.coffee/api/interpreter,"
    "https://overpass.kumi.systems/api/interpreter",
).split(",")


def driving_route(points):
    """Driving directions through [(lat, lon), ...]; returns (lat, lon) arrays of the full geometry."""
    coords = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in points)
    j = fetch_json(f"{OSRM_URL}/route/v1/driving/{coords}",
                   params={"overview": "full", "geometries": "geojson", "steps": "false"},
                   min_interval=1.0)
    if j.get("code") != "Ok" or not j.get("routes"):
        raise RuntimeError(f"OSRM routing failed: {j.get('code')} {j.get('message', '')}")
    c = np.asarray(j["routes"][0]["geometry"]["coordinates"], float)
    return c[:, 1], c[:, 0]


def elevations(lat, lon, batch=100):
    """Ground elevation (m) from the Copernicus 90 m DEM via Open-Meteo."""
    out = []
    use_fallback = False
    for i in range(0, len(lat), batch):
        la, lo = lat[i:i + batch], lon[i:i + batch]
        if not use_fallback:
            try:
                j = fetch_json(ELEVATION_URL, params={
                    "latitude": ",".join(f"{x:.5f}" for x in la),
                    "longitude": ",".join(f"{x:.5f}" for x in lo),
                }, min_interval=0.25, retries=2)
                out.extend(np.nan if e is None else e for e in j["elevation"])
                continue
            except RuntimeError:
                use_fallback = True  # rate limited: switch to OpenTopoData for the rest
        j = fetch_json(FALLBACK_ELEVATION_URL, params={
            "locations": "|".join(f"{a:.5f},{b:.5f}" for a, b in zip(la, lo))}, min_interval=1.05)
        if j.get("status") not in (None, "OK"):
            raise RuntimeError(f"OpenTopoData elevation: {j.get('error') or j.get('status')}")
        out.extend(np.nan if r.get("elevation") is None else r["elevation"] for r in j["results"])
    z = np.asarray(out, float)
    bad = ~np.isfinite(z)
    if bad.all():
        raise RuntimeError("elevation service returned no data")
    if bad.any():
        idx = np.arange(len(z))
        z[bad] = np.interp(idx[bad], idx[~bad], z[~bad])
    return z


_ELEV_FILE = CACHE_DIR / "elevation_points.npz"
_ELEV_LOCK = threading.Lock()
_elev = {"xyz": None, "z": None, "tree": None}


def _elev_load():
    if _elev["xyz"] is None:
        try:
            d = np.load(_ELEV_FILE)
            _elev["xyz"], _elev["z"] = d["xyz"], d["z"]
        except (OSError, KeyError, ValueError):
            _elev["xyz"], _elev["z"] = np.zeros((0, 3)), np.zeros(0)
        _elev["tree"] = cKDTree(_elev["xyz"]) if len(_elev["z"]) else None


def elevations_cached(lat, lon, tol_m=40.0, log=None):
    """elevations(), but any point within tol_m of one looked up before reuses its value
    (kept on disk), so re-building a route only fetches the parts that moved."""
    lat, lon = np.asarray(lat, float), np.asarray(lon, float)
    xyz = geo.to_xyz(lat, lon)
    z = np.full(len(lat), np.nan)
    with _ELEV_LOCK:
        _elev_load()
        if _elev["tree"] is not None:
            d, i = _elev["tree"].query(xyz)
            hit = d < tol_m
            z[hit] = _elev["z"][i[hit]]
    miss = ~np.isfinite(z)
    if log:
        log(f"  elevation: {len(z)} samples, {miss.sum()} to fetch")
    if miss.any():
        z[miss] = elevations(lat[miss], lon[miss])
        with _ELEV_LOCK:
            _elev["xyz"] = np.vstack([_elev["xyz"], xyz[miss]])
            _elev["z"] = np.concatenate([_elev["z"], z[miss]])
            _elev["tree"] = cKDTree(_elev["xyz"])
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                tmp = _ELEV_FILE.with_suffix(".tmp.npz")
                np.savez(tmp, xyz=_elev["xyz"], z=_elev["z"])
                os.replace(tmp, _ELEV_FILE)
            except OSError:
                pass
    return z


def overpass(query, retries=4, timeout=300):
    last = None
    for url in OVERPASS_URLS:
        try:
            return fetch_json(url.strip(), data={"data": query}, min_interval=1.0, retries=retries, timeout=timeout)
        except RuntimeError as e:
            last = e
    raise RuntimeError(f"all Overpass (OpenStreetMap/OpenRailwayMap data) servers are busy or failing; "
                       f"try again shortly or set RAILSIM_OVERPASS to another server. Last error: {last}")

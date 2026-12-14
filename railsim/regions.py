"""Local cache of all railway lines in a state/province (OpenStreetMap = OpenRailwayMap data).

    python -m railsim.regions download "Alberta" [--types rail]
    python -m railsim.regions list
    python -m railsim.regions delete alberta

A downloaded region is used automatically by rail routing: map tiles that lie fully
inside a cached region are read from disk; only tiles outside it go to Overpass.
"""
import argparse
import json
import math
import re
import time
from pathlib import Path

import numpy as np

from .net import CACHE_DIR, check_cancel
from .sources import overpass

REGION_DIR = CACHE_DIR / "regions"
TILE_DEG = 0.5        # must match railgraph's routing tile size
DOWNLOAD_DEG = 2.0    # size of each download query (plain bbox: cheap for Overpass)
GRID = 0.25           # spacing of the inside-the-boundary test points
EXCLUDED_SERVICE = "yard|siding|spur"
KEEP_TAGS = ("railway", "name", "ref", "operator", "usage", "service", "maxspeed",
             "maxspeed:forward", "maxspeed:backward", "electrified", "gauge", "tracks")
_loaded: dict[str, dict] = {}


def slugify(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


# ----------------------------------------------------------------------------- boundary

def find_region(name, log=print):
    """Find a state/province (admin_level 4) by name, or 'relation:<id>'."""
    m = re.fullmatch(r"\s*relation:(\d+)\s*", name)
    if m:
        sel = f"rel({m.group(1)});"
    else:
        rx = re.escape(name.strip()).replace('"', '\\"')
        sel = (f'(rel["boundary"="administrative"]["admin_level"="4"]["name"~"^{rx}$",i];'
               f'rel["boundary"="administrative"]["admin_level"="4"]["name:en"~"^{rx}$",i];);')
    res = overpass(f"[out:json][timeout:60];{sel}out tags bb;").get("elements", [])
    if not res:
        raise RuntimeError(f"no state/province called {name!r} found in OpenStreetMap")
    if len(res) > 1:
        opts = "; ".join(f"relation:{r['id']} = {r['tags'].get('name')} "
                         f"({r['tags'].get('ISO3166-2', r['tags'].get('is_in:country', '?'))})" for r in res)
        raise RuntimeError(f"{name!r} is ambiguous, pass one of: {opts}")
    r = res[0]
    b = r["bounds"]
    return {"id": r["id"], "name": r["tags"].get("name:en") or r["tags"].get("name", name),
            "code": r["tags"].get("ISO3166-2", ""),
            "bounds": [b["minlat"], b["minlon"], b["maxlat"], b["maxlon"]]}


def boundary_segments(rel_id):
    """All outer/inner boundary edges as (lat1, lon1, lat2, lon2); even-odd testing needs no ring assembly."""
    res = overpass(f"[out:json][timeout:300];rel({rel_id});out geom;")["elements"][0]
    segs = []
    for m in res.get("members", []):
        if m.get("type") == "way" and m.get("role") in ("outer", "inner", "") and m.get("geometry"):
            g = np.array([[p["lat"], p["lon"]] for p in m["geometry"] if p])
            if len(g) > 1:
                segs.append(np.hstack([g[:-1], g[1:]]))
    if not segs:
        raise RuntimeError(f"relation {rel_id} has no boundary geometry")
    return np.vstack(segs)


def inside_grid(segs, lats, lons):
    """Boolean [len(lats), len(lons)]: point inside the boundary (even-odd rule)."""
    out = np.zeros((len(lats), len(lons)), bool)
    y1, x1, y2, x2 = segs.T
    for i, py in enumerate(lats):
        cross = (y1 > py) != (y2 > py)
        xs = x1[cross] + (py - y1[cross]) * (x2[cross] - x1[cross]) / (y2[cross] - y1[cross])
        out[i] = ((xs[None, :] > lons[:, None]).sum(axis=1) % 2) == 1
    return out


# ----------------------------------------------------------------------------- download

def download(name, types=("rail",), log=print):
    reg = find_region(name, log)
    slug = slugify(reg["name"])
    log(f"Found {reg['name']} {reg['code']} (relation {reg['id']}); reading its boundary")
    segs = boundary_segments(reg["id"])
    s, w, n, e = reg["bounds"]

    lat0, lon0 = math.floor(s / GRID) * GRID, math.floor(w / GRID) * GRID
    lats = np.arange(lat0, n + GRID, GRID)
    lons = np.arange(lon0, e + GRID, GRID)
    inside = inside_grid(segs, lats, lons)

    def pts_in(a, b, c, d):  # grid points within a box
        li = (lats >= a - 1e-9) & (lats <= c + 1e-9)
        lj = (lons >= b - 1e-9) & (lons <= d + 1e-9)
        return inside[np.ix_(li, lj)]

    # routing tiles fully inside the boundary (all their grid points inside)
    covered = []
    for i in range(math.floor(s / TILE_DEG), math.floor(n / TILE_DEG) + 1):
        for j in range(math.floor(w / TILE_DEG), math.floor(e / TILE_DEG) + 1):
            p = pts_in(i * TILE_DEG, j * TILE_DEG, (i + 1) * TILE_DEG, (j + 1) * TILE_DEG)
            if p.size and p.all():
                covered.append([i, j])

    # download tiles touching the region at all
    tiles = []
    for i in range(math.floor(s / DOWNLOAD_DEG), math.floor(n / DOWNLOAD_DEG) + 1):
        for j in range(math.floor(w / DOWNLOAD_DEG), math.floor(e / DOWNLOAD_DEG) + 1):
            a, b = i * DOWNLOAD_DEG, j * DOWNLOAD_DEG
            c, d = a + DOWNLOAD_DEG, b + DOWNLOAD_DEG
            touches_edge = ((segs[:, 0] >= a) & (segs[:, 0] <= c) & (segs[:, 1] >= b) & (segs[:, 1] <= d)).any()
            if pts_in(a, b, c, d).any() or touches_edge:
                tiles.append((a, b, c, d))

    return _fetch_and_save(slug, reg["name"], tiles, covered, types, log,
                           {"code": reg["code"], "relation": reg["id"], "bounds": reg["bounds"], "kind": "province"})


def plan_bbox(bbox, chunk_deg=1.0):
    """Rectangle -> snapped outward to the routing grid; the routing tiles it covers; download chunks."""
    s, w, n, e = (float(x) for x in bbox)
    if s > n:
        s, n = n, s
    if w > e:
        w, e = e, w
    i0, i1 = math.floor(s / TILE_DEG), math.ceil(n / TILE_DEG)
    j0, j1 = math.floor(w / TILE_DEG), math.ceil(e / TILE_DEG)
    i1, j1 = max(i1, i0 + 1), max(j1, j0 + 1)
    snapped = [i0 * TILE_DEG, j0 * TILE_DEG, i1 * TILE_DEG, j1 * TILE_DEG]
    covered = [[i, j] for i in range(i0, i1) for j in range(j0, j1)]
    chunks = []
    lat = snapped[0]
    while lat < snapped[2] - 1e-9:
        lon = snapped[1]
        while lon < snapped[3] - 1e-9:
            chunks.append((lat, lon, min(lat + chunk_deg, snapped[2]), min(lon + chunk_deg, snapped[3])))
            lon += chunk_deg
        lat += chunk_deg
    mid = math.radians((snapped[0] + snapped[2]) / 2)
    area = (snapped[2] - snapped[0]) * 111.2 * (snapped[3] - snapped[1]) * 111.2 * math.cos(mid)
    return {"bbox": snapped, "tiles": covered, "tile_deg": TILE_DEG, "chunks": len(chunks),
            "area_km2": round(area), "_chunks": chunks}


def download_bbox(name, bbox, types=("rail",), log=print):
    plan = plan_bbox(bbox)
    name = name.strip() or "area {:.1f},{:.1f}".format(*plan["bbox"][:2])
    log(f"{name}: {plan['bbox']} -> {len(plan['tiles'])} routing tiles, {plan['chunks']} download requests, "
        f"~{plan['area_km2']:,} km2")
    return _fetch_and_save(slugify(name), name, plan["_chunks"], plan["tiles"], types, log,
                           {"bounds": plan["bbox"], "kind": "rectangle"})


def _fetch_and_save(slug, name, tiles, covered, types, log, extra):
    type_re = "|".join(types)
    ways = {}
    failed = []
    t0 = time.time()
    for k, (a, b, c, d) in enumerate(tiles, 1):
        check_cancel()
        # plain bbox query (clipping to a boundary server-side is very slow); a little
        # track beyond the border comes along, which is harmless
        q = (f"[out:json][timeout:300];"
             f'way["railway"~"^({type_re})$"]["service"!~"^({EXCLUDED_SERVICE})$"]'
             f"({a},{b},{c},{d});out geom;")
        got = 0
        try:
            elements = overpass(q).get("elements", [])
        except RuntimeError as e:
            failed.append((a, b, c, d))
            log(f"  request {k}/{len(tiles)} ({a:.1f},{b:.1f}) FAILED, skipping: {e}")
            continue
        for el in elements:
            if el.get("type") == "way" and el.get("geometry"):
                tags = {t: v for t, v in el.get("tags", {}).items() if t in KEEP_TAGS}
                ways[el["id"]] = {"type": "way", "id": el["id"], "nodes": el["nodes"],
                                  "geometry": [{"lat": p["lat"], "lon": p["lon"]} for p in el["geometry"]],
                                  "tags": tags}
                got += 1
        eta = (time.time() - t0) / k * (len(tiles) - k)
        log(f"  request {k}/{len(tiles)} ({a:.1f},{b:.1f}): {got} ways, {len(ways)} total, ~{eta:.0f}s left")

    if failed:
        # don't claim coverage where data is missing: those tiles keep going to Overpass
        def in_failed(i, j):
            la, lo = (i + 0.5) * TILE_DEG, (j + 0.5) * TILE_DEG
            return any(a <= la <= c and b <= lo <= d for a, b, c, d in failed)
        covered = [t for t in covered if not in_failed(*t)]
        log(f"WARNING: {len(failed)} of {len(tiles)} requests failed; saved what was downloaded. "
            f"Download again to fill the gaps (finished requests are cached, so it is quick).")

    REGION_DIR.mkdir(parents=True, exist_ok=True)
    meta = {"slug": slug, "name": name, "code": "", **extra, "types": list(types), "tile_deg": TILE_DEG,
            "covered_tiles": covered, "ways": len(ways), "downloaded": time.strftime("%Y-%m-%d %H:%M"),
            "failed_tiles": len(failed)}
    (REGION_DIR / f"{slug}.ways.json").write_text(json.dumps(list(ways.values()), separators=(",", ":")))
    (REGION_DIR / f"{slug}.meta.json").write_text(json.dumps(meta))
    _loaded.pop(slug, None)
    size = (REGION_DIR / f"{slug}.ways.json").stat().st_size / 1e6
    log(f"Saved {name}: {len(ways)} rail ways, {size:.1f} MB, {len(covered)} routing tiles covered")
    return meta


# ----------------------------------------------------------------------------- use

def list_regions(with_tiles=False):
    if not REGION_DIR.exists():
        return []
    out = []
    for f in sorted(REGION_DIR.glob("*.meta.json")):
        m = json.loads(f.read_text())
        wf = REGION_DIR / f"{m['slug']}.ways.json"
        m["size_mb"] = round(wf.stat().st_size / 1e6, 1) if wf.exists() else 0
        if not with_tiles:
            m.pop("covered_tiles", None)
        out.append(m)
    return out


def delete(slug):
    for suffix in (".meta.json", ".ways.json"):
        (REGION_DIR / f"{slugify(slug)}{suffix}").unlink(missing_ok=True)
    _loaded.pop(slugify(slug), None)


def _load(slug):
    if slug not in _loaded:
        meta = json.loads((REGION_DIR / f"{slug}.meta.json").read_text())
        ways = json.loads((REGION_DIR / f"{slug}.ways.json").read_text())
        for w in ways:  # bbox per way for fast corridor filtering
            la = [p["lat"] for p in w["geometry"]]
            lo = [p["lon"] for p in w["geometry"]]
            w["_bb"] = (min(la), min(lo), max(la), max(lo))
        meta["covered"] = {tuple(t) for t in meta["covered_tiles"]}
        _loaded[slug] = {"meta": meta, "ways": ways}
    return _loaded[slug]


def ways_near(lat, lon, radius_m, types):
    """Cached ways within radius_m of a point, or None if no cached region covers the point."""
    key = (math.floor(lat / TILE_DEG), math.floor(lon / TILE_DEG))
    dlat = radius_m / 111_000
    dlon = radius_m / (111_000 * max(0.2, math.cos(math.radians(lat))))
    for m in list_regions():
        if not set(types) <= set(m["types"]) or m.get("tile_deg") != TILE_DEG:
            continue
        reg = _load(m["slug"])
        if key not in reg["meta"]["covered"]:
            continue
        return [w for w in reg["ways"]
                if w["_bb"][0] - dlat <= lat <= w["_bb"][2] + dlat and w["_bb"][1] - dlon <= lon <= w["_bb"][3] + dlon]
    return None


def cached_ways(tiles, types, tile_deg):
    """For routing tiles [(s,w,n,e)], return (ways dict, tiles still needing download, region names used)."""
    ways, used, remaining = {}, [], list(tiles)
    for m in list_regions():
        if not set(types) <= set(m["types"]) or m.get("tile_deg") != tile_deg:
            continue
        reg = _load(m["slug"])
        cov = reg["meta"]["covered"]
        mine = [t for t in remaining if (round(t[0] / tile_deg), round(t[1] / tile_deg)) in cov]
        if not mine:
            continue
        remaining = [t for t in remaining if t not in mine]
        bs, bw = min(t[0] for t in mine), min(t[1] for t in mine)
        bn, be = max(t[2] for t in mine), max(t[3] for t in mine)
        for w in reg["ways"]:
            a, b, c, d = w["_bb"]
            if a <= bn and c >= bs and b <= be and d >= bw:
                ways[w["id"]] = w
        used.append(f"{m['name']} ({len(mine)} tiles)")
    return ways, remaining, used


def main(argv=None):
    p = argparse.ArgumentParser(prog="railsim.regions", description="cache all rail lines in a state/province")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("download")
    d.add_argument("name", help='e.g. "Alberta", "California", or relation:<OSM id>')
    d.add_argument("--types", default="rail", help="comma list of OSM railway=* values (default rail)")
    r = sub.add_parser("download-bbox", help="download a rectangle: S W N E (snapped out to the 0.5 deg grid)")
    r.add_argument("name")
    r.add_argument("bbox", nargs=4, type=float, metavar=("S", "W", "N", "E"))
    r.add_argument("--types", default="rail")
    r.add_argument("--plan", action="store_true", help="only show the tiles, don't download")
    sub.add_parser("list")
    x = sub.add_parser("delete")
    x.add_argument("slug")
    a = p.parse_args(argv)
    if a.cmd == "download":
        download(a.name, tuple(a.types.split(",")))
    elif a.cmd == "download-bbox":
        if a.plan:
            pl = plan_bbox(a.bbox)
            print(f"snapped bbox {pl['bbox']}: {len(pl['tiles'])} tiles of {TILE_DEG} deg, "
                  f"{pl['chunks']} requests, ~{pl['area_km2']:,} km2")
            for i, j in pl["tiles"]:
                print(f"  tile lat {i * TILE_DEG:.1f}..{(i + 1) * TILE_DEG:.1f}  lon {j * TILE_DEG:.1f}..{(j + 1) * TILE_DEG:.1f}")
        else:
            download_bbox(a.name, a.bbox, tuple(a.types.split(",")))
    elif a.cmd == "list":
        for m in list_regions():
            print(f"{m['slug']:<24} {m['name']:<24} {m['ways']:>7} ways {m['size_mb']:>7} MB  "
                  f"types={','.join(m['types'])}  {m['downloaded']}")
    else:
        delete(a.slug)


if __name__ == "__main__":
    main()

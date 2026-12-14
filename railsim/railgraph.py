"""Route along existing railway corridors from OpenStreetMap.

Rail ways are downloaded in tiles covering a buffer around the straight line
between the endpoints, turned into a graph, and searched with A*. The search
is edge-based (state = current node + previous node) so a path may never turn
more than `max_turn_deg` at a node: that stops routes from "turning" 90° at
diamond crossings or reversing through a wye, which trains cannot do.
"""
import heapq
import math
import re
from collections import defaultdict

import numpy as np
from scipy.spatial import cKDTree

from .geo import densify, to_latlon, to_xyz
from .net import check_cancel
from .sources import overpass

EXCLUDED_SERVICE = "yard|siding|spur"  # crossovers are kept so parallel tracks connect


def _tiles(guide_xyz, buffer_m, tile_deg):
    lat, lon = to_latlon(densify(guide_xyz, 2000.0))
    pad_lat = buffer_m / 111_000
    pad_lon = buffer_m / (111_000 * max(0.2, math.cos(math.radians(float(np.mean(lat))))))
    lat0 = math.floor((lat.min() - pad_lat) / tile_deg)
    lat1 = math.floor((lat.max() + pad_lat) / tile_deg)
    lon0 = math.floor((lon.min() - pad_lon) / tile_deg)
    lon1 = math.floor((lon.max() + pad_lon) / tile_deg)
    tree = cKDTree(to_xyz(lat, lon))
    for i in range(lat0, lat1 + 1):
        for j in range(lon0, lon1 + 1):
            s, w = i * tile_deg, j * tile_deg
            n, e = s + tile_deg, w + tile_deg
            corners = to_xyz([s, s, n, n], [w, e, w, e])
            centre = to_xyz(s + tile_deg / 2, w + tile_deg / 2)
            half_diag = np.linalg.norm(corners - centre, axis=1).max()
            if tree.query(centre)[0] <= buffer_m + half_diag:
                yield s, w, n, e


def fetch_rail_ways(guide_xyz, buffer_m=25_000, types=("rail",), tile_deg=0.5, log=print):
    from .regions import cached_ways  # local state/province caches (python -m railsim.regions)
    type_re = "|".join(types)
    all_tiles = list(_tiles(guide_xyz, buffer_m, tile_deg))
    ways, tiles, used = cached_ways(all_tiles, types, tile_deg)
    if used:
        log(f"    using cached rail data: {', '.join(used)}; {len(tiles)} of {len(all_tiles)} tiles still to download")
    for k, (s, w, n, e) in enumerate(tiles, 1):
        log(f"    rail data tile {k}/{len(tiles)} ({s:.1f},{w:.1f})")
        q = (f'[out:json][timeout:180];'
             f'way["railway"~"^({type_re})$"]["service"!~"^({EXCLUDED_SERVICE})$"]'
             f'({s:.4f},{w:.4f},{n:.4f},{e:.4f});out geom;')
        for el in overpass(q).get("elements", []):
            if el.get("type") == "way" and "geometry" in el:
                ways[el["id"]] = el
    return ways


def parse_maxspeed(tags):
    """OSM maxspeed tags -> km/h (lowest of the direction variants), or nan if unknown."""
    vals = []
    for key in ("maxspeed", "maxspeed:forward", "maxspeed:backward"):
        raw = tags.get(key)
        if not raw:
            continue
        for part in re.split(r"[;,]", raw):
            m = re.match(r"\s*(\d+(?:\.\d+)?)\s*(mph)?", part)
            if m:
                vals.append(float(m.group(1)) * (1.609344 if m.group(2) else 1.0))
    return min(vals) if vals else math.nan


class RailGraph:
    def __init__(self, ways):
        index, coords = {}, []
        adj = defaultdict(list)
        self.edge_speed = {}
        for way in ways.values():
            vmax = parse_maxspeed(way.get("tags", {}))
            ids = []
            for nid, g in zip(way["nodes"], way["geometry"]):
                if nid not in index:
                    index[nid] = len(coords)
                    coords.append((g["lat"], g["lon"]))
                ids.append(index[nid])
            for a, b in zip(ids[:-1], ids[1:]):
                if a != b:
                    adj[a].append(b)
                    adj[b].append(a)
                    key = (min(a, b), max(a, b))
                    # fmin ignores nan: keep the lowest known limit of overlapping ways
                    self.edge_speed[key] = float(np.fmin(self.edge_speed.get(key, math.nan), vmax))
        if not coords:
            raise RuntimeError("no railway lines found near this route")
        lat, lon = np.array(coords).T
        self.xyz = to_xyz(lat, lon)
        self.pts = [tuple(p) for p in self.xyz]
        self.adj = adj
        self.tree = cKDTree(self.xyz)

    def _candidates(self, p, radius, k=12):
        d, i = self.tree.query(p, k=min(k, len(self.pts)))
        ok = d <= radius
        if not ok.any():
            ok = d == d.min()
        return {int(n): float(dist) for n, dist, o in zip(i, d, ok) if o}

    def route(self, a_xyz, b_xyz, snap_radius=3000.0, max_turn_deg=35.0, log=print):
        starts = self._candidates(a_xyz, snap_radius)
        goals = self._candidates(b_xyz, snap_radius)
        for name, c in (("start", starts), ("end", goals)):
            if min(c.values()) > snap_radius:
                log(f"    warning: nearest track to the {name} point is {min(c.values()) / 1000:.1f} km away")

        pts, adj = self.pts, self.adj
        bx, by, bz = b_xyz
        cos_lim = math.cos(math.radians(max_turn_deg))

        def h(n):
            x, y, z = pts[n]
            return math.sqrt((x - bx) ** 2 + (y - by) ** 2 + (z - bz) ** 2)

        GOAL = (-2, -2)
        heap = [(d + h(n), d, n, -1) for n, d in starts.items()]
        heapq.heapify(heap)
        best = {(n, -1): d for n, d in starts.items()}
        parent = {}
        pops = 0
        while heap:
            pops += 1
            if pops % 20000 == 0:
                check_cancel()
            _, g, u, p = heapq.heappop(heap)
            if (u, p) == GOAL:
                break
            if best.get((u, p), math.inf) < g:
                continue
            if u in goals:
                gg = g + goals[u]
                if gg < best.get(GOAL, math.inf):
                    best[GOAL] = gg
                    parent[GOAL] = (u, p)
                    heapq.heappush(heap, (gg, gg, -2, -2))
            ux, uy, uz = pts[u]
            if p >= 0:
                px, py, pz = pts[p]
                ix, iy, iz = ux - px, uy - py, uz - pz
                ilen = math.sqrt(ix * ix + iy * iy + iz * iz)
            for v in adj[u]:
                if v == p:
                    continue
                vx, vy, vz = pts[v]
                ox, oy, oz = vx - ux, vy - uy, vz - uz
                olen = math.sqrt(ox * ox + oy * oy + oz * oz)
                if p >= 0 and ilen > 1.0 and olen > 1.0:
                    if (ix * ox + iy * oy + iz * oz) / (ilen * olen) < cos_lim:
                        continue  # turn too sharp for a train
                ng = g + olen
                if ng < best.get((v, u), math.inf):
                    best[(v, u)] = ng
                    parent[(v, u)] = (u, p)
                    heapq.heappush(heap, (ng + h(v), ng, v, u))
        if GOAL not in parent:
            raise RuntimeError("no connected rail path between these points "
                               "(try a larger --rail-buffer, more --rail-types, or --max-turn)")
        path, state = [], parent[GOAL]
        while True:  # walk back to a start state (previous node == -1)
            path.append(state[0])
            if state[1] == -1:
                break
            state = parent[state]
        path.reverse()
        # starts/ends on the track nearest the requested points; speed[i] applies from point i to i+1
        speeds = [self.edge_speed.get((min(a, b), max(a, b)), math.nan) for a, b in zip(path[:-1], path[1:])]
        return self.xyz[path], np.array(speeds + [speeds[-1] if speeds else math.nan])


def rail_route(points_xyz, buffer_m, types, max_turn_deg, log=print):
    """Returns (xyz, maxspeed_kmh per point; nan where OSM has no maxspeed)."""
    ways = fetch_rail_ways(np.asarray(points_xyz), buffer_m, types, log=log)
    log(f"    {len(ways)} rail ways downloaded")
    graph = RailGraph(ways)
    legs = [graph.route(a, b, max_turn_deg=max_turn_deg, log=log)
            for a, b in zip(points_xyz[:-1], points_xyz[1:])]
    xyz = np.vstack([leg[0] for leg in legs])
    speed = np.concatenate([leg[1] for leg in legs])
    known = np.isfinite(speed)
    if known.any():
        lens = np.linalg.norm(np.diff(xyz, axis=0), axis=1)
        frac = lens[known[:-1]].sum() / max(lens.sum(), 1)
        log(f"    OSM maxspeed known on {100 * frac:.0f}% of the path "
            f"({np.nanmin(speed):.0f}-{np.nanmax(speed):.0f} km/h)")
    else:
        log("    no OSM maxspeed tags on this path")
    return xyz, speed

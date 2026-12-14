"""Command line: python -m railsim --help"""
import argparse
import math
import re
import sys
from pathlib import Path

from . import report
from .alignment import MODES, Config, Route, Segment, Stop, build_alignment, load_route
from .geo import parse_latlon
from .simulate import G, GAUGE_MM, simulate
from .train import load_train


def parse_stop(text):
    parts = text.split(",")
    lat, lon = parse_latlon(",".join(parts[:2]))
    dwell = float(parts[2]) if len(parts) > 2 and parts[2] else 120.0
    name = parts[3] if len(parts) > 3 else ""
    return Stop(lat, lon, dwell, name)


def main(argv=None):
    p = argparse.ArgumentParser(prog="railsim", description=(
        "Simulate high-speed rail trip times along freeway medians, existing rail corridors or new lines."))
    p.add_argument("--train", "-t", nargs="+", required=True, help="train XML file(s)")
    src = p.add_argument_group("route (use --route, or --from/--to with --mode)")
    src.add_argument("--route", help="route XML file with one or more segments")
    src.add_argument("--from", dest="start", type=parse_latlon, help="start LAT,LON")
    src.add_argument("--to", dest="end", type=parse_latlon, help="end LAT,LON")
    src.add_argument("--via", action="append", type=parse_latlon, default=[], help="waypoint LAT,LON (repeatable)")
    src.add_argument("--mode", choices=MODES, default="median",
                     help="median: freeway median; rail: existing rail lines; new: straight lines through "
                          "waypoints with curves; file: GeoJSON LineString given by --file")
    src.add_argument("--file", help="GeoJSON LineString (for --mode file)")
    src.add_argument("--stop", action="append", type=parse_stop, default=[],
                     help="intermediate stop LAT,LON[,DWELL_S[,NAME]] (repeatable)")

    c = Config()
    t = p.add_argument_group("track and alignment")
    t.add_argument("--cant", type=float, default=c.cant_mm, help="installed cant, mm (default %(default)s)")
    t.add_argument("--line-speed", type=float, default=None, help="line speed limit, km/h")
    t.add_argument("--design-radius", type=float, default=None,
                   help="curve radius for new lines, m (default: radius that allows the fastest train's top speed)")
    t.add_argument("--smooth", type=float, default=c.smooth_m, help="centreline smoothing, m (default %(default)s)")
    t.add_argument("--curvature-span", type=float, default=c.curvature_span_m,
                   help="half-chord for measuring radius, m (default %(default)s)")
    t.add_argument("--median-max-offset", type=float, default=c.median_max_offset_m,
                   help="max distance the median may sit from the A->B carriageway, m (default %(default)s)")
    t.add_argument("--vertical", choices=("dem", "flat", "capped"), default=c.vertical,
                   help="dem: follow the ground; flat: ignore grades; capped: cut/fill to --max-grade")
    t.add_argument("--max-grade", type=float, default=None,
                   help="max grade %% for --vertical capped (default: lowest train rating)")
    t.add_argument("--rail-buffer", type=float, default=c.rail_buffer_m / 1000,
                   help="km either side of the straight line to search for rail (default %(default)s)")
    t.add_argument("--rail-types", default="rail",
                   help="comma list of OSM railway=* values to route over, e.g. rail,disused (default rail)")
    t.add_argument("--max-turn", type=float, default=c.max_turn_deg,
                   help="max turn at a rail junction node, degrees (default %(default)s)")
    t.add_argument("--ignore-posted-speeds", action="store_true",
                   help="rail mode: ignore the existing line's top speed (OpenRailwayMap/OSM maxspeed); geometry only")
    t.add_argument("--unknown-speed", type=float, default=None,
                   help="rail mode: km/h limit where a line has no maxspeed tag (default: geometry only)")
    t.add_argument("--keep-loops", action="store_true",
                   help="median mode: don't cut ramp loops / out-and-back detours from a leg")
    t.add_argument("--loop-tolerance", type=float, default=c.loop_tolerance_m,
                   help="median mode: the line coming back within this many metres of itself closes a loop "
                        "(default %(default)s)")
    t.add_argument("--use-design-speed", action="store_true", help="run at design rather than operating top speed")

    p.add_argument("--out", default="output", help="output directory (default %(default)s)")
    p.add_argument("--no-plot", action="store_true")
    a = p.parse_args(argv)

    trains = [load_train(f) for f in a.train]
    vtop = max((tr.max_design_kmh if a.use_design_speed else tr.max_operating_kmh) for tr in trains) / 3.6
    dmin = min(tr.max_cant_deficiency_mm for tr in trains)
    design_radius = a.design_radius or vtop ** 2 * GAUGE_MM / (G * (a.cant + dmin))

    cfg = Config(cant_mm=a.cant, line_speed_kmh=a.line_speed or math.inf, design_radius_m=design_radius,
                 smooth_m=a.smooth, curvature_span_m=a.curvature_span, median_max_offset_m=a.median_max_offset,
                 vertical=a.vertical,
                 max_grade_percent=a.max_grade or min(tr.max_grade_percent for tr in trains),
                 rail_buffer_m=a.rail_buffer * 1000, rail_types=tuple(a.rail_types.split(",")),
                 max_turn_deg=a.max_turn, remove_loops=not a.keep_loops,
                 loop_tolerance_m=a.loop_tolerance)

    if a.route:
        route = load_route(a.route)
        route.stops += a.stop
    elif a.mode == "file":
        if not a.file:
            p.error("--mode file needs --file")
        route = Route(Path(a.file).stem, [Segment("file", [], file=a.file)], a.stop)
    else:
        if not (a.start and a.end):
            p.error("give --route, or --from and --to")
        route = Route(f"{a.mode} route", [Segment(a.mode, [a.start, *a.via, a.end])], a.stop)
    for seg in route.segments:
        if a.ignore_posted_speeds:
            seg.existing_speeds = False
        if a.unknown_speed is not None and seg.unknown_speed_kmh is None:
            seg.unknown_speed_kmh = a.unknown_speed

    print(f"Building alignment for {route.name!r}"
          + (f" (new-line design radius {design_radius:.0f} m)" if any(s.mode == "new" for s in route.segments) else ""))
    al = build_alignment(route, cfg)

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9]+", "_", route.name).strip("_") or "route"
    results, texts = [], []
    for tr in trains:
        res = simulate(al, tr, a.use_design_speed)
        results.append(res)
        texts.append(report.summary(al, res, route.name))
        report.write_csv(out / f"{slug}__{tr.id}.csv", al, res)
        print("\n" + texts[-1])
    (out / f"{slug}__summary.txt").write_text("\n\n".join(texts) + "\n")
    report.write_geojson(out / f"{slug}.geojson", al, results)
    if not a.no_plot:
        report.plot(out / f"{slug}.png", al, results, route.name)
    print(f"\nOutputs written to {out.resolve()}/ ({slug}.*)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

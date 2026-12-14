"""Build a route file's corridor (and simulate trains on it) and store the result inside the XML,
in the same <result> element the web page's Export XML writes, so Import XML shows the corridor
and the simulations straight away instead of just the waypoints.

usage: python -m railsim.embed ROUTE.xml [ROUTE.xml ...] [--trains CR400AF.xml ...] [--no-simulate]
                               [--vertical dem|flat|capped] [--cant MM]

The command-line simulator (python -m railsim) ignores the <result> element, so the files keep working there.
Running it again replaces the stored result.
"""
import argparse
import datetime
import json
import re
import sys
from pathlib import Path

from .alignment import load_route
from .server import TRAIN_DIR, build_result, config_from_settings
from .train import load_train

RESULT_RE = re.compile(r"\s*<result\b[^>]*>.*?</result>", re.S)


def embed(path, train_files, simulate=True, settings=None, log=print):
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    route = load_route(path)
    trains = [load_train(f) for f in train_files] if simulate else []
    cfg = config_from_settings(settings or {}, trains)
    result = build_result(route, cfg, trains, bool((settings or {}).get("use_design_speed")), log)
    payload = json.dumps(result, separators=(",", ":")).replace("]]>", "]]]]><![CDATA[>")
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    block = f'\n  <result format="railsim-json" saved="{stamp}"><![CDATA[{payload}]]></result>'
    text = RESULT_RE.sub("", text)
    end = text.rfind("</route>")
    if end < 0:
        raise ValueError(f"{path}: no </route> closing tag")
    text = text[:end].rstrip() + block + "\n" + text[end:]
    path.write_text(text, encoding="utf-8")
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("routes", nargs="+")
    ap.add_argument("--trains", nargs="+", help="train XML files (default: every train in trains/)")
    ap.add_argument("--no-simulate", action="store_true", help="store only the built corridor")
    ap.add_argument("--vertical", choices=["dem", "flat", "capped"], default="dem")
    ap.add_argument("--cant", type=float, default=160)
    a = ap.parse_args(argv)
    trains = [Path(t) if Path(t).exists() else TRAIN_DIR / t for t in a.trains] if a.trains \
        else sorted(TRAIN_DIR.glob("*.xml"))
    settings = {"vertical": a.vertical, "cant_mm": a.cant}
    ok = True
    for r in a.routes:
        print(f"== {r}")
        try:
            res = embed(r, trains, not a.no_simulate, settings, log=lambda m: print("  " + m))
            times = ", ".join(f"{x['name']} {int(x['total_time_s'] // 3600)}:{int(x['total_time_s'] % 3600 // 60):02d}"
                              for x in res["runs"])
            print(f"  stored: {res['km'][-1]:.1f} km{'; ' + times if times else ''}")
        except Exception as e:  # keep going with the other files
            ok = False
            print(f"  ERROR: {e}", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

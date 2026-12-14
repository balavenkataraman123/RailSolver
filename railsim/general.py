"""general.xml: the web interface's overall settings plus the user's train data
(parameter overrides, consists and custom trains). Written by the server; readable and hand-editable.

<general version="1">
  <settings><setting name="snap_radius_m" value="1500"/> ...</settings>
  <overrides><override train="builtin:CR400AF" power_kw="10000"/> ...</overrides>
  <consists><consist id name service_decel_ms2><vehicle ref reversed/> ...</consist></consists>
  <customTrains><train ...>(trains/*.xml schema)</train></customTrains>
</general>
"""
import os
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

from .train import train_from_dict, train_from_element, train_to_element

GENERAL_PATH = Path(os.environ.get("RAILSIM_GENERAL") or Path(__file__).parent.parent / "general.xml")
_LOCK = threading.Lock()

# name: (default, type, description). None as default = empty (automatic).
SETTINGS = {
    # corridor page
    "snap_radius_m": (1500.0, float, "Snapping distance to an existing rail line (m)"),
    "default_dwell_s": (120.0, float, "Dwell time for a new stop (s)"),
    "cant_mm": (160.0, float, "Installed cant (mm)"),
    "vertical": ("dem", str, "Vertical profile: dem | capped | flat"),
    "design_radius_m": (None, float, "New-line curve radius (m); empty = from design speed"),
    "design_speed_kmh": (350.0, float, "Design speed for automatic new-line curve radius (km/h)"),
    "design_cant_deficiency_mm": (90.0, float, "Cant deficiency for the automatic radius (mm)"),
    "max_grade": (None, float, "Max grade for cut/fill (%); empty = 3.0"),
    "smooth_m": (150.0, float, "Centreline smoothing (m)"),
    "rail_buffer_km": (10.0, float, "Rail search buffer (km)"),
    "rail_types": ("rail", str, "OSM railway=* types to route over"),
    "max_turn_deg": (35.0, float, "Max turn at a rail junction (deg)"),
    "time_limit_s": (None, float, "Build time limit (s); empty = none"),
    "loop_tolerance_m": (100.0, float, "Loop tolerance (m)"),
    "remove_loops": (True, bool, "Cut loops inside freeway-median legs"),
    # trains / simulation
    "use_design_speed": (False, bool, "Run trains at design rather than operating top speed"),
    "passenger_mass_kg": (80.0, float, "Mass per passenger incl. luggage (kg), for consists"),
    "load_factor": (1.0, float, "Share of seats occupied, for consists"),
    "consist_decel_ms2": (0.5, float, "Default service braking rate for consists (m/s2)"),
    "selected_trains": ("builtin:CR400AF,builtin:AveliaLiberty,builtin:AmericanPioneer220", str,
                        "Trains selected on the simulation page"),
}


def _conv(name, raw):
    default, typ, _ = SETTINGS.get(name, (None, str, ""))
    if raw in (None, ""):
        return None
    if typ is bool:
        return raw if isinstance(raw, bool) else str(raw).lower() in ("1", "true", "yes", "on")
    if typ is float:
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default
    return str(raw)


def _ov_val(v):
    if v in ("true", "false"):
        return v == "true"
    try:
        return float(v)
    except ValueError:
        return v


def defaults():
    return {"settings": {k: v[0] for k, v in SETTINGS.items()}, "overrides": {}, "consists": [],
            "custom_trains": []}


def _attr_val(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return f"{v:.10g}"
    return str(v)


def load():
    data = defaults()
    if not GENERAL_PATH.exists():
        return data
    root = ET.parse(GENERAL_PATH).getroot()
    for s in root.iterfind("settings/setting"):
        n = s.get("name")
        if n:
            data["settings"][n] = _conv(n, s.get("value"))
    for o in root.iterfind("overrides/override"):
        key = o.get("train")
        if key:
            data["overrides"][key] = {k: _ov_val(v) for k, v in o.attrib.items() if k != "train"}
    for c in root.iterfind("consists/consist"):
        d = {k: v for k, v in c.attrib.items()}
        for k in ("service_decel_ms2",):
            if k in d:
                d[k] = float(d[k])
        d["vehicles"] = [{"ref": v.get("ref"), "reversed": v.get("reversed") == "true"} for v in c.iterfind("vehicle")]
        data["consists"].append(d)
    for t in root.iterfind("customTrains/train"):
        data["custom_trains"].append(train_from_element(t, "general.xml custom train").to_dict())
    return data


def save(data):
    root = ET.Element("general", {"version": "1"})
    root.append(ET.Comment(" railsim overall settings and train data, written by the web interface. "
                           "Edit by hand only while the server is stopped. "))
    st = ET.SubElement(root, "settings")
    for k, v in data["settings"].items():
        el = ET.SubElement(st, "setting", {"name": k, "value": "" if v is None else _attr_val(v)})
        if k in SETTINGS:
            el.set("description", SETTINGS[k][2])
    ov = ET.SubElement(root, "overrides")
    for key, d in data["overrides"].items():
        if d:
            ET.SubElement(ov, "override", {"train": key, **{k: _attr_val(v) for k, v in d.items()}})
    cs = ET.SubElement(root, "consists")
    for c in data["consists"]:
        el = ET.SubElement(cs, "consist", {k: _attr_val(v) for k, v in c.items()
                                           if k != "vehicles" and v not in (None, "")})
        for v in c.get("vehicles", []):
            ET.SubElement(el, "vehicle", {"ref": v["ref"], "reversed": _attr_val(bool(v.get("reversed")))})
    ct = ET.SubElement(root, "customTrains")
    for t in data["custom_trains"]:
        ct.append(train_to_element(train_from_dict(t)))
    ET.indent(root, "  ")
    tmp = GENERAL_PATH.with_suffix(".xml.tmp")
    tmp.write_text('<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n",
                   encoding="utf-8")
    tmp.replace(GENERAL_PATH)


def get():
    with _LOCK:
        data = load()
        if not GENERAL_PATH.exists():
            save(data)
        return data


def update(patch):
    """Merge a partial update: settings are merged key by key; overrides merged per train
    (an empty dict removes one); consists and custom_trains replace the stored lists."""
    with _LOCK:
        data = load()
        for k, v in (patch.get("settings") or {}).items():
            data["settings"][k] = _conv(k, v)
        for k, v in (patch.get("overrides") or {}).items():
            if v:
                data["overrides"][k] = {a: (b if isinstance(b, (bool, str)) else float(b)) for a, b in v.items()
                                        if b not in (None, "") and a != "te_curve"}
            else:
                data["overrides"].pop(k, None)
        if "consists" in patch:
            data["consists"] = list(patch["consists"])
        if "custom_trains" in patch:
            for t in patch["custom_trains"]:
                train_from_dict(t)  # validate before writing
            data["custom_trains"] = list(patch["custom_trains"])
        save(data)
        return data

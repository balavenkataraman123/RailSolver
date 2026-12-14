"""Train performance model loaded from XML (see trains/*.xml for the schema).

The same <train> element is used in trains/*.xml, in general.xml (custom trains) and, as a JSON dict
with the field names of Train, by the web interface."""
import json
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field, fields

import numpy as np

DIESEL_DENSITY_KG_L = 0.84
HEP_ALTERNATOR_EFF = 0.93


def _f(el, attr, default=None):
    if el is None or el.get(attr) in (None, ""):
        if default is None:
            raise ValueError(f"missing required attribute {attr!r}")
        return default
    return float(el.get(attr))


@dataclass
class Train:
    id: str
    name: str
    length_m: float
    tare_t: float
    payload_t: float
    rotational_factor: float
    max_operating_kmh: float
    max_design_kmh: float
    power_kw: float
    max_tractive_effort_kn: float
    service_decel_ms2: float
    davis_a_kn: float
    davis_b_kn_per_kmh: float
    davis_c_kn_per_kmh2: float
    max_cant_deficiency_mm: float
    tilting: bool
    max_grade_percent: float
    te_curve: list = field(default_factory=list)  # [(v_kmh, kN), ...] optional override
    source: str = ""
    cars: int = 0
    seats: int = 0
    power_source: str = "electric"   # electric | diesel (diesel: energy is shown as litres of fuel)
    transmission_efficiency: float = 0.82  # diesel: engine output -> power at the wheel
    sfc_g_per_kwh: float = 215.0           # diesel: specific fuel consumption of the engine(s)
    hep_kw: float = 0.0                    # diesel: head-end (hotel) power drawn from the engine(s), whole trip
    category: str = ""       # hsr | commuter | ...: how the web UI groups built-in trains
    family: str = ""         # trains of one family (e.g. 8- and 16-car CR400AF) are shown as one choice
    variant: str = ""
    appearance: dict = field(default_factory=dict)  # thumbnail drawing hints, no effect on the physics

    @property
    def mass_kg(self):
        return (self.tare_t + self.payload_t) * 1000.0

    @property
    def effective_mass_kg(self):
        return self.mass_kg * self.rotational_factor

    def tractive_effort_n(self, v_ms):
        """Maximum tractive effort at the wheel (N) at speed v (m/s)."""
        if self.te_curve:
            v, f = np.array(self.te_curve).T
            return float(np.interp(v_ms * 3.6, v, f)) * 1000.0
        return min(self.max_tractive_effort_kn * 1000.0, self.power_kw * 1000.0 / max(v_ms, 0.1))

    def resistance_n(self, v_ms):
        """Davis running resistance on straight, level track (N)."""
        v = v_ms * 3.6
        return (self.davis_a_kn + self.davis_b_kn_per_kmh * v + self.davis_c_kn_per_kmh2 * v * v) * 1000.0

    @property
    def is_diesel(self):
        return self.power_source == "diesel"

    def diesel_litres(self, wheel_kwh, time_s):
        """Fuel for wheel_kwh of traction work plus head-end power over time_s (arrays or scalars)."""
        engine_kwh = np.asarray(wheel_kwh) / max(self.transmission_efficiency, 0.05) \
            + self.hep_kw * np.asarray(time_s) / 3600.0 / HEP_ALTERNATOR_EFF
        return engine_kwh * self.sfc_g_per_kwh / 1000.0 / DIESEL_DENSITY_KG_L

    def to_dict(self):
        d = asdict(self)
        d["te_curve"] = [list(p) for p in self.te_curve]
        return d


_FLOATS = {f.name for f in fields(Train) if f.type in (float, "float")}
_INTS = {"cars", "seats"}
_STRS = {"power_source"}


def train_from_dict(d):
    """JSON dict (field names of Train) -> Train. Missing optional fields get defaults."""
    kw = {}
    for f in fields(Train):
        if f.name not in d or d[f.name] in (None, ""):
            continue
        v = d[f.name]
        if f.name in _STRS:
            v = str(v)
        elif f.name in _FLOATS:
            v = float(v)
        elif f.name in _INTS:
            v = int(float(v))
        elif f.name == "tilting":
            v = v if isinstance(v, bool) else str(v).lower() == "true"
        elif f.name == "te_curve":
            v = sorted((float(a), float(b)) for a, b in v)
        kw[f.name] = v
    kw.setdefault("id", "train")
    kw.setdefault("name", kw["id"])
    kw.setdefault("payload_t", 0.0)
    kw.setdefault("rotational_factor", 1.06)
    kw.setdefault("tilting", False)
    kw.setdefault("max_grade_percent", 3.5)
    if kw.get("power_source") not in (None, "electric", "diesel"):
        raise ValueError(f"power_source must be electric or diesel, not {kw['power_source']!r}")
    if "max_operating_kmh" in kw:
        kw.setdefault("max_design_kmh", kw["max_operating_kmh"])
    try:
        return Train(**kw)
    except TypeError as e:
        raise ValueError(f"train {kw.get('name')!r}: {e}") from None


def train_from_element(root, where="train"):
    if root.tag != "train":
        raise ValueError(f"{where}: root element must be <train>")
    g = root.find
    curve = [(_f(p, "v_kmh"), _f(p, "force_kn")) for p in root.iterfind("traction/curve/point")]
    cons = g("consist")
    app = g("appearance")
    return Train(
        id=root.get("id", str(where)),
        name=root.get("name", root.get("id", str(where))),
        length_m=_f(cons, "length_m"),
        tare_t=_f(g("mass"), "tare_t"),
        payload_t=_f(g("mass"), "payload_t", 0.0),
        rotational_factor=_f(g("mass"), "rotational_factor", 1.06),
        max_operating_kmh=_f(g("speed"), "max_operating_kmh"),
        max_design_kmh=_f(g("speed"), "max_design_kmh", _f(g("speed"), "max_operating_kmh")),
        power_kw=_f(g("traction"), "power_kw"),
        max_tractive_effort_kn=_f(g("traction"), "max_tractive_effort_kn"),
        service_decel_ms2=_f(g("braking"), "service_decel_ms2"),
        davis_a_kn=_f(g("resistance"), "a_kn"),
        davis_b_kn_per_kmh=_f(g("resistance"), "b_kn_per_kmh"),
        davis_c_kn_per_kmh2=_f(g("resistance"), "c_kn_per_kmh2"),
        max_cant_deficiency_mm=_f(g("curving"), "max_cant_deficiency_mm"),
        tilting=(g("curving").get("tilting", "false").lower() == "true"),
        max_grade_percent=_f(g("limits"), "max_grade_percent", 3.5),
        te_curve=sorted(curve),
        source=(g("notes").text or "").strip() if g("notes") is not None else "",
        power_source=g("traction").get("source", "electric"),
        transmission_efficiency=_f(g("traction"), "transmission_efficiency", 0.82),
        sfc_g_per_kwh=_f(g("traction"), "sfc_g_per_kwh", 215.0),
        hep_kw=_f(g("traction"), "hep_kw", 0.0),
        cars=int(_f(cons, "cars", 0)),
        seats=int(_f(cons, "seats", 0)),
        category=root.get("category", ""),
        family=root.get("family", ""),
        variant=root.get("variant", ""),
        appearance={k: (json.loads(v) if v[:1] in "[{" else v) for k, v in app.attrib.items()} if app is not None else {},
    )


def load_train(path):
    return train_from_element(ET.parse(path).getroot(), str(path))


def _num(x):
    return f"{x:.6g}" if isinstance(x, float) else str(x)


def train_to_element(t):
    """Train -> <train> element in the trains/*.xml schema."""
    root = ET.Element("train", {"id": t.id, "name": t.name})
    if t.category:
        root.set("category", t.category)
    if t.family:
        root.set("family", t.family)
    if t.variant:
        root.set("variant", t.variant)
    if t.source:
        ET.SubElement(root, "notes").text = t.source
    cons = {"length_m": _num(t.length_m)}
    if t.cars:
        cons["cars"] = str(t.cars)
    if t.seats:
        cons["seats"] = str(t.seats)
    ET.SubElement(root, "consist", cons)
    ET.SubElement(root, "mass", {"tare_t": _num(t.tare_t), "payload_t": _num(t.payload_t),
                                 "rotational_factor": _num(t.rotational_factor)})
    ET.SubElement(root, "speed", {"max_operating_kmh": _num(t.max_operating_kmh),
                                  "max_design_kmh": _num(t.max_design_kmh)})
    tr = ET.SubElement(root, "traction", {"power_kw": _num(t.power_kw),
                                          "max_tractive_effort_kn": _num(t.max_tractive_effort_kn)})
    if t.is_diesel:
        tr.set("source", "diesel")
        tr.set("transmission_efficiency", _num(t.transmission_efficiency))
        tr.set("sfc_g_per_kwh", _num(t.sfc_g_per_kwh))
        tr.set("hep_kw", _num(t.hep_kw))
    if t.te_curve:
        c = ET.SubElement(tr, "curve")
        for v, f in t.te_curve:
            ET.SubElement(c, "point", {"v_kmh": _num(float(v)), "force_kn": _num(float(f))})
    ET.SubElement(root, "braking", {"service_decel_ms2": _num(t.service_decel_ms2)})
    ET.SubElement(root, "resistance", {"a_kn": _num(t.davis_a_kn), "b_kn_per_kmh": _num(t.davis_b_kn_per_kmh),
                                       "c_kn_per_kmh2": _num(t.davis_c_kn_per_kmh2)})
    ET.SubElement(root, "curving", {"max_cant_deficiency_mm": _num(t.max_cant_deficiency_mm),
                                    "tilting": "true" if t.tilting else "false"})
    ET.SubElement(root, "limits", {"max_grade_percent": _num(t.max_grade_percent)})
    if t.appearance:
        ET.SubElement(root, "appearance", {k: v if isinstance(v, str) else json.dumps(v, separators=(",", ":"))
                                           for k, v in t.appearance.items()})
    return root


def train_to_xml(t):
    root = train_to_element(t)
    ET.indent(root, "  ")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<!-- railsim train definition; see trains/CR400AF.xml '
            'for the schema. -->\n' + ET.tostring(root, encoding="unicode") + "\n")

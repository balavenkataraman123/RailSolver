"""Train performance model loaded from XML (see trains/*.xml for the schema)."""
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import numpy as np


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


def load_train(path):
    root = ET.parse(path).getroot()
    if root.tag != "train":
        raise ValueError(f"{path}: root element must be <train>")
    g = root.find
    curve = [(_f(p, "v_kmh"), _f(p, "force_kn")) for p in root.iterfind("traction/curve/point")]
    return Train(
        id=root.get("id", str(path)),
        name=root.get("name", root.get("id", str(path))),
        length_m=_f(g("consist"), "length_m"),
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
    )

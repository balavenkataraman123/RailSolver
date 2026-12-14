"""Geometry on a spherical Earth using Earth-centred (ECEF) coordinates in metres.

Working in 3-D Cartesian space avoids map-projection distortion on long routes;
over the short chords used here (metres to a few km) chord ~= arc length.
"""
import numpy as np
from scipy.ndimage import gaussian_filter1d

R_EARTH = 6371008.8


def to_xyz(lat, lon):
    lat = np.radians(np.asarray(lat, float))
    lon = np.radians(np.asarray(lon, float))
    return R_EARTH * np.stack(
        [np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)], axis=-1)


def to_latlon(xyz):
    xyz = np.asarray(xyz, float)
    n = xyz / np.linalg.norm(xyz, axis=-1, keepdims=True)
    return np.degrees(np.arcsin(np.clip(n[..., 2], -1, 1))), np.degrees(np.arctan2(n[..., 1], n[..., 0]))


def to_sphere(xyz):
    return xyz * (R_EARTH / np.linalg.norm(xyz, axis=-1, keepdims=True))


def seg_lengths(xyz):
    return np.linalg.norm(np.diff(xyz, axis=0), axis=1)


def cumdist(xyz):
    return np.concatenate([[0.0], np.cumsum(seg_lengths(xyz))])


def dedupe(xyz, tol=0.01):
    keep = np.concatenate([[True], seg_lengths(xyz) > tol])
    return xyz[keep]


def densify(xyz, step):
    """Insert great-circle points so no segment is longer than `step` metres."""
    xyz = dedupe(xyz)
    out = [xyz[:1]]
    for a, b, d in zip(xyz[:-1], xyz[1:], seg_lengths(xyz)):
        n = int(np.ceil(d / step))
        if n > 1:
            t = np.linspace(0, 1, n + 1)[1:, None]
            out.append(to_sphere(a + (b - a) * t))  # linear then re-project = slerp for short chords
        else:
            out.append(b[None])
    return np.concatenate(out)


def resample(xyz, step):
    """Uniformly resample a polyline every `step` metres along its length."""
    xyz = densify(xyz, 1000.0)
    s = cumdist(xyz)
    n = max(2, int(np.ceil(s[-1] / step)) + 1)
    t = np.linspace(0, s[-1], n)
    return to_sphere(np.stack([np.interp(t, s, xyz[:, k]) for k in range(3)], axis=1))


def smooth(xyz, sigma_samples):
    if sigma_samples <= 0:
        return xyz
    return to_sphere(gaussian_filter1d(xyz, sigma_samples, axis=0, mode="nearest"))


def curve_radius(xyz, k):
    """Radius (m) of the circle through points i-k, i, i+k. Straight track gives inf."""
    n = len(xyz)
    i = np.arange(n)
    a, b, c = xyz[np.clip(i - k, 0, n - 1)], xyz, xyz[np.clip(i + k, 0, n - 1)]
    ab = np.linalg.norm(b - a, axis=1)
    bc = np.linalg.norm(c - b, axis=1)
    ca = np.linalg.norm(a - c, axis=1)
    cross2 = np.linalg.norm(np.cross(b - a, c - a), axis=1)  # = 2 * triangle area
    with np.errstate(divide="ignore", invalid="ignore"):
        r = ab * bc * ca / (2 * cross2)
    r[~np.isfinite(r) | (ab == 0) | (bc == 0)] = np.inf
    return r


def parse_latlon(text):
    lat, lon = (float(x) for x in str(text).replace(" ", "").split(",")[:2])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError(f"bad coordinate {text!r} (expected LAT,LON)")
    return lat, lon

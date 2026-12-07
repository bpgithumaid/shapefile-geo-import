"""Ground vs grid coordinates (contract §10 `suspected_ground_coordinate`).

Surveyors sometimes export GROUND coordinates (grid / combined scale factor, CSF ~0.9997 in Alberta,
scaled about the projection origin) under a plain grid .prj. Shapes change by only ~0.03%, so every
other check passes, but each lot lands northing x (1/CSF - 1) too far north: ~1.6 km in Calgary.

The only reliable witness is a neighbour already on the platform: an adjacent phase shares lot corners
with the new one. `check` looks for the factor s that makes the drawing's vertices land on the
neighbour's vertices. Each (drawing vertex v, neighbour vertex r) pair lying on the ray from the origin
through v votes for s = v.r / |v|^2; the true factor collects many votes, chance pairs do not.
Escalates when that factor is not 1. It never corrects: `apply_scale` (--ground-scale) does, on request.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import shapely

from . import crs as crsmod
from .io import Layer
from .spatial import reproject

S_RANGE = (0.999, 1.001)  # grid / file factors searched (CSF in AB / SK / MB / BC markets ~0.9995-1.0000)
RAY_TOL = 0.02  # m — neighbour vertex this close to the ray origin->v votes
BIN = 1e-7  # vote histogram bin (~0.6 m of northing at 5.7e6 m)
MATCH_TOL = 0.05  # m — a scaled vertex this close to a neighbour vertex is a shared corner
MIN_SHARED = 4  # shared corners needed before a factor counts as evidence
# m — a ground export moves lots by hundreds of metres; adjacent phases legitimately differ by decimetres
# (Key Ranch Ph3 grid vs Ph2: 0.18 m, the client's CSF rounded to 6 places)
MIN_SHIFT = 2.0


def apply_scale(layers: list[Layer], k: float, working: int) -> tuple[list[Layer], dict]:
    """--ground-scale K: grid = file x CSF about (0, 0) of each layer's own CRS.
    K < 1 is the CSF itself; K > 1 is read as ground/grid (CSF = 1/K)."""
    if not (S_RANGE[0] < k < S_RANGE[1]) or k == 1:
        raise ValueError(f"--ground-scale {k} is not a combined scale factor (expected {S_RANGE[0]}-{S_RANGE[1]}, not 1)")
    csf = k if k < 1 else 1 / k
    out = []
    for l in layers:
        srid = l.srid or working
        if not crsmod.is_projected_metres(srid):
            raise ValueError(f"--ground-scale needs projected coordinates; layer {l.name} is EPSG:{srid}")
        out.append(Layer(**{**l.__dict__, "geoms": shapely.transform(l.geoms, lambda xy: xy * csf)}))
    return out, {"given": k, "csf": round(csf, 10), "origin": [0, 0],
                 "rule": "grid = file x csf about the projection origin", "layers": [l.name for l in layers]}


def check(layers: list[Layer], adjacent: list[str], working: int) -> dict:
    """Best grid/file factor against the adjacent phases' platform parcels, with its evidence."""
    from .compare import _load_reference  # same readers as --compare (table_*.csv hex EWKB, .gpkg)

    carriers = [l for l in layers if l.geometry_type in ("polygon", "line")]
    src = (carriers[0].srid if carriers else None) or working
    res: dict = {"adjacent": adjacent, "crs": src}
    if not carriers or not crsmod.is_projected_metres(src):
        res["note"] = "no projected polygon / line layer to check"
        return res
    v = _vertices([reproject(l.geoms, l.srid or working, src) for l in carriers])
    ref = [g for p in adjacent for *_, g in _load_reference(Path(p))]
    # platform parcels are stored in the old convention (NAD83 values labelled 4326): read them without the shift
    r = _vertices([reproject(np.array([shapely.force_2d(g) for g in ref], dtype=object), 4326, src, legacy=True)]) if ref else np.empty((0, 2))
    lo, hi = v.min(0) * S_RANGE[0], v.max(0) * S_RANGE[1]  # (v > 0 in every market's projected CRS)
    r = r[np.all((r >= np.minimum(lo, hi) - 1) & (r <= np.maximum(lo, hi) + 1), axis=1)]
    res.update(drawing_vertices=len(v), adjacent_vertices=len(r), shared_corners_unscaled=_shared(v, r))
    votes = _votes(v, r)
    if len(votes) < MIN_SHARED:
        res["note"] = "the adjacent parcels share too few corners with this drawing to test ground vs grid"
        return res
    bins = np.round(votes / BIN).astype(np.int64)
    u, c = np.unique(bins, return_counts=True)
    near = np.array([c[np.abs(u - b) <= 1].sum() for b in u])  # count a peak split across two bins once
    peak = u[np.argmax(near)] * BIN
    s = float(np.median(votes[np.abs(votes - peak) <= 1.5 * BIN]))
    c0 = v.mean(0)
    res.update(factor=round(s, 8), inverse=round(1 / s, 8), shared_corners_at_factor=_shared(v * s, r),
               shift_m=[round(float(d), 2) for d in c0 * (s - 1)])
    res["suspected"] = bool(res["shared_corners_at_factor"] >= max(MIN_SHARED, 2 * res["shared_corners_unscaled"] + 1)
                            and float(np.hypot(*(c0 * (s - 1)))) > MIN_SHIFT)
    return res


def _vertices(geom_arrays) -> np.ndarray:
    xy = np.vstack([shapely.get_coordinates(g) for g in geom_arrays if len(g)] or [np.empty((0, 2))])
    return np.unique(np.round(xy, 3), axis=0)


def _votes(v: np.ndarray, r: np.ndarray, chunk: int = 512) -> np.ndarray:
    out = []
    for i in range(0, len(v), chunk):
        vc = v[i:i + chunk]
        s = (vc @ r.T) / (vc * vc).sum(1)[:, None]
        a, b = np.nonzero((s > S_RANGE[0]) & (s < S_RANGE[1]))
        sp = s[a, b]
        ok = np.hypot(*(r[b] - sp[:, None] * vc[a]).T) < RAY_TOL
        out.append(sp[ok])
    return np.concatenate(out) if out else np.empty(0)


def _shared(v: np.ndarray, r: np.ndarray) -> int:
    if not len(v) or not len(r):
        return 0
    tree = shapely.STRtree(shapely.points(r))
    return int(len(np.unique(tree.query(shapely.points(v), predicate="dwithin", distance=MATCH_TOL)[0])))

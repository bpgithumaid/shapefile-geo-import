"""In-memory geometry engine. Port of src/geo/spatial.ts (JSTS -> shapely, proj4 -> pyproj).

All metre-tolerant math runs in the working CRS; 4326 is emit-only (§8).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import shapely
from shapely import STRtree

from .crs import transformer

# Parts smaller than this (m²) after MakeValid are numerical noise from the repair, not lots.
MIN_PART_AREA = 0.01


def reproject(geoms: np.ndarray, src: int, dst: int, legacy: bool = False) -> np.ndarray:
    """legacy=True: 4326 data in the old platform convention (NAD83 values, no datum shift)."""
    if src == dst:
        return geoms
    tr = transformer(src, dst, legacy)

    def fn(xy: np.ndarray) -> np.ndarray:
        x, y = tr.transform(xy[:, 0], xy[:, 1])
        return np.column_stack([x, y])

    return shapely.transform(geoms, fn)


@dataclass
class Parcel:
    pid: int
    geom: shapely.Geometry  # working CRS, single-part Polygon
    props: dict = field(default_factory=dict)
    source_fid: int | None = None
    lot: str | None = None
    block: str | None = None
    plan: str | None = None
    status: str = "built"  # emitted | dropped:<reason>


def polygonize_count(geoms: np.ndarray) -> int:
    """Trial-polygonize raw linework (no noding) — §5a / §9a detection."""
    return len(shapely.get_parts(shapely.polygonize(geoms)))


def construct(geoms_working: np.ndarray, props: list[dict], state: str, snap_tol: float) -> list[Parcel]:
    """§9a conditional construction -> single-part polygons in working CRS."""
    parcels: list[Parcel] = []
    if state == "closed_polygons":
        for fid, (g, p) in enumerate(zip(geoms_working, props)):
            valid = shapely.make_valid(g)
            for part in shapely.get_parts(valid):
                for poly in _polygons(part):
                    if poly.area >= MIN_PART_AREA:
                        parcels.append(Parcel(pid=len(parcels) + 1, geom=poly, props=p, source_fid=fid))
        return parcels

    collected = shapely.unary_union(geoms_working)
    if state == "defective_lines":
        collected = shapely.set_precision(collected, grid_size=snap_tol)
    noded = shapely.unary_union(collected)
    for poly in shapely.get_parts(shapely.polygonize(shapely.get_parts(noded))):
        if not poly.is_empty and poly.area >= MIN_PART_AREA:
            parcels.append(Parcel(pid=len(parcels) + 1, geom=poly))
    return parcels


def _polygons(g):
    t = g.geom_type
    if t == "Polygon":
        return [g] if not g.is_empty else []
    if t in ("MultiPolygon", "GeometryCollection"):
        return [x for sub in shapely.get_parts(g) for x in _polygons(sub)]
    return []


def containment(parcels: list[Parcel], points_working: np.ndarray) -> list[tuple[int, int]]:
    """(point index, parcel index) pairs where the parcel strictly contains the point (ST_Contains)."""
    if not parcels or len(points_working) == 0:
        return []
    tree = STRtree([p.geom for p in parcels])
    pt_idx, parcel_idx = tree.query(points_working, predicate="within")
    return list(zip(pt_idx.tolist(), parcel_idx.tolist()))


def adjacency_pairs(parcels: list[Parcel], gap: float, min_shared: float) -> list[tuple[int, int]]:
    """§7a.3 edge adjacency: a's boundary runs within `gap` of b for more than `min_shared` metres.

    Survey-exported neighbours often share edges that are nearly (not exactly) collinear, so an exact
    boundary intersection returns points, not a line. The gap tolerance absorbs that (contract open
    item); min_shared keeps corner-touch from counting as adjacency.
    """
    geoms = [p.geom for p in parcels]
    if not geoms:
        return []
    tree = STRtree(geoms)
    a_idx, b_idx = tree.query(geoms, predicate="dwithin", distance=gap)
    keep = a_idx < b_idx
    a_idx, b_idx = a_idx[keep], b_idx[keep]
    if len(a_idx) == 0:
        return []
    arr = np.empty(len(geoms), dtype=object)
    arr[:] = geoms
    shared = shapely.length(shapely.intersection(shapely.boundary(arr[a_idx]), shapely.buffer(arr[b_idx], gap)))
    return [(parcels[a].pid, parcels[b].pid) for a, b, s in zip(a_idx, b_idx, shared) if s > min_shared]


def to_ewkb_4326(geoms_working: list, working: int) -> tuple[list[str], np.ndarray]:
    g4326 = reproject(np.array(geoms_working, dtype=object), working, 4326)
    g4326 = shapely.set_srid(g4326, 4326)
    hexes = shapely.to_wkb(g4326, hex=True, include_srid=True, output_dimension=2)
    return [h.upper() for h in hexes], g4326

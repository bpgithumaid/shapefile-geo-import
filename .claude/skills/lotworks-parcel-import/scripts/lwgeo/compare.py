"""Compare emitted parcels to a reference output (prior LotWorks table_*.csv / .gpkg).

Matches on (lot, block); reports key-set differences and shape agreement (IoU in the working CRS).
Phase is ignored: reference tables format it inconsistently.
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import numpy as np
import shapely

from .inspect import BLOCK_NAME, LOT_NAME
from .io import read_layers
from .spatial import reproject

GEOM_COLS = ("the_geom", "geom", "wkb_geometry", "geometry")


def _load_reference(path: Path) -> list[tuple[str, str, shapely.Geometry]]:
    if path.suffix.lower() == ".csv":
        csv.field_size_limit(sys.maxsize)
        rows = []
        with path.open(newline="", encoding="utf-8-sig") as fh:
            for rec in csv.DictReader(fh):
                rec = {k.strip().lower(): (v or "").strip() for k, v in rec.items() if k}
                gcol = next((c for c in GEOM_COLS if rec.get(c)), None)
                lc = next((c for c in rec if LOT_NAME.match(c)), None)
                bc = next((c for c in rec if BLOCK_NAME.match(c)), None)
                if not gcol or not lc or not rec.get(lc):
                    continue
                g = shapely.from_wkb(bytes.fromhex(rec[gcol]))
                rows.append((rec[lc], rec.get(bc, "") if bc else "", g))
        return rows
    rows = []
    for lyr in read_layers(path):
        lf = next((f for f in lyr.fields if LOT_NAME.match(f)), None)
        bf = next((f for f in lyr.fields if BLOCK_NAME.match(f)), None)
        g = reproject(lyr.geoms, lyr.srid or 4326, 4326)
        rows += [(p.get(lf, ""), p.get(bf, ""), gg) for p, gg in zip(lyr.props, g) if lf and p.get(lf)]
    return rows


def _norm(v: str) -> str:
    v = (v or "").strip()
    return (v.lstrip("0") or "0") if v.isdigit() else v.upper()


def compare(parcels_geojson: str | Path, reference: str | Path, working: int) -> dict:
    ours = json.loads(Path(parcels_geojson).read_text())["features"]
    ref = _load_reference(Path(reference))
    o_by = {(_norm(f["properties"]["lot"]), _norm(f["properties"]["block"])): shapely.from_geojson(json.dumps(f["geometry"])) for f in ours}
    r_by: dict = {}
    for lot, blk, g in ref:
        k = (_norm(lot), _norm(blk))
        r_by[k] = shapely.union(r_by[k], g) if k in r_by else g
    common = sorted(set(o_by) & set(r_by))
    ious = []
    low = []
    for k in common:
        a = reproject(np.array([o_by[k]], dtype=object), 4326, working)[0]
        b = reproject(np.array([shapely.force_2d(r_by[k])], dtype=object), 4326, working)[0]
        b = shapely.make_valid(b)
        inter = shapely.area(shapely.intersection(a, b))
        uni = shapely.area(shapely.union(a, b))
        iou = inter / uni if uni else 0.0
        ious.append(iou)
        if iou < 0.95:
            low.append({"lot": k[0], "block": k[1], "iou": round(iou, 3)})
    only_ours = sorted(set(o_by) - set(r_by))
    only_ref = sorted(set(r_by) - set(o_by))
    arr = np.array(ious) if ious else np.array([0.0])
    return {
        "reference": str(reference),
        "ours": len(o_by), "reference_keys": len(r_by), "matched_keys": len(common),
        "only_ours": [f"{a}/{b}" for a, b in only_ours[:30]], "only_reference": [f"{a}/{b}" for a, b in only_ref[:30]],
        "iou_min": round(float(arr.min()), 4), "iou_median": round(float(np.median(arr)), 4),
        "iou_below_0.95": low[:30],
        "verdict": "match" if common and not only_ours and not only_ref and not low else "differs",
    }

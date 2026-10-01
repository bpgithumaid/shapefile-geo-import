"""§5a layer-role resolution + carrier (§9), block branch (§7a), input state (§9a).
Port of src/geo/layers.ts.

Deviations from the TS, each closing a silent-guess path the contract forbids:
  - two point layers resolving to the same role -> escalate (TS: last one wins silently);
  - a point layer carrying neither the lot nor the block field gets no role
    (TS: defaulted to block_points, which could route into connectivity);
  - field labels match case-insensitively per layer ("Lot" == "LOT").
"""
from __future__ import annotations

from .io import Layer
from .spatial import polygonize_count


def field_of(layer: Layer, label: str | None) -> str | None:
    """Actual field name on this layer for a mapping label (case-insensitive)."""
    if not label:
        return None
    for f in layer.fields:
        if f.lower() == label.lower():
            return f
    return None


def values(layer: Layer, label: str | None) -> list[str | None]:
    f = field_of(layer, label)
    return [p.get(f) for p in layer.props] if f else [None] * layer.count


def distinct(layer: Layer, label: str | None) -> set[str]:
    return {v for v in values(layer, label) if v is not None}


def _overlap(vals: set[str], target: set[str]) -> float:
    return sum(1 for v in vals if v in target) / len(vals) if vals else 0.0


def _escalate(msg: str, **ctx) -> dict:
    f = {"disposition": "escalate", "zone": "front_gate", "code": "layer_role_ambiguity", "message": msg}
    if ctx:
        f["context"] = ctx
    return f


def resolve_roles(layers: list[Layer], mapping: dict, sheet: list[dict]) -> dict:
    """Returns {"by_role": {role: Layer}, "resolved": [...], "finding": escalate|None}."""
    by_role: dict[str, Layer] = {}
    resolved: list[dict] = []
    polys = [l for l in layers if l.geometry_type == "polygon"]
    lines = [l for l in layers if l.geometry_type == "line"]
    points = [l for l in layers if l.geometry_type == "point"]
    sheet_lots = {r["lot"] for r in sheet}
    sheet_blocks = {r["block"] for r in sheet}

    def rl(layer, role, by):
        by_role[role] = layer
        resolved.append({"layer": layer.name, "geometry_type": layer.geometry_type, "role": role, "resolved_by": by})

    # 1/3. parcel carrier: the polygon layer, else a line layer (§9a)
    if len(polys) == 1:
        rl(polys[0], "parcel_polygon", "geometry_type")
    elif len(polys) > 1:
        carriers = [p for p in polys if distinct(p, mapping["lot"])]
        if len(carriers) == 1:
            rl(carriers[0], "parcel_polygon", "cardinality_match")
        else:
            return {"by_role": by_role, "resolved": resolved,
                    "finding": _escalate("multiple polygon layers could be the parcel carrier",
                                         candidates=[p.name for p in (carriers or polys)])}
    elif lines:
        line = _pick_line_layer(lines, len(sheet))
        if line is None:
            return {"by_role": by_role, "resolved": resolved,
                    "finding": _escalate("cannot pick the parcel-boundary line layer (ambiguous reconcile)",
                                         candidates=[l.name for l in lines])}
        rl(line, "parcel_lines", "trial_polygonize" if len(lines) > 1 else "geometry_type")

    # 2. point layers: value match against the sheet, or (no sheet) which mapped field they populate
    no_sheet = not sheet_lots and not sheet_blocks
    claimed: dict[str, str] = {}
    for p in points:
        lot_vals, blk_vals = distinct(p, mapping["lot"]), distinct(p, mapping.get("block"))
        if not lot_vals and not blk_vals:
            continue  # carries neither identifier: not an identifier layer
        if no_sheet:
            role = "lot_points" if lot_vals and len(lot_vals) >= len(blk_vals) else "block_points"
        else:
            lot_m, blk_m = _overlap(lot_vals, sheet_lots), _overlap(blk_vals, sheet_blocks)
            if lot_m >= blk_m and lot_m > 0.5:
                role = "lot_points"
            elif blk_vals:
                role = "block_points"
            else:
                continue
        if role in claimed:
            return {"by_role": by_role, "resolved": resolved,
                    "finding": _escalate(f"two point layers both resolve to {role}", layers=[claimed[role], p.name])}
        claimed[role] = p.name
        rl(p, role, "cardinality_match")
    return {"by_role": by_role, "resolved": resolved, "finding": None}


def _pick_line_layer(lines: list[Layer], expected_faces: int) -> Layer | None:
    """Light trial-polygonize: the line layer whose face count best matches the sheet."""
    if len(lines) == 1:
        return lines[0]
    scored = sorted(((abs(polygonize_count(l.geoms) - expected_faces), l) for l in lines
                     if polygonize_count(l.geoms) > 0), key=lambda t: t[0])
    if not scored or (len(scored) > 1 and scored[0][0] == scored[1][0]):
        return None
    return scored[0][1]


def carrier(by_role: dict, mapping: dict) -> str:
    poly = by_role.get("parcel_polygon")
    if poly is not None and distinct(poly, mapping["lot"]):
        return "A_polygon_attributes"
    if "lot_points" in by_role and (poly is not None or "parcel_lines" in by_role):
        return "B_lot_points"
    return "none"


def block_branch(by_role: dict, carrier_kind: str, mapping: dict) -> int:
    lot_carrier = by_role.get("parcel_polygon") if carrier_kind == "A_polygon_attributes" else by_role.get("lot_points")
    if lot_carrier is not None and distinct(lot_carrier, mapping.get("block")):
        return 2
    if "block_points" in by_role:
        return 3
    return 1


def input_state(by_role: dict) -> str:
    if "parcel_polygon" in by_role:
        return "closed_polygons"
    return "clean_lines" if polygonize_count(by_role["parcel_lines"].geoms) > 0 else "defective_lines"

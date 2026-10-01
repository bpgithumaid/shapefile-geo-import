"""Derive lot / block / plan from a single text field (runs before role resolution).

Two shapes seen in real submissions:
  composite — every feature carries all identifiers in one string:
              "PLAN 2511642 BLOCK 15 LOT 28", "LOT 2, BLOCK 1, PLAN 182 2720", "L12 B3"
  mixed     — one annotation field, different features carry different things (QCE family):
              "BLOCK 26" on some points, "12" / "LOT 1" on others, plus noise ("5.49", street names)

Derived values land in canonical fields _lot / _block / _plan. A point layer that mixes
block-only and lot features is split into "<name>#lot_points" and "<name>#block_points" so the
§7a branch-3 connectivity path can consume it. Nothing is guessed: a value that does not parse
is ignored and counted.
"""
from __future__ import annotations

import re
from dataclasses import replace

import numpy as np

from .io import Layer

KW = r"(?:LOT|BLOCK|BLK|PLAN)"
LOT_RE = re.compile(r"\bLOT\s*[:#]?\s*([0-9]+[A-Z]?)\b", re.I)
BLOCK_RE = re.compile(r"\b(?:BLOCK|BLK)\s*[:#]?\s*([0-9]+[A-Z]?)\b", re.I)
PLAN_RE = re.compile(rf"\bPLAN\s*[:#]?\s*([0-9A-Z][0-9A-Z ]*?)\s*(?=$|[,;]|\b{KW}\b)", re.I)
COMPACT_RE = re.compile(r"^\s*L\s*([0-9]+[A-Z]?)\s*[-/ ,]?\s*B\s*([0-9]+[A-Z]?)\s*$", re.I)  # L12B3 / L12-B3
BARE_ID = re.compile(r"^\s*([0-9]{1,4}[A-Z]?)\s*$", re.I)

CANON = ("_lot", "_block", "_plan")


def parse_value(v: str, pattern: re.Pattern | None = None) -> dict:
    """-> {"lot"?, "block"?, "plan"?}; empty dict when the value carries no identifier."""
    if pattern is not None:
        m = pattern.search(v)
        return {k: val.strip() for k, val in (m.groupdict() if m else {}).items() if val and k in ("lot", "block", "plan")}
    out: dict[str, str] = {}
    m = COMPACT_RE.match(v)
    if m:
        return {"lot": m.group(1).upper(), "block": m.group(2).upper()}
    for key, rx in (("lot", LOT_RE), ("block", BLOCK_RE), ("plan", PLAN_RE)):
        m = rx.search(v)
        if m:
            out[key] = m.group(1).strip().upper()
    if not out:
        m = BARE_ID.match(v)
        if m:
            out["lot"] = m.group(1).upper()  # bare short id in a label field = lot label
    return out


def classify_field(layer: Layer, field: str) -> str | None:
    """'composite' | 'mixed' | None — does this field need deriving?"""
    vals = [p[field] for p in layer.props if field in p]
    if not vals:
        return None
    parsed = [parse_value(v) for v in vals]
    kw = sum(1 for v in vals if re.search(rf"\b{KW}\b", v, re.I) or COMPACT_RE.match(v))
    if kw == 0:
        return None
    both = sum(1 for p in parsed if "lot" in p and "block" in p)
    block_only = sum(1 for p in parsed if "block" in p and "lot" not in p)
    lot_any = sum(1 for p in parsed if "lot" in p)
    if both / len(vals) > 0.5:
        return "composite"
    if block_only and lot_any:
        return "mixed"
    return None


def derive(layer: Layer, field: str, pattern: str | None = None) -> tuple[list[Layer], dict]:
    """Apply derivation to one layer. Returns (replacement layers, report)."""
    rx = re.compile(pattern, re.I) if pattern else None
    actual = next((f for f in layer.fields if f.lower() == field.lower()), None)
    if actual is None:
        raise ValueError(f"layer '{layer.name}' has no field '{field}' (fields: {layer.fields})")
    new_props, kinds, ignored = [], [], []
    for p in layer.props:
        v = p.get(actual)
        parsed = parse_value(v, rx) if v is not None else {}
        q = {k: val for k, val in p.items() if k not in CANON}
        for k in ("lot", "block", "plan"):
            if k in parsed:
                q[f"_{k}"] = parsed[k]
        new_props.append(q)
        if "lot" in parsed:
            kinds.append("lot")
        elif "block" in parsed:
            kinds.append("block")
        else:
            kinds.append("none")
            if v is not None:
                ignored.append(v)
    fields = layer.fields + [c for c in CANON if c not in layer.fields]
    kinds_arr = np.array(kinds)
    report = {
        "layer": layer.name, "field": actual,
        "lot_features": int((kinds_arr == "lot").sum()),
        "block_only_features": int((kinds_arr == "block").sum()),
        "with_lot_and_block": sum(1 for q in new_props if "_lot" in q and "_block" in q),
        "ignored": len(ignored), "ignored_sample": sorted(set(ignored))[:10],
        "distinct_lots": len({q["_lot"] for q in new_props if "_lot" in q}),
        "blocks": sorted({q["_block"] for q in new_props if "_block" in q}, key=lambda s: (len(s), s)),
    }
    base = replace(layer, props=new_props, fields=fields)
    if layer.geometry_type == "point" and report["block_only_features"] and report["lot_features"]:
        lot_mask, blk_mask = kinds_arr == "lot", kinds_arr == "block"
        lot_layer = replace(base, name=f"{layer.name}#lot_points", geoms=layer.geoms[lot_mask],
                            props=[q for q, k in zip(new_props, kinds) if k == "lot"])
        blk_layer = replace(base, name=f"{layer.name}#block_points", geoms=layer.geoms[blk_mask],
                            props=[q for q, k in zip(new_props, kinds) if k == "block"])
        report["split_into"] = [lot_layer.name, blk_layer.name]
        return [lot_layer, blk_layer], report
    return [base], report


def parse_spec(spec: str) -> tuple[str, str, str | None]:
    """'LAYER:FIELD' or 'LAYER:FIELD:REGEX' (regex with named groups lot/block/plan)."""
    parts = spec.split(":", 2)
    if len(parts) < 2:
        raise ValueError(f"--derive expects LAYER:FIELD[:REGEX], got '{spec}'")
    return parts[0], parts[1], (parts[2] if len(parts) == 3 else None)


def auto_specs(layers: list[Layer]) -> list[str]:
    specs = []
    for lyr in layers:
        if lyr.geometry_type not in ("point", "polygon"):
            continue
        for f in lyr.fields:
            if classify_field(lyr, f):
                specs.append(f"{lyr.name}:{f}")
                break  # one identifier field per layer
    return specs


def apply(layers: list[Layer], specs: list[str]) -> tuple[list[Layer], list[dict]]:
    """Apply --derive specs ('auto' expands to every detected field). Unlisted layers pass through."""
    if "auto" in specs:
        specs = [s for s in specs if s != "auto"] + auto_specs(layers)
    by_name = {l.name: l for l in layers}
    targets: dict[str, tuple[str, str | None]] = {}
    for s in specs:
        lname, field, rx = parse_spec(s)
        if lname not in by_name:
            raise ValueError(f"--derive: no layer named '{lname}' (layers: {list(by_name)})")
        targets[lname] = (field, rx)
    out, reports = [], []
    for lyr in layers:
        if lyr.name in targets:
            new, rep = derive(lyr, *targets[lyr.name])
            out.extend(new)
            reports.append(rep)
        else:
            out.append(lyr)
    return out, reports

"""Zone 1/2 inspection: enumerate layers + attribute fields, resolve CRS, suggest a mapping.

Output is a compact dict meant to be read by Claude (not a human UI), so samples are capped.
"""
from __future__ import annotations

import re

import shapely

from . import crs as crsmod
from . import derive as derivemod
from .io import Layer

# DBF truncates names to 10 chars ("BlockNumbe"), so suffixes match loosely.
LOT_NAME = re.compile(r"^lot_?(no|num\w*|id|label)?$", re.I)
BLOCK_NAME = re.compile(r"^(block|blk)_?(no|num\w*|id)?$", re.I)
PLAN_NAME = re.compile(r"^(reg_?)?plan_?(no|num\w*)?$", re.I)
PHASE_NAME = re.compile(r"^(phase|stage|phase_?(no|num)|stage_?(no|num))$", re.I)
ANNOT_NAME = re.compile(r"^(textstring|text|label|txt|refname|annotation|name|layer)$", re.I)
BLOCK_TEXT = re.compile(r"^\s*(block|blk)\s*[:#]?\s*(\w+)\s*$", re.I)
SHORT_ID = re.compile(r"^[A-Za-z]?\d{1,4}[A-Za-z]?$")


def _natural(v: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", v)]


def field_profile(layer: Layer, name: str, sample: int = 8) -> dict:
    vals = [p[name] for p in layer.props if name in p]
    distinct = sorted(set(vals), key=_natural)
    prof = {"name": name, "non_null": len(vals), "distinct": len(distinct), "sample": distinct[:sample]}
    if distinct:
        ids = sum(1 for v in distinct if SHORT_ID.match(v))
        blocks = sum(1 for v in distinct if BLOCK_TEXT.match(v))
        if ids / len(distinct) > 0.8:
            prof["hint"] = "short_ids"
        kind = derivemod.classify_field(layer, name)
        if kind == "composite":
            prof["hint"] = "composite_lot_block"  # "PLAN x BLOCK 15 LOT 28" in one value
        elif kind == "mixed" or (blocks and ids):
            prof["hint"] = "annotation_mixed"  # "BLOCK n" on some features, lot labels on others
            prof["block_texts"] = [v for v in distinct if BLOCK_TEXT.match(v)][:sample]
    return prof


def _bbox(layer: Layer) -> list[float]:
    return [float(v) for v in shapely.total_bounds(layer.geoms)]


def inspect_layers(layers: list[Layer], working_crs: int | None = None) -> dict:
    out_layers = []
    for lyr in layers:
        bbox = _bbox(lyr)
        info = {
            "name": lyr.name,
            "geometry_type": lyr.geometry_type,
            "count": lyr.count,
            "srid": lyr.srid,
            "srid_source": {"recognised": "prj/metadata", "unrecognised": "prj present but not an EPSG code (local / custom CRS)",
                            "absent": "absent"}[lyr.prj_status] if not lyr.srid or lyr.prj_status != "recognised" else "prj/metadata",
            "bbox": [round(v, 3) for v in bbox],
            "fields": [field_profile(lyr, f) for f in lyr.fields],
        }
        if lyr.geometry_type == "polygon":
            multi = int((shapely.get_num_geometries(lyr.geoms) > 1).sum())
            invalid = int((~shapely.is_valid(lyr.geoms)).sum())
            if multi or invalid:
                info["geometry_issues"] = {"multipart": multi, "invalid": invalid}
        if lyr.geometry_type == "line":
            closed = int(shapely.is_closed(shapely.get_geometry(shapely.line_merge(lyr.geoms), 0)).sum())
            info["closed_rings"] = closed
        src = lyr.srid or working_crs
        if src:
            try:
                ll = crsmod.bbox_to(bbox, src, 4326)
                info["bbox_4326"] = [round(v, 5) for v in ll]
                m = crsmod.market_for_lonlat((ll[0] + ll[2]) / 2, (ll[1] + ll[3]) / 2)
                info["market"] = m["id"] if m else None
            except Exception as e:  # noqa: BLE001
                info["bbox_4326_error"] = str(e)
        else:
            info["srid_guesses"] = crsmod.guess_srid(bbox)
        out_layers.append(info)

    return {"layers": out_layers, "suggested": suggest(layers, out_layers)}


def suggest(layers: list[Layer], infos: list[dict]) -> dict:
    """Suggested confirmed_mapping + market/working CRS. Advisory only (§5): the pipeline re-validates."""
    mapping: dict[str, str] = {}
    carriers: dict[str, list[str]] = {}
    annotation: list[dict] = []
    def labelled(info) -> bool:  # populated lot AND block fields on this layer
        has = {r for f in info["fields"] if f["non_null"] > 0
               for r, rx in (("lot", LOT_NAME), ("block", BLOCK_NAME)) if rx.match(f["name"])}
        return {"lot", "block"} <= has
    # parcels already labelled on a polygon layer: no --derive anywhere (annotation layers are then redundant)
    polygons_labelled = any(info["geometry_type"] == "polygon" and labelled(info) for info in infos)
    for lyr, info in zip(layers, infos):
        skip_derive = polygons_labelled or labelled(info)
        for f in info["fields"]:
            n = f["name"]
            role = None
            if LOT_NAME.match(n):
                role = "lot"
            elif BLOCK_NAME.match(n):
                role = "block"
            elif PLAN_NAME.match(n):
                role = "plan"
            elif PHASE_NAME.match(n):
                role = "phase"
            if role and f["non_null"] > 0:
                mapping.setdefault(role, n)
                carriers.setdefault(role, []).append(f"{lyr.name} ({lyr.geometry_type})")
            if (not skip_derive and f.get("hint") in ("annotation_mixed", "composite_lot_block")
                    and not any(a["layer"] == lyr.name for a in annotation)):
                annotation.append({"layer": lyr.name, "field": n, "kind": f["hint"], "derive": f"{lyr.name}:{n}"})

    markets = {i.get("market") for i in infos if i.get("market")}
    srids = {i["srid"] for i in infos if i["srid"]}
    res: dict = {"mapping": mapping, "carriers": carriers}
    if len(markets) == 1:
        m = next(x for x in crsmod.MARKETS if x["id"] == next(iter(markets)))
        res["market"] = m["id"]
        res["working_crs"] = m["working_crs"]
    elif not markets:
        guesses, seen = [], set()
        for g in (g for i in infos for g in i.get("srid_guesses", [])):
            if g["epsg"] not in seen:  # one entry per CRS, not per layer
                seen.add(g["epsg"])
                guesses.append(g)
        if guesses:
            res["srid_guesses"] = guesses
            if len(guesses) > 1:
                res["srid_guesses_note"] = ("several CRSs place the data in a market: prefer the one whose market matches the "
                                            "community (folder name, site map, developer); the result will be flagged for review")
        located = [i["bbox_4326"] for i in infos if i.get("bbox_4326")]
        if located:  # outside every market: jurisdiction-less UTM/3TM suggestion from the location
            b = located[0]
            lon, lat = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
            if -180 <= lon <= 180 and -90 <= lat <= 90 and (b[0], b[1]) != (b[2], b[3]):
                res["working_crs"] = crsmod.suggest_crs(lat, lon)
                res["working_crs_basis"] = "no market matched; suggested from location"
                res["center_lonlat"] = [round(lon, 5), round(lat, 5)]
    if srids:
        res["source_srids"] = sorted(srids)
    if annotation:
        res["derive"] = annotation  # pass each "derive" value to `run --derive` (or use --derive auto)
    return res

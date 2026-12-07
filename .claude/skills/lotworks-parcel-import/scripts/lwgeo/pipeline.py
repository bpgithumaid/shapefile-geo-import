"""Zone 2 front gate + Zone 3 heavy transform. Port of src/pipeline/frontGate.ts + heavy.ts.

run(opts) reads the geometry, applies --derive, resolves CRS/envelope, then:
  front gate : sheet schema, phase, key uniqueness (sheet AND drawing), roles, carrier,
               block branch, CRS warning, coarse envelope, attribute key-set reconciliation
  heavy      : construct (§9a) -> lot join (§9) -> block resolve (§7a) -> reconcile (§10)
               -> fine envelope -> 4326 EWKB (§12)

Deviations from the TS (contract-driven):
  - drawing-side (lot, block) uniqueness is checked (§10 "on either side"); TS checked the sheet only.
  - two emitted parcels with the same key (e.g. one lot drawn as a multipart) -> reject, not
    duplicate output rows.
"""
from __future__ import annotations

import csv
import json
import re
from dataclasses import replace
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import shapely
from shapely.geometry import box

from . import CONTRACT_VERSION
from . import crs as crsmod
from . import derive as derivemod
from . import ground as groundmod
from . import roles as R
from .io import Layer, parse_sheet, read_layers, split_mixed
from shapely import STRtree

from .spatial import Parcel, adjacency_pairs, construct, containment, reproject, to_ewkb_4326

RUN_OUTPUTS = {"summary.json", "findings.json", "parcels.csv", "parcels.geojson", "all_parcels.geojson",
               "points.geojson", "source.geojson"}
ADJ_GAP = 0.05  # m — neighbours' edges may be this far apart and still be "shared" (§7a.3 open item)
ADJ_MIN_SHARED = 0.5  # m — shared edge length below this is a corner touch, not adjacency
# No-sheet mode: with no sheet to arbitrate, an identifier must look like one. Drops road / lane /
# reserve polygons that surveyors label with street names, "ROAD", "53MR", lot "0", etc.
# No-sheet mode: an unlabelled polygon whose area is within this band of the emitted lots' median
# is probably a lot that lost its label (nothing else would catch it without a sheet).
LOT_SIZED_BAND = (0.5, 2.0)
LANE_ASPECT = 8.0  # length:width above this is a lane / walkway strip, not a lot (corpus lots max 9.0, p99 7.7)
LOT_ID = re.compile(r"^(?!0+$)\d{1,4}[A-Z]?$", re.I)
BLOCK_ID = re.compile(r"^(?!0+$)(\d{1,4}[A-Z]?|[A-Z])$", re.I)


PHASE_PREFIX = re.compile(r"^\s*(phase|stage|ph\.?)\s*", re.I)
PHASE_SUFFIX = re.compile(r"\s*(?:[-–]\s*|\(\s*)(future|prelim\w*|tbd|proposed|draft|new)\s*\)?\s*$", re.I)


def clean_phase(v) -> str:
    """'15 - FUTURE' -> '15', 'Phase 6B' -> '6B', '29A (proposed)' -> '29A'. Status words are not part of the phase."""
    return PHASE_SUFFIX.sub("", PHASE_PREFIX.sub("", str(v or "").strip())).strip()


def same_phase(a, b) -> bool:
    return clean_phase(a).upper() == clean_phase(b).upper()


def id_like(lot, block) -> bool:
    return bool(lot and block and LOT_ID.match(str(lot)) and BLOCK_ID.match(str(block)))


@dataclass
class Options:
    geometry: str
    phase: str
    lot: str | None = None
    block: str | None = None
    plan: str | None = None
    sheet: str | None = None  # None => no-sheet mode
    sheet_cols: dict = field(default_factory=dict)
    sheet_phase: str | None = None  # keep only these sheet rows (multi-phase sheets)
    derive: list[str] = field(default_factory=list)
    layers: list[str] = field(default_factory=list)  # restrict to these layers (names or name#kind)
    phase_field: str | None = None  # drawing attribute holding phase: keep only this phase's features
    phase_value: str | None = None  # value of phase_field to keep (default: --phase; "" selects blank)
    assume_source_crs: int | None = None  # CRS for layers with no .prj (default: working CRS, §8)
    working_crs: int | None = None
    market: str | None = None
    envelope: list[float] | None = None  # working-CRS bbox
    envelope_circle: list[float] | None = None  # lat, lon, radius_km
    snap_tolerance: float = 0.05
    include_plan: bool = False
    out: str = "lw_out"
    crosscheck: str | None = None  # second copy of the same drawing (e.g. the UTM copy of a WGS84 file)
    sheet_kind: str = "developer"  # "sitemap": sheet was read off the site map -> disagreement is a two-sided reject
    assign: str | None = None  # parcel_id,lot,block CSV (labels for unlabelled polygons, matched against the site map)
    adjacent: list[str] = field(default_factory=list)  # platform parcels of neighbouring phases (ground-vs-grid check)
    ground_scale: float | None = None  # --ground-scale: CSF (or 1/CSF) to bring ground coordinates to grid


class Stop(Exception):
    """Pipeline terminated with a reject / escalate finding."""

    def __init__(self, status: str, finding: dict):
        super().__init__(finding["message"])
        self.status, self.finding = status, finding


def F(disposition, zone, code, message, **context) -> dict:
    f = {"disposition": disposition, "zone": zone, "code": code, "message": message}
    if context:
        f["context"] = context
    return f


def reject(zone, code, message, **ctx):
    raise Stop("rejected", F("reject", zone, code, message, **ctx))


# ── setup: CRS + envelope ────────────────────────────────────────────────────
def resolve_crs_envelope(layers: list[Layer], o: Options) -> tuple[int, list[float], str]:
    market = next((m for m in crsmod.MARKETS if m["id"] == o.market), None) if o.market else None
    if o.market and market is None:
        raise ValueError(f"unknown market '{o.market}' (known: {[m['id'] for m in crsmod.MARKETS]})")
    working = o.working_crs or (market["working_crs"] if market else None)

    if o.envelope_circle is not None:
        lat, lon, km = o.envelope_circle
        working = working or crsmod.suggest_crs(lat, lon)
        return working, crsmod.envelope_from_circle(lat, lon, km, working), f"circle:{lat},{lon},{km}km"
    if market is None and o.envelope is None:  # locate the data to find its market
        located = [l for l in layers if l.srid or working]
        for l in located:
            b = crsmod.bbox_to(list(shapely.total_bounds(l.geoms)), l.srid or working, 4326)
            market = crsmod.market_for_lonlat((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
            if market:
                break
        if market is None:
            raise ValueError("data is not inside any known market and no --envelope/--market given; "
                             "pass --envelope-circle LAT,LON,KM (the community's location) or --working-crs + --envelope")
    working = working or market["working_crs"]
    if not crsmod.is_projected_metres(working):
        raise ValueError(f"working CRS EPSG:{working} is not a projected metre CRS (§3)")
    if o.envelope is not None:
        return working, list(o.envelope), "explicit"
    env = crsmod.bbox_to(market["lonlat"], 4326, working)
    return working, env, f"market:{market['id']}"


# ── front gate (Zone 2) ──────────────────────────────────────────────────────
def front_gate(layers, sheet, schema_errors, o: Options, mapping, working, envelope, warnings) -> dict:
    zone = "front_gate"
    use_sheet = o.sheet is not None
    if use_sheet and schema_errors:
        reject(zone, "mapping_sheet_invalid", "; ".join(schema_errors[:10]))
    if not str(o.phase or "").strip():
        reject(zone, "phase_missing_or_mismatch", "payload phase is missing/blank")
    if use_sheet:
        expect = o.sheet_phase if o.sheet_phase is not None else o.phase  # --sheet-phase selects rows; --phase is stamped
        bad = sorted({r["phase"] for r in sheet if not same_phase(r["phase"], expect)})
        if bad:
            reject(zone, "phase_missing_or_mismatch", f"sheet rows do not match phase {expect}", sheet_phases=bad)
        dups = _dups((r["lot"], r["block"]) for r in sheet)
        if dups:
            reject(zone, "nonunique_composite_key", f"sheet has {len(dups)} duplicate key(s): " + ", ".join(f"{a}/{b}" for a, b in dups[:10]),
                   keys=[f"{a}/{b}" for a, b in dups[:50]])

    res = R.resolve_roles(layers, mapping, sheet)
    if res["finding"]:
        raise Stop("escalated", res["finding"])
    by_role = res["by_role"]
    if o.assign:  # labels come from the assignment table, not from any layer
        if "parcel_polygon" not in by_role and "parcel_lines" not in by_role:
            reject(zone, "missing_identifier_carrier", "--assign needs a parcel polygon or line layer")
        carrier, branch = "assigned", 2
        return _gate_tail(layers, by_role, res, carrier, branch, working, envelope, warnings, zone, o)
    carrier = R.carrier(by_role, mapping)
    if carrier == "none":
        no_shapes = not any(l.geometry_type in ("polygon", "line") for l in layers)
        reject(zone, "missing_identifier_carrier",
               "the drawing has label points but no lot polygons or lines to put them on" if no_shapes else
               "neither Carrier A nor a lot-points layer present",
               lot_field=mapping["lot"], layers=[f"{l.name} ({l.geometry_type})" for l in layers])
    branch = R.block_branch(by_role, carrier, mapping)
    if branch == 1 and use_sheet and sheet:
        branch = 4  # no block in the drawing: taken from the sheet / site map, verified per lot group
    if branch == 1:
        reject(zone, "no_block_carrier", "no block carrier anywhere; block is non-recoverable from lot alone")
    plan = _gate_tail(layers, by_role, res, carrier, branch, working, envelope, warnings, zone, o)

    # drawing-side key uniqueness + attribute key-set reconciliation (branch 2 only: attribute-resolvable)
    if branch == 2:
        src = by_role["parcel_polygon"] if carrier == "A_polygon_attributes" else by_role["lot_points"]
        pairs = [(a, b) for a, b in zip(R.values(src, mapping["lot"]), R.values(src, mapping["block"])) if a and b]
        # uniqueness only among keys that can be emitted: sheet keys, or (no sheet) id-like keys
        sheet_keys = {(r["lot"], r["block"]) for r in sheet}
        candidates = [k for k in pairs if (k in sheet_keys if use_sheet else id_like(*k))]
        dups = _dups(candidates)
        if dups:
            reject(zone, "nonunique_composite_key",
                   f"drawing has {len(dups)} key(s) on more than one feature: " + ", ".join(f"{a}/{b}" for a, b in dups[:10]),
                   layer=src.name, keys=[f"{a}/{b}" for a, b in dups[:50]], copies=_copy_hints(src, mapping, dups))
        if use_sheet and o.sheet_kind == "sitemap":
            _reject_sitemap_mismatch(zone, {k for k in pairs if id_like(*k)}, sheet_keys)
        elif use_sheet:
            only_sheet = sorted(sheet_keys - set(pairs))
            if only_sheet:
                reject(zone, "keyset_mismatch_attribute", f"{len(only_sheet)} sheet key(s) absent from the drawing",
                       only_sheet=[f"{a}/{b}" for a, b in only_sheet[:30]])
    return plan


def _gate_tail(layers, by_role, res, carrier, branch, working, envelope, warnings, zone, o: Options) -> dict:
    for l in layers:
        if l.srid is not None and l.srid != working:
            warnings.append(F("warning", zone, "crs_disagreement_in_envelope",
                              f"layer {l.name} CRS EPSG:{l.srid} differs from working EPSG:{working}"))
    bounds = [crsmod.bbox_to(list(shapely.total_bounds(l.geoms)), l.srid or working, working) for l in layers]
    raw = [min(b[0] for b in bounds), min(b[1] for b in bounds), max(b[2] for b in bounds), max(b[3] for b in bounds)]
    if not box(*envelope).intersects(box(*raw)):
        reject(zone, "coarse_envelope_failure", "raw bounding box falls outside the community envelope",
               bbox_working=[round(v, 1) for v in raw], envelope=[round(v, 1) for v in envelope])
    gc = groundmod.check(layers, o.adjacent, working) if o.adjacent else None
    if gc and gc["suspected"]:
        dx, dy = gc["shift_m"]
        raise Stop("escalated", F("escalate", zone, "suspected_ground_coordinate",
                                  f"coordinates look like GROUND, not grid: scaled by {gc['factor']} about the projection origin the drawing "
                                  f"meets the adjacent phase at {gc['shared_corners_at_factor']} shared corners "
                                  f"({gc['shared_corners_unscaled']} as submitted); as submitted every lot sits ~{abs(dy):.0f} m "
                                  f"{'north' if dy < 0 else 'south'} of where it belongs. Ask the surveyor for a grid export, or confirm "
                                  f"the combined scale factor and rerun with --ground-scale", **gc))

    return {"roles": res["resolved"], "by_role": by_role, "carrier": carrier, "block_branch": branch,
            "input_state": R.input_state(by_role), "ground_check": gc}


def _reject_sitemap_mismatch(zone, drawing: set, sitemap: set, unusable: list | None = None):
    """Site map as the sheet: any disagreement is a reject that shows BOTH values, per block."""
    only_d, only_s = drawing - sitemap, sitemap - drawing
    if not only_d and not only_s:
        return
    per = defaultdict(lambda: {"shapefile_only": [], "sitemap_only": []})
    for a, b in only_d:
        per[b]["shapefile_only"].append(a)
    for a, b in only_s:
        per[b]["sitemap_only"].append(a)
    blocks = {b: {k: sorted(v, key=_nat) for k, v in d.items()} for b, d in sorted(per.items(), key=lambda t: _nat(t[0]))}
    ctx = {"blocks": blocks}
    if unusable:  # e.g. a lot polygon labelled "0 / 9": not an identifier, so it shows on neither side above
        ctx["shapefile_non_identifier_labels"] = unusable[:30]
    reject(zone, "sitemap_label_mismatch",
           f"shapefile labels and site map disagree: {len(only_d)} key(s) only in the shapefile, {len(only_s)} only on the site map",
           **ctx)


def _dups(items) -> list:
    return sorted((k for k, n in Counter(items).items() if n > 1), key=lambda k: (_nat(k[1]), _nat(k[0])))


def _copy_hints(src: Layer, mapping: dict, dups: list) -> list[str]:
    """A duplicate whose shape is identical to a DIFFERENT lot's polygon = that lot exported twice, mislabelled."""
    lots, blks = R.values(src, mapping["lot"]), R.values(src, mapping.get("block"))
    want = set(dups[:30])
    hints = []
    tree = shapely.STRtree(src.geoms)
    for i, (a, b) in enumerate(zip(lots, blks)):
        if (a, b) not in want:
            continue
        g = src.geoms[i]
        tol = 1e-7 * max(g.bounds[2] - g.bounds[0], g.bounds[3] - g.bounds[1], 1e-9)
        for j in tree.query(g, predicate="intersects"):
            if j != i and (lots[j], blks[j]) != (a, b) and shapely.hausdorff_distance(g, src.geoms[j]) <= tol:
                hints.append(f"a {a}/{b} polygon is an exact copy of lot {lots[j]}/{blks[j]}")
    return sorted(set(hints))[:20]


def _first_dup(items):
    seen = set()
    for k in items:
        if k in seen:
            return k
        seen.add(k)
    return None


# ── heavy transform (Zone 3) ─────────────────────────────────────────────────
def heavy(plan: dict, sheet, o: Options, mapping, working, envelope, findings, built: list) -> list[Parcel]:
    zone = "heavy"
    by_role = plan["by_role"]
    parcel_layer = by_role.get("parcel_polygon") or by_role["parcel_lines"]
    geoms_w = reproject(parcel_layer.geoms, parcel_layer.srid or working, working)

    # 1. construct (§9a)
    parcels = construct(geoms_w, parcel_layer.props, plan["input_state"], o.snap_tolerance)
    built.extend(parcels)  # visible to run() even if a later step stops the pipeline
    if plan["input_state"] != "closed_polygons" and not parcels:
        reject(zone, "lines_not_polygonizable",
               f"line input did not polygonize after node+snap (gaps exceed {o.snap_tolerance} m tolerance)")

    # 2. lot-identifier join (§9)
    if plan["carrier"] == "A_polygon_attributes":
        lf, bf, pf = (R.field_of(parcel_layer, mapping.get(k)) for k in ("lot", "block", "plan"))
        for p in parcels:
            p.lot = p.props.get(lf) if lf else None
            if plan["block_branch"] == 2 and bf:
                p.block = p.props.get(bf)
            p.plan = p.props.get(pf) if pf else None
    elif plan["carrier"] == "assigned":
        if o.assign == "-":
            _prefill_labels(parcels, parcel_layer, by_role, mapping, working)
        _apply_assignments(parcels, o.assign, findings)
    else:
        _bind_lot_points(parcels, by_role["lot_points"], plan, mapping, working, findings)
    for p in parcels:
        if not p.lot:
            p.status = "dropped:no_lot"  # unlabeled fillers wash out silently (§10)
    live = [p for p in parcels if p.status == "built"]

    # 3. block resolve (§7a)
    if plan["block_branch"] == 4:
        _blocks_from_sheet(live, live, sheet, findings, why="the drawing has no block labels")
    if plan["block_branch"] == 3:
        # with a site-map sheet, membership disagreement is the two-sided sitemap_label_mismatch reject below
        _connectivity(live, by_role["block_points"], mapping, [] if o.sheet_kind == "sitemap" else sheet, working, findings,
                      fill_sheet=sheet)

    # 4. reconcile (§10)
    if o.sheet is not None:
        by_key = {(r["lot"], r["block"]): r for r in sheet}
        for p in live:
            if not p.block:
                p.status = "dropped:no_block"
                findings.append(F("warning", zone, "filler_polygon_dropped", f"parcel lot={p.lot} has no block; dropped", lot=p.lot))
            elif (p.lot, p.block) not in by_key:
                p.status = "dropped:not_in_sheet"
                findings.append(F("warning", zone, "filler_polygon_dropped",
                                  f"parcel (lot={p.lot}, block={p.block}) matched no sheet row; dropped as filler", lot=p.lot, block=p.block))
            else:
                row = by_key[(p.lot, p.block)]
                p.plan = row.get("plan") or p.plan
    else:
        for p in live:
            missing = [k for k, v in (("lot", p.lot), ("block", p.block), ("phase", o.phase)) if not str(v or "").strip()]
            if not missing and not id_like(p.lot, p.block):
                p.status = "dropped:not_id_like"
                findings.append(F("warning", zone, "filler_polygon_dropped",
                                  f"parcel (lot={p.lot}, block={p.block}) is not a lot/block identifier (road, lane, reserve); dropped",
                                  lot=p.lot, block=p.block))
                continue
            if missing:
                p.status = "dropped:missing_" + "_".join(missing)
                findings.append(F("warning", zone, "filler_polygon_dropped",
                                  f"parcel dropped: no-sheet mode requires non-empty {'/'.join(missing)} (lot={p.lot or ''}, block={p.block or ''})",
                                  lot=p.lot, block=p.block, missing=missing))
    keep = [p for p in live if p.status == "built"]
    if o.sheet is None or o.assign:
        _flag_unlabelled_lots(parcels, keep, findings)
    quiet = [p for p in parcels if p.status == "dropped:no_lot"]
    if quiet:  # roads / lanes / PUL faces: one summary line rather than silence (§10 drops them)
        findings.append(F("warning", zone, "filler_polygon_dropped", f"{len(quiet)} unlabelled polygon(s) dropped (roads, lanes, PUL, fillers)",
                          count=len(quiet), parcel_ids=[p.pid for p in quiet[:40]]))

    if o.sheet is not None and o.sheet_kind == "sitemap":
        drawing = {(p.lot, p.block) for p in live if p.lot and p.block and id_like(p.lot, p.block)}
        med = float(np.median([p.geom.area for p in live])) if live else 0
        unusable = [f"{p.lot}/{p.block} (parcel {p.pid}, {p.geom.area:.0f} m²)" for p in live
                    if (p.lot or p.block) and not id_like(p.lot, p.block) and 0.5 * med <= p.geom.area <= 2 * med]
        _reject_sitemap_mismatch(zone, drawing, {(r["lot"], r["block"]) for r in sheet}, unusable)
    if o.sheet is not None:
        got = {(p.lot, p.block) for p in keep}
        missing_rows = [r for r in sheet if (r["lot"], r["block"]) not in got]
        if missing_rows:
            reject(zone, "sheet_row_no_polygon", f"{len(missing_rows)} sheet row(s) have no matching polygon after binding",
                   rows=[f"{r['lot']}/{r['block']}" for r in missing_rows[:50]])

    dups = [k for k, n in Counter((p.lot, p.block) for p in keep).items() if n > 1]
    if dups:
        reject(zone, "nonunique_composite_key", f"{len(dups)} key(s) resolve to more than one parcel (multipart lot or duplicate label): "
               + ", ".join(f"{a}/{b}" for a, b in dups[:10]),
               keys=[f"{a}/{b}" for a, b in dups[:30]])

    # 5. fine envelope (§8)
    env = box(*envelope)
    for p in keep:
        if not env.contains(p.geom):
            reject(zone, "fine_envelope_failure", f"built parcel (lot={p.lot}, block={p.block}) drifts outside the community envelope",
                   lot=p.lot, block=p.block)
    if o.assign:
        _check_assigned_blocks(keep, findings)
    for p in keep:
        p.status = "emitted"
    return parcels


def fingerprint(parcels: list[Parcel]) -> str:
    """Identifies a parcel build: an --assign table only applies to the build it was written against."""
    import hashlib
    h = hashlib.sha1()
    for p in parcels:
        c = p.geom.centroid
        h.update(f"{p.pid}:{p.geom.area:.0f}:{c.x:.1f}:{c.y:.1f};".encode())
    return h.hexdigest()[:12]


def _prefill_labels(parcels, parcel_layer, by_role, mapping, working) -> None:
    """Build-only pass: carry over whatever the drawing already says (polygon attributes, a lot point strictly
    inside the polygon, a block point labelling its group of adjacent lots) so assign-template only needs the
    missing part filled in. Labels that are not lot / block numbers (reserves such as "PR G") stay blank."""
    lf, bf = R.field_of(parcel_layer, mapping.get("lot")), R.field_of(parcel_layer, mapping.get("block"))
    for p in parcels:
        p.lot = p.props.get(lf) if lf else None
        p.block = p.props.get(bf) if bf else None
    lots_layer = by_role.get("lot_points")
    if lots_layer is not None:
        vals, blks = R.values(lots_layer, mapping.get("lot")), R.values(lots_layer, mapping.get("block"))
        hits = defaultdict(list)
        for pi, qi in containment(parcels, reproject(lots_layer.geoms, lots_layer.srid or working, working)):
            hits[qi].append(pi)
        for qi, pis in hits.items():
            if len(pis) == 1 and vals[pis[0]] is not None:  # exactly one label inside: unambiguous
                parcels[qi].lot = vals[pis[0]]
                parcels[qi].block = parcels[qi].block or blks[pis[0]]
    for p in parcels:
        if p.lot and not LOT_ID.match(str(p.lot)):
            p.lot = None
        if p.block and not BLOCK_ID.match(str(p.block)):
            p.block = None
    blk_layer = by_role.get("block_points")
    if blk_layer is not None:  # one distinct block label in a group of adjacent lotted parcels -> the whole group
        lotted = [p for p in parcels if p.lot]
        labels = R.values(blk_layer, mapping.get("block"))
        where = {}
        for pi, qi in containment(lotted, reproject(blk_layer.geoms, blk_layer.srid or working, working)):
            if labels[pi]:
                where.setdefault(lotted[qi].pid, set()).add(labels[pi])
        for group in _components(lotted):
            found = set().union(*(where.get(p.pid, set()) for p in group))
            if len(found) == 1:
                b = next(iter(found))
                for p in group:
                    p.block = p.block or b


def _apply_assignments(parcels: list[Parcel], path: str, findings: list) -> None:
    """parcel_id,lot,block rows (Claude's match of the site map to the numbered render) -> identities."""
    if path == "-":  # build-only pass: number the parcels so the table can be written
        return
    lines = Path(path).read_text().splitlines()
    fp = next((l.split(":", 1)[1].strip() for l in lines if l.startswith("# fingerprint")), None)
    if fp and fp != fingerprint(parcels):
        raise ValueError(f"--assign was written for a different parcel build (fingerprint {fp} != {fingerprint(parcels)}); "
                         "re-run assign-template with the same geometry and options")
    rows = list(csv.DictReader([l for l in lines if l.strip() and not l.startswith("#")]))
    by_pid = {p.pid: p for p in parcels}
    seen: dict[int, int] = Counter()
    bad = []
    for r in rows:
        lot, blk = (r.get("lot") or "").strip(), (r.get("block") or "").strip()
        if not lot and not blk:
            continue  # template row left blank = not a lot
        try:
            pid = int(r["parcel_id"])
        except (KeyError, ValueError):
            bad.append(f"bad parcel_id {r.get('parcel_id')!r}")
            continue
        if pid not in by_pid:
            bad.append(f"parcel_id {pid} does not exist")
            continue
        seen[pid] += 1
        if not (lot and blk):
            bad.append(f"parcel {pid}: lot and block are both required")
            continue
        by_pid[pid].lot, by_pid[pid].block = lot, blk
    bad += [f"parcel {pid} assigned {n} times" for pid, n in seen.items() if n > 1]
    if bad:
        reject("heavy", "assignment_invalid", f"{len(bad)} problem(s) in the assignment table", problems=bad[:30])


def _check_assigned_blocks(keep: list[Parcel], findings: list) -> None:
    """Assigned labels must look like the plan: a block's lots adjacent, consecutive lots side by side."""
    pairs = adjacency_pairs(keep, ADJ_GAP, ADJ_MIN_SHARED)
    adj = defaultdict(set)
    for a, b in pairs:
        adj[a].add(b)
        adj[b].add(a)
    by_block = defaultdict(list)
    for p in keep:
        by_block[p.block].append(p)
    for blk, ps in by_block.items():
        ids = {p.pid for p in ps}
        comps, seen = [], set()
        for p in ps:  # components of this block's own lots
            if p.pid in seen:
                continue
            stack, comp = [p.pid], []
            while stack:
                x = stack.pop()
                if x in seen:
                    continue
                seen.add(x)
                comp.append(x)
                stack += [y for y in adj[x] if y in ids and y not in seen]
            comps.append(comp)
        lot_of = {p.pid: p.lot for p in ps}
        if len(comps) > 1:  # legitimate when a lane / walkway splits the block; report for review
            findings.append(F("warning", "heavy", "assigned_block_fragmented",
                              f"block {blk}'s assigned lots form {len(comps)} separate groups (a lane or walkway, or a mis-assignment)",
                              block=blk, groups=[sorted((lot_of[x] for x in c), key=_nat) for c in comps]))
        pid_of = {p.lot: p.pid for p in ps}
        nums = sorted((int(l) for l in pid_of if l.isdigit()))
        breaks = [f"{a}-{b}" for a, b in zip(nums, nums[1:])
                  if b == a + 1 and pid_of[str(b)] not in adj[pid_of[str(a)]]]
        if len(breaks) > max(2, len(comps)):  # a row end or corner breaks the sequence a few times; many breaks = swapped labels
            findings.append(F("warning", "heavy", "assigned_lot_order",
                              f"block {blk}: {len(breaks)} consecutive lot pairs are not next to each other", block=blk, pairs=breaks[:20]))


def _flag_unlabelled_lots(parcels: list[Parcel], keep: list[Parcel], findings: list) -> None:
    """Warn (not reject) on unlabelled polygons the size of a lot: with no sheet, a lot whose label
    point is missing or misplaced would otherwise disappear silently."""
    if len(keep) < 3:
        return
    med = float(np.median([p.geom.area for p in keep]))
    lo, hi = LOT_SIZED_BAND[0] * med, LOT_SIZED_BAND[1] * med
    for p in parcels:
        if p.status == "dropped:no_lot" and lo <= p.geom.area <= hi and _aspect(p.geom) <= LANE_ASPECT:
            p.status = "dropped:no_lot_lot_sized"
            c = shapely.point_on_surface(p.geom)
            neighbours = sorted({q.lot for q in keep if q.geom.distance(p.geom) < 0.5}, key=_nat)
            findings.append(F("warning", "heavy", "unlabelled_lot_sized_polygon",
                              f"parcel {p.pid} ({p.geom.area:.0f} m², lot-sized) has no lot label; dropped — "
                              f"check the site map: a missing lot, or a walkway / PUL strip (neighbours: {', '.join(neighbours[:6]) or 'none'})",
                              parcel_id=p.pid, area_m2=round(p.geom.area, 1), mean_width_m=round(2 * p.geom.area / p.geom.length, 1),
                              neighbour_lots=neighbours[:10],
                              point_working=[round(c.x, 2), round(c.y, 2)]))


def _aspect(g) -> float:
    r = shapely.oriented_envelope(g)
    xs, ys = r.exterior.xy
    a, b = sorted(np.hypot(np.diff(xs[:3]), np.diff(ys[:3])))
    return b / max(a, 1e-9)


def _bind_lot_points(parcels, lot_layer: Layer, plan, mapping, working, findings):
    """Carrier B: each lot point binds to exactly one distinct polygon (strictly 1:1, §9)."""
    lots = R.values(lot_layer, mapping["lot"])
    blocks = R.values(lot_layer, mapping.get("block")) if plan["block_branch"] == 2 else [None] * lot_layer.count
    pts = reproject(lot_layer.geoms, lot_layer.srid or working, working)
    pts = np.array([shapely.point_on_surface(g) if g.geom_type != "Point" else g for g in pts], dtype=object)
    hits = defaultdict(list)
    for pi, qi in containment(parcels, pts):
        hits[pi].append(qi)
    claimed: dict[int, str] = {}
    for i, lot in enumerate(lots):
        if lot is None:
            continue
        hs = hits.get(i, [])
        if not hs:
            findings.append(F("warning", "heavy", "orphan_lot_point_dropped", f"lot-point {lot} fell in no polygon; dropped", lot=lot))
            continue
        if len(hs) > 1 or hs[0] in claimed:
            other = claimed.get(hs[0])
            reject("heavy", "binding_failure", f"lot-point {lot} did not land in a distinct polygon"
                   + (f" (polygon already bound to lot-point {other})" if other else f" (matched {len(hs)})"),
                   lot=lot, matches=len(hs), already_bound_to=other)
        claimed[hs[0]] = lot
        p = parcels[hs[0]]
        p.lot = lot
        if blocks[i] is not None:
            p.block = blocks[i]


def _connectivity(live: list[Parcel], blk_layer: Layer, mapping, sheet, working, findings, fill_sheet=None):
    """§7a.3: connected components of edge-adjacent parcels, one block point each -> stamp."""
    parent = {p.pid: p.pid for p in live}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in adjacency_pairs(live, ADJ_GAP, ADJ_MIN_SHARED):
        parent[find(a)] = find(b)
    comp_parcels, comp_points = defaultdict(list), defaultdict(list)
    for p in live:
        comp_parcels[find(p.pid)].append(p)
    blocks = R.values(blk_layer, mapping.get("block"))
    pts = reproject(blk_layer.geoms, blk_layer.srid or working, working)
    unplaced = []
    placed = set()
    for pi, qi in containment(live, pts):
        if blocks[pi] is not None:
            comp_points[find(live[qi].pid)].append(blocks[pi])
            placed.add(pi)
    unplaced = sorted({blocks[i] for i in range(len(blocks)) if blocks[i] is not None and i not in placed})

    escalations = []
    stamped: dict[str, list[Parcel]] = defaultdict(list)
    for root, members in comp_parcels.items():
        pts_here = comp_points.get(root, [])
        lots = sorted({p.lot for p in members})
        # A long / L-shaped block is often labelled twice with the same number: that is one block.
        # The ambiguity §7a.3 guards against is two DIFFERENT blocks (or none) in one component.
        if not pts_here and fill_sheet:  # a group with no block label: the sheet may settle it (verified)
            got = _blocks_from_sheet(members, live, fill_sheet, findings, why="this lot group has no block label in the drawing",
                                     stamp=False)
            if got is not None:
                for p in members:
                    if p.pid in got:  # lots absent from the sheet stay blockless -> dropped as filler
                        stamped[got[p.pid]].append(p)
                continue
        if len(set(pts_here)) != 1:
            escalations.append(F("escalate", "heavy", "block_point_component_count",
                                 f"connected component of {len(members)} lots has {len(set(pts_here))} distinct block labels {sorted(set(pts_here))} (expected exactly 1)",
                                 component_lots=lots[:40], block_points=pts_here, block_points_in_no_parcel=unplaced))
            continue
        stamped[pts_here[0]].extend(members)
    # Sheet membership is checked per BLOCK, over every component stamped with it: lanes and
    # walkways split one block into several labelled components. A silent merge shows up as
    # stamped lots the sheet puts in another block (only_drawing).
    for block, members in stamped.items():
        lots = {p.lot for p in members}
        if sheet:
            sheet_lots = {r["lot"] for r in sheet if r["block"] == block}
            if lots != sheet_lots:
                escalations.append(F("escalate", "heavy", "stamped_cluster_sheet_mismatch",
                                     f"lots stamped with block {block} disagree with sheet membership"
                                     + (" (possible silent merge)" if lots - sheet_lots else " (sheet lots missing from drawing)"),
                                     block=block, only_drawing=sorted(lots - sheet_lots, key=_nat),
                                     only_sheet=sorted(sheet_lots - lots, key=_nat)))
                continue
        for p in members:
            p.block = block
    if escalations:
        findings.extend(escalations)
        raise Stop("escalated", escalations[0])


def _components(parcels: list[Parcel]) -> list[list[Parcel]]:
    parent = {p.pid: p.pid for p in parcels}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for a, b in adjacency_pairs(parcels, ADJ_GAP, ADJ_MIN_SHARED):
        parent[find(a)] = find(b)
    groups = defaultdict(list)
    for p in parcels:
        groups[find(p.pid)].append(p)
    return list(groups.values())


def _blocks_from_sheet(members: list[Parcel], live: list[Parcel], sheet, findings, why: str, stamp: bool = True):
    """Lots are labelled, blocks are not: take each lot's block from the sheet, ONLY where it is unambiguous.

    Per group of edge-adjacent lots: a lot number that exists in one block only decides that lot; lot numbers
    shared by several blocks take the block their group's decided lots agree on (must be one of their candidates).
    Anything still open escalates. The normal sheet checks (every row matched once, unique keys) run afterwards.
    Returns {pid: block} (stamp=False) or None after escalating."""
    cand = defaultdict(set)
    for r in sheet:
        cand[r["lot"]].add(r["block"])
    groups = _components(members) if stamp else [members]
    decided, open_lots = {}, []
    for g in groups:
        sure = {p.pid: next(iter(cand[p.lot])) for p in g if len(cand.get(p.lot, ())) == 1}
        group_blocks = set(sure.values())
        for p in g:
            c = cand.get(p.lot, set())
            if p.pid in sure:
                decided[p.pid] = sure[p.pid]
            elif not c:
                continue  # lot not in the sheet: left without a block, dropped as filler later
            else:
                pick = c & group_blocks if group_blocks else (set.intersection(*[cand[q.lot] for q in g if cand.get(q.lot)]) if g else set())
                if len(pick) == 1:
                    decided[p.pid] = next(iter(pick))
                else:
                    open_lots.append({"lot": p.lot, "candidates": sorted(c, key=_nat), "group_lots": sorted({q.lot for q in g}, key=_nat)[:20]})
    if open_lots:
        f = F("escalate", "heavy", "block_point_component_count",
              f"{why}; the sheet does not settle the block for {len(open_lots)} lot(s)", unresolved=open_lots[:20])
        findings.append(f)
        raise Stop("escalated", f)
    per_block = Counter(decided.values())
    findings.append(F("warning", "heavy", "block_from_sheet",
                      f"{why}: block taken from the sheet for {len(decided)} lot(s) ({', '.join(f'block {b}: {n}' for b, n in sorted(per_block.items(), key=lambda t: _nat(t[0])))})",
                      blocks=dict(per_block)))
    if not stamp:
        return decided
    by_pid = {p.pid: p for p in members}
    for pid, b in decided.items():
        by_pid[pid].block = b
    return decided


# ── orchestration + outputs ──────────────────────────────────────────────────
def run(o: Options) -> dict:
    out = Path(o.out)
    out.mkdir(parents=True, exist_ok=True)
    _archive_previous(out)
    phase_given = o.phase
    o.phase = clean_phase(o.phase) or o.phase  # stamped value: no status suffix (user decision)
    raw_sheet_phases: list = []
    layers = split_mixed(read_layers(o.geometry))
    if o.layers:
        wanted = set(o.layers)
        layers = [l for l in layers if l.name in wanted or l.name.split("#")[0] in wanted]
        if not layers:
            raise ValueError(f"--layer matched nothing (asked for {sorted(wanted)})")
    declared = {l.name: l.srid for l in layers}
    if o.assume_source_crs:
        layers = [replace(l, srid=o.assume_source_crs) if l.srid is None else l for l in layers]
    phase_report = None
    if o.phase_field:
        layers, phase_report = filter_phase(layers, o.phase_field, o.phase if o.phase_value is None else o.phase_value)
    layers, derive_reports = derivemod.apply(layers, o.derive) if o.derive else (layers, [])
    mapping = {
        "lot": o.lot or ("_lot" if derive_reports else None),
        "block": o.block or ("_block" if derive_reports else None),
        "plan": o.plan or ("_plan" if any(any("_plan" in p for p in l.props) for l in layers) else None),
    }
    if not mapping["lot"] and not o.assign:
        raise ValueError("--lot is required (or use --derive, or --assign)")
    if o.assign:
        mapping["lot"] = mapping["lot"] or "_lot"
        mapping["block"] = mapping["block"] or "_block"
    working, envelope, env_src = resolve_crs_envelope(layers, o)
    scaled = None
    if o.ground_scale is not None:
        layers, scaled = groundmod.apply_scale(layers, o.ground_scale, working)

    sheet, schema_errors = [], []
    if o.sheet is not None:
        parsed = parse_sheet(o.sheet, o.sheet_cols)
        sheet, schema_errors = parsed["rows"], parsed["schema_errors"]
        if o.sheet_phase is not None:
            sheet = [r for r in sheet if same_phase(r["phase"], o.sheet_phase)]
        raw_sheet_phases = sorted({r["phase"] for r in sheet if r["phase"] != o.phase})

    findings: list[dict] = []
    status, plan, parcels = "succeeded", None, []
    try:
        if phase_report and phase_report["kept"] == 0:
            reject("front_gate", "phase_missing_or_mismatch",
                   f"no features have {o.phase_field}={o.phase if o.phase_value is None else o.phase_value!r}",
                   drawing_phases=phase_report["values_in_field"], blank_values=phase_report["blank"])
        layers = drop_exact_duplicates(layers, findings)
        plan = front_gate(layers, sheet, schema_errors, o, mapping, working, envelope, findings)
        heavy(plan, sheet, o, mapping, working, envelope, findings, parcels)
        if any(f["disposition"] == "escalate" for f in findings):
            status = "escalated"
    except Stop as s:
        status = s.status
        if s.finding not in findings:
            findings.append(s.finding)

    emitted = [p for p in parcels if p.status == "emitted"] if status == "succeeded" else []
    files = _write_outputs(out, parcels, emitted, o, working, findings)
    if not parcels:
        files.update(_write_source(out, layers, mapping, working))
    if plan:
        files.update(_write_points(out, plan["by_role"], mapping, working))
    fp = fingerprint(parcels) if parcels else None

    summary = {
        "status": status,
        "contract_version": CONTRACT_VERSION,
        "mode": "sheet" if o.sheet is not None else "no_sheet",
        "phase": o.phase,
        "mapping": {k: v for k, v in mapping.items() if v},
        "working_crs": working, "envelope": env_src,
        "parcels_emitted": len(emitted),
        "parcels_built": len(parcels),
        "dropped": dict(Counter(p.status for p in parcels if p.status.startswith("dropped"))),
        "findings_by_code": dict(Counter(f["code"] for f in findings)),
        "blocking": [f for f in findings if f["disposition"] != "warning"],
        "warnings_sample": [f["message"] for f in findings if f["disposition"] == "warning"][:8],
        "outputs": files,
        "parcel_fingerprint": fp,
    }
    if plan:
        summary["plan"] = {"roles": plan["roles"], "carrier": plan["carrier"],
                           "block_branch": plan["block_branch"], "input_state": plan["input_state"]}
    if o.sheet is not None:
        summary["sheet_rows"] = len(sheet)
        summary["sheet_kind"] = o.sheet_kind
        prov = Path(o.sheet).with_suffix(".json")
        if o.sheet_kind == "sitemap" and prov.exists():  # how the plan was read (extracted / transcribed, Claude's notes)
            meta = json.loads(prov.read_text())
            summary["sheet_source"] = {k: meta[k] for k in ("source", "lot_styles", "block_source", "region", "notes", "block_ties") if k in meta}
    if o.assign:
        summary["labels_from"] = "assignment table (site map matched to numbered parcels by Claude) - needs human review"
    if derive_reports:
        summary["derive"] = derive_reports
    if phase_report:
        summary["phase_filter"] = phase_report
    renamed = sorted({v for v in [phase_given] + raw_sheet_phases if v != o.phase})
    if renamed:
        summary["phase_cleaned"] = {"from": renamed, "stamped": o.phase}
    summary["crs"] = _provenance(layers, declared, working, o)
    if scaled:
        summary["crs"]["ground_scale"] = scaled
    if plan and plan["ground_check"]:
        summary["crs"]["ground_check"] = plan["ground_check"]
    summary["review_required"] = _review_reasons(summary, emitted)
    (out / "summary.json").write_text(json.dumps(summary, indent=1, default=str))
    return summary


def _archive_previous(out: Path) -> None:
    """Re-running into the same --out keeps the earlier attempt under _previous/<n>/ instead of overwriting it."""
    if not (out / "summary.json").exists():
        return
    prev = out / "_previous"
    n = 1 + max([int(d.name) for d in prev.glob("*") if d.name.isdigit()] or [0])
    dest = prev / str(n)
    dest.mkdir(parents=True)
    for f in out.iterdir():  # only this run's own outputs move; files the user wrote (assign.csv, sheets) stay
        if f.is_file() and (f.name in RUN_OUTPUTS or f.name.startswith("render_")):
            f.rename(dest / f.name)


def _review_reasons(summary: dict, emitted: list) -> list[str]:
    """Things no automatic check can catch: the parcels must be looked at on imagery / against the plan."""
    why = []
    for s in summary["crs"]["sources"]:
        if s["source"] != "prj/metadata":
            why.append(f"source CRS of {s['layer']} was {s['source']} (EPSG:{s['epsg']}): a wrong CRS or the wrong stage can be "
                       "hundreds of metres off without failing any check; confirm on satellite imagery")
    if summary["crs"].get("ground_scale"):
        why.append(f"coordinates were scaled ground -> grid by --ground-scale (csf {summary['crs']['ground_scale']['csf']}): "
                   "confirm the factor with the surveyor and check the lots meet the adjacent phase")
    gc = summary["crs"].get("ground_check")
    if gc and "factor" not in gc:
        why.append(f"ground-vs-grid check was inconclusive ({gc.get('note')}): confirm on imagery that the lots meet the adjacent phase")
    if summary.get("labels_from"):
        why.append("labels come from an assignment table matched to the site map by Claude")
    src = (summary.get("sheet_source") or {}).get("source", "")
    if "transcribed" in src or (summary.get("sheet_source") or {}).get("notes"):
        why.append("the lot sheet was read off the site map with judgment calls (see sheet_source.notes)")
    if emitted:
        c = shapely.unary_union([p.geom for p in emitted]).centroid
        lon, lat = crsmod.transformer(summary["working_crs"], 4326).transform(c.x, c.y)
        summary["center_lonlat"] = [round(lon, 5), round(lat, 5)]
    return sorted(set(why))


def _provenance(layers: list[Layer], declared: dict, working: int, o: Options) -> dict:
    """Where the coordinates came from — so a later datum migration can find NAD83-sourced lots."""
    src = []
    for l in layers:
        epsg = l.srid or working
        how = "prj/metadata" if declared.get(l.name.split("#")[0], declared.get(l.name)) else (
            "assumed (--assume-source-crs)" if l.srid else "working CRS fallback (§8)")
        src.append({"layer": l.name, "epsg": epsg, "datum": crsmod.datum_family(epsg),
                    "datum_name": crsmod.CRS.from_epsg(epsg).geodetic_crs.name, "source": how,
                    **({"prj": l.prj_status} if l.prj_status != "recognised" else {})})
    rule = ("NAD83 sources: unprojected, taken as NAD83(CSRS)v7 (no grid correction), shifted to WGS 84 (G2139) via ITRF2014 "
            f"at epoch {crsmod.DATUM_EPOCH}; WGS84 sources unchanged" if crsmod.DATUM_SHIFT == "csrs1997" else
            "no datum shift: NAD83 values labelled WGS84 (old platform convention)")
    return {"datum_shift": crsmod.DATUM_SHIFT, "rule": rule,
            "working_crs": working, "sources": src}


def crosscheck(primary: dict, o: Options) -> dict:
    """Compare the primary run's emitted parcels with the polygons of a second copy of the drawing BY SHAPE.

    Labels and phase attributes are not used (copies often label phases differently), so this measures only
    whether the two copies put the same lots in the same place."""
    res: dict = {"other": o.crosscheck}
    a_path = primary["outputs"].get("parcels_geojson")
    if not a_path:
        res["note"] = "primary run emitted no parcels; nothing to compare"
        return res
    w = primary["working_crs"]
    other = split_mixed(read_layers(o.crosscheck))
    polys = [l for l in other if l.geometry_type == "polygon"]
    lines = [l for l in other if l.geometry_type == "line"]
    parts = []
    for l in polys or lines:
        g = reproject(l.geoms, l.srid or w, w)
        parts += [p.geom for p in construct(g, l.props, "closed_polygons" if polys else "clean_lines", o.snap_tolerance)]
    res["other_crs"] = sorted({l.srid for l in other if l.srid})
    if not parts:
        res["note"] = "the other copy has no polygons / polygonizable lines"
        return res
    A = reproject(np.array([shapely.from_geojson(json.dumps(f["geometry"])) for f in
                            json.loads(Path(a_path).read_text())["features"]], dtype=object), 4326, w)
    B = np.empty(len(parts), dtype=object)
    B[:] = parts
    tree = STRtree(B)
    ious, dx, dy, unmatched = [], [], [], 0
    for a in A:
        cand = tree.query(a, predicate="dwithin", distance=5.0)
        best = max(cand, key=lambda j: shapely.area(shapely.intersection(a, B[j])) / shapely.area(shapely.union(a, B[j])), default=None)
        iou = shapely.area(shapely.intersection(a, B[best])) / shapely.area(shapely.union(a, B[best])) if best is not None else 0.0
        if iou < 0.5:
            unmatched += 1
            continue
        ious.append(iou)
        dx.append(B[best].centroid.x - a.centroid.x)
        dy.append(B[best].centroid.y - a.centroid.y)
    res.update(parcels=len(A), matched=len(ious), unmatched=unmatched)
    if ious:
        dist = np.hypot(dx, dy)
        res.update(median_offset_m=round(float(np.median(dist)), 3), max_offset_m=round(float(dist.max()), 3),
                   mean_dx_m=round(float(np.mean(dx)), 3), mean_dy_m=round(float(np.mean(dy)), 3),
                   median_iou=round(float(np.median(ious)), 4))
    # with the datum shift both copies are true WGS84 and agree to a few cm; 0.15 m catches a wrong export shift
    limit = 0.15 if crsmod.DATUM_SHIFT == "csrs1997" else 0.5
    res["disagrees"] = bool(unmatched or (ious and np.median(np.hypot(dx, dy)) > limit))
    res["limit_m"] = limit
    return res


def filter_phase(layers: list[Layer], label: str, phase: str) -> tuple[list[Layer], dict]:
    """Multi-phase drawing: keep only features whose phase attribute equals the submission phase."""
    out, values, kept, had, blank = [], set(), 0, False, 0
    for l in layers:
        f = R.field_of(l, label)
        if f is None:
            out.append(l)
            continue
        had = True
        vals = [p.get(f) for p in l.props]
        values |= {v for v in vals if v is not None}
        blank += sum(1 for v in vals if not str(v or "").strip())
        mask = np.array([(not str(v or "").strip()) if phase == "" else same_phase(v, phase) for v in vals])
        kept += int(mask.sum())
        if mask.any():
            out.append(replace(l, geoms=l.geoms[mask], props=[p for p, m in zip(l.props, mask) if m]))
    if not had:
        raise ValueError(f"--phase-field '{label}' is not a field on any layer")
    report = {"field": label, "selected": phase, "values_in_field": sorted(values), "blank": blank, "kept": kept}
    return (out if kept else layers), report  # kept == 0 -> run() rejects phase_missing_or_mismatch


def drop_exact_duplicates(layers: list[Layer], findings: list) -> list[Layer]:
    """Identical features (same attributes, same geometry) are one feature exported twice."""
    out = []
    for l in layers:
        groups: dict = defaultdict(list)  # attribute tuple -> kept geometries
        keep = []
        for g, p in zip(l.geoms, l.props):
            k = tuple(sorted(p.items()))
            b = g.bounds
            tol = 1e-7 * max(b[2] - b[0], b[3] - b[1], 1e-9)  # scale-free: works in degrees or metres
            dup = any(shapely.hausdorff_distance(g, h) <= tol for h in groups[k])
            keep.append(not dup)
            if not dup:
                groups[k].append(g)
        n = keep.count(False)
        if n:
            findings.append(F("warning", "front_gate", "filler_polygon_dropped",
                              f"{n} exact duplicate feature(s) in layer {l.name} dropped", layer=l.name, count=n))
            mask = np.array(keep)
            l = replace(l, geoms=l.geoms[mask], props=[p for p, m in zip(l.props, keep) if m])
        out.append(l)
    return out


def _write_outputs(out: Path, parcels, emitted, o: Options, working, findings) -> dict:
    files = {"findings": str(out / "findings.json"), "summary": str(out / "summary.json")}
    (out / "findings.json").write_text(json.dumps(findings, indent=1, default=str))
    if parcels:  # every built parcel with its fate — the review / site-map-labelling surface
        _, g4326 = to_ewkb_4326([p.geom for p in parcels], working)
        feats = [{"type": "Feature", "geometry": json.loads(shapely.to_geojson(g)),
                  "properties": {"parcel_id": p.pid, "lot": p.lot, "block": p.block, "status": p.status,
                                 "area_m2": round(p.geom.area, 1)}}
                 for p, g in zip(parcels, g4326)]
        (out / "all_parcels.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
        files["all_parcels"] = str(out / "all_parcels.geojson")
    for stale in ("parcels.csv", "parcels.geojson"):
        (out / stale).unlink(missing_ok=True)
    if emitted:
        hexes, g4326 = to_ewkb_4326([p.geom for p in emitted], working)
        cols = ["lot", "block", "phase"] + (["plan"] if o.include_plan else []) + ["geom"]
        with (out / "parcels.csv").open("w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(cols)
            for p, h in sorted(zip(emitted, hexes), key=lambda t: (_nat(t[0].block), _nat(t[0].lot))):
                row = [p.lot, p.block, o.phase] + ([p.plan or ""] if o.include_plan else []) + [h]
                w.writerow(row)
        feats = [{"type": "Feature", "geometry": json.loads(shapely.to_geojson(g)),
                  "properties": {"lot": p.lot, "block": p.block, "phase": o.phase,
                                 **({"plan": p.plan} if o.include_plan and p.plan else {})}}
                 for p, g in zip(emitted, g4326)]
        (out / "parcels.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
        files["parcels_csv"] = str(out / "parcels.csv")
        files["parcels_geojson"] = str(out / "parcels.geojson")
    return files


def _write_source(out: Path, layers: list[Layer], mapping: dict, working: int) -> dict:
    """The drawing's lot shapes as delivered (4326), for render when the run stopped before building parcels."""
    feats = []
    for l in layers:
        if l.geometry_type not in ("polygon", "line"):
            continue
        g = reproject(l.geoms, l.srid or working, 4326)
        lots, blks = R.values(l, mapping.get("lot")), R.values(l, mapping.get("block"))
        for i, (gg, lot, blk) in enumerate(zip(g, lots, blks)):
            feats.append({"type": "Feature", "geometry": json.loads(shapely.to_geojson(gg)),
                          "properties": {"parcel_id": i + 1, "lot": lot, "block": blk, "status": "source", "layer": l.name}})
    if not feats:
        return {}
    (out / "source.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
    return {"source": str(out / "source.geojson")}


def _write_points(out: Path, by_role: dict, mapping: dict, working: int) -> dict:
    """Identifier points used by the run (lot / block points), 4326, for render + review."""
    feats = []
    for role, label in (("lot_points", "lot"), ("block_points", "block")):
        lyr = by_role.get(role)
        if lyr is None:
            continue
        g = reproject(lyr.geoms, lyr.srid or working, 4326)
        for gg, v in zip(g, R.values(lyr, mapping.get(label))):
            if v is not None:
                feats.append({"type": "Feature", "geometry": json.loads(shapely.to_geojson(shapely.point_on_surface(gg))),
                              "properties": {"role": role, "value": v}})
    if not feats:
        return {}
    (out / "points.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
    return {"points": str(out / "points.geojson")}


def _nat(s):
    import re
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s or "")]

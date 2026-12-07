#!/usr/bin/env python3
"""LotWorks parcel import CLI. All output is JSON on stdout.

  lw.py discover <ticket_folder>
  lw.py inspect  <geometry> [--working-crs EPSG]
  lw.py sheet    <csv> [--lot COL --block COL --phase COL --plan COL]
  lw.py derive   <geometry> --derive LAYER:FIELD[:REGEX] | --derive auto
  lw.py run      <geometry> --phase P (--lot F --block F | --derive ...) (--sheet CSV | --no-sheet) --out DIR
  lw.py render   <run_dir> [--label labels|ids] [--bbox ...]
  lw.py compare  <parcels.geojson> <reference.csv|.gpkg> --working-crs EPSG
"""
from __future__ import annotations

import argparse
import json
import sys
import warnings

warnings.filterwarnings("ignore")  # pyogrio "Measured (M) geometry" noise; real problems surface as findings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lwgeo import derive as derivemod  # noqa: E402
from lwgeo import io as lwio  # noqa: E402
from lwgeo.inspect import inspect_layers  # noqa: E402


def emit(obj) -> None:
    json.dump(obj, sys.stdout, indent=1, default=str)
    sys.stdout.write("\n")


def cmd_discover(a):
    emit(lwio.discover(a.folder))


def cmd_inspect(a):
    layers = lwio.split_mixed(lwio.read_layers(a.path))
    emit(inspect_layers(layers, a.working_crs))


def cmd_sheet(a):
    colmap = {k: getattr(a, k) for k in ("lot", "block", "phase", "plan") if getattr(a, k)}
    parsed = lwio.parse_sheet(a.csv, colmap)
    rows = parsed["rows"]
    emit({
        "rows": len(rows),
        "schema_errors": parsed["schema_errors"][:20],
        "phases": sorted({r["phase"] for r in rows}),
        "blocks": sorted({r["block"] for r in rows}),
        "sample": rows[:5],
    })


def cmd_derive(a):
    layers = lwio.split_mixed(lwio.read_layers(a.path))
    out, reports = derivemod.apply(layers, a.derive)
    emit({"derive": reports, "layers_after": [f"{l.name} ({l.geometry_type}, {l.count})" for l in out]})


def cmd_run(a):
    from lwgeo import crs as crsmod
    crsmod.set_datum_shift(a.datum_shift)
    from lwgeo.pipeline import Options, run

    if a.sheet is None and not a.no_sheet:
        raise ValueError("pass --sheet CSV, or --no-sheet to use the shapefile's own labels as the source of truth")
    env = [float(v) for v in a.envelope.split(",")] if a.envelope else None
    o = Options(
        geometry=a.path, phase=a.phase, lot=a.lot, block=a.block, plan=a.plan,
        sheet=None if a.no_sheet else a.sheet,
        sheet_cols={k: v for k, v in (("lot", a.sheet_lot), ("block", a.sheet_block), ("phase", a.sheet_phase_col), ("plan", a.sheet_plan)) if v},
        sheet_phase=a.sheet_phase, derive=a.derive or [], layers=a.layer or [], phase_field=a.phase_field,
        phase_value=a.phase_value,
        assume_source_crs=a.assume_source_crs, working_crs=a.working_crs, market=a.market, envelope=env,
        envelope_circle=[float(v) for v in a.envelope_circle.split(",")] if a.envelope_circle else None, snap_tolerance=a.snap_tolerance, include_plan=a.include_plan, out=a.out,
    )
    o.crosscheck = a.crosscheck
    o.sheet_kind = a.sheet_kind
    o.assign = a.assign
    o.adjacent = a.adjacent or []
    o.ground_scale = a.ground_scale
    summary = run(o)
    if a.crosscheck:
        from lwgeo.pipeline import crosscheck
        cc = crosscheck(summary, o)
        summary["crosscheck"] = cc
        if cc.get("disagrees"):
            f = {"disposition": "warning", "zone": "front_gate", "code": "copy_disagreement",
                 "message": f"the two copies of this drawing differ (median {cc.get('median_offset_m')} m, "
                            f"{cc.get('only_primary', 0)}/{cc.get('only_other', 0)} unmatched keys); output uses {a.path}",
                 "context": cc}
            summary.setdefault("warnings_sample", []).insert(0, f["message"])
            fpath = Path(a.out, "findings.json")
            fpath.write_text(json.dumps(json.loads(fpath.read_text()) + [f], indent=1, default=str))
        Path(a.out, "summary.json").write_text(json.dumps(summary, indent=1, default=str))
    if a.compare and summary.get("outputs", {}).get("parcels_geojson"):
        from lwgeo.compare import compare
        summary["compare"] = compare(summary["outputs"]["parcels_geojson"], a.compare, summary["working_crs"])
        Path(a.out, "summary.json").write_text(json.dumps(summary, indent=1, default=str))
    emit(summary)


def cmd_render(a):
    from lwgeo.render import render
    summary = json.loads(Path(a.run_dir, "summary.json").read_text())
    if not (Path(a.run_dir, "all_parcels.geojson").exists() or Path(a.run_dir, "source.geojson").exists()):
        stop = (summary.get("blocking") or [{}])[0]
        emit({"note": "nothing to render: the run stopped before any parcels were built",
              "status": summary.get("status"), "stopped_at": stop.get("code"), "message": stop.get("message")})
        return
    bbox = [float(v) for v in a.bbox.split(",")] if a.bbox else None
    emit(render(a.run_dir, a.png or str(Path(a.run_dir, f"render_{a.label}.png")), summary["working_crs"], a.label, bbox))


def cmd_sitemap_extract(a):
    from lwgeo.sitemap import extract
    emit(extract(a.file, a.out, a.page))


def cmd_sitemap_sheet(a):
    from lwgeo.sitemap import build_sheet
    region = [float(v) for v in a.region.split(",")] if a.region else None
    emit(build_sheet(a.out, a.lot_style, a.phase, a.block_style, region, expect=a.expect))


def cmd_assign_template(a):
    """parcel_id,lot,block CSV for every built parcel of a run, to fill in from the site map."""
    feats = json.loads(Path(a.run_dir, "all_parcels.geojson").read_text())["features"]
    fp = json.loads(Path(a.run_dir, "summary.json").read_text())["parcel_fingerprint"]
    out = Path(a.out or Path(a.run_dir, "assign.csv"))
    lines = [f"# fingerprint: {fp}", "# fill lot and block from the site map; leave both blank for roads / PUL / walkways",
             "parcel_id,area_m2,lot,block"]
    lines += [f"{f['properties']['parcel_id']},{f['properties']['area_m2']},{f['properties']['lot'] or ''},{f['properties']['block'] or ''}"
              for f in feats]
    out.write_text("\n".join(lines) + "\n")
    emit({"template": str(out), "parcels": len(feats), "fingerprint": fp,
          "next": f"render {a.run_dir} --label ids, fill the table from the site map, then run ... --assign {out}"})


def cmd_sitemap_crop(a):
    from lwgeo.sitemap import crop
    emit({"png": crop(a.out, [float(v) for v in a.region.split(",")], a.dpi)})


def cmd_compare(a):
    from lwgeo.compare import compare
    emit(compare(a.parcels, a.reference, a.working_crs))


def main():
    ap = argparse.ArgumentParser(prog="lw.py")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("discover", help="classify files in a ticket folder")
    p.add_argument("folder")
    p.set_defaults(fn=cmd_discover)

    p = sub.add_parser("inspect", help="enumerate layers/fields, resolve CRS, suggest mapping")
    p.add_argument("path")
    p.add_argument("--working-crs", type=int, default=None)
    p.set_defaults(fn=cmd_inspect)

    p = sub.add_parser("sheet", help="parse + summarize a mapping sheet CSV")
    p.add_argument("csv")
    for k in ("lot", "block", "phase", "plan"):
        p.add_argument(f"--{k}", default=None, help=f"column holding {k}")
    p.set_defaults(fn=cmd_sheet)

    p = sub.add_parser("derive", help="preview parsing lot/block out of one text field")
    p.add_argument("path")
    p.add_argument("--derive", action="append", required=True, help="LAYER:FIELD[:REGEX] or 'auto'")
    p.set_defaults(fn=cmd_derive)

    p = sub.add_parser("run", help="front gate + heavy transform -> parcels.csv / parcels.geojson")
    p.add_argument("path")
    p.add_argument("--phase", required=True, help="the ONE phase of this submission (stamped on every parcel)")
    p.add_argument("--lot", help="field label holding lot (default _lot when --derive is used)")
    p.add_argument("--block", help="field label holding block (default _block when --derive is used)")
    p.add_argument("--plan", help="field label holding plan (optional)")
    p.add_argument("--derive", action="append", help="LAYER:FIELD[:REGEX] or 'auto' (repeatable)")
    p.add_argument("--sheet", help="developer mapping sheet CSV (mode S)")
    p.add_argument("--no-sheet", action="store_true", help="no sheet: shapefile labels are the source of truth (mode G)")
    p.add_argument("--sheet-kind", choices=["developer", "sitemap"], default="developer",
                   help="sitemap: the sheet was read off the site map; any disagreement with shapefile labels rejects, showing both")
    p.add_argument("--assign", help="parcel_id,lot,block CSV (from assign-template) labelling unlabelled polygons")
    p.add_argument("--sheet-lot"), p.add_argument("--sheet-block"), p.add_argument("--sheet-plan")
    p.add_argument("--sheet-phase-col", help="sheet column holding phase if not 'phase' (e.g. stage)")
    p.add_argument("--sheet-phase", help="sheet rows to use, by their exact phase value (e.g. '15 - FUTURE'); --phase is what is stamped")
    p.add_argument("--layer", action="append", help="use only this layer (repeatable); for multi-stage ZIPs")
    p.add_argument("--phase-field", help="drawing field holding phase: keep only features of --phase (or --phase-value)")
    p.add_argument("--phase-value", help="value of --phase-field to keep when it differs from the stamped --phase ('' = blank)")
    p.add_argument("--assume-source-crs", type=int, help="EPSG for layers with no .prj (default: working CRS)")
    p.add_argument("--working-crs", type=int)
    p.add_argument("--envelope-circle", help="LAT,LON,KM around the community (outside the known markets)")
    p.add_argument("--market", help="calgary|edmonton|reddeer|lethbridge|winnipeg|saskatoon|regina|kelowna")
    p.add_argument("--envelope", help="minx,miny,maxx,maxy in the working CRS")
    p.add_argument("--snap-tolerance", type=float, default=0.05, help="metres (line repair, §9a)")
    p.add_argument("--include-plan", action="store_true", help="output_includes_plan (§12)")
    p.add_argument("--crosscheck", help="second copy of the same drawing in another CRS (e.g. the WGS copy); warns if they differ > 0.15 m")
    p.add_argument("--datum-shift", choices=["csrs1997", "none"], default="csrs1997",
                   help="csrs1997 (default): NAD83 -> WGS84 via NAD83(CSRS) at epoch 1997.0; none: old platform convention, no shift")
    p.add_argument("--compare", help="reference output (table_*.csv / .gpkg) to check the result against")
    p.add_argument("--adjacent", action="append",
                   help="platform parcels of a neighbouring phase (table_*.csv / .gpkg, repeatable): escalates "
                        "suspected_ground_coordinate when the drawing only meets them after a ground->grid scale")
    p.add_argument("--ground-scale", type=float, metavar="K",
                   help="bring ground coordinates to grid: grid = file x K about the projection origin "
                        "(K < 1 is the CSF; K > 1 is read as 1/CSF). Only on the surveyor's confirmed factor")
    p.add_argument("--out", required=True)
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("render", help="draw a run's parcels + identifier points to a PNG")
    p.add_argument("run_dir")
    p.add_argument("--label", choices=["labels", "ids"], default="labels")
    p.add_argument("--bbox", help="minx,miny,maxx,maxy (working CRS) to zoom")
    p.add_argument("--png")
    p.set_defaults(fn=cmd_render)

    p = sub.add_parser("sitemap-extract", help="site map PDF/image -> label styles + page tiles")
    p.add_argument("file")
    p.add_argument("--out", required=True)
    p.add_argument("--page", type=int, default=0)
    p.set_defaults(fn=cmd_sitemap_extract)

    p = sub.add_parser("sitemap-sheet", help="chosen label styles -> sitemap_sheet.csv + check image")
    p.add_argument("out", help="the --out dir of sitemap-extract")
    p.add_argument("--lot-style", action="append", required=True, help="style id(s) holding lot numbers; repeatable or comma list (pass a whole style family)")
    p.add_argument("--block-style", action="append", help="style id(s) holding block numbers; repeatable or comma list (default: 'BLOCK n' / 'BLK. n' text)")
    p.add_argument("--phase", required=True)
    p.add_argument("--region", help="x0,y0,x1,y1 or a polygon x1,y1,x2,y2,x3,y3,... in page points: only this phase's lots")
    p.add_argument("--expect", type=int, help="number of lots the plan should hold (e.g. the parcel count from inspect): warns on a partial read")
    p.set_defaults(fn=cmd_sitemap_sheet)

    p = sub.add_parser("sitemap-crop", help="high-resolution crop of the plan for reading dense labels")
    p.add_argument("out", help="the --out dir of sitemap-extract")
    p.add_argument("--region", required=True, help="x0,y0,x1,y1 in page points (pixels for raster plans)")
    p.add_argument("--dpi", type=int, default=300)
    p.set_defaults(fn=cmd_sitemap_crop)

    p = sub.add_parser("assign-template", help="parcel_id,lot,block table to fill from the site map")
    p.add_argument("run_dir")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_assign_template)

    p = sub.add_parser("compare", help="compare parcels.geojson to a reference output")
    p.add_argument("parcels")
    p.add_argument("reference")
    p.add_argument("--working-crs", type=int, required=True)
    p.set_defaults(fn=cmd_compare)

    a = ap.parse_args()
    try:
        a.fn(a)
    except Exception as e:  # noqa: BLE001
        emit({"error": type(e).__name__, "message": str(e)})
        sys.exit(1)


if __name__ == "__main__":
    main()

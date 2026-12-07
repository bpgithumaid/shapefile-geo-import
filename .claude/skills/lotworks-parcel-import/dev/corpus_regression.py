"""Corpus regression: run every ticket folder unattended and score each output against its earlier LotWorks output.

    .venv/bin/python dev/corpus_regression.py <tickets root> <out dir> [--datum-shift csrs1997|none] [--only SUBSTR]

Picks inputs the way an unattended run would (surveyor shapefile, a usable sheet, inspect's suggested mapping or
--derive auto, phase from the sheet or the folder name). Earlier outputs are read in the old platform convention
(compare.py does that), so results are comparable across datum modes. Writes <out>/results.json and prints a table.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from lwgeo import crs as crsmod  # noqa: E402
from lwgeo import io as lwio  # noqa: E402
from lwgeo.compare import compare  # noqa: E402
from lwgeo.inspect import inspect_layers  # noqa: E402
from lwgeo.pipeline import Options, run  # noqa: E402


def one(ticket: Path, out: Path) -> list[dict]:
    d = lwio.discover(ticket)
    geo = ([g for g in d["geometry"] if g["kind"] == "shapefile_zip"]
           or [g for g in d["geometry"] if g["kind"] == "shapefile_dir"])
    if not geo:
        return [{"ticket": ticket.name, "status": "no_geometry"}]
    prefer = {c["prefer"] for c in d.get("copies", [])}
    geo = [g for g in geo if g["path"] in prefer] or geo
    refs = [r["path"] for r in d["reference_outputs"] if r["path"].endswith(".csv")]
    rows = []
    for g in geo[:3]:
        rec = {"ticket": ticket.name, "geom": g["path"]}
        try:
            layers = lwio.split_mixed(lwio.read_layers(ticket / g["path"]))
            s = inspect_layers(layers)["suggested"]
            m = s["mapping"]
            lot, block, derive = m.get("lot"), m.get("block"), []
            if not (lot and block) and s.get("derive"):
                derive, lot, block = ["auto"], None, None
            sheet = next((x for x in d["sheets"] if "columns" in x and not x.get("headerless")), None)
            col, phase = None, None
            if sheet:
                col = "stage" if "phase" not in sheet["columns"] and "stage" in sheet["columns"] else None
                parsed = lwio.parse_sheet(ticket / sheet["path"], {"phase": col} if col else None)
                phases = sorted({r["phase"] for r in parsed["rows"]})
                if len(phases) == 1:
                    phase = phases[0]
                else:
                    rec["note"] = f"sheet phases {phases[:4]} -> no sheet"
                    sheet = None
            if phase is None:
                mm = re.search(r"_([0-9]+[A-Za-z]*)$", ticket.name)
                phase = mm.group(1) if mm else "1"
            if not lot and not derive:
                rec["status"] = "no_mapping"
                rows.append(rec)
                continue
            wk = s.get("working_crs") or (s.get("srid_guesses") or [{}])[0].get("epsg")
            o = Options(geometry=str(ticket / g["path"]), phase=phase, lot=lot, block=block, plan=m.get("plan"),
                        sheet=str(ticket / sheet["path"]) if sheet else None,
                        sheet_cols={"phase": col} if col else {}, derive=derive,
                        phase_field=m.get("phase") if m.get("phase") and not sheet else None,
                        working_crs=wk if wk and wk != 4326 else None, out=str(out / ticket.name / Path(g["path"]).stem))
            r = run(o)
            rec.update(status=r["status"], n=r["parcels_emitted"],
                       blocking=[f"{b['code']}: {b['message'][:100]}" for b in r["blocking"]][:2])
            if refs and r["outputs"].get("parcels_geojson"):
                best = max((compare(r["outputs"]["parcels_geojson"], ticket / x, r["working_crs"]) for x in refs),
                           key=lambda c: (c["matched_keys"], c["iou_median"]))
                rec["cmp"] = f'{best["verdict"]} {best["matched_keys"]}/{best["reference_keys"]} iou_min={best["iou_min"]}'
        except Exception as e:  # noqa: BLE001
            rec.update(status="ERROR", error=f"{type(e).__name__}: {str(e)[:150]}")
        rows.append(rec)
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("out")
    ap.add_argument("--datum-shift", default="csrs1997", choices=["csrs1997", "none"])
    ap.add_argument("--only")
    a = ap.parse_args()
    crsmod.set_datum_shift(a.datum_shift)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    results = []
    for t in sorted(Path(a.root).iterdir()):
        if t.is_dir() and (not a.only or a.only in t.name):
            results += one(t, out)
    (out / "results.json").write_text(json.dumps(results, indent=1))
    for r in results:
        print(f'{r["ticket"][:34]:34} {r.get("status", ""):11} n={str(r.get("n", "-")):4} {r.get("cmp", "")}')
        for b in r.get("blocking", []):
            print("      ", b)
        if r.get("error"):
            print("       ERR", r["error"])
    print(Counter(r.get("status") for r in results))
    print(Counter((r.get("cmp") or "no-compare").split()[0] for r in results if r.get("status") == "succeeded"))


if __name__ == "__main__":
    main()

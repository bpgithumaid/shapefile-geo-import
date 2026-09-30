#!/usr/bin/env python3
"""LotWorks parcel import CLI. All output is JSON on stdout.

  lw.py discover <ticket_folder>
  lw.py inspect  <geometry_path> [--working-crs EPSG]
  lw.py sheet    <csv> [--lot COL --block COL --phase COL --plan COL]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lwgeo import io as lwio  # noqa: E402
from lwgeo.inspect import inspect_layers  # noqa: E402


def emit(obj) -> None:
    json.dump(obj, sys.stdout, indent=1, default=str)
    sys.stdout.write("\n")


def cmd_discover(a):
    emit(lwio.discover(a.folder))


def cmd_inspect(a):
    layers = lwio.read_layers(a.path)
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

    a = ap.parse_args()
    try:
        a.fn(a)
    except Exception as e:  # noqa: BLE001
        emit({"error": type(e).__name__, "message": str(e)})
        sys.exit(1)


if __name__ == "__main__":
    main()

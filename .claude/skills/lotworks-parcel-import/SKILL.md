---
name: lotworks-parcel-import
description: Process surveyor shapefiles / GeoPackages / DXF of subdivision lots into validated LotWorks parcels (lot, block, phase, EPSG:4326 EWKB), following the LotWorks Geospatial Import Contract v0.4.0. Use when asked to process, import, validate, or convert a shapefile, lot lines, parcel polygons, or a ZD map ticket folder, including when the only label source is a site-map image/PDF or the shapefile's own attributes.
---

# LotWorks parcel import

Turns a ticket's geometry into `lot,block,phase,[plan],geom` rows (geom = hex EWKB, SRID 4326,
single-part polygon). The geometry steps are deterministic and live in `scripts/` — run them
rather than reasoning about coordinates yourself. Your job is choosing inputs, confirming the
mapping, reading findings, and (when needed) reading a site-map image.

Contract rules and the findings taxonomy: `references/contract.md`. Read it when a finding needs
interpreting.

## Setup (once per session)

```bash
SK=<this skill dir>
PY=$(bash "$SK/scripts/bootstrap.sh")   # creates $SK/.venv on first run (~1 min)
```

All commands print JSON to stdout: `"$PY" "$SK/scripts/lw.py" <cmd> ...`

## Workflow

### 1. Discover the ticket folder
`lw.py discover <folder>` classifies files into:
- `geometry` — `.zip` / shapefile dir / `.gpkg` / `.dxf`. A `.zip` and its extracted folder are
  the same data; inspect one.
- `sheets` — developer mapping CSVs (lot/block/phase columns). **Source of truth when present.**
- `sitemaps` — PDF / JPG / PNG plans with lots drawn and labelled.
- `reference_outputs` — `table_*.csv` / `table_*.gpkg` with a geometry column. These are
  **earlier finished LotWorks outputs**, not inputs. Use them only to check results, never as the
  sheet (that would be circular) unless the user says otherwise.
- `cad_only` — `.dwg` with no vector export: say it is unsupported and ask for a shapefile/GPKG/DXF.

### 2. Choose the source-of-truth mode
| Mode | When | Arbiter |
|---|---|---|
| **S — sheet** | a mapping CSV exists | the CSV (contract default) |
| **I — site map** | no CSV, but a site-map image/PDF | a sheet you transcribe from the image (step 4, not built yet) |
| **G — geometry only** | no CSV, no site map | the shapefile's own lot/block labels (no-sheet mode) |

Tell the user which mode you picked and why before running.

### 3. Inspect the geometry
`lw.py inspect <geometry_path> [--working-crs EPSG]` returns per layer: geometry type, count,
source SRID, bbox (source + 4326), market, and every attribute field with distinct count and
samples. `suggested` gives:
- `mapping` — candidate field labels for lot / block / plan / phase, and which layers carry them.
- `market` + `working_crs` — from where the data falls. Outside all markets it suggests a
  UTM/3TM code from the location (`working_crs_basis` says so).
- `srid_guesses` — for layers with no `.prj`: CRSs that place the data inside a market. One
  guess → use it as the working CRS. Several → ask the user.
- `annotation_layers` — a point field mixing `BLOCK n` text and bare lot numbers (the QCE
  family). These need the annotation splitter (step 3, not built yet).

Confirm the mapping with the user (labels, not layers — §5) unless it is unambiguous.

### 4. Phase
One phase per submission (§4). Take it from the sheet's `phase` column; else from the user;
else propose the trailing token of the ticket folder name (`17848_zd_hopewell_mahogany_18` → `18`)
and confirm. A folder like `uplands_29ABC` spans several phases: each phase is its own run.

### 5. Parse the sheet (mode S)
`lw.py sheet <csv> [--lot COL --block COL --phase COL --plan COL]` → row count, schema errors,
phases, blocks. Schema errors are a `mapping_sheet_invalid` reject; report them, don't patch the CSV.

### 6. Run the pipeline — step 2, not built yet
### 7. Site-map image mode — step 4, not built yet

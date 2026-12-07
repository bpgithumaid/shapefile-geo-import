---
name: lotworks-parcel-import
description: Process surveyor shapefiles of subdivision lots into validated LotWorks parcels (lot, block, phase, EPSG:4326 EWKB), following the LotWorks Geospatial Import Contract v0.4.0. Use when asked to process, import, validate, or convert a shapefile, lot lines, parcel polygons, or a ZD map ticket folder, including when the only label source is a site-map PDF/image or the shapefile's own attributes.
---

# LotWorks parcel import

Turns a ticket's surveyor shapefile into `lot,block,phase,[plan],geom` rows (geom = hex EWKB,
SRID 4326, single-part polygon). The geometry steps are deterministic and live in `scripts/` — run
them rather than reasoning about coordinates yourself. Your job is choosing inputs, confirming the
mapping, reading findings, and (when needed) reading a site map.

**Scope: shapefiles only** (`.zip`, an extracted folder, or `.shp`). DXF / DWG / other CAD are out of
scope: say so and ask for a shapefile. GeoPackages in a ticket are usually analyst exports, not the
surveyor's file: use one only if the user says it is the input.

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
- `geometry` — surveyor shapefiles (`shapefile_zip` / `shapefile_dir`). A `.zip` and its extracted
  folder are the same data; use one. **Pass the zip or the shapefile folder itself, not the ticket
  folder**, unless `discover` lists the ticket folder (`.`) as the shapefile dir.
- `other_vector` — GeoPackages (see Scope). `unsupported` — CAD and other formats.
- `sheets` — developer mapping CSVs. **Source of truth when present.** `headerless: true` = the first
  row is data (a `mapping_sheet_invalid` reject as-is; report it). `.xlsx` sheets are listed as
  unreadable: ask for a CSV. Several sheets: use the one whose lot/block/phase columns cover this
  phase; if two disagree, report both and ask.
- `sitemaps` — PDF / JPG / PNG plans with lots drawn and labelled.
- `reference_outputs` — earlier finished LotWorks outputs (`table_*`, CSVs with a geometry column,
  exports whose layers are `table_*`). **Never inputs, never the sheet, never opened to "check" a
  choice.** Use them only via `--compare` after a run, when the user asks for a comparison.
- `copies` — the same drawing delivered twice, named by CRS (`UTM_25_0446` / `WGS_25_0446`, Qualico
  Winnipeg). **Use the UTM copy (`prefer`)** and pass the WGS copy as `--crosscheck`. With the datum rule
  below the two copies agree to about 1 mm (Qualico's software applies the same transformation), so a
  `copy_disagreement` now means one of the copies is wrong: report it.
- `revisions` — an original and a revised drawing (`..._28` / `..._28-rev`, `X` / `X-GRID (UPDATED)`): use
  the revision and say so. A `note` on a GRID revision means the original is probably in ground coordinates
  (lots 1-2 km off): never process the original.
- `earlier_results_skipped` — folders of earlier runs or exports (`output/`, `out_*`, `_previous/`,
  `_superseded/`, any folder with a run's `summary.json`). Their files are never listed as inputs; do not
  open them to choose inputs either.
- `note` — present when there is no surveyor shapefile at all: nothing to process; tell the user what
  the folder does contain.

### 2. Choose the source-of-truth mode
| Mode | When | Arbiter |
|---|---|---|
| **S — sheet** | a usable mapping CSV exists | the CSV (contract default) |
| **I — site map** | no usable CSV, but a site-map PDF/image | the plan, read into `sitemap_sheet.csv` (step 9) |
| **G — geometry only** | neither | the shapefile's own lot/block labels (no-sheet mode) |

Tell the user which mode you picked and why before running.

### 3. Inspect the geometry
`lw.py inspect <geometry_path> [--working-crs EPSG]` returns per layer: geometry type, count,
source SRID and `srid_source` (`prj/metadata`, `prj present but not an EPSG code`, or `absent`), bbox
(source + 4326), market, and every attribute field with distinct count and samples. `suggested` gives:
- `mapping` — candidate field labels for lot / block / plan / phase, and which layers carry them.
- `market` + `working_crs` — from where the data falls. Outside all markets it suggests a
  UTM/3TM code from the location (`working_crs_basis` says so).
- `srid_guesses` — for layers without a usable `.prj`: CRSs that place the data inside a market. One
  guess → `--assume-source-crs` it. Several → pick the one whose market matches the community (folder
  name, site map, developer) or ask. Either way the run is flagged for review on imagery.
- `derive` — **a field that holds lot and block together** (step 3b). If `inspect` lists a `derive`
  entry, pass it (`--derive auto` or the exact `LAYER:FIELD`); without it the run will see lots but no
  blocks and reject `no_block_carrier`.
- `mapping.phase` — the drawing has its own phase field: pass it as `--phase-field` (step 4).

Confirm the mapping with the user (labels, not layers — §5) unless it is unambiguous.

### 3b. One field holding both lot and block
Surveyors often put identifiers in a single text field. Two shapes, both handled by `--derive`:
- **composite** — each feature has everything: `PLAN 2511642 BLOCK 15 LOT 28`,
  `LOT 2, BLOCK 1, PLAN 182 2720`, `L12 B3`. Parsed into `_lot` / `_block` / `_plan` on the same layer.
- **mixed** — one annotation field, different features say different things (QCE family):
  `BLOCK 26` on some points, `12` or `LOT 1` on others. The layer is split into
  `<layer>#lot_points` and `<layer>#block_points`; blocks are then stamped by connectivity (§7a.3).

Preview before running: `lw.py derive <geometry> --derive auto` (or `LAYER:FIELD`). Check
`ignored_sample` — setback distances (`5.49`), street names and notes are ignored, not guessed.
For another format, pass a regex with named groups: `--derive 'LAYER:FIELD:(?P<block>\d+)-(?P<lot>\d+)'`.
When `--derive` is used, `--lot/--block` default to `_lot/_block`.

### 4. Phase
One phase per submission (§4). Where to take it from, in this order, recording the choice:
1. the drawing's own phase field (`mapping.phase`), when it has one;
2. the sheet's `phase` column;
3. a stage token in the shapefile / plan name (`Keswick_Stage59` → `59`);
4. the trailing token of the ticket folder name (`17848_zd_hopewell_mahogany_18` → `18`).
When these disagree (folder `glacier_10mf`, drawing `10A`), use the drawing's value and say so.
A folder spanning several phases (`uplands_29ABC`, `emberside_1_1B_1C`) is one run per phase.

The value used to **select** features or sheet rows and the value **stamped** on the output can
differ: `--phase-field F --phase-value V` keeps features with `F = V` (`--phase-value ''` selects
features whose phase is blank); `--sheet-phase V` keeps sheet rows whose phase is exactly `V`
(e.g. `15 - FUTURE`). `--phase` is what is stamped. Status words are not part of a phase: phases are
compared and stamped cleaned (`15 - FUTURE` → `15`, `Phase 6B` → `6B`), so `--phase 15` matches sheet rows
`15 - FUTURE`; `summary.phase_cleaned` records the original values.

### 5. Parse the sheet (mode S)
`lw.py sheet <csv> [--lot COL --block COL --phase COL --plan COL]` → row count, schema errors,
phases, blocks. Schema errors are a `mapping_sheet_invalid` reject; report them, don't patch the CSV.

### 6. Run the pipeline
```bash
"$PY" "$SK/scripts/lw.py" run <geometry> --phase <P> \
    (--lot F --block F [--plan F] | --derive auto | --derive LAYER:FIELD) \
    (--sheet <csv> [--sheet-phase-col stage] [--sheet-phase V] | --no-sheet) \
    --out <dir>
```
Optional: `--layer NAME` (repeatable; pick one stage out of a multi-stage ZIP), `--phase-field F`,
`--phase-value V`, `--assume-source-crs EPSG`, `--working-crs`, `--market ID`,
`--envelope-circle LAT,LON,KM` (outside the 8 markets), `--envelope minx,miny,maxx,maxy`,
`--snap-tolerance M` (default 0.05; only used when lines do not polygonize), `--include-plan`,
`--crosscheck <other copy>`, `--adjacent <platform export>`, `--ground-scale K`. Re-running into the same
`--out` moves the earlier attempt to `_previous/`.

**`--adjacent <table_*.csv | .gpkg>` (repeatable): pass it whenever the community already has a phase on
the platform** (e.g. `GIS_15869_keyranch_ph2.csv`: hex EWKB `the_geom`, any lot/block columns). A surveyor
who exports GROUND coordinates under a grid `.prj` (EPSG:3776 etc.) produces lots that are the right
shape (0.03% too big) but sit northing × (1/CSF − 1) too far north (~1.6 km in Calgary), and nothing
else catches that. The check finds the scale about the projection origin that makes the drawing's corners land on
the neighbour's corners. A factor other than 1 (more than 2 m of shift) escalates
`suspected_ground_coordinate`. `summary.json` `crs.ground_check` records the factor and the shared
corners either way. Without a neighbour, the check cannot run: look at the lots on imagery.

**`--ground-scale K`** applies ground → grid (`grid = file × K` about (0, 0) of the layer's CRS, every
layer) and records it in `summary.json` `crs.ground_scale`. Use it only with the factor the surveyor
confirms, never with the estimate alone. Prefer asking for a grid export. Pass the factor in the form the surveyor
states it: `K < 1` is the CSF and `K > 1` is read as 1/CSF, and these are not interchangeable after rounding
(1/1.000276 = 0.99972408 ≠ 0.999724, 0.43 m apart at Calgary northings). Never hand-scale a file.

stdout is a short summary: `status` (`succeeded` | `rejected` | `escalated`), `parcels_emitted`,
`plan` (roles, carrier A/B, block branch 2/3, input state), `blocking` findings, `dropped` counts,
`warnings_sample`, `review_required`, `center_lonlat`. Files in `--out`:
- `parcels.csv` — `lot,block,phase,[plan],geom` (hex EWKB, SRID 4326). **The deliverable.**
- `parcels.geojson` — the same, for maps.
- `all_parcels.geojson` — every built parcel with `parcel_id` and `status` (emitted / dropped:reason).
- `points.geojson` — lot/block points the run used. `findings.json` — every finding.
- `summary.json` `crs` block — each source layer's EPSG code, datum and how it was resolved
  (`.prj`, assumed, or working-CRS fallback), plus the datum rule used. Report it with the result.

**Datum rule (do not work around it).** Output is true WGS84. A NAD83 source (NAD83 or NAD83(CSRS),
any version) is unprojected, its lon/lat taken as NAD83(CSRS) (no grid correction), and shifted to
WGS84 at coordinate epoch 1997.0 (NAD83(CSRS)v7 → ITRF2014 → WGS 84 (G2139)): about 1.2 m
(Calgary 0.99 m W, 0.75 m N). A file labelled NAD83 and one labelled NAD83(CSRS) give identical
coordinates. WGS84 / Web Mercator sources are not shifted. `--datum-shift none` reproduces the old
platform convention (NAD83 values labelled WGS84), which is how every lot imported before this rule is
stored: **new NAD83-based phases sit ~1.2 m from those older phases until they are migrated**, so say so
whenever the community already has phases on the platform. `--compare` and `--adjacent` read earlier
outputs in that old convention automatically.

**`--crosscheck <other copy>`** compares the emitted parcels with the other copy's polygons **by
shape** (labels and phase fields are ignored, since copies label them differently) and adds a
`copy_disagreement` warning when the median offset exceeds 0.15 m (0.5 m with `--datum-shift none`)
or lots do not overlap.

Mode S uses `--sheet`; mode G uses `--no-sheet`; mode I uses the site-map sheet (step 9). In no-sheet
mode a parcel is emitted only if lot and block look like identifiers (`12`, `12A`, block `7` / `C`);
roads, lanes, `53MR`, `PUL` and lot `0` are dropped as fillers.

### 7. Review before handing over
- Always `lw.py render <out_dir>` and look at the PNG: each block has its own colour (legend at the
  right), lots labelled `lot / B block`, block points as red stars, unlabelled lot-sized polygons orange
  (hatched), dropped parcels grey and drawn underneath. Check the labels against the site map if there is
  one. A run that stopped before building parcels renders the source drawing (`source.geojson`) instead,
  so a reject such as a duplicated label can still be shown.
- **`review_required`** lists what no check can catch. Pass each reason on to the user. In particular,
  when a source CRS was assumed, the parcels can be hundreds of metres off (a wrong guess, or the wrong
  stage of a whole-neighbourhood drawing) while every check passes: the user must look at them on
  satellite imagery at `center_lonlat` before accepting.
- Compare with an earlier output (`--compare` / `lw.py compare`) only when the user asks for it.
  `reference_convention` says how that output was stored: `old_no_shift` (NAD83 values, most) or
  `true_wgs84` (imported from a surveyor's WGS84 copy, e.g. Qualico).
- The app's acceptance gate is a human confirming the parcels on satellite imagery (option C):
  say the result still needs that confirm; `parcels.geojson` is the file to show.

### 8. Reading a reject or escalation
Report the finding code and message; do not work around a reject by editing inputs. Typical causes:
| Finding | Usual cause | What to do |
|---|---|---|
| `layer_role_ambiguity` | ZIP holds several stages / a UTM + WGS copy | rerun with `--layer` for the one stage |
| `nonunique_composite_key` (drawing) | two different polygons carry the same lot/block; `copies` in the context = a lot exported twice under another lot's number | real labelling error: ask the client, or use the site map to say which is which |
| `phase_missing_or_mismatch` | `--phase` / `--sheet-phase` / `--phase-value` not matching the data | use the exact value shown in the context (`blank_values` > 0: `--phase-value ''`) |
| `block_point_component_count` | 2+ different block labels in one lot group; or a group with no label that the sheet cannot settle (`unresolved` lists the lots and candidate blocks) | escalate; check the plan |
| `stamped_cluster_sheet_mismatch` | `only_drawing` non-empty = two blocks merged | escalate |
| `no_block_carrier` | drawing has lot numbers but no block, and there is no sheet | first check `inspect` for a `derive` entry; otherwise read the site map into a sheet (step 9a) and re-run with it |
| `block_from_sheet` (warning) | lots are labelled but a lot group had no block: the block was taken from the sheet / site map where it is unambiguous | report it; the normal sheet checks still apply |
| `unlabelled_lot_sized_polygon` (warning) | a lot-sized polygon has no lot label: a lot whose label point is missing, or a walkway / PUL strip | look at it in the render (orange) or the site map; never invent a label |
| `sitemap_label_mismatch` | shapefile and site map disagree (both sides listed per block; `shapefile_non_identifier_labels` = a lot-sized polygon labelled e.g. `0/9`) | report both; ask the client |
| `suspected_ground_coordinate` | surveyor exported ground coordinates under a grid `.prj`: the drawing meets the `--adjacent` phase only after scaling by `factor` (~0.9997) about the projection origin; `shift_m` is how far off it lands as submitted (~1.6 km north in Calgary) | escalate: ask the surveyor for a grid export (or their CSF). Rerun with the grid file, or with `--ground-scale <their CSF>`. Never hand-scale, never pass the estimate as the factor |
| `coarse_envelope_failure` | wrong CRS (often a no-`.prj` layer really in 4326) | check `inspect` `srid_guesses`, use `--assume-source-crs` |
| `lines_not_polygonizable` / lots merged in one face | line work does not close | ask for closed lot polygons; do not raise the snap tolerance to force it |

### 9. Site map as the lot sheet (mode I)
The site map is used the way the manual QGIS workflow uses it: as the lot sheet the polygons are
matched against. It is never georeferenced. Note: QCE plans are the surveyor's drawing over
satellite imagery, so agreement with the shapefile checks little; say so.

**a. Read the plan into a sheet.**
`lw.py sitemap-extract <pdf|jpg|png> --out <dir>` reports `kind`:
- `vector`: text labels with positions. `styles` groups them (size, circle/box enclosure, rotation,
  colour); kinds are `number`, `lot_text` (`LOT 12`), `block_text` (`BLOCK 18`, `BLK. 11`,
  letter-spaced `B LOC K 18`) and `range_text` (`LOTS 33 TO 40`). Read the plan's legend (look at
  `overview` / `tiles`) and pick the lot-number style(s) and the block style(s). **`style_families`**
  lists styles that differ only by an enclosing box (a lot number touching its outline): pass the
  whole family. Ignore addresses, dimensions, lot types.
  `lw.py sitemap-sheet <dir> --lot-style S1,S2 [--block-style S4] --phase P [--region ...] --expect N`
  builds `sitemap_sheet.csv`. Always pass `--expect` with the number of lots the plan should hold (the
  parcel layer's `count` from `inspect`, or the sheet's row count): a `warning` means part of the plan was
  not read (lot numbers drawn as shapes, or outside the region); read the rest with `sitemap-crop`, add it
  to the CSV and say so in `notes`. `--region` is `x0,y0,x1,y1` or a polygon `x1,y1,x2,y2,...` in page points
  (= `sitemap_page.png` pixels): use it to exclude the legend and other phases' lots. Lots are grouped
  into rows; each row takes the nearest block label; each range label is expanded and takes its own
  block; the endpoint numbers printed next to a range are not double-counted.
  ALWAYS open `sitemap_sheet_check.png` (full resolution, cropped to the labels): used lot labels
  circled in their block's colour, block labels boxed, near-ties marked ✕ `nearest?also`. Resolve every
  tie by looking (`lw.py sitemap-crop <dir> --region x0,y0,x1,y1 [--dpi 300]` for a close-up); fix the
  CSV if needed and say so in `sitemap_sheet.json` `notes`. If block labels are not text at all, write
  the block column yourself from the plan and note it.
- `raster` / `vector_no_text` (scans, JPGs, text drawn as outlines): read the tiles (and
  `sitemap-crop` close-ups) yourself and write `sitemap_sheet.csv` (`lot,block,phase`) plus
  `sitemap_sheet.json` `{"source": "transcribed ...", "notes": [...]}` — record every judgment (e.g. a
  lot group with no printed block number assigned by numbering continuity). Exclude PUL / MR / ER.
- Only this phase's lots belong in the sheet.

**b. Polygons already labelled with lot AND block** (attributes, points, or `--derive`): run in sheet
mode with `--sheet <dir>/sitemap_sheet.csv --sheet-kind sitemap`. Any disagreement rejects with
`sitemap_label_mismatch`, listing per block what only the shapefile has and what only the site map
has. Report both; do not decide which is right.

**Lots labelled but blocks missing** (in the whole drawing, or for some lot groups): no extra step. Run
with the sheet (developer CSV or `sitemap_sheet.csv`). Each unlabelled lot group gets its block from
the sheet when it is unambiguous: a lot number found in only one block decides it; shared lot numbers
take the block the rest of their group resolved to. Otherwise the run escalates with the open lots.

**c. Polygons with no lot labels** (also with a developer sheet: use it in place of the site-map sheet):
1. `lw.py run <geometry> [--derive ...] --assign - --sheet <sheet> [--sheet-kind sitemap] --phase P --out <run>`
   builds and numbers the parcels and carries over any lot and block the drawing already has (lot
   attributes or points; blocks from block points across each group of adjacent lots). Labels that are not
   lot / block numbers (reserves such as `PR G`) are left blank.
2. `lw.py render <run> --label ids` and `lw.py assign-template <run>` → `<run>/assign.csv`
   (pre-filled with those labels). Re-running into the same `<run>` keeps `assign.csv`; only the run's
   own outputs move to `_previous/`.
3. Match the numbered render to the plan block by block, using shapes (corner chamfers, lot widths,
   row lengths) and order, and fill the missing `lot` / `block` values in `assign.csv`. Leave roads /
   PUL / walkways blank.
4. Re-run with `--assign <run>/assign.csv` (same geometry and options; a fingerprint guards this).
   Checks: each sheet row used exactly once, keys unique, no lot-sized parcel left unlabelled,
   `assigned_block_fragmented` (a lane can split a block — confirm on the plan), `assigned_lot_order`
   (consecutive lots not side by side = likely swapped labels).
5. `review_required` says the labels came from an assignment table: show the user the
   block-coloured render next to the plan and ask them to confirm.

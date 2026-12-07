# LotWorks Import Contract v0.4.0 — working digest

Condensed from `lotworks-shapefile-import-contract.docx`. Section numbers (§) match the source.
The scripts implement these rules; read this when interpreting findings or when a case is not
covered by a script.

## Principles
- **Fail closed.** A submission that breaks the contract is rejected at a gate. Nothing is partially imported.
- **Escalate genuine ambiguity.** Never guess a layer role, a block, or a lot identity.
- **The sheet is the arbiter** (when one exists). Anything not in the sheet is dropped. The only hard
  "missing" failure is a sheet row with no matching polygon.
- **Fail cheap before expensive:** front-gate checks (no geometry built) run before heavy checks.

## Inputs (§2–§4)
| Input | Carries |
|---|---|
| Shapefile / GeoPackage | Geometry (polygons or lines), CRS (`.prj`), lot/block identifiers, optional plan |
| Lot mapping sheet (CSV) | Authoritative `(lot, block, phase)` list + optional `plan` |
| Payload | `phase` (ONE per submission, stamped onto every parcel) + `confirmed_mapping` (field label for lot / block / plan) |
| Project config | `working_crs` (projected, metres), `community_envelope`, `snap_tolerance` (m), `output_includes_plan` |

## Natural key (§7)
`(lot, block, phase)`. Lot numbers restart per block, so **block is always required**. `plan` is
passenger data only: never part of the key.

## Layer roles (§5a) — resolved, never configured
1. Geometry type: polygon layer = parcel carrier; else a line layer; points carry identifiers.
2. Several point layers: the one whose values match the sheet's lots and is ~1 per parcel is
   `lot_points`; the sparse one matching the sheet's blocks is `block_points`.
3. Several line layers: trial-polygonize; the one whose face count reconciles with the sheet wins.
4. Still ambiguous → **escalate** `layer_role_ambiguity`.

## Identifier carrier (§9)
- **Carrier A**: lot (and maybe block) are attributes on the polygons. Used directly.
- **Carrier B**: a lot-points layer. Each point binds to its containing polygon, **strictly 1:1**.

## Block resolution trichotomy (§7a)
1. No block anywhere → **reject** `no_block_carrier` (front gate).
2. Block per lot (attribute on polygon or lot point) → direct.
3. One block point per group of lots → **connectivity**: connected components of
   edge-adjacent parcels (shared edge length > 0, not corner touch). Exactly one block point per
   component → stamp the block on all its parcels, then check the component's lot set equals the
   sheet's lots for that block. 0 or 2+ points → **escalate** `block_point_component_count`.
   Mismatch with sheet → **escalate** `stamped_cluster_sheet_mismatch`.

## Geometry construction (§9a) — only as needed
| Input state | Detection | Construction |
|---|---|---|
| `closed_polygons` | polygon layer | MakeValid + explode multipart only |
| `clean_lines` | line layer that polygonizes | polygonize |
| `defective_lines` | line layer, 0 faces | node → snap within `snap_tolerance` → polygonize; still 0 → reject |

## CRS (§8)
Source CRS: `.prj` if present, else `working_crs`. All math in `working_crs`. EPSG:4326 at emit
only. Order: source → working → process → 4326 → EWKB. A source CRS that differs from
`working_crs` but still lands in the envelope → warning only.

## Findings taxonomy (§10)
| Code | Disposition | Zone |
|---|---|---|
| `orphan_lot_point_dropped` | warning | heavy |
| `filler_polygon_dropped` | warning | heavy |
| `crs_disagreement_in_envelope` | warning | front gate |
| `mapping_sheet_invalid` | reject | front gate |
| `phase_missing_or_mismatch` | reject | front gate |
| `nonunique_composite_key` | reject | front gate |
| `no_block_carrier` | reject | front gate |
| `missing_identifier_carrier` | reject | front gate |
| `coarse_envelope_failure` | reject | front gate |
| `keyset_mismatch_attribute` | reject | front gate |
| `lines_not_polygonizable` | reject | heavy |
| `binding_failure` | reject | heavy |
| `fine_envelope_failure` | reject | heavy |
| `sheet_row_no_polygon` | reject | heavy |
| `layer_role_ambiguity` | escalate | front gate |
| `block_point_component_count` | escalate | heavy |
| `stamped_cluster_sheet_mismatch` | escalate | heavy |
| `suspected_ground_coordinate` | escalate | front gate (needs `--adjacent`) |

## Output (§12)
`lot, block, phase, [plan], geom` where `geom` = hex EWKB, SRID 4326, valid **single-part**
polygon. Only parcels that join a sheet row are emitted (or, in no-sheet mode, every parcel with
non-blank lot + block + phase).

## No-sheet mode (repo extension, not in the docx)
With no sheet, the shapefile is the only identity source. Sheet-dependent gates (schema, phase
match, key uniqueness on sheet, key-set reconciliation, `sheet_row_no_polygon`) are skipped.
Every emitted parcel must still carry a non-blank lot, block, and phase; others are dropped as
`filler_polygon_dropped`.

## Where the Python port deliberately differs from the TS (src/)
Each change closes a silent-guess path, or fixes a false escalation seen on the corpus:
- `.prj` parsing: only a top-level AUTHORITY names the CRS (TS took the last one, e.g. 9001 = metre).
- Point layer with neither the lot nor the block field gets no role (TS defaulted it to block points).
  Two point layers resolving to the same role escalate (TS: last one silently won).
- Drawing-side `(lot, block)` uniqueness is enforced (§10 "either side"), over the keys that can
  be emitted. Features that are exact copies (same attributes, same shape) are dropped with a warning.
- No-sheet mode also requires identifier-like lot/block (TS emitted roads such as `LANE/108`).
- Edge adjacency tolerates 5 cm between neighbours' edges (min 0.5 m shared): survey exports have
  near-collinear shared edges that an exact intersection misses (contract open item, §7a.3).
- Block connectivity counts DISTINCT block labels per component (a block labelled twice is one
  block), and checks sheet membership per block over all its components (lanes split blocks).
- **Datum (user decision 2026-12-07): output is true WGS84.** NAD83-family sources are unprojected,
  taken as NAD83(CSRS)v7 (no NAD83 -> CSRS grid correction), and transformed NAD83(CSRS)v7 -> ITRF2014 ->
  WGS 84 (G2139) at coordinate epoch 1997.0 (`crs.DATUM_SHIFT = "csrs1997"`): ~1.2 m in our markets, equal
  to the static EPSG "NAD83(CSRS) to WGS 84 (2)" and to Qualico's own WGS84 exports (copies agree to ~1 mm).
  WGS84 sources are not shifted. `--datum-shift none` is the old convention (TS, CARTO, every lot imported
  before this rule): NAD83 values relabelled as WGS84. Earlier outputs and platform neighbours are always
  read in the old convention (`legacy=True`), so `--compare` and `--adjacent` stay valid.
- Alberta 3TM codes: 117 W is EPSG:3777 (TS labels it 3779, which is NAD83(CSRS) 111 W).
  CSRS variants are 3779-3782. ESRI CSRS `.prj` names (`GCS_North_American_1983_CSRS`,
  `NAD_1983_CSRS_UTM_Zone_13N`) are recognised.
- New warning `copy_disagreement` (not in the docx taxonomy): two CRS copies of one drawing differ.
- New warning `unlabelled_lot_sized_polygon` (no-sheet mode only): an unlabelled polygon of
  0.5-2x the median emitted lot area and length:width <= 8 is reported with its parcel_id. Without a
  sheet nothing else would notice a lot whose label point is missing. Walkway / PUL strips between
  lot rows also trigger it (2 of 3 hits on the corpus); it is a prompt to look, not a reject.
- Site map as the lot sheet (`--sheet-kind sitemap`): disagreement with shapefile labels is a reject
  `sitemap_label_mismatch` (new code) listing both sides per block, instead of filler drops / the
  connectivity membership escalation. Unlabelled polygons get labels from `--assign` (Claude's match of the
  plan to the numbered render), checked for completeness, uniqueness and block shape (new warnings
  `assigned_block_fragmented`, `assigned_lot_order`; new reject `assignment_invalid`).
- Inputs: surveyor shapefiles only (DXF/DWG out of scope). Folders never yield reference outputs
  (`table_*`, CSVs with a geometry column, exports whose layers are `table_*`) or GeoPackages as layers.
- Phase: the value that selects features / sheet rows (`--phase-value`, `--sheet-phase`) may differ
  from the stamped `--phase`; default is the source value unchanged.
- `review_required` in the summary: assumed source CRS, assignment-table labels, transcribed sheets.
- **Blocks from the sheet (user decision 2026-10-01; deviates from §7 "block from the geometry").** When
  the drawing has lot labels but no block for a lot group (no block carrier at all, or a §7a.3 component
  with no block point), the block is taken from the sheet / site-map sheet, verified per group: a lot
  number in exactly one sheet block decides it; shared numbers take the block their group's decided lots
  agree on; anything else escalates. Warning `block_from_sheet` lists what was filled. Without a sheet,
  no block is still `no_block_carrier`.
- **Phase cleaning (user decision):** status words are stripped (`15 - FUTURE` -> `15`) for matching and stamping.
- **Two CRS copies (user decision):** the UTM copy is the input; the WGS84 copy is the crosscheck.
- **`suspected_ground_coordinate` (docx code, implemented 2026-10-26 after ticket 18639):** runs only when
  `--adjacent` platform parcels are given. Every (drawing vertex, neighbour vertex) pair on a ray from the
  projection origin votes for a scale factor in 0.999-1.001; the peak must give >= 4 shared corners (and
  > 2x the unscaled count) and move the drawing > 2 m. Then the run escalates with `factor` / `inverse` /
  `shift_m`. Nothing is corrected automatically. `--ground-scale K` (new option) applies a confirmed
  CSF and records it in `crs.ground_scale` + `review_required`.

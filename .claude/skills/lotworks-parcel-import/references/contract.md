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
| `suspected_ground_coordinate` | escalate | — |

## Output (§12)
`lot, block, phase, [plan], geom` where `geom` = hex EWKB, SRID 4326, valid **single-part**
polygon. Only parcels that join a sheet row are emitted (or, in no-sheet mode, every parcel with
non-blank lot + block + phase).

## No-sheet mode (repo extension, not in the docx)
With no sheet, the shapefile is the only identity source. Sheet-dependent gates (schema, phase
match, key uniqueness on sheet, key-set reconciliation, `sheet_row_no_polygon`) are skipped.
Every emitted parcel must still carry a non-blank lot, block, and phase; others are dropped as
`filler_polygon_dropped`.

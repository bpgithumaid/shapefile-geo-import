# shapefile-geo-import — Claude skill

This branch holds `lotworks-parcel-import`, a Claude Code skill that turns a surveyor's
subdivision shapefile into validated LotWorks parcels: `lot, block, phase, [plan], geom` rows,
where `geom` is a single-part polygon as hex EWKB in EPSG:4326. It follows the LotWorks Geospatial
Import Contract v0.4.0.

The geometry work is deterministic Python in `scripts/`; Claude picks the inputs, confirms the
lot/block mapping, reads the findings, and reads a site map when there is no mapping sheet.

## Layout

```
.claude/skills/lotworks-parcel-import/
├── SKILL.md                 # instructions Claude follows (workflow, modes, options)
├── references/contract.md   # contract rules and the findings taxonomy
└── scripts/
    ├── bootstrap.sh         # creates the skill's private .venv, prints its python
    ├── requirements.txt     # shapely, pyproj, pyogrio, matplotlib, pymupdf, pillow
    ├── lw.py                # CLI entry point; every command prints JSON
    └── lwgeo/               # discover, inspect, derive, pipeline, sitemap, ground, ...
```

## Install

The skill is not auto-synced. Copy it to your user skills directory (or keep it in a project's
`.claude/skills/`):

```bash
rsync -a --exclude .venv --exclude __pycache__ \
  .claude/skills/lotworks-parcel-import/ ~/.claude/skills/lotworks-parcel-import/
```

When you change the installed copy, copy it back here and commit, so the branch stays the source
of record.

## Use

In Claude Code, run `/lotworks-parcel-import` or ask to process or import a shapefile or a ZD
ticket folder. To drive the scripts directly:

```bash
SK=~/.claude/skills/lotworks-parcel-import
PY=$(bash "$SK/scripts/bootstrap.sh")      # first run builds .venv (~1 min)

"$PY" "$SK/scripts/lw.py" discover <ticket-folder>
"$PY" "$SK/scripts/lw.py" inspect  <shapefile.zip | dir | .shp>
"$PY" "$SK/scripts/lw.py" run <geometry> --phase <P> \
    (--lot F --block F | --derive auto) \
    (--sheet <mapping.csv> | --no-sheet) \
    --out <dir>
```

Other commands: `sheet`, `derive`, `render`, `sitemap-extract`, `sitemap-sheet`, `sitemap-crop`,
`assign-template`, `compare`. `SKILL.md` documents each one and every `run` option.

### Source-of-truth modes

| Mode | When | Labels come from |
|---|---|---|
| S — sheet | a developer mapping CSV exists | the CSV |
| I — site map | no CSV, but a site-map PDF/image | the plan, read into `sitemap_sheet.csv` |
| G — geometry only | neither | the shapefile's own lot/block attributes |

### Output

`<out>/parcels.csv` is the deliverable. Runs also write findings, a summary, and review renders.
A run either passes, escalates for human review, or rejects with codes from `references/contract.md`.

## Scope

Shapefiles only (`.zip`, extracted folder, or `.shp`). DXF/DWG and other CAD formats are out of
scope.

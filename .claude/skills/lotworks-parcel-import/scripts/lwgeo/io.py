"""Input adapters (contract §2, §5, §6). Port of src/geo/io.ts, plus GeoPackage/DXF via GDAL.

- discover(folder)   : classify a ticket folder's files (geometry / sheet / sitemap / reference).
- read_layers(path)  : .zip | folder | .shp | .gpkg | .dxf -> list[Layer] (shapely geometries).
- parse_sheet(csv)   : developer mapping sheet -> rows + schema errors.
"""
from __future__ import annotations

import csv
import io
import re
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pyogrio
import shapely

from .crs import srid_from_prj

# A submitted ZIP is untrusted input; bound worst-case memory/CPU before reading.
MAX_ENTRIES = 2000
MAX_ENTRY_BYTES = 200 * 1024 * 1024
MAX_TOTAL_BYTES = 500 * 1024 * 1024
MAX_RATIO = 200

GEOM_EXT = {".zip", ".shp", ".gpkg", ".dxf", ".geojson", ".kml"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".pdf"}
CAD_ONLY_EXT = {".dwg", ".bak"}


@dataclass
class Layer:
    name: str
    source: str  # file the layer came from
    geometry_type: str  # polygon | line | point | mixed | empty
    srid: int | None  # None => no CRS metadata (working_crs fallback, §8)
    geoms: np.ndarray  # shapely geometries, source CRS
    props: list[dict] = field(default_factory=list)
    fields: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.geoms)


# ── ZIP safety (port of validateZip) ─────────────────────────────────────────
def validate_zip(zf: zipfile.ZipFile) -> None:
    infos = zf.infolist()
    if not infos:
        raise ValueError("ZIP is empty")
    if len(infos) > MAX_ENTRIES:
        raise ValueError(f"ZIP has too many entries ({len(infos)} > {MAX_ENTRIES})")
    total = comp = 0
    for i in infos:
        norm = i.filename.replace("\\", "/")
        if norm.startswith("/") or re.match(r"^[a-zA-Z]:", norm) or ".." in norm.split("/"):
            raise ValueError(f"illegal entry path in ZIP: '{i.filename}'")
        if i.is_dir():
            continue
        if i.file_size > MAX_ENTRY_BYTES:
            raise ValueError(f"ZIP entry '{i.filename}' too large ({i.file_size} bytes)")
        total += i.file_size
        comp += i.compress_size
        if total > MAX_TOTAL_BYTES:
            raise ValueError(f"ZIP uncompressed size exceeds {MAX_TOTAL_BYTES} bytes")
    if comp > 0 and total / comp > MAX_RATIO:
        raise ValueError(f"ZIP compression ratio {round(total / comp)}x exceeds {MAX_RATIO}x (possible zip bomb)")


def _extract_zip(path: Path) -> Path:
    zf = zipfile.ZipFile(path)
    validate_zip(zf)
    out = Path(tempfile.mkdtemp(prefix="lw_zip_"))
    zf.extractall(out)
    return out


# ── discovery ────────────────────────────────────────────────────────────────
def _csv_header(p: Path) -> list[str]:
    try:
        with p.open(newline="", encoding="utf-8-sig", errors="replace") as fh:
            line = fh.readline(200_000)
        return [h.strip().lower() for h in next(csv.reader([line]))]
    except Exception:
        return []


def _looks_like_reference(p: Path, header: list[str]) -> bool:
    """Prior LotWorks output tables carry a geometry column (the_geom/geom/wkb)."""
    return p.name.lower().startswith("table_") or any(h in ("the_geom", "geom", "wkb_geometry", "geometry") for h in header)


def discover(folder: str | Path) -> dict:
    """Classify files in a ticket folder. Extracted shapefile dirs duplicate their .zip; both listed."""
    root = Path(folder)
    out = {"geometry": [], "sheets": [], "sitemaps": [], "reference_outputs": [], "cad_only": [], "other": []}
    shp_dirs: set[Path] = set()
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name.startswith(".") or "__MACOSX" in p.parts:
            continue
        ext = p.suffix.lower()
        rel = str(p.relative_to(root))
        if ext == ".shp":
            shp_dirs.add(p.parent)
        elif ext == ".csv":
            header = _csv_header(p)
            bucket = "reference_outputs" if _looks_like_reference(p, header) else "sheets"
            out[bucket].append({"path": rel, "columns": header[:20]})
        elif ext == ".gpkg" and p.name.lower().startswith("table_"):
            out["reference_outputs"].append({"path": rel})
        elif ext in GEOM_EXT:
            out["geometry"].append({"path": rel, "kind": ext[1:]})
        elif ext in IMAGE_EXT:
            out["sitemaps"].append({"path": rel, "kind": ext[1:]})
        elif ext in CAD_ONLY_EXT:
            out["cad_only"].append(rel)
        elif ext not in {".dbf", ".shx", ".prj", ".cpg", ".idx", ".sbn", ".sbx", ".xml", ".qmd", ".qix"}:
            out["other"].append(rel)
    for d in sorted(shp_dirs):
        out["geometry"].append({"path": str(d.relative_to(root)) or ".", "kind": "shapefile_dir"})
    return out


# ── reading ──────────────────────────────────────────────────────────────────
def _kind(geoms: np.ndarray) -> str:
    types = set(shapely.get_type_id(geoms[~shapely.is_missing(geoms)]).tolist())
    kinds = set()
    for t in types:
        if t in (3, 6):
            kinds.add("polygon")
        elif t in (1, 5, 2):  # LineString, MultiLineString, LinearRing
            kinds.add("line")
        elif t in (0, 4):
            kinds.add("point")
        else:
            kinds.add("other")
    if not kinds:
        return "empty"
    return kinds.pop() if len(kinds) == 1 else "mixed"


def _read_one(path: Path, layer: str | None, srid_override: int | None) -> Layer:
    meta, _fids, wkb, field_data = pyogrio.raw.read(path, layer=layer, encoding=None)
    geoms = shapely.from_wkb(wkb) if wkb is not None else np.array([], dtype=object)
    geoms = shapely.force_2d(geoms)
    keep = ~(shapely.is_missing(geoms) | shapely.is_empty(geoms))
    names = list(meta["fields"])
    cols = [np.asarray(c)[keep] for c in field_data]
    geoms = geoms[keep]
    props = []
    for i in range(len(geoms)):
        row = {}
        for n, c in zip(names, cols):
            v = c[i]
            if v is None or (isinstance(v, float) and np.isnan(v)):
                continue
            if isinstance(v, (np.floating, float)) and float(v).is_integer():
                v = int(v)  # DBF numerics arrive as 18.0; identifiers compare as "18"
            elif isinstance(v, np.generic):
                v = v.item()
            s = str(v).strip()
            if s != "":
                row[n] = s
        props.append(row)

    srid = srid_override
    if srid is None and path.suffix.lower() == ".shp":
        prj = path.with_suffix(".prj")
        if not prj.exists():  # shared .prj: a lone .prj beside the .shp (one CRS file for the set)
            lone = [p for p in path.parent.glob("*.prj") if not p.with_suffix(".shp").exists()]
            prj = lone[0] if len(lone) == 1 else prj
        if prj.exists():
            srid = srid_from_prj(prj.read_text(errors="replace"))
    elif srid is None and meta.get("crs"):
        srid = srid_from_prj(str(meta["crs"]))

    name = layer or path.stem
    return Layer(name=name, source=str(path), geometry_type=_kind(geoms), srid=srid, geoms=geoms, props=props, fields=names)


def read_layers(path: str | Path) -> list[Layer]:
    """Read every vector layer from a .zip / directory / .shp / .gpkg / .dxf."""
    p = Path(path)
    if p.is_dir():
        files = sorted(x for x in p.rglob("*") if x.suffix.lower() in (".shp", ".gpkg") and "__MACOSX" not in x.parts)
    elif p.suffix.lower() == ".zip":
        return read_layers(_extract_zip(p))
    else:
        files = [p]
    layers: list[Layer] = []
    for f in files:
        for lname, _gtype in pyogrio.list_layers(f):
            lyr = _read_one(f, None if f.suffix.lower() == ".shp" else lname, None)
            if f.suffix.lower() == ".shp":
                lyr.name = f.stem
            if lyr.count > 0:
                layers.append(lyr)
    if not layers:
        raise ValueError(f"no vector layers with geometry found in {p}")
    # disambiguate duplicate names (same stem in different subfolders)
    seen: dict[str, int] = {}
    for lyr in layers:
        if lyr.name in seen:
            seen[lyr.name] += 1
            lyr.name = f"{lyr.name}_{seen[lyr.name]}"
        else:
            seen[lyr.name] = 0
    return layers


# ── mapping sheet (§6) ───────────────────────────────────────────────────────
def parse_sheet(path: str | Path, colmap: dict | None = None) -> dict:
    """Parse the developer CSV. colmap renames headers: {"lot": "LOT_NO", "block": ..., "phase": ..., "plan": ...}."""
    colmap = {k: v.lower() for k, v in (colmap or {}).items() if v}
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    reader.fieldnames = [h.strip().lower() for h in (reader.fieldnames or [])]
    keys = {r: colmap.get(r, r) for r in ("lot", "block", "phase", "plan")}
    errors = [f"missing required column '{keys[r]}'" for r in ("lot", "block", "phase") if keys[r] not in reader.fieldnames]
    rows = []
    if errors:
        return {"rows": rows, "schema_errors": errors}
    for idx, rec in enumerate(reader):
        rec = {k: (v or "").strip() for k, v in rec.items() if k}
        if not any(rec.values()):
            continue
        if not (rec.get(keys["lot"]) and rec.get(keys["block"]) and rec.get(keys["phase"])):
            errors.append(f"row {idx + 2}: null key component (lot/block/phase)")
            continue
        rows.append({"lot": rec[keys["lot"]], "block": rec[keys["block"]], "phase": rec[keys["phase"]],
                     "plan": rec.get(keys["plan"]) or None})
    if not rows and not errors:
        errors.append("mapping sheet is empty")
    return {"rows": rows, "schema_errors": errors}

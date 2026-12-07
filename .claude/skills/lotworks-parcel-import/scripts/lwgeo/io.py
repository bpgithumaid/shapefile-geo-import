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

# Scope: surveyor SHAPEFILES (zip / folder / .shp). GeoPackages are listed but not preferred (in practice
# they are analyst exports); CAD (DXF/DWG) is out of scope.
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".pdf"}
UNSUPPORTED_EXT = {".dxf", ".dwg", ".bak", ".kml", ".kmz", ".geojson"}
SIDECAR_EXT = {".dbf", ".shx", ".prj", ".cpg", ".idx", ".sbn", ".sbx", ".xml", ".qmd", ".qix", ".shp.xml"}
# Folders holding earlier processing results (this skill's runs, an analyst's exports): never inputs.
RESULT_DIR = re.compile(r"^(outputs?|out|out[_-].*|results?|_?previous|_?superseded|crosscheck|sitemap.*|renders?)$", re.I)
RUN_MARKERS = ("summary.json", "sitemap_labels.json", "all_parcels.geojson")


def in_results_dir(p: Path, root: Path) -> bool:
    """True when p lies under a folder (below root) that holds earlier results, by name or by a run's marker files."""
    for d in list(p.relative_to(root).parents)[:-1]:
        full = root / d
        if RESULT_DIR.match(full.name) or any((full / m).exists() for m in RUN_MARKERS):
            return True
    return False


# trailing revision words, possibly several: "-rev", "-GRID (UPDATED)", "_v2", "_final"
REV_TOKEN = re.compile(r"(?:[-_ ]*\(?(?:rev(?:ised)?\d*|r\d+|v\d+|updated|final|grid)\)?)+$", re.I)


@dataclass
class Layer:
    name: str
    source: str  # file the layer came from
    geometry_type: str  # polygon | line | point | mixed | empty
    srid: int | None  # None => no CRS metadata (working_crs fallback, §8)
    geoms: np.ndarray  # shapely geometries, source CRS
    props: list[dict] = field(default_factory=list)
    fields: list[str] = field(default_factory=list)
    prj_status: str = "absent"  # recognised | unrecognised (.prj present, no EPSG match) | absent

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
            while line.startswith("#"):  # comment lines (e.g. an assignment table's fingerprint)
                line = fh.readline(200_000)
        return [h.strip().lower() for h in next(csv.reader([line]))]
    except Exception:
        return []


def is_reference(p: Path) -> bool:
    """Earlier LotWorks outputs (the answer key): never an input. table_* files of any type, CSVs with a
    geometry column, and vector files whose only layers are table_* exports."""
    if p.name.lower().startswith("table_"):
        return True
    ext = p.suffix.lower()
    if ext == ".csv":
        return any(h in ("the_geom", "geom", "wkb_geometry", "geometry") for h in _csv_header(p))
    if ext in (".gpkg", ".shp"):
        try:
            names = [str(n).lower() for n, _ in pyogrio.list_layers(p)]
        except Exception:  # noqa: BLE001
            return False
        return bool(names) and all(n.startswith("table_") for n in names)
    return False


def discover(folder: str | Path) -> dict:
    """Classify a ticket folder. A .zip and its extracted folder are the same data (both listed)."""
    root = Path(folder)
    out = {"geometry": [], "other_vector": [], "sheets": [], "sitemaps": [], "reference_outputs": [],
           "unsupported": [], "other": []}
    shp_dirs: set[Path] = set()
    skipped: set[str] = set()
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name.startswith(".") or "__MACOSX" in p.parts:
            continue
        if in_results_dir(p, root):
            skipped.add(str(p.relative_to(root).parts[0]))
            continue
        ext = p.suffix.lower()
        rel = str(p.relative_to(root))
        if is_reference(p):
            if ext not in SIDECAR_EXT:
                out["reference_outputs"].append({"path": rel})
        elif ext == ".shp":
            shp_dirs.add(p.parent)
        elif ext == ".zip":
            if _zip_has_shapefile(p):
                out["geometry"].append({"path": rel, "kind": "shapefile_zip"})
            else:
                out["other"].append(rel)
        elif ext == ".csv":
            header = _csv_header(p)
            entry = {"path": rel, "columns": header[:20]}
            if "parcel_id" in header:  # an assignment table from an earlier run, not a developer sheet
                out["other"].append(rel)
                continue
            if header and all(re.fullmatch(r"[\d.]+", h or "") for h in header):
                entry["headerless"] = True  # first row is data: mapping_sheet_invalid as-is
            out["sheets"].append(entry)
        elif ext in (".xlsx", ".xls"):
            out["sheets"].append({"path": rel, "unreadable": "spreadsheet: export it to CSV to use it as the sheet"})
        elif ext == ".gpkg":
            out["other_vector"].append({"path": rel, "note": "GeoPackage: usually an analyst export; use the surveyor shapefile"})
        elif ext in IMAGE_EXT:
            out["sitemaps"].append({"path": rel, "kind": ext[1:]})
        elif ext in UNSUPPORTED_EXT:
            out["unsupported"].append(rel)
        elif ext not in SIDECAR_EXT:
            out["other"].append(rel)
    for d in sorted(shp_dirs):
        out["geometry"].append({"path": str(d.relative_to(root)) or ".", "kind": "shapefile_dir"})
    if skipped:
        out["earlier_results_skipped"] = sorted(skipped)  # folders of earlier runs / exports: not inputs, not read
    copies = _crs_copies([g["path"] for g in out["geometry"]])
    if copies:
        out["copies"] = copies
    revs = _revisions([g["path"] for g in out["geometry"]])
    if revs:
        out["revisions"] = revs
    if not out["geometry"]:
        out["note"] = ("no surveyor shapefile in this folder" + (" (only unsupported CAD files)" if out["unsupported"] else "")
                       + ": nothing to process unless the user supplies one")
    return out


def _zip_has_shapefile(p: Path) -> bool:
    try:
        return any(n.lower().endswith(".shp") and not Path(n).name.lower().startswith("table_") for n in zipfile.ZipFile(p).namelist())
    except Exception:  # noqa: BLE001
        return False


def _revisions(paths: list[str]) -> list[dict]:
    """Same drawing delivered as original + revision ('..._28' / '..._28-rev', 'X' / 'X-GRID (UPDATED)'):
    the revision is newer. A revision named GRID means the original was likely in ground coordinates."""
    stem = lambda q: (Path(q).stem if Path(q).suffix else Path(q).name)
    out, seen = [], set()
    for q in paths:
        st = stem(q)
        base = REV_TOKEN.sub("", st)
        if base == st or not base:
            continue
        originals = [o for o in paths if stem(o) == base]
        if originals and (q, originals[0]) not in seen:
            seen.add((q, originals[0]))
            entry = {"revision": q, "original": originals[0], "prefer": q}
            if re.search(r"grid", st, re.I):
                entry["note"] = ("the revision is named GRID: the original is probably in GROUND coordinates "
                                 "(lots ~1-2 km off). Use the revision; do not process the original")
            out.append(entry)
    return out


_CRS_TOKEN = re.compile(r"(utm\s*_?(\d{1,2}\s*n)?|wgs\s*_?(84)?|nad\s*_?83)", re.I)  # "UTM14N", not "UTM_25" (drawing no.)


def _crs_copies(paths: list[str]) -> list[dict]:
    """Same drawing delivered twice, named by CRS (UTM_25_0446 / WGS_25_0446): use the UTM (surveyor's
    native) copy; the WGS84 export carries a ~1.16 m datum shift. Crosscheck the WGS copy."""
    def key(p):
        stem = Path(p).stem if Path(p).suffix else Path(p).name
        return re.sub(r"[^a-z0-9]", "", _CRS_TOKEN.sub("", stem.lower()))
    groups: dict[str, list[str]] = {}
    for p in paths:
        if _CRS_TOKEN.search(Path(p).name):
            groups.setdefault(key(p), []).append(p)
    out = []
    for k, ps in groups.items():
        wgs = [p for p in ps if re.search(r"wgs", Path(p).name, re.I)]
        other = [p for p in ps if p not in wgs]
        if k and wgs and other:
            out.append({"prefer": other[0], "crosscheck": wgs[0], "all": ps,
                        "note": "use the UTM copy; with the default datum rule the two copies agree to ~1 mm"})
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

    srid, prj_status = srid_override, "absent"
    if srid is None and path.suffix.lower() == ".shp":
        prj = path.with_suffix(".prj")
        if not prj.exists():  # shared .prj: a lone .prj beside the .shp (one CRS file for the set)
            lone = [p for p in path.parent.glob("*.prj") if not p.with_suffix(".shp").exists()]
            prj = lone[0] if len(lone) == 1 else prj
        if prj.exists():
            srid = srid_from_prj(prj.read_text(errors="replace"))
            prj_status = "recognised" if srid else "unrecognised"
    elif srid is None and meta.get("crs"):
        srid = srid_from_prj(str(meta["crs"]))
        prj_status = "recognised" if srid else "unrecognised"

    name = layer or path.stem
    return Layer(name=name, source=str(path), geometry_type=_kind(geoms), srid=srid, geoms=geoms, props=props,
                 fields=names, prj_status=prj_status)


def read_layers(path: str | Path) -> list[Layer]:
    """Read every layer of a shapefile .zip / folder / .shp (or an explicitly named .gpkg).

    Walking a folder reads surveyor shapefiles only: reference outputs (table_*, earlier exports) and
    GeoPackages sitting in the folder are never picked up implicitly."""
    p = Path(path)
    if p.is_dir():
        files = sorted(x for x in p.rglob("*.shp")
                       if "__MACOSX" not in x.parts and not is_reference(x) and not in_results_dir(x, p))
        if not files:
            raise ValueError(f"no surveyor shapefile (.shp) under {p} (reference outputs and GeoPackages are not read from folders)")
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


def split_mixed(layers: list[Layer]) -> list[Layer]:
    """A mixed-geometry layer (DXF 'entities', some GPKGs) -> one layer per geometry kind."""
    out: list[Layer] = []
    kind_of = {0: "point", 4: "point", 1: "line", 2: "line", 5: "line", 3: "polygon", 6: "polygon"}
    for lyr in layers:
        if lyr.geometry_type != "mixed":
            out.append(lyr)
            continue
        ids = shapely.get_type_id(lyr.geoms)
        kinds = np.array([kind_of.get(int(t), "other") for t in ids])
        for k in ("polygon", "line", "point"):
            m = kinds == k
            if m.any():
                out.append(Layer(name=f"{lyr.name}#{k}", source=lyr.source, geometry_type=k, srid=lyr.srid,
                                 geoms=lyr.geoms[m], props=[p for p, keep in zip(lyr.props, m) if keep], fields=lyr.fields))
    return out

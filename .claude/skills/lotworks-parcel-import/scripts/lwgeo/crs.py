"""CRS concerns (contract §8). Port of src/crs.ts, src/markets.ts, src/regions.ts.

pyproj carries the full EPSG registry, so the TS BUILTIN_DEFS table is not needed.
All math runs in the working CRS (projected, metres); 4326 is emit-only.

Datum rule (DATUM_SHIFT = "none"): every transform converts the PROJECTION exactly and treats
NAD83, NAD83(CSRS) and WGS84 as the same datum. This reproduces how every lot already on the
platform was produced (QGIS export in the source CRS -> CARTO -> 4326 with EPSG's zero
"NAD83 to WGS 84 (1)"), and makes the result independent of how a file labels its datum.
Left to itself pyproj applies ~1.2 m for NAD83(CSRS)-labelled files and 0 m for NAD83-labelled
ones, so the same survey would land in two places depending on its label.
"""
from __future__ import annotations

import math
import re
from functools import lru_cache

from pyproj import CRS, Transformer

# ESRI-style WKT names that pyproj cannot map to an EPSG code on its own.
# Alberta 3TM: NAD83 = 3775-3778, NAD83(CSRS) = 3779-3782, for 111/114/117/120 W.
# (src/crs.ts and src/geo/io.ts label 117 W as 3779, which is really CSRS 111 W.)
ESRI_NAME_TO_EPSG = {
    "nad_1983_3tm_111": 3775, "nad_1983_3tm_114": 3776, "nad_1983_3tm_117": 3777, "nad_1983_3tm_120": 3778,
    "nad_1983(csrs)_3tm_111": 3779, "nad_1983(csrs)_3tm_114": 3780, "nad_1983(csrs)_3tm_117": 3781, "nad_1983(csrs)_3tm_120": 3782,
    "nad_1983_csrs_3tm_111": 3779, "nad_1983_csrs_3tm_114": 3780, "nad_1983_csrs_3tm_117": 3781, "nad_1983_csrs_3tm_120": 3782,
    "gcs_north_american_1983_csrs": 4617, "gcs_nad83(csrs)": 4617,
    "nad_1983_utm_zone_10n": 26910, "nad_1983_utm_zone_11n": 26911, "nad_1983_utm_zone_12n": 26912,
    "nad_1983_utm_zone_13n": 26913, "nad_1983_utm_zone_14n": 26914,
    "wgs_1984_utm_zone_10n": 32610, "wgs_1984_utm_zone_11n": 32611, "wgs_1984_utm_zone_12n": 32612,
    "wgs_1984_utm_zone_13n": 32613, "wgs_1984_utm_zone_14n": 32614,
    "wgs_1984_web_mercator_auxiliary_sphere": 3857, "wgs_1984_web_mercator": 3857,
    "gcs_wgs_1984": 4326, "gcs_north_american_1983": 4269,
}
# NAD83(CSRS) UTM zones 7N-22N are EPSG 3154-3160 (7-13 differ) / 2955-2962 (11-18): name -> code via pyproj.
CSRS_UTM = re.compile(r"^nad_1983_csrs(?:98)?_utm_zone_(\d+)n$")

DATUM_SHIFT = "none"  # the only mode implemented; see module docstring

# Regional envelopes (WGS84 [west, south, east, north]) + working CRS. From src/markets.ts.
MARKETS = [
    {"id": "calgary", "label": "Calgary region, AB", "working_crs": 3776, "lonlat": [-114.90, 50.55, -113.40, 51.45]},
    {"id": "edmonton", "label": "Edmonton region, AB", "working_crs": 3776, "lonlat": [-114.30, 53.05, -112.90, 53.95]},
    {"id": "reddeer", "label": "Red Deer region, AB", "working_crs": 3776, "lonlat": [-114.30, 51.95, -113.30, 52.55]},
    {"id": "lethbridge", "label": "Lethbridge region, AB", "working_crs": 3776, "lonlat": [-113.50, 49.40, -112.00, 49.95]},
    {"id": "winnipeg", "label": "Winnipeg region, MB", "working_crs": 26914, "lonlat": [-97.80, 49.50, -96.60, 50.35]},
    {"id": "saskatoon", "label": "Saskatoon region, SK", "working_crs": 26913, "lonlat": [-107.05, 51.85, -106.30, 52.50]},
    {"id": "regina", "label": "Regina region, SK", "working_crs": 26913, "lonlat": [-105.05, 50.20, -104.10, 50.75]},
    {"id": "kelowna", "label": "Kelowna region, BC", "working_crs": 26911, "lonlat": [-119.95, 49.40, -119.10, 50.30]},
]

# CRSs tried when a layer has no .prj, to guess which one puts it inside a market.
FALLBACK_CANDIDATES = [3776, 3775, 3777, 26911, 26912, 26913, 26914, 32611, 32612, 32613, 32614, 3857, 4326]


def srid_from_prj(wkt: str | None) -> int | None:
    """ESRI/OGC WKT (.prj) -> EPSG code, or None (-> working_crs fallback, §8)."""
    if not wkt or not wkt.strip():
        return None
    wkt = wkt.strip()
    if re.fullmatch(r"EPSG:\d+", wkt, flags=re.I):
        return int(wkt.split(":")[1])
    # Only a TOP-LEVEL authority names the CRS. Nested ones name the unit (9001 = metre),
    # datum, spheroid, etc. — taking "the last AUTHORITY" (as io.ts does) yields 9001.
    top = re.search(r'(?:AUTHORITY|ID)\s*\[\s*"EPSG"\s*,\s*"?(\d+)"?\s*\]\s*\]\s*$', wkt, flags=re.I)
    if top:
        return int(top.group(1))
    m = re.match(r'(?:PROJCS|GEOGCS|PROJCRS|GEOGCRS)\s*\[\s*"([^"]+)"', wkt, flags=re.I)
    if m:
        key = re.sub(r"\s+", "_", m.group(1).strip().lower())
        if key in ESRI_NAME_TO_EPSG:
            return ESRI_NAME_TO_EPSG[key]
        z = CSRS_UTM.match(key)
        if z:
            return _csrs_utm_epsg(int(z.group(1)))
    try:
        code = CRS.from_user_input(wkt).to_epsg(min_confidence=70)
        return int(code) if code else None
    except Exception:
        return None


@lru_cache(maxsize=32)
def _csrs_utm_epsg(zone: int) -> int | None:
    from pyproj.database import query_crs_info
    want = f"NAD83(CSRS) / UTM zone {zone}N"
    hit = next((c for c in query_crs_info(auth_name="EPSG") if c.name == want), None)
    return int(hit.code) if hit else None


class ProjectionOnly:
    """src -> dst converting the projection exactly; the datum is relabelled, never shifted."""

    def __init__(self, src: int, dst: int):
        s, d = CRS.from_epsg(src), CRS.from_epsg(dst)
        # projected -> its own geographic base and back are pure (inverse) projections: no datum op
        self._inv = Transformer.from_crs(s, s.geodetic_crs, always_xy=True) if s.is_projected else None
        self._fwd = Transformer.from_crs(d.geodetic_crs, d, always_xy=True) if d.is_projected else None
        self.description = f"EPSG:{src} -> lon/lat ({s.geodetic_crs.name}) == ({d.geodetic_crs.name}) -> EPSG:{dst}"

    def transform(self, x, y):
        if self._inv is not None:
            x, y = self._inv.transform(x, y)
        if self._fwd is not None:
            x, y = self._fwd.transform(x, y)
        return x, y


@lru_cache(maxsize=64)
def transformer(src: int, dst: int) -> ProjectionOnly:
    return ProjectionOnly(src, dst)


def datum_family(epsg: int) -> str:
    """'NAD83' (any realization), 'WGS84', or the datum name — for provenance in summary.json."""
    name = CRS.from_epsg(epsg).geodetic_crs.name
    if name.startswith("NAD83"):
        return "NAD83"
    if name.startswith("WGS 84"):
        return "WGS84"
    return name


def is_projected_metres(epsg: int) -> bool:
    c = CRS.from_epsg(epsg)
    return c.is_projected and c.axis_info[0].unit_name in ("metre", "meter")


def bbox_to(bbox: list[float], src: int, dst: int) -> list[float]:
    """Reproject an axis-aligned bbox by its 4 corners (+ edge midpoints)."""
    if src == dst:
        return list(bbox)
    x0, y0, x1, y1 = bbox
    xs = [x0, x1, x0, x1, (x0 + x1) / 2, (x0 + x1) / 2, x0, x1]
    ys = [y0, y0, y1, y1, y0, y1, (y0 + y1) / 2, (y0 + y1) / 2]
    tx, ty = transformer(src, dst).transform(xs, ys)
    return [min(tx), min(ty), max(tx), max(ty)]


def market_for_lonlat(lon: float, lat: float) -> dict | None:
    for m in MARKETS:
        w, s, e, n = m["lonlat"]
        if w <= lon <= e and s <= lat <= n:
            return m
    return None


def market_envelope(market: dict) -> list[float]:
    """Market envelope in its working CRS (metres), [minx, miny, maxx, maxy]."""
    return bbox_to(market["lonlat"], 4326, market["working_crs"])


def suggest_crs(lat: float, lon: float, province: str = "", country: str = "") -> int:
    """Jurisdiction-aware working CRS (port of CrsService.suggestCrs)."""
    c, p = country.lower(), province.lower()
    zone = int((lon + 180) // 6) + 1
    if c == "us" or (c == "" and lat < 49):
        return 32600 + zone
    if "alberta" in p or (not p and -120 <= lon <= -110 and 49 <= lat <= 60):
        if lon >= -112.5:
            return 3775
        if lon >= -115.5:
            return 3776
        return 3777
    return 26900 + zone


def envelope_from_circle(lat: float, lon: float, radius_km: float, epsg: int) -> list[float]:
    """Circle (WGS84 centre + radius) -> working-CRS bbox (port of RegionBuilder.fromCircle)."""
    dlat = radius_km / 111.32
    dlon = radius_km / (111.32 * math.cos(math.radians(lat)))
    return bbox_to([lon - dlon, lat - dlat, lon + dlon, lat + dlat], 4326, epsg)


def guess_srid(bbox: list[float]) -> list[dict]:
    """For a layer with no .prj: which candidate CRSs place the bbox inside a known market."""
    hits = []
    for code in FALLBACK_CANDIDATES:
        try:
            ll = bbox_to(bbox, code, 4326)
        except Exception:
            continue
        if not all(math.isfinite(v) for v in ll):
            continue
        cx, cy = (ll[0] + ll[2]) / 2, (ll[1] + ll[3]) / 2
        m = market_for_lonlat(cx, cy)
        if m:
            hits.append({"epsg": code, "market": m["id"], "center_lonlat": [round(cx, 5), round(cy, 5)]})
    return hits

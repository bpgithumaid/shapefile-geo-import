"""Render a run's parcels (and identifier points) to a PNG for visual review.

label="ids"    -> parcel_id on every built parcel (for matching against a site-map image)
label="labels" -> lot/block on each parcel
Colour: each block its own colour (neighbouring blocks always differ), dropped grey,
unlabelled white, unlabelled lot-sized orange (hatched).
"""
from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import shapely  # noqa: E402

from .spatial import reproject  # noqa: E402

FILL = {"dropped:no_lot": "#ffffff", "dropped:no_lot_lot_sized": "#f4a261"}
# 12 light, mutually distinct fills (text stays readable on all of them)
BLOCK_COLORS = ["#a6cee3", "#b2df8a", "#fb9a99", "#fdbf6f", "#cab2d6", "#ffff99", "#8dd3c7", "#bebada",
                "#80b1d3", "#fccde5", "#e5c494", "#ccebc5"]  # no grey: grey means dropped


def block_colors(feats, geoms) -> dict:
    """A distinct colour per block. With more blocks than colours, blocks within 40 m of each other
    (neighbours, or facing across a street) still never share one (greedy graph colouring)."""
    import re
    nat = lambda v: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", v)]
    blk = [f["properties"].get("block") if not str(f["properties"].get("status", "")).startswith("dropped") else None
           for f in feats]  # dropped parcels (roads, lanes) get no block colour or legend entry
    blocks = sorted({b for b in blk if b}, key=nat)
    if len(blocks) <= len(BLOCK_COLORS):
        return {b: BLOCK_COLORS[i] for i, b in enumerate(blocks)}
    idx = [i for i, b in enumerate(blk) if b]
    sub = [geoms[i] for i in idx]
    a, b = shapely.STRtree(sub).query(sub, predicate="dwithin", distance=40.0)
    adj: dict = {k: set() for k in blocks}
    for i, j in zip(a, b):
        bi, bj = blk[idx[i]], blk[idx[j]]
        if bi != bj:
            adj[bi].add(bj)
            adj[bj].add(bi)
    colors: dict = {}
    for k in sorted(blocks, key=lambda k: (-len(adj[k]), nat(k))):
        used = {colors[n] for n in adj[k] if n in colors}
        colors[k] = next((c for c in BLOCK_COLORS if c not in used), BLOCK_COLORS[len(colors) % len(BLOCK_COLORS)])
    return colors


def render(run_dir: str | Path, out_png: str | Path, working: int, label: str = "labels",
           bbox: list[float] | None = None, width_in: float = 16, dpi: int = 130) -> dict:
    run_dir = Path(run_dir)
    src = run_dir / ("all_parcels.geojson" if (run_dir / "all_parcels.geojson").exists() else "source.geojson")
    feats = json.loads(src.read_text())["features"]
    # dropped first, emitted last: an emitted lot is never hidden under a dropped duplicate
    feats.sort(key=lambda f: 0 if str(f["properties"].get("status", "")).startswith("dropped") else 1)
    geoms = reproject(np.array([shapely.from_geojson(json.dumps(f["geometry"])) for f in feats], dtype=object), 4326, working)
    pts_file = run_dir / "points.geojson"
    pts = json.loads(pts_file.read_text())["features"] if pts_file.exists() else []
    pgeoms = reproject(np.array([shapely.from_geojson(json.dumps(f["geometry"])) for f in pts], dtype=object), 4326, working) if pts else []

    b = bbox or list(shapely.total_bounds(geoms))
    w, h = b[2] - b[0], b[3] - b[1]
    fig, ax = plt.subplots(figsize=(width_in, max(4, width_in * h / max(w, 1e-9))))
    area = [g.area for g in geoms]
    bcol = block_colors(feats, geoms)
    font = 6 if len(feats) > 150 else 7
    for f, g in zip(feats, geoms):
        if bbox and not shapely.intersects(g, shapely.box(*bbox)):
            continue
        st = f["properties"]["status"]
        blk = f["properties"].get("block")
        if st in FILL:
            color = FILL[st]
        elif st.startswith("dropped"):
            color = "#e0e0e0"
        else:
            color = bcol.get(blk, "#b7e4c7")
        for part in shapely.get_parts(g):
            x, y = part.exterior.xy
            ax.fill(x, y, facecolor=color, edgecolor="#333333", linewidth=0.4,
                    hatch="//" if st == "dropped:no_lot_lot_sized" else None)
        pr = f["properties"]
        if label == "ids":
            txt = str(pr["parcel_id"])
        else:
            txt = f'{pr["lot"] or ""}' + (f'\nB{pr["block"]}' if pr.get("block") else "")
        if txt.strip() and g.area > np.percentile(area, 2) * 0.5:
            c = shapely.point_on_surface(g)
            ax.text(c.x, c.y, txt, fontsize=font, ha="center", va="center", color="#111111")
    for f, g in zip(pts, pgeoms):
        role = f["properties"]["role"]
        ax.plot(g.x, g.y, marker="*" if role == "block_points" else ".", markersize=10 if role == "block_points" else 3,
                color="#d62828" if role == "block_points" else "#1d3557")
        if role == "block_points":
            ax.text(g.x, g.y, f' B{f["properties"]["value"]}', fontsize=font + 2, color="#d62828", weight="bold")
    if bcol:
        from matplotlib.patches import Patch
        ax.legend(handles=[Patch(facecolor=c, edgecolor="#333333", label=f"Block {b}")
                           for b, c in sorted(bcol.items(), key=lambda t: [int(x) if x.isdigit() else x for x in __import__("re").split(r"(\d+)", t[0])])],
                  loc="upper left", bbox_to_anchor=(1.0, 1.0), fontsize=font + 2, frameon=False)
    ax.set_aspect("equal")
    ax.set_xlim(b[0] - w * 0.02, b[2] + w * 0.02)
    ax.set_ylim(b[1] - h * 0.02, b[3] + h * 0.02)
    ax.axis("off")
    fig.tight_layout()
    fig.savefig(out_png, dpi=dpi)
    plt.close(fig)
    return {"png": str(out_png), "parcels": len(feats), "points": len(pts), "label": label,
            "drawn_from": src.name}

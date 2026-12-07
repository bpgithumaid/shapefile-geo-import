"""Site map (PDF / image) -> lot sheet. The plan is used as the lot sheet, not georeferenced.

extract(path, out)  vector PDF: every short label with its style (size, enclosure, rotation, colour),
                    grouped into styles for Claude to pick from using the plan's legend. Also renders
                    the page (overview + tiles) for reading. Raster input: tiles only (Claude reads them).
build_sheet(...)    chosen lot style (+ block style / "BLOCK n" text) -> sitemap_sheet.csv, a JSON
                    report, and a check image showing which labels were used and which block each
                    lot was given. Blocks come from the nearest block label; near-ties are flagged.

Page coordinates are in the displayed (rotated) orientation, in PDF points.
"""
from __future__ import annotations

import csv
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import pymupdf
import shapely
from shapely import STRtree

LABEL = re.compile(r"^\d{1,4}[A-Z]?$")
# "BLOCK 18", "BLK. 11", letter-spaced "B LOC K 18" / "B L O C K 18"
BLOCK_TXT = re.compile(r"^\s*(?:B\s*L\s*O\s*C\s*K|B\s*L\s*K)\s*[.:#]?\s*(\d{1,4}[A-Z]?)\s*$", re.I)
LOT_TXT = re.compile(r"^\s*LOT\s*[.:#]?\s*(\d{1,4}[A-Z]?)\s*$", re.I)  # "LOT 12" printed as one label
RANGE_TXT = re.compile(r"^\s*LOTS?\s+(\d{1,4})\s*(?:TO|-|–)\s*(\d{1,4})\s*$", re.I)
RASTER_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff"}
TILE_PX = 1600  # long side of a tile: readable lot numbers for vision transcription


def _spans(page) -> list[dict]:
    """Text spans in displayed orientation. "BLOCK" + "10" in one line are joined into one label."""
    rot = page.rotation_matrix
    out = []
    for b in page.get_text("dict")["blocks"]:
        for line in b.get("lines", []):
            spans = [s for s in line["spans"] if s["text"].strip()]
            texts = [s["text"].strip() for s in spans]
            joined = " ".join(texts)
            whole = BLOCK_TXT.match(joined) or RANGE_TXT.match(joined) or LOT_TXT.match(joined)
            groups = [spans] if whole else [[s] for s in spans]
            for g in groups:
                txt = " ".join(s["text"].strip() for s in g)
                raw = pymupdf.Rect(g[0]["bbox"])
                for s in g[1:]:
                    raw |= pymupdf.Rect(s["bbox"])
                base = {"size": round(g[0]["size"], 1), "color": f"#{g[0]['color']:06x}",
                        "dir": [round(v, 2) for v in line["dir"]], "font": g[0]["font"]}
                toks = txt.split()
                if not whole and len(toks) > 1 and all(LABEL.match(t) for t in toks):
                    # adjacent narrow lots: "24 23" in one span -> one label per number, placed along the span
                    horiz = abs(line["dir"][0]) >= abs(line["dir"][1])
                    pos = 0
                    for t in toks:
                        i = txt.index(t, pos)
                        f0, f1 = i / len(txt), (i + len(t)) / len(txt)
                        pos = i + len(t)
                        if horiz:
                            sub = pymupdf.Rect(raw.x0 + f0 * raw.width, raw.y0, raw.x0 + f1 * raw.width, raw.y1)
                        else:  # vertical text runs along y; direction sign decides which end is first
                            a, b = (f0, f1) if line["dir"][1] > 0 else (1 - f1, 1 - f0)
                            sub = pymupdf.Rect(raw.x0, raw.y0 + a * raw.height, raw.x1, raw.y0 + b * raw.height)
                        r = sub * rot
                        out.append({"text": t, "raw": [sub.x0, sub.y0, sub.x1, sub.y1], "bbox": [r.x0, r.y0, r.x1, r.y1], **base})
                    continue
                r = raw * rot
                out.append({"text": txt, "raw": [raw.x0, raw.y0, raw.x1, raw.y1], "bbox": [r.x0, r.y0, r.x1, r.y1], **base})
        lines = b.get("lines", [])
        whole = "".join(s["text"] for l in lines for s in l["spans"])
        m = re.fullmatch(r"(?:B\s*L\s*O\s*C\s*K|B\s*L\s*K\.?)\s*(\d{1,4}[A-Z]?)", re.sub(r"\s+", "", whole), re.I)
        if m and len(lines) > 1 and not any(BLOCK_TXT.match(" ".join(s["text"] for s in l["spans"])) for l in lines):
            raw = pymupdf.Rect(b["bbox"])
            r = raw * rot
            sp = lines[0]["spans"][0]
            out.append({"text": f"BLOCK {m.group(1)}", "raw": [raw.x0, raw.y0, raw.x1, raw.y1], "bbox": [r.x0, r.y0, r.x1, r.y1],
                        "size": round(sp["size"], 1), "color": f"#{sp['color']:06x}", "dir": [round(v, 2) for v in lines[0]["dir"]],
                        "font": sp["font"]})
    return out


def _enclosures(page, spans: list[dict]) -> list[str]:
    """'circle' / 'box' / 'none' per span: a small closed drawing around the label (legend style)."""
    shapes, kinds = [], []
    for d in page.get_drawings():
        r = d["rect"]
        if r.width <= 0 or r.height <= 0 or max(r.width, r.height) > 80:
            continue
        items = [i[0] for i in d["items"]]
        if items.count("c") >= 3 and 0.75 <= r.width / r.height <= 1.33:
            kinds.append("circle")
        elif "re" in items or "qu" in items or (items.count("l") >= 4 and len(items) <= 6):
            kinds.append("box")
        else:
            continue
        shapes.append(shapely.box(r.x0, r.y0, r.x1, r.y1))
    if not shapes:
        return ["none"] * len(spans)
    tree = STRtree(shapes)
    res = []
    for s in spans:
        x0, y0, x1, y1 = s["raw"]
        c = shapely.Point((x0 + x1) / 2, (y0 + y1) / 2)
        h = max(x1 - x0, y1 - y0)
        hits = [i for i in tree.query(c, predicate="within")
                if shapes[i].bounds[2] - shapes[i].bounds[0] <= 4 * h]  # snug around the label, not a whole lot
        res.append(kinds[min(hits, key=lambda i: shapes[i].area)] if hits else "none")
    return res


def _tiles(img_path: Path, out: Path, stem: str) -> list[str]:
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    im = Image.open(img_path)
    w, h = im.size
    nx, ny = max(1, round(w / TILE_PX)), max(1, round(h / TILE_PX))
    names = []
    for j in range(ny):
        for i in range(nx):
            box = (int(i * w / nx), int(j * h / ny), int((i + 1) * w / nx), int((j + 1) * h / ny))
            pad = 60  # overlap so a label on a seam is whole in at least one tile
            box = (max(0, box[0] - pad), max(0, box[1] - pad), min(w, box[2] + pad), min(h, box[3] + pad))
            name = out / f"{stem}_tile_r{j + 1}c{i + 1}.png"
            im.crop(box).save(name)
            names.append(str(name))
    return names


def extract(path: str | Path, out: str | Path, page_no: int = 0, dpi: int = 150) -> dict:
    path, out = Path(path), Path(out)
    out.mkdir(parents=True, exist_ok=True)
    res: dict = {"source": str(path)}
    if path.suffix.lower() in RASTER_EXT:
        res["kind"] = "raster"
        from PIL import Image
        res["size_px"] = list(Image.open(path).size)
        res["tiles"] = _tiles(path, out, "sitemap")
        (out / "sitemap_meta.json").write_text(json.dumps({"source": str(path), "page": 0, "dpi": None}))
        res["next"] = "no text layer: read the tiles and write sitemap_sheet.csv (lot,block,phase) yourself"
        return res

    doc = pymupdf.open(path)
    page = doc[page_no]
    overview = out / "sitemap_page.png"
    page.get_pixmap(dpi=72).save(overview)
    full = out / "sitemap_full.png"
    page.get_pixmap(dpi=dpi).save(full)
    res.update(pages=len(doc), page=page_no, page_size_pt=[round(page.rect.width), round(page.rect.height)],
               overview=str(overview), tiles=_tiles(full, out, "sitemap"))

    spans = _spans(page)
    enc = _enclosures(page, spans)
    labels = []
    for s, e in zip(spans, enc):
        t = s["text"]
        kind = ("block_text" if BLOCK_TXT.match(t) else "range_text" if RANGE_TXT.match(t)
                else "lot_text" if LOT_TXT.match(t) else "number" if LABEL.match(t) else None)
        if kind is None:
            continue
        x0, y0, x1, y1 = s["bbox"]
        rot = "horizontal" if abs(s["dir"][0]) >= abs(s["dir"][1]) else "vertical"
        style = f"{kind}|{s['size']}|{e}|{rot}|{s['color']}"
        labels.append({"text": t, "kind": kind, "x": round((x0 + x1) / 2, 1), "y": round((y0 + y1) / 2, 1),
                       "size": s["size"], "enclosure": e, "rotation": rot, "color": s["color"], "style": style})
    counts = Counter(l["style"] for l in labels)
    ids = {st: f"S{i + 1}" for i, (st, _) in enumerate(counts.most_common())}
    for l in labels:
        l["style_id"] = ids[l["style"]]
    styles = []
    for st, n in counts.most_common():
        mem = [l for l in labels if l["style"] == st]
        kind, size, e, rot, color = st.split("|")
        vals = sorted({l["text"] for l in mem}, key=lambda v: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", v)])
        styles.append({"id": ids[st], "kind": kind, "count": n, "size": float(size), "enclosure": e, "rotation": rot,
                       "color": color, "distinct": len(vals), "sample": vals[:14]})
    # Families: styles identical except for an enclosing box/circle. A lot number touching its lot outline is
    # detected as "boxed", so one plan's lot numbers usually arrive as 2 styles: pass the whole family.
    fam: dict = defaultdict(list)
    for st in styles:
        fam[(st["kind"], st["size"], st["rotation"], st["color"])].append(st["id"])
    families = [{"styles": ids, "count": sum(x["count"] for x in styles if x["id"] in ids)}
                for ids in fam.values() if len(ids) > 1]
    (out / "sitemap_labels.json").write_text(json.dumps(labels))
    (out / "sitemap_meta.json").write_text(json.dumps({"source": str(path), "page": page_no, "dpi": dpi}))
    res.update(kind="vector" if labels else "vector_no_text", labels=len(labels), styles=styles[:20],
               style_families=families, labels_file=str(out / "sitemap_labels.json"))
    if not labels:
        res["next"] = "page has no text labels (text drawn as outlines or scanned): read the tiles and write sitemap_sheet.csv yourself"
    return res


def build_sheet(out: str | Path, lot_styles: list[str], phase: str, block_styles: list[str] | None = None,
                region: list[float] | None = None, tie_ratio: float = 1.25, expect: int | None = None) -> dict:
    """Lot labels of the chosen style(s) -> (lot, block, phase) rows. Block = nearest block label."""
    out = Path(out)
    labels = json.loads((out / "sitemap_labels.json").read_text())
    lot_styles = [x for s_ in lot_styles for x in s_.split(",") if x]
    block_styles = [x for s_ in (block_styles or []) for x in s_.split(",") if x] or None
    inreg = _region_test(region)
    lots = [dict(l, text=LOT_TXT.match(l["text"]).group(1)) if l["kind"] == "lot_text" else l
            for l in labels if l["style_id"] in lot_styles and inreg(l) and l["kind"] != "range_text"]
    ranges = [l for l in labels if l["kind"] == "range_text" and inreg(l)]
    lots, dropped_endpoints = _drop_range_endpoints(lots, ranges)
    lots += ranges
    if block_styles:
        blocks = [l for l in labels if l["style_id"] in block_styles and inreg(l)]
    else:
        blocks = [l for l in labels if l["kind"] == "block_text" and inreg(l)]
    if not blocks:
        raise ValueError("no block labels found: pass --block-style (see extract styles) or transcribe blocks")
    bxy = np.array([[b["x"], b["y"]] for b in blocks])
    bval = [BLOCK_TXT.match(b["text"]).group(1) if BLOCK_TXT.match(b["text"]) else b["text"] for b in blocks]

    # Rows: chain lot labels whose neighbour is within ROW_LINK x the typical label spacing (single
    # linkage). A row takes the block label nearest to ANY of its labels; a row with a different
    # block label almost as close is flagged, never decided silently.
    xy = np.array([[l["x"], l["y"]] for l in lots]) if lots else np.zeros((0, 2))
    singles = [i for i, l in enumerate(lots) if l["kind"] == "range_text"]  # a range label IS a row already
    others = [i for i in range(len(lots)) if i not in singles]
    rows_of = [[others[j] for j in r] for r in _rows(xy[others])] + [[i] for i in singles]
    rows, ties = [], []
    for members in rows_of:
        d = np.min(np.hypot(bxy[:, None, 0] - xy[members][None, :, 0], bxy[:, None, 1] - xy[members][None, :, 1]), axis=1)
        order = np.argsort(d)
        blk = bval[order[0]]
        other = next((k for k in order[1:] if bval[k] != blk), None)
        row_lots = [lots[i]["text"] for i in members]
        if other is not None and d[other] <= tie_ratio * max(d[order[0]], 1e-9):
            ties.append({"row_lots": row_lots, "x": float(xy[members, 0].mean()), "y": float(xy[members, 1].mean()),
                         "nearest": blk, "also": bval[other], "dist": [round(float(d[order[0]]), 1), round(float(d[other]), 1)]})
        for i in members:
            l = lots[i]
            m = RANGE_TXT.match(l["text"])
            lot_values = [str(v) for v in range(int(m.group(1)), int(m.group(2)) + 1)] if m else [l["text"]]
            for v in lot_values:
                rows.append({"lot": v, "block": blk, "phase": phase, "x": l["x"], "y": l["y"], "from_range": bool(m),
                             "row": len(ties) and None})

    dup = [k for k, n in Counter((r["lot"], r["block"]) for r in rows).items() if n > 1]
    with (out / "sitemap_sheet.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["lot", "block", "phase"])
        seen = set()
        for r in sorted(rows, key=lambda r: (_nat(r["block"]), _nat(r["lot"]))):
            k = (r["lot"], r["block"])
            if k not in seen:
                seen.add(k)
                w.writerow([r["lot"], r["block"], phase])
    per_block = defaultdict(list)
    for r in rows:
        per_block[r["block"]].append(r["lot"])
    report = {
        "sheet": str(out / "sitemap_sheet.csv"), "source": "extracted", "lot_styles": lot_styles,
        "block_source": block_styles or "BLOCK n text", "region": region, "rows": len(seen),
        "blocks": {b: sorted(set(v), key=_nat) for b, v in sorted(per_block.items(), key=lambda t: _nat(t[0]))},
        "duplicates": [f"{a}/{b}" for a, b in dup], "block_ties": ties,
        "ranges_expanded": sum(1 for r in rows if r["from_range"]),
        "range_endpoint_labels_dropped": dropped_endpoints,
    }
    if expect is not None:
        report["expected_lots"] = expect
        if len(seen) != expect:  # e.g. lot numbers drawn as outlines: only some are text
            report["warning"] = (f"read {len(seen)} lots but expected {expect}: some lot numbers are probably not text "
                                 "(drawn as shapes) or sit outside --region. Read the missing ones from the plan "
                                 "(sitemap-crop) and add them to the CSV, noting it in sitemap_sheet.json")
    (out / "sitemap_sheet.json").write_text(json.dumps(report, indent=1))
    report["check_png"] = _check_png(out, lots, blocks, rows, ties, region)
    return report


ROW_LINK = 1.8


def _region_test(region):
    """None | [x0,y0,x1,y1] | [x1,y1,x2,y2,x3,y3,...] polygon (page points) -> predicate on a label."""
    if region is None:
        return lambda l: True
    if len(region) == 4:
        return lambda l: region[0] <= l["x"] <= region[2] and region[1] <= l["y"] <= region[3]
    poly = shapely.Polygon(list(zip(region[0::2], region[1::2])))
    return lambda l: poly.covers(shapely.Point(l["x"], l["y"]))


def _drop_range_endpoints(lots: list[dict], ranges: list[dict]) -> tuple[list[dict], list[str]]:
    """'LOTS 33 TO 40' usually comes with '33' and '40' printed on the end lots: those are part of the range,
    not extra lots. Drop, per range endpoint, the nearest same-valued lot label."""
    drop, notes = set(), []
    for r in ranges:
        m = RANGE_TXT.match(r["text"])
        for v in {m.group(1), m.group(2)}:
            cands = [i for i, l in enumerate(lots) if l["text"] == v and i not in drop]
            if cands:
                i = min(cands, key=lambda i: math.hypot(lots[i]["x"] - r["x"], lots[i]["y"] - r["y"]))
                drop.add(i)
                notes.append(f"{v} (endpoint of '{r['text']}')")
    return [l for i, l in enumerate(lots) if i not in drop], notes


def _rows(xy: np.ndarray) -> list[list[int]]:
    """Single-linkage chains of label positions (the rows of lots on the plan)."""
    n = len(xy)
    if n == 0:
        return []
    if n == 1:
        return [[0]]
    dist = np.hypot(xy[:, None, 0] - xy[None, :, 0], xy[:, None, 1] - xy[None, :, 1])
    np.fill_diagonal(dist, np.inf)
    link = ROW_LINK * float(np.median(dist.min(axis=1)))
    parent = list(range(n))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    for i, j in zip(*np.where(dist <= link)):
        parent[find(i)] = find(j)
    groups: dict = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)
    return list(groups.values())


def _check_png(out: Path, lots, blocks, rows, ties, region=None) -> str:
    """The page with used lot labels (circled, coloured by assigned block) and block labels (boxed), drawn on
    the full-resolution render and cropped to the region (or the labels' extent) so it is readable."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    meta = json.loads((out / "sitemap_meta.json").read_text()) if (out / "sitemap_meta.json").exists() else {"dpi": 72}
    k = meta["dpi"] / 72.0  # points -> pixels of sitemap_full.png
    im = Image.open(out / ("sitemap_full.png" if (out / "sitemap_full.png").exists() else "sitemap_page.png"))
    pts = [(l["x"], l["y"]) for l in lots + blocks]
    if region is not None and len(region) == 4:
        x0, y0, x1, y1 = region
    else:
        xs, ys = [p[0] for p in pts] or [0], [p[1] for p in pts] or [0]
        pad = 40
        x0, y0, x1, y1 = min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad
    box = [max(0, int(x0 * k)), max(0, int(y0 * k)), min(im.width, int(x1 * k)), min(im.height, int(y1 * k))]
    im = im.crop(box)
    ox, oy = box[0], box[1]
    w, h = im.size
    fig, ax = plt.subplots(figsize=(max(6, w / 100), max(4, h / 100)))
    ax.imshow(im, alpha=0.45)
    X = lambda x: x * k - ox
    Y = lambda y: y * k - oy
    colors = plt.get_cmap("tab20").colors
    bcol = {b: colors[i % 20] for i, b in enumerate(sorted({r["block"] for r in rows}, key=_nat))}
    for r in rows:
        if not r["from_range"]:
            ax.plot(X(r["x"]), Y(r["y"]), "o", ms=12, mfc="none", mec=bcol[r["block"]], mew=2.5)
    for b in blocks:
        ax.text(X(b["x"]), Y(b["y"]), b["text"], color="red", fontsize=10, weight="bold",
                bbox={"fc": "white", "ec": "red", "lw": 1, "pad": 1})
    for t in ties:
        ax.plot(X(t["x"]), Y(t["y"]), "x", ms=18, color="red", mew=3)
        ax.text(X(t["x"]), Y(t["y"]), f" {t['nearest']}?{t['also']}", color="red", fontsize=11, weight="bold")
    ax.set_xlim(0, w)
    ax.set_ylim(h, 0)
    ax.axis("off")
    png = out / "sitemap_sheet_check.png"
    fig.tight_layout()
    fig.savefig(png, dpi=100)
    plt.close(fig)
    return str(png)


def _nat(s):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(s))]


def crop(out: str | Path, region: list[float], dpi: int = 300) -> str:
    """High-resolution crop of the plan (page points) for reading dense labels."""
    out = Path(out)
    meta = json.loads((out / "sitemap_meta.json").read_text())
    src = Path(meta["source"])
    name = out / f"sitemap_crop_{'_'.join(str(int(v)) for v in region[:4])}.png"
    if src.suffix.lower() in RASTER_EXT:
        from PIL import Image
        Image.MAX_IMAGE_PIXELS = None
        Image.open(src).crop(tuple(int(v) for v in region[:4])).save(name)  # raster: region is in pixels
        return str(name)
    page = pymupdf.open(src)[meta["page"]]
    clip = pymupdf.Rect(*region[:4])  # get_pixmap's clip is in displayed (rotated) page space, like the region
    page.get_pixmap(dpi=dpi, clip=clip).save(name)
    return str(name)

"""Readers for the job inputs: dig sheets (.xlsx), alignment sheets (.pdf) and county lookup.

Everything here fills fields only when the information is actually found; anything not found stays blank.
"""
from __future__ import annotations

import io
import json
import os
import re
from functools import lru_cache

STATION_RE = re.compile(r"^(\d{1,5})\+(\d{2}(?:\.\d+)?)$")


def station_to_ft(s: str):
    m = STATION_RE.match(s.strip())
    return int(m.group(1)) * 100 + float(m.group(2)) if m else None


def ft_to_station(ft) -> str:
    if ft is None:
        return ""
    ft = round(float(ft), 1)
    txt = f"{int(ft // 100)}+{ft % 100:04.1f}"
    return txt[:-2] if txt.endswith(".0") else txt


# --------------------------------------------------------------------------------------
# Dig sheets
# --------------------------------------------------------------------------------------
def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def read_dig_sheet(data: bytes, filename: str = "") -> dict:
    """ONEOK dig sheet, Excel or PDF."""
    if data[:4] == b"%PDF" or filename.lower().endswith(".pdf"):
        return read_dig_sheet_pdf(data, filename)
    return read_dig_sheet_xlsx(data, filename)


DIG_RE = re.compile(r"^[A-Z]{2,}[A-Z0-9]*-[A-Z0-9][A-Z0-9-]*$")
ODO_RE = re.compile(r"^\d{3,7}\.\d{2}$")


def _interp(odo, pts):
    before = [p for p in pts if p[0] <= odo]
    after = [p for p in pts if p[0] >= odo]
    if not (before and after):
        return None, None
    a, b = before[-1], after[0]
    t = 0 if b[0] == a[0] else (odo - a[0]) / (b[0] - a[0])
    return a[1] + t * (b[1] - a[1]), a[2] + t * (b[2] - a[2])


def read_dig_sheet_pdf(data: bytes, filename: str = "") -> dict:
    """PDF dig sheet: title = dig number; the table row whose Dig Number cell matches is the dig.

    The PDF's long text cells overlap, so values are taken by pattern along each row:
    station (###+##), the odometer just left of it, and lat/long where printed."""
    import pdfplumber
    rows = {}
    coords = []   # (page, top, x0, kind, value)
    title = ""
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for pi, page in enumerate(pdf.pages):
            words = page.extract_words(x_tolerance=1.5, y_tolerance=2)
            # lat/long pairs, read in content-stream order (their glyphs overlap the comment column)
            chars = page.chars
            stream = "".join(c["text"] for c in chars)
            for m in re.finditer(r"(\d{2}\.\d{4,})\s*(-\d{2,3}\.\d{4,})", stream):
                lat, lon = float(m.group(1)), float(m.group(2))
                if 15 < lat < 72 and 60 < -lon < 180:
                    c0 = chars[m.start(2)]
                    coords.append((pi, c0["top"], c0["x0"], "pair", (lat, lon)))
            if pi == 0:
                for w in sorted(words, key=lambda w: (w["top"], w["x0"])):
                    if DIG_RE.match(w["text"]):
                        title = w["text"]
                        title_top = w["top"]
                        break
            for w in words:
                key = (pi, round(w["top"] / 2.5))
                rows.setdefault(key, []).append(w)
    if not title:
        m = re.search(r"Dig[_ ]Sheet[_ ](.+?)\.pdf$", filename, re.I)
        title = m.group(1) if m else ""
    out = {"dig": title, "station_ft": None, "feature_id": "", "lat": None, "lon": None, "agm_ref": "",
           "source": filename}
    parsed = []
    for (pi, _), ws in sorted(rows.items()):
        ws.sort(key=lambda w: w["x0"])
        st = next((w for w in ws if station_to_ft(w["text"]) is not None), None)
        if st is None:
            continue
        odo = next((_num(w["text"]) for w in reversed(ws) if w["x1"] <= st["x0"] + 1 and ODO_RE.match(w["text"])), None)
        lat = lon = None
        near = [c for c in coords if c[0] == pi and abs(c[1] - st["top"]) < 4]
        if near:
            lat, lon = min(near, key=lambda c: abs(c[1] - st["top"]))[4]
        digcell = next((w["text"] for w in ws if DIG_RE.match(w["text"]) and w["x1"] <= st["x0"]
                        and not (pi == 0 and abs(w["top"] - title_top) < 2)), "")
        fid = next((w["text"] for w in ws if re.fullmatch(r"\d{5,9}", w["text"]) and w["x1"] <= st["x0"]), "")
        parsed.append({"dig": digcell, "station_ft": station_to_ft(st["text"]), "odo": odo, "lat": lat, "lon": lon,
                       "fid": fid})
    target = next((r for r in parsed if r["dig"] == title), None)
    if target:
        out["station_ft"] = target["station_ft"]
        out["feature_id"] = target["fid"]
        if target["lat"] and target["lon"]:
            out["lat"], out["lon"] = target["lat"], target["lon"]
        elif target["odo"] is not None:
            pts = sorted((r["odo"], r["lat"], r["lon"]) for r in parsed if r["odo"] is not None and r["lat"] and r["lon"])
            lat, lon = _interp(target["odo"], pts)
            if lat is not None:
                out["lat"], out["lon"] = lat, lon
                out["coord_note"] = "interpolated from dig sheet"
    return out


def read_dig_sheet_xlsx(data: bytes, filename: str = "") -> dict:
    """ONEOK dig sheet: A1 = dig number, row 2 = headers, the row whose 'Dig Number' matches is the dig."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    if len(rows) < 3:
        raise ValueError("Sheet has no data rows")
    dig = str(rows[0][0] or "").strip()
    hdr = [str(h).strip() if h is not None else "" for h in rows[1]]
    col = {h: i for i, h in enumerate(hdr) if h}
    if "Dig Number" not in col:
        raise ValueError("No 'Dig Number' column in row 2")
    if not dig:
        m = re.search(r"Dig[_ ]Sheet[_ ](.+?)\.xlsx?$", filename, re.I)
        dig = m.group(1) if m else ""

    def get(r, name):
        i = col.get(name)
        return r[i] if i is not None and i < len(r) else None

    data_rows = rows[2:]
    target = next((r for r in data_rows if str(get(r, "Dig Number") or "").strip() == dig), None)
    if target is None:
        target = next((r for r in data_rows if get(r, "Dig Number")), None)
    out = {"dig": dig, "station_ft": None, "feature_id": "", "lat": None, "lon": None, "agm_ref": "",
           "source": filename}
    if target is not None:
        out["station_ft"] = _num(get(target, "Data From Station"))
        out["feature_id"] = str(get(target, "ILI Feature ID") or "")
        out["agm_ref"] = str(get(target, "US AGM Ref") or "")
        lat, lon = _num(get(target, "ILI Latitude")), _num(get(target, "ILI Longitude"))
        if lat and lon:
            out["lat"], out["lon"] = lat, lon
        else:  # interpolate along the odometer between the nearest rows that do carry coordinates
            odo = _num(get(target, "Absolute Odometer"))
            pts = sorted((o, la, lo) for r in data_rows
                         if (o := _num(get(r, "Absolute Odometer"))) is not None
                         and (la := _num(get(r, "ILI Latitude"))) and (lo := _num(get(r, "ILI Longitude"))))
            if odo is not None and pts:
                before = [p for p in pts if p[0] <= odo]
                after = [p for p in pts if p[0] >= odo]
                if before and after:
                    a, b = before[-1], after[0]
                    t = 0 if b[0] == a[0] else (odo - a[0]) / (b[0] - a[0])
                    out["lat"], out["lon"] = a[1] + t * (b[1] - a[1]), a[2] + t * (b[2] - a[2])
                    out["coord_note"] = "interpolated from dig sheet"
    return out


# --------------------------------------------------------------------------------------
# Alignment sheets
# --------------------------------------------------------------------------------------
LEGAL_PATTERNS = [
    re.compile(r"SEC(?:TION)?\s*(\d{1,2})\s*,?\s*T\s*(\d{1,3})\s*([NS])\s*[,\-\s]*R\s*(\d{1,3})\s*([EW])", re.I),
    re.compile(r"T\s*(\d{1,3})\s*([NS])\s*,?\s*R\s*(\d{1,3})\s*([EW])\s*,?\s*SEC(?:TION)?\s*(\d{1,2})", re.I),
]
COUNTY_RE = re.compile(r"\b((?:(?!COUNTY\b)[A-Z][A-Z'\-]*\s?){1,3}?)\s*COUNTY\s*,\s*([A-Z]+(?:\s[A-Z]+)?)")


def _legal(text: str):
    m = LEGAL_PATTERNS[0].search(text)
    if m:
        sec, t, tn, r, re_ = m.groups()
        return f"Sec {int(sec)}, T{int(t)}{tn.upper()}, R{int(r)}{re_.upper()}"
    m = LEGAL_PATTERNS[1].search(text)
    if m:
        t, tn, r, re_, sec = m.groups()
        return f"Sec {int(sec)}, T{int(t)}{tn.upper()}, R{int(r)}{re_.upper()}"
    return None


def _column_runs(chars):
    """Group characters stacked in one vertical column into runs (top to bottom)."""
    cols = {}
    for c in chars:
        cols.setdefault(round(c["x0"] / 1.5), []).append(c)
    for cs in cols.values():
        cs.sort(key=lambda c: c["top"])
        run = [cs[0]]
        for c in cs[1:]:
            h = max(run[-1]["bottom"] - run[-1]["top"], 1.0)
            if c["top"] - run[-1]["bottom"] < max(3.0, h * 0.8):
                run.append(c)
            else:
                yield run
                run = [c]
        yield run


def _phrases(words, gap=7.0):
    """Join words that sit on the same baseline and close together into phrases."""
    out = []
    for w in sorted(words, key=lambda w: (round(w["top"]), w["x0"])):
        p = next((p for p in reversed(out) if abs(p["top"] - w["top"]) < 2 and 0 <= w["x0"] - p["x1"] < gap), None)
        if p:
            p["text"] += " " + w["text"]
            p["x1"] = w["x1"]
        else:
            out.append({"text": w["text"], "x0": w["x0"], "x1": w["x1"], "top": w["top"]})
    return out


def _vertical_labels(page):
    """Vertical labels: rotated text (most sheets) and stacked upright digits (some station rows).

    Returns (labels, keys of stacked upright chars to drop from the horizontal text)."""
    labels, used = [], set()
    rotated = [c for c in page.chars if not c.get("upright", True)]
    for run in _column_runs(rotated):
        fwd = "".join(r["text"] for r in run)
        reads_up = (run[0].get("matrix") or (0, 1))[1] > 0   # text rotated 90 deg CCW reads bottom-to-top
        text = (fwd[::-1] if reads_up else fwd).strip()
        if station_to_ft(text) is None and station_to_ft(fwd[::-1].strip()) is not None:
            text = fwd[::-1].strip()
        if text:
            labels.append({"text": text, "x0": min(r["x0"] for r in run), "x1": max(r["x1"] for r in run),
                           "top": run[0]["top"], "rot": True})
    stacked = [c for c in page.chars if c.get("upright", True) and c["text"] in "0123456789+."]
    for run in _column_runs(stacked):
        if len(run) < 5:
            continue
        fwd = "".join(r["text"] for r in run)
        text = fwd if station_to_ft(fwd) is not None else fwd[::-1] if station_to_ft(fwd[::-1]) is not None else None
        if text:
            labels.append({"text": text, "x0": min(r["x0"] for r in run), "x1": max(r["x1"] for r in run),
                           "top": run[0]["top"], "rot": True})
            used.update((round(r["x0"], 2), round(r["top"], 2)) for r in run)
    return labels, used


def read_alignment_sheet(data: bytes, filename: str = "") -> dict:
    """Pull pipeline no., sheet id, station range, landowners (by property-line station), legal labels, county."""
    import pdfplumber
    stem = os.path.splitext(os.path.basename(filename))[0]
    m = re.search(r"(\d{3,6}_\d{1,3})", stem)
    out = {"file": filename, "sheet": m.group(1) if m else stem, "pipeline": "", "route": "", "from_ft": None, "to_ft": None,
           "owners": [], "legal": [], "counties": [], "warnings": []}
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        page = pdf.pages[0]
        rot_lines, used = _vertical_labels(page)
        upright = page.filter(lambda o: o.get("object_type") != "char" or (
            o.get("upright", True) and (round(o["x0"], 2), round(o["top"], 2)) not in used))
        up_lines = _phrases(upright.extract_words(x_tolerance=1.5, y_tolerance=2, keep_blank_chars=False))
        segs = []
        for o in list(page.lines) + list(page.curves):
            pts = o.get("pts") or [(o["x0"], o["top"]), (o["x1"], o["bottom"])]
            if len(pts) >= 2:
                segs.append([(float(x), float(y)) for x, y in pts])
    lines = [{"text": l["text"].strip(), "x0": l["x0"], "x1": l["x1"], "top": l["top"], "rot": False}
             for l in up_lines if l["text"].strip()] + rot_lines
    full = "\n".join(l["text"] for l in sorted(lines, key=lambda l: (l["top"], l["x0"])))

    m = re.search(r"Pipeline Number:\s*(\d+)", full)
    fm = re.search(r"(\d{3,6})_\d{1,3}", stem)
    out["pipeline"] = m.group(1) if m else (fm.group(1) if fm else "")
    m = re.search(r"\((\d{3,6})\)\s*([^\n]+)", full)
    if m:
        out["route"] = f"({m.group(1)}) {m.group(2).strip()}"
    m = re.search(r"\b(\d{3,6}_\d{1,3})\b", full)
    if m:
        out["sheet"] = m.group(1)
    m = re.search(r"(\d{1,5}\+\d{2})\s*To\s*(\d{1,5}\+\d{2})", full)
    if m:
        out["from_ft"], out["to_ft"] = station_to_ft(m.group(1)), station_to_ft(m.group(2))

    # --- ownership band: property-line stations across the top, owner names under them ---
    stations = [l for l in lines if station_to_ft(l["text"]) is not None]
    top_stations = []
    if stations:
        y_top = min(l["top"] for l in stations)
        top_stations = sorted({(station_to_ft(l["text"]), (l["x0"] + l["x1"]) / 2)
                               for l in stations if l["top"] <= y_top + 6})
    stat_lbl = next((l for l in lines if l["rot"] and "STATIONING" in l["text"].upper()), None)
    if len(top_stations) >= 2:
        if out["from_ft"] is None:
            out["from_ft"], out["to_ft"] = top_stations[0][0], top_stations[-1][0]
        # least-squares x -> station
        n = len(top_stations)
        mx = sum(x for _, x in top_stations) / n
        ms = sum(s for s, _ in top_stations) / n
        sxx = sum((x - mx) ** 2 for _, x in top_stations)
        slope = sum((x - mx) * (s - ms) for s, x in top_stations) / sxx if sxx else 0
        x_to_ft = lambda x: ms + slope * (x - mx)  # noqa: E731
        xmin = min(x for _, x in top_stations) - 8
        xmax = max(x for _, x in top_stations) + 8
        y0 = y_top + 2
        y1 = stat_lbl["top"] - 2 if stat_lbl else y_top + 70
        band = [l for l in lines if not l["rot"] and y0 <= l["top"] < y1 and l["x0"] >= xmin
                and l["x1"] <= xmax and station_to_ft(l["text"]) is None]
        # group stacked lines into name blocks by horizontal overlap
        blocks = []
        for l in sorted(band, key=lambda l: (l["top"], l["x0"])):
            cx = (l["x0"] + l["x1"]) / 2
            for b in blocks:
                if b["x0"] - 6 <= cx <= b["x1"] + 6:
                    b["parts"].append(l)
                    b["x0"], b["x1"] = min(b["x0"], l["x0"]), max(b["x1"], l["x1"])
                    break
            else:
                blocks.append({"x0": l["x0"], "x1": l["x1"], "parts": [l]})
        bounds = [s for s, _ in top_stations]
        for b in blocks:
            name = " ".join(p["text"] for p in sorted(b["parts"], key=lambda p: p["top"]))
            name = re.sub(r"\s+,", ",", re.sub(r"\s+", " ", name)).strip(" ,")
            st = x_to_ft((b["x0"] + b["x1"]) / 2)
            seg = next(((bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)
                        if bounds[i] <= st < bounds[i + 1]), None)
            if seg and name:
                out["owners"].append({"from_ft": seg[0], "to_ft": seg[1], "name": name})
        # legal labels: the section band under the aerial has tick lines at each section line crossing.
        # A tick may jog sideways so labels don't collide; its bottom end is the true position.
        legal_lbls = [l for l in lines if not l["rot"] and _legal(l["text"])
                      and xmin - 40 <= (l["x0"] + l["x1"]) / 2 <= xmax + 40]
        sec_ranges = _section_ranges(segs, legal_lbls, x_to_ft, out["from_ft"], out["to_ft"],
                                     xmin + 8, xmax - 8) if legal_lbls else []
        if sec_ranges:
            out["legal_ranges"] = sec_ranges
        for l in legal_lbls:
            out["legal"].append({"ft": x_to_ft((l["x0"] + l["x1"]) / 2), "legal": _legal(l["text"])})
            cm = COUNTY_RE.search(l["text"].upper())
            if cm:
                out["counties"].append({"ft": x_to_ft((l["x0"] + l["x1"]) / 2),
                                        "county": cm.group(1).strip().title(), "state": cm.group(2).strip().title()})
    else:
        out["warnings"].append("Could not find the ownership stations on this sheet.")
    return out


def _section_ranges(segs, labels, x_to_ft, from_ft=None, to_ft=None, x_start=None, x_end=None):
    """Section bounds from the tick lines in the legal label band. Returns [{from_ft, to_ft, legal}]."""
    lt = min(l["top"] for l in labels)
    lb = max(l["top"] for l in labels) + 9
    ticks = {}
    for pts in segs:
        ys = [p[1] for p in pts]
        if not (min(ys) <= lt + 1 and max(ys) >= lb - 1 and max(ys) - min(ys) < 60):
            continue
        top = min(pts, key=lambda p: p[1])
        bot = max(pts, key=lambda p: p[1])
        # a tick is vertical where it crosses the label row
        if abs(pts[0][0] - pts[-1][0]) > 0.5 and not any(abs(p[0] - top[0]) < 0.5 for p in pts if p is not top):
            continue
        if abs(bot[1] - top[1]) < 8:
            continue
        ticks[round(top[0], 1)] = bot[0]
    if len(ticks) < 2:
        return []
    tops = sorted(ticks)
    # The first and last ticks sit on the sheet's match lines; when they do, scale between them exactly.
    b0, b1 = ticks[tops[0]], ticks[tops[-1]]
    if (from_ft is not None and to_ft is not None and x_start is not None and b1 > b0
            and abs(b0 - x_start) < 15 and abs(b1 - x_end) < 15):
        x_to_ft = lambda x: from_ft + (x - b0) / (b1 - b0) * (to_ft - from_ft)  # noqa: E731
    out = []
    for l in labels:
        cx = (l["x0"] + l["x1"]) / 2
        for i in range(len(tops) - 1):
            if tops[i] <= cx <= tops[i + 1]:
                a_, b_ = x_to_ft(ticks[tops[i]]), x_to_ft(ticks[tops[i + 1]])
                out.append({"from_ft": min(a_, b_), "to_ft": max(a_, b_), "legal": _legal(l["text"])})
                break
    return sorted(out, key=lambda r: r["from_ft"])


def legal_for(labels, station_ft, ranges=None) -> str:
    """Section whose bounds on the alignment sheet contain the station; nearest label if the sheet has no bounds."""
    for r in ranges or []:
        if r["from_ft"] - 0.5 <= station_ft <= r["to_ft"] + 0.5:
            return r["legal"]
    if not labels:
        return ""
    return min(labels, key=lambda g: abs(g["ft"] - station_ft))["legal"]


def lookup_alignment(sheets: list[dict], pipeline: str, station_ft):
    """Find the sheet covering this station (on the matching pipeline when known) and read its fields."""
    if station_ft is None:
        return None, {}
    cands = [s for s in sheets if s["from_ft"] is not None and s["from_ft"] - 1 <= station_ft <= s["to_ft"] + 1]
    if pipeline:
        on_line = [s for s in cands if s["pipeline"] == str(pipeline)]
        cands = on_line
    if len(cands) != 1:
        return None, {}
    s = cands[0]
    found = {"alignment_sheet": s["sheet"], "pipeline": s["route"] or s["pipeline"]}
    owner = next((o["name"] for o in s["owners"] if o["from_ft"] <= station_ft < o["to_ft"]), "")
    if owner:
        found["landowner"] = owner
    if s["legal"]:
        found["legal"] = legal_for(s["legal"], station_ft, s.get("legal_ranges"))
    if s["counties"]:
        c = min(s["counties"], key=lambda g: abs(g["ft"] - station_ft))
        found["sheet_county"], found["sheet_state"] = c["county"], c["state"]
    return s, found


# --------------------------------------------------------------------------------------
# County / state from coordinates (US Census boundaries via us-atlas, bundled; works offline)
# --------------------------------------------------------------------------------------
STATE_NAMES = {
    "01": "Alabama", "02": "Alaska", "04": "Arizona", "05": "Arkansas", "06": "California", "08": "Colorado",
    "09": "Connecticut", "10": "Delaware", "11": "District of Columbia", "12": "Florida", "13": "Georgia",
    "15": "Hawaii", "16": "Idaho", "17": "Illinois", "18": "Indiana", "19": "Iowa", "20": "Kansas",
    "21": "Kentucky", "22": "Louisiana", "23": "Maine", "24": "Maryland", "25": "Massachusetts",
    "26": "Michigan", "27": "Minnesota", "28": "Mississippi", "29": "Missouri", "30": "Montana",
    "31": "Nebraska", "32": "Nevada", "33": "New Hampshire", "34": "New Jersey", "35": "New Mexico",
    "36": "New York", "37": "North Carolina", "38": "North Dakota", "39": "Ohio", "40": "Oklahoma",
    "41": "Oregon", "42": "Pennsylvania", "44": "Rhode Island", "45": "South Carolina", "46": "South Dakota",
    "47": "Tennessee", "48": "Texas", "49": "Utah", "50": "Vermont", "51": "Virginia", "53": "Washington",
    "54": "West Virginia", "55": "Wisconsin", "56": "Wyoming", "72": "Puerto Rico",
}


@lru_cache(maxsize=1)
def _counties():
    from shapely.geometry import Polygon, MultiPolygon
    from shapely.strtree import STRtree
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "us_counties_10m.json")
    topo = json.load(open(path))
    sx, sy = topo["transform"]["scale"]
    tx, ty = topo["transform"]["translate"]
    arcs = []
    for arc in topo["arcs"]:
        x = y = 0
        pts = []
        for dx, dy in arc:
            x += dx
            y += dy
            pts.append((x * sx + tx, y * sy + ty))
        arcs.append(pts)

    def ring(idx):
        pts = []
        for i in idx:
            a = arcs[i] if i >= 0 else arcs[~i][::-1]
            pts.extend(a if not pts else a[1:])
        return pts

    geoms, meta = [], []
    for g in topo["objects"]["counties"]["geometries"]:
        polys = [g["arcs"]] if g["type"] == "Polygon" else g["arcs"] if g["type"] == "MultiPolygon" else []
        shapes = []
        for p in polys:
            rings = [ring(r) for r in p]
            if rings and len(rings[0]) >= 4:
                shapes.append(Polygon(rings[0], [r for r in rings[1:] if len(r) >= 4]))
        if shapes:
            geom = shapes[0] if len(shapes) == 1 else MultiPolygon(shapes)
            geoms.append(geom.buffer(0))
            fips = str(g["id"]).zfill(5)
            meta.append((g.get("properties", {}).get("name", ""), STATE_NAMES.get(fips[:2], "")))
    return STRtree(geoms), geoms, meta


def county_state(lat, lon):
    """(county, state) for a point, or ('', '') if outside the US data."""
    if lat is None or lon is None:
        return "", ""
    from shapely.geometry import Point
    tree, geoms, meta = _counties()
    pt = Point(lon, lat)
    for i in tree.query(pt):
        if geoms[i].contains(pt):
            return meta[i]
    near = tree.nearest(pt)
    if near is not None and geoms[near].distance(pt) < 0.02:  # ~1.5 mi of the generalized boundary
        return meta[near]
    return "", ""

"""Aerial exhibit (PNG) and PDF report builder."""
from __future__ import annotations

import io
import os
from datetime import date

import matplotlib
matplotlib.use("Agg")
import matplotlib.patheffects as pe
import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrow, Patch, Polygon as MplPolygon, Rectangle
from matplotlib.lines import Line2D
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (Image as RLImage, KeepTogether, PageBreak, Paragraph,
                                SimpleDocTemplate, Spacer, Table, TableStyle)

import geo
from PIL import Image as PILImage

NICE_FT = [10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 2500, 5000]


# --------------------------------------------------------------------------------------
# Exhibit
# --------------------------------------------------------------------------------------
def _bbox(points, pad_frac=0.25, min_ft=250.0, aspect=10.0 / 6.4):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
    lat = (miny + maxy) / 2
    ft_per_deg_lat = 364000.0
    ft_per_deg_lon = ft_per_deg_lat * max(0.2, __import__("math").cos(__import__("math").radians(lat)))
    w_ft = max((maxx - minx) * ft_per_deg_lon, min_ft) * (1 + 2 * pad_frac)
    h_ft = max((maxy - miny) * ft_per_deg_lat, min_ft) * (1 + 2 * pad_frac)
    if w_ft / h_ft < aspect:
        w_ft = h_ft * aspect
    else:
        h_ft = w_ft / aspect
    cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
    dx, dy = w_ft / ft_per_deg_lon / 2, h_ft / ft_per_deg_lat / 2
    return (cx - dx, cy - dy, cx + dx, cy + dy)


def render_exhibit(features, measures, refs, photos, job, provider, token,
                   show_photos=True, show_labels=True, focus_points=None) -> tuple[bytes, str]:
    """Returns (png bytes, status message). focus_points frame the map when there are no areas (e.g. the dig)."""
    pts = []
    for f in features.values():
        g = f["geometry"]
        pts += g["coordinates"][0] if g["type"] == "Polygon" else g["coordinates"]
    if not pts and focus_points:
        pts = list(focus_points)
    if not pts:
        pts = [r["coords"] for r in refs if r["type"] == "Point"]
    if not pts:
        raise ValueError("Nothing to map yet: draw a damage area or load a KMZ with dig points.")
    bbox = _bbox(pts)
    img, z, x0, y0, ok, total = geo.fetch_mosaic(provider, token, bbox)
    W, H = img.size

    def px(lon, lat):
        x, y = geo.lonlat_to_px(lon, lat, z)
        return x - x0, y - y0

    fig_w = 10.0
    fig = plt.figure(figsize=(fig_w, fig_w * H / W), dpi=220)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.imshow(img, extent=(0, W, H, 0))
    ax.set_xlim(0, W)
    ax.set_ylim(H, 0)
    ax.axis("off")
    halo = [pe.withStroke(linewidth=2.6, foreground="black")]

    # client reference layers
    for r in refs:
        if r["type"] == "LineString":
            xy = [px(*c) for c in r["coords"]]
            ax.plot([p[0] for p in xy], [p[1] for p in xy], color="white", lw=1.4, ls=(0, (6, 4)), zorder=3)
    for r in refs:
        if r["type"] == "Point":
            x, y = px(*r["coords"])
            if 0 <= x <= W and 0 <= y <= H:
                ax.plot(x, y, marker="o", ms=7, mfc="#00e5ff", mec="black", mew=1, zorder=6)
                ax.annotate(r["name"], (x, y), xytext=(6, 6), textcoords="offset points", fontsize=6.5,
                            color="#00e5ff", path_effects=halo, zorder=7)

    # damage areas
    for uid, f in features.items():
        p, m = f["props"], measures[uid]
        col = geo.CATEGORIES[geo.cat_code(p.get("category"))]["color"]
        g = f["geometry"]
        if g["type"] == "Polygon":
            ring = g["coordinates"][0]
        else:
            ring = geo.buffer_line(g["coordinates"], m["width_used"] or 0) or []
            xy = [px(*c) for c in g["coordinates"]]
            ax.plot([q[0] for q in xy], [q[1] for q in xy], color=col, lw=0.8, ls="--", zorder=5)
        if ring:
            xy = [px(*c) for c in ring]
            ax.add_patch(MplPolygon(xy, closed=True, fc=col, alpha=0.38, ec="none", zorder=4))
            ax.add_patch(MplPolygon(xy, closed=True, fill=False, ec=col, lw=1.6, zorder=5))
        if show_labels:
            cx, cy = px(*geo.feature_centroid(f))
            ax.text(cx, cy, f'{p.get("aid", "")}\n{m["reported_sqft"]:,.0f} sf', ha="center", va="center",
                    fontsize=7.5, fontweight="bold", color="white", path_effects=halo, zorder=8)

    if show_photos:
        for ph in photos:
            if ph.get("lat") is None or not ph.get("include", True):
                continue
            x, y = px(ph["lon"], ph["lat"])
            if 0 <= x <= W and 0 <= y <= H:
                ax.plot(x, y, marker="s", ms=4.5, mfc="white", mec="black", mew=0.7, zorder=9)
                ax.annotate(str(ph.get("no", "")), (x, y), xytext=(4, -8), textcoords="offset points",
                            fontsize=5.5, color="white", path_effects=[pe.withStroke(linewidth=1.8, foreground="black")],
                            zorder=9)

    # scale bar (ft)
    lat_c = (bbox[1] + bbox[3]) / 2
    fpp = geo.ft_per_px(lat_c, z)
    target = W * 0.22 * fpp
    sb_ft = max([n for n in NICE_FT if n <= target] or [NICE_FT[0]])
    sb_px = sb_ft / fpp
    bx, by = W * 0.035, H * 0.94
    ax.add_patch(Rectangle((bx - W * 0.012, by - H * 0.075), sb_px + W * 0.05, H * 0.105,
                           fc="white", alpha=0.85, ec="black", lw=0.6, zorder=10))
    ax.add_patch(Rectangle((bx, by - H * 0.012), sb_px / 2, H * 0.012, fc="black", ec="black", lw=0.6, zorder=11))
    ax.add_patch(Rectangle((bx + sb_px / 2, by - H * 0.012), sb_px / 2, H * 0.012, fc="white", ec="black", lw=0.6, zorder=11))
    for frac, lab in ((0, "0"), (0.5, f"{sb_ft / 2:g}"), (1, f"{sb_ft:g} ft")):
        ax.text(bx + sb_px * frac, by - H * 0.022, lab, ha="center", va="bottom", fontsize=6.5, zorder=12)

    # north arrow (web mercator is north-up)
    nx, ny = W * 0.955, H * 0.06
    ax.add_patch(Rectangle((nx - W * 0.022, ny - H * 0.035), W * 0.044, H * 0.12, fc="white", alpha=0.85,
                           ec="black", lw=0.6, zorder=10))
    ax.add_patch(FancyArrow(nx, ny + H * 0.075, 0, -H * 0.06, width=W * 0.006, head_width=W * 0.02,
                            head_length=H * 0.03, fc="black", ec="black", zorder=11, length_includes_head=True))
    ax.text(nx, ny - H * 0.012, "N", ha="center", va="top", fontsize=9, fontweight="bold", zorder=12,
            transform=ax.transData)

    # legend
    used = sorted({geo.cat_code(f["props"].get("category")) for f in features.values()})
    handles = [Patch(fc=geo.CATEGORIES[c]["color"], ec=geo.CATEGORIES[c]["color"], alpha=0.6,
                     label=f'{c} – {geo.CATEGORIES[c]["label"]}') for c in used]
    if any(r["type"] == "LineString" for r in refs):
        handles.append(Line2D([], [], color="white", lw=1.4, ls=(0, (6, 4)), label="Pipeline (client KMZ)"))
    if any(r["type"] == "Point" for r in refs):
        handles.append(Line2D([], [], color="none", marker="o", mfc="#00e5ff", mec="black", label="Dig / KMZ point"))
    if show_photos and any(p.get("lat") is not None for p in photos):
        handles.append(Line2D([], [], color="none", marker="s", mfc="white", mec="black", ms=5, label="Photo point"))
    if handles:
        leg = ax.legend(handles=handles, loc="upper left", fontsize=6.5, framealpha=0.88, edgecolor="black",
                        fancybox=False)
        leg.set_zorder(12)

    credit = f'{geo.PROVIDERS[provider]["attr"]} · imagery date varies — may predate work · areas from field measurement / GNSS'
    ax.text(W - W * 0.01, H - H * 0.012, credit, ha="right", va="bottom", fontsize=5.2, color="white",
            path_effects=[pe.withStroke(linewidth=1.6, foreground="black")], zorder=12)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=220)
    plt.close(fig)
    status = f"Imagery tiles loaded: {ok}/{total} (zoom {z})."
    if ok < total:
        status += " Missing tiles show gray — try another imagery source."
    return buf.getvalue(), status


# --------------------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------------------
def _fmt(v, nd=0):
    if v is None or v == "":
        return ""
    try:
        return f"{float(v):,.{nd}f}"
    except (TypeError, ValueError):
        return str(v)


def summarize(features, measures):
    by_cat, by_cover = {}, {}
    route_new = 0.0
    for uid, f in features.items():
        p, m = f["props"], measures[uid]
        c = geo.cat_code(p.get("category"))
        d = by_cat.setdefault(c, {"ids": [], "digs": set(), "sqft": 0.0})
        d["ids"].append(p.get("aid", ""))
        if p.get("dig"):
            d["digs"].add(str(p["dig"]))
        d["sqft"] += m["reported_sqft"]
        cov = p.get("land_cover") or "Not specified"
        by_cover[cov] = by_cover.get(cov, 0.0) + m["reported_sqft"]
        if m.get("new_sqft") is not None and float(p.get("field_sqft") or 0) <= 0:
            route_new += m["new_sqft"]
    return by_cat, by_cover, route_new


ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
GIBSON_LOGO = os.path.join(ASSETS, "gibson_logo.png")
CLIENT_LOGOS = {"oneok": os.path.join(ASSETS, "client_oneok.png")}


def client_logo_for(client: str):
    """Built-in client logo matched on the client name (e.g. 'ONEOK'), or None."""
    name = (client or "").lower()
    return next((p for key, p in CLIENT_LOGOS.items() if key in name and os.path.exists(p)), None)


def build_pdf(job, digs, features, measures, items, photos, exhibits, photo_bytes, client_logo=None) -> bytes:
    """client_logo: bytes of an uploaded logo; falls back to the built-in logo matched on the client name."""
    buf = io.BytesIO()
    pagesize = landscape(letter)
    left_logo = ImageReader(GIBSON_LOGO) if os.path.exists(GIBSON_LOGO) else None
    if client_logo:
        right_logo = ImageReader(io.BytesIO(client_logo))
    else:
        path = client_logo_for(job.get("client", ""))
        right_logo = ImageReader(path) if path else None
    doc = SimpleDocTemplate(buf, pagesize=pagesize, leftMargin=0.5 * inch, rightMargin=0.5 * inch,
                            topMargin=0.95 * inch, bottomMargin=0.55 * inch,
                            title=f'Land Damage Report {job.get("client", "")}')
    ss = getSampleStyleSheet()
    H1 = ParagraphStyle("H1", parent=ss["Heading1"], fontSize=16, spaceAfter=4)
    H2 = ParagraphStyle("H2", parent=ss["Heading2"], fontSize=11.5, spaceBefore=8, spaceAfter=4)
    B = ParagraphStyle("B", parent=ss["BodyText"], fontSize=8.5, leading=10.5)
    S = ParagraphStyle("S", parent=B, fontSize=7.5, leading=9)
    C = ParagraphStyle("C", parent=S, alignment=TA_CENTER)
    navy = colors.HexColor("#1f3a5f")

    def tbl(data, widths, header=True, zebra=True, bold_last=False):
        t = Table(data, colWidths=widths, repeatRows=1 if header else 0)
        st = [("FONT", (0, 0), (-1, -1), "Helvetica", 7.8),
              ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#9aa5b1")),
              ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
              ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5)]
        if header:
            st += [("BACKGROUND", (0, 0), (-1, 0), navy), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                   ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 7.8)]
        if zebra:
            for r in range(1 if header else 0, len(data)):
                if r % 2 == 0:
                    st.append(("BACKGROUND", (0, r), (-1, r), colors.HexColor("#f2f4f7")))
        if bold_last:
            st += [("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 7.8),
                   ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#dfe6ee"))]
        t.setStyle(TableStyle(st))
        return t

    P = lambda s, st=S: Paragraph(str(s or "").replace("\n", "<br/>"), st)
    story = []

    # ---------- page 1: job, digs, summary ----------
    story.append(Paragraph("Land Damage Report — Pipeline Digs &amp; Access", H1))
    dig_names = [d["dig"] for d in digs]
    story.append(Paragraph(f'{job.get("client", "")} · {len(dig_names)} dig(s): {", ".join(dig_names)}', B))
    story.append(Spacer(1, 6))
    pipes = sorted({d.get("pipeline", "") for d in digs if d.get("pipeline")})
    counties = sorted({f'{d.get("county", "")}, {d.get("state", "")}'.strip(", ") for d in digs
                       if d.get("county") or d.get("state")})
    jrows = [[P("<b>Client / operator</b>"), P(job.get("client", "")), P("<b>Pipeline(s)</b>"), P("; ".join(pipes)),
              P("<b>County, State</b>"), P("; ".join(counties))],
             [P("<b>Crew lead</b>"), P(job.get("crew_lead", "")), P("<b>Prepared by</b>"), P(job.get("prepared_by", "")),
              "", ""]]
    story.append(tbl(jrows, [1.25 * inch, 2.08 * inch] * 3, header=False, zebra=True))

    story.append(Paragraph("Dig information", H2))
    drows = [["Dig", "Alignment\nsheet", "Station", "Landowner", "Contact / phone", "Tract",
              "Legal description", "County, State", "Entry", "Exit"]]
    for d in digs:
        drows.append([P(d["dig"]), P(d.get("alignment_sheet", "")), P(d.get("station", "")), P(d.get("landowner", "")),
                      P(" / ".join(x for x in (d.get("contact", ""), d.get("phone", "")) if x)), P(d.get("tract", "")),
                      P(d.get("legal", "")), P(", ".join(x for x in (d.get("county", ""), d.get("state", "")) if x)),
                      P(d.get("entry", "")), P(d.get("exit", ""))])
    story.append(tbl(drows, [w * inch for w in [0.95, 0.75, 0.65, 1.75, 1.2, 0.6, 1.3, 1.1, 0.7, 0.7]]))

    by_cat, by_cover, route_new = summarize(features, measures)
    total = sum(d["sqft"] for d in by_cat.values())
    story.append(Paragraph("Square footage summary by dig", H2))
    cats = [c for c in "DSAX" if c in by_cat]
    per = {}
    for uid, f in features.items():
        dg = f["props"].get("dig") or "Unassigned"
        c = geo.cat_code(f["props"].get("category"))
        per.setdefault(dg, {}).setdefault(c, 0.0)
        per[dg][c] += measures[uid]["reported_sqft"]
    order = [d for d in dig_names if d in per] + [d for d in per if d not in dig_names]
    data = [["Dig"] + [f'{c} – {geo.CATEGORIES[c]["label"]} (sq ft)' for c in cats] + ["Total (sq ft)", "Acres"]]
    for dg in order:
        t = sum(per[dg].values())
        data.append([dg] + [_fmt(round(per[dg].get(c, 0), -1)) if per[dg].get(c) else "" for c in cats]
                    + [_fmt(round(t, -1)), _fmt(t / geo.SQFT_PER_ACRE, 3)])
    data.append(["Total"] + [_fmt(round(by_cat[c]["sqft"], -1)) for c in cats]
                + [_fmt(round(total, -1)), _fmt(total / geo.SQFT_PER_ACRE, 3)])
    wcat = (10.0 - 1.3 - 1.1 - 0.8) / max(len(cats), 1)
    SH = ParagraphStyle("SH", parent=S, textColor=colors.white, fontName="Helvetica-Bold")
    story.append(tbl([[Paragraph(x, SH) for x in data[0]]] + data[1:],
                     [1.3 * inch] + [wcat * inch] * len(cats) + [1.1 * inch, 0.8 * inch], bold_last=True))

    cov_data = [["Land cover", "Area (sq ft)", "Area (acres)"]]
    for k, v in sorted(by_cover.items(), key=lambda kv: -kv[1]):
        cov_data.append([k, _fmt(round(v, -1)), _fmt(v / geo.SQFT_PER_ACRE, 3)])
    cov_data.append(["Total", _fmt(round(total, -1)), _fmt(total / geo.SQFT_PER_ACRE, 3)])
    notes = []
    if route_new:
        notes.append(f"Access route area beyond the existing travel width (subset of the access total): "
                     f"<b>{route_new:,.0f} sq ft</b>.")
    notes.append("Areas rounded to the nearest 10 sq ft. Acres = sq ft ÷ 43,560. Areas are measured from field "
                 "GNSS / tape measurements or digitized on imagery as noted per area; this is not a boundary survey. "
                 "Valuation and payment are determined by the client.")
    story.append(KeepTogether([Paragraph("By land cover", H2),
                               tbl(cov_data, [2.6 * inch, 1.3 * inch, 1.2 * inch], bold_last=True),
                               Spacer(1, 4)] + [Paragraph(n, S) for n in notes]))

    # ---------- exhibits: one page per dig ----------
    dig_by_name = {d["dig"]: d for d in digs}
    for i, (dg, png) in enumerate((exhibits or {}).items()):
        story.append(PageBreak())
        d = dig_by_name.get(dg, {})
        sub = " · ".join(x for x in (d.get("landowner", ""), d.get("legal", ""),
                                      ", ".join(y for y in (d.get("county", ""), d.get("state", "")) if y)) if x)
        story.append(Paragraph(f"Exhibit {chr(65 + i) if i < 26 else i + 1} — Aerial damage map · {dg}"
                               + (f" · {sub}" if sub else ""), H2))
        im = PILImage.open(io.BytesIO(png))
        maxw, maxh = 10.0 * inch, 5.75 * inch
        w = maxw
        h = w * im.height / im.width
        if h > maxh:
            h = maxh
            w = h * im.width / im.height
        story.append(RLImage(io.BytesIO(png), width=w, height=h))

    # ---------- area detail ----------
    story.append(PageBreak())
    story.append(Paragraph("Damage area detail", H2))
    data = [["ID", "Category", "Dig", "Land cover", "Length\n(ft)", "Width\n(ft)", "Mapped\n(sq ft)",
             "Field\n(sq ft)", "Reported\n(sq ft)", "Method", "Sev.", "Notes"]]
    order = sorted(features.items(), key=lambda kv: ("DSAX".find(geo.cat_code(kv[1]["props"].get("category"))),
                                                      kv[1]["props"].get("aid", "")))
    for uid, f in order:
        p, m = f["props"], measures[uid]
        data.append([p.get("aid", ""), P(geo.CATEGORIES[geo.cat_code(p.get("category"))]["label"]),
                     P(p.get("dig", "")), P(p.get("land_cover", "")), _fmt(m["length_ft"]),
                     _fmt(m["width_used"], 1) if m["width_used"] else "", _fmt(m["mapped_sqft"]),
                     _fmt(p.get("field_sqft")) if float(p.get("field_sqft") or 0) > 0 else "",
                     _fmt(m["reported_sqft"]), P(p.get("method", "")), str(p.get("severity", "") or ""),
                     P(p.get("notes", ""))])
    story.append(tbl(data, [w * inch for w in [0.45, 1.15, 0.55, 1.0, 0.6, 0.5, 0.75, 0.7, 0.75, 0.9, 0.35, 2.3]]))
    story.append(Spacer(1, 3))
    story.append(Paragraph("Severity: 1 = surface only (vegetation crushed or matted, no ruts) · 2 = rutted or vegetation "
                           "removed, topsoil in place · 3 = excavated, topsoil stripped or mixed. Reported = "
                           "field-measured value when entered, otherwise mapped value. Access route mapped area = "
                           "centerline length × average disturbed width.", S))

    # ---------- improvements ----------
    item_rows = [r for r in (items or []) if str(r.get("Item") or "").strip()]
    if item_rows:
        story.append(Paragraph("Improvements &amp; non-area damage", H2))
        cols = ["Dig", "Item", "Location / GPS", "Qty", "Unit", "Description", "Repaired by us", "Photo nos."]
        data = [cols] + [[P(r.get(c, "")) for c in cols] for r in item_rows]
        story.append(tbl(data, [w * inch for w in [1.0, 1.5, 1.3, 0.45, 0.5, 2.85, 1.0, 1.4]]))

    # ---------- photo log ----------
    inc = [p for p in photos if p.get("include", True)]
    if inc:
        story.append(PageBreak())
        story.append(Paragraph("Photo log", H2))
        cells, row = [], []
        for ph in inc:
            jb = photo_bytes.get(ph["name"])
            if not jb:
                continue
            im = PILImage.open(io.BytesIO(jb))
            maxw, maxh = 3.05 * inch, 2.05 * inch
            w = maxw
            h = w * im.height / im.width
            if h > maxh:
                h = maxh
                w = h * im.width / im.height
            gps = f'{ph["lat"]:.6f}, {ph["lon"]:.6f}' if ph.get("lat") is not None else "no GPS"
            cap = (f'<b>Photo {ph.get("no", "")}</b> · {ph.get("area", "") or "—"} · {ph.get("stage", "")}<br/>'
                   f'{ph.get("dt", "")} · {gps}<br/>{ph.get("caption", "")}')
            row.append([RLImage(io.BytesIO(jb), width=w, height=h), Paragraph(cap, C)])
            if len(row) == 3:
                cells.append(row)
                row = []
        if row:
            cells.append(row + [""] * (3 - len(row)))
        t = Table(cells, colWidths=[3.33 * inch] * 3)
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
        story.append(t)

    # ---------- restoration notes (only if entered) ----------
    if job.get("restoration_done") or job.get("restoration_open"):
        story.append(KeepTogether([
            Paragraph("Restoration status", H2),
            P(f'<b>Restoration completed:</b> {job.get("restoration_done", "")}', B),
            P(f'<b>Restoration still open:</b> {job.get("restoration_open", "")}', B),
        ]))

    def on_page(canvas, d):
        canvas.saveState()
        # logo header: Gibson left, client right, rule underneath
        logo_h, top = 0.48 * inch, pagesize[1] - 0.22 * inch
        for img, align in ((left_logo, "left"), (right_logo, "right")):
            if img is None:
                continue
            iw, ih = img.getSize()
            w = min(logo_h * iw / ih, 2.6 * inch)
            h = w * ih / iw
            x = 0.5 * inch if align == "left" else pagesize[0] - 0.5 * inch - w
            canvas.drawImage(img, x, top - h, width=w, height=h, mask="auto")
        canvas.setStrokeColor(colors.HexColor("#9aa5b1"))
        canvas.setLineWidth(0.6)
        canvas.line(0.5 * inch, top - logo_h - 0.08 * inch, pagesize[0] - 0.5 * inch, top - logo_h - 0.08 * inch)
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor("#555555"))
        canvas.drawString(0.5 * inch, 0.3 * inch,
                          f'Land Damage Report · {job.get("client", "")} · {", ".join(dig_names)} · '
                          f'{job.get("prepared_by", "")} · Generated {date.today():%Y-%m-%d}')
        canvas.drawRightString(pagesize[0] - 0.5 * inch, 0.3 * inch, f"Page {d.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)
    return buf.getvalue()

"""Aerial exhibit (PNG) and PDF report builder."""
from __future__ import annotations

import io
import math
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


def _segs_cross(p1, p2, p3, p4) -> bool:
    def o(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    return (o(p1, p2, p3) * o(p1, p2, p4) < 0) and (o(p3, p4, p1) * o(p3, p4, p2) < 0)


def render_exhibit(features, measures, refs, photos, job, provider, token,
                   show_photos=True, show_labels=True, focus_points=None, dig_names=None) -> tuple[bytes, str]:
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
    fig = plt.figure(figsize=(fig_w, fig_w * H / W), dpi=300)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.imshow(img, extent=(0, W, H, 0), interpolation="lanczos")
    ax.set_xlim(0, W)
    ax.set_ylim(H, 0)
    ax.axis("off")
    halo = [pe.withStroke(linewidth=2.6, foreground="black")]

    # client reference layers: pipelines in their KMZ color
    pipe_legend = {}
    for r in refs:
        if r["type"] == "LineString":
            xy = [px(*c) for c in r["coords"]]
            if not any(-W * 0.1 <= x <= W * 1.1 and -H * 0.1 <= y <= H * 1.1 for x, y in xy):
                continue
            colr = r.get("color") or "#ffffff"
            ax.plot([p[0] for p in xy], [p[1] for p in xy], color=colr, lw=2.2, zorder=3,
                    path_effects=[pe.withStroke(linewidth=3.6, foreground="black")])
            pipe_legend.setdefault(f'Pipeline {r["name"]}'.strip(), colr)
    digset = {d.strip().upper() for d in (dig_names or [])}
    dig_pts, other_pts = [], []
    for r in refs:
        if r["type"] == "Point":
            x, y = px(*r["coords"])
            if 0 <= x <= W and 0 <= y <= H:
                (dig_pts if (r["name"] or "").strip().upper() in digset else other_pts).append((r["name"], x, y))
    for name, x, y in other_pts:
        ax.plot(x, y, marker="o", ms=5, mfc="#00e5ff", mec="black", mew=0.8, zorder=6)
        ax.annotate(name, (x, y), xytext=(5, 5), textcoords="offset points", fontsize=6,
                    color="#00e5ff", path_effects=halo, zorder=7)
    # dig callouts: boxed label with an arrow, placed clear of the damage areas and the frame edges
    avoid = []
    for f in features.values():
        g = f["geometry"]
        if g["type"] == "Polygon":
            avoid += [px(*c) for c in g["coordinates"][0]]
    placed, arrows = [], []
    for name, x, y in dig_pts:
        ax.plot(x, y, marker="o", ms=9, mfc="#ffeb3b", mec="black", mew=1.4, zorder=13)
        best, score = None, -1e18
        for k in range(16):
            ang = k * math.pi / 8
            for rr in (0.16, 0.24, 0.32):
                bx_ = x + math.cos(ang) * W * rr
                by_ = y - math.sin(ang) * H * rr * 1.4
                if not (W * 0.08 <= bx_ <= W * 0.92 and H * 0.1 <= by_ <= H * 0.86):
                    continue
                d_av = min((math.hypot(bx_ - ax_, by_ - ay_) for ax_, ay_ in avoid), default=W)
                d_pl = min((math.hypot(bx_ - px_, by_ - py_) for px_, py_ in placed), default=W)
                cross = sum(_segs_cross((x, y), (bx_, by_), a_, b_) for a_, b_ in arrows)
                s = min(d_av, W * 0.12) + min(d_pl, W * 0.2) * 1.5 - rr * W * 0.05 - cross * W
                if d_pl < W * 0.12:
                    s -= W * 0.5
                if s > score:
                    best, score = (bx_, by_), s
        if best is None:
            best = (min(max(x + W * 0.15, W * 0.1), W * 0.9), min(max(y - H * 0.2, H * 0.1), H * 0.85))
        placed.append(best)
        arrows.append(((x, y), best))
        ax.annotate(name, xy=(x, y), xytext=best, textcoords="data", ha="center", va="center",
                    fontsize=11, fontweight="bold", color="black", zorder=14,
                    bbox=dict(boxstyle="round,pad=0.35", fc="#ffeb3b", ec="black", lw=1.3),
                    arrowprops=dict(arrowstyle="-|>", color="black", lw=1.8, mutation_scale=16,
                                    shrinkA=2, shrinkB=6,
                                    path_effects=[pe.withStroke(linewidth=3.4, foreground="white")]))

    # damage areas
    area_labels = []
    for uid, f in features.items():
        p, m = f["props"], measures[uid]
        col = geo.CATEGORIES[geo.cat_code(p.get("category"))]["color"]
        g = f["geometry"]
        if g["type"] != "Polygon":
            continue
        ring = g["coordinates"][0]
        if ring:
            xy = [px(*c) for c in ring]
            ax.add_patch(MplPolygon(xy, closed=True, fc=col, alpha=0.38, ec="none", zorder=4))
            ax.add_patch(MplPolygon(xy, closed=True, fill=False, ec=col, lw=1.6, zorder=5))
        if show_labels:
            area_labels.append((px(*geo.feature_centroid(f)), f'{p.get("aid", "")}\n{m["reported_sqft"]:,.0f} sf'))

    # area labels: keep clear of the dig markers and of each other; leader line when moved
    taken = [(x, y) for _, x, y in dig_pts]
    gap = W * 0.04
    for (cx, cy), txt in sorted(area_labels, key=lambda t: t[0][1]):
        pos = (cx, cy)
        if any(math.hypot(cx - tx, cy - ty) < gap for tx, ty in taken):
            for rr in (1.2, 1.8, 2.5, 3.3):
                cands = [(cx + math.cos(k * math.pi / 6) * gap * rr, cy - math.sin(k * math.pi / 6) * gap * rr)
                         for k in range(12)]
                free = [c for c in cands if all(math.hypot(c[0] - tx, c[1] - ty) >= gap for tx, ty in taken)
                      and 0.03 * W < c[0] < 0.97 * W and 0.03 * H < c[1] < 0.97 * H]
                if free:
                    pos = free[0]
                    break
        if pos != (cx, cy):
            ax.plot([cx, pos[0]], [cy, pos[1]], color="white", lw=0.9, zorder=8,
                    path_effects=[pe.withStroke(linewidth=2, foreground="black")])
        taken.append(pos)
        ax.text(pos[0], pos[1], txt, ha="center", va="center", fontsize=7.5, fontweight="bold", color="white",
                path_effects=halo, zorder=8)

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
    for lbl, colr in pipe_legend.items():
        handles.append(Line2D([], [], color=colr, lw=2.2, label=lbl,
                              path_effects=[pe.withStroke(linewidth=3.6, foreground="black")]))
    if dig_pts:
        handles.append(Line2D([], [], color="none", marker="o", mfc="#ffeb3b", mec="black", ms=7, label="Dig"))
    if other_pts:
        handles.append(Line2D([], [], color="none", marker="o", mfc="#00e5ff", mec="black", ms=5, label="Other KMZ point"))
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
    fig.savefig(buf, format="jpg", dpi=300, pil_kwargs={"quality": 92, "subsampling": 0})
    plt.close(fig)
    status = f"Imagery tiles loaded: {ok}/{total} (zoom {z:g}, {geo.ft_per_px((bbox[1] + bbox[3]) / 2, z):.2f} ft/px)."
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
    return by_cat, by_cover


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
    jrows = [[P("<b>Client / operator</b>"), P(job.get("client", "")), P("<b>Pipeline(s)</b>"), P("<br/>".join(pipes))],
             [P("<b>Crew lead</b>"), P(job.get("crew_lead", "")), P("<b>Prepared by</b>"), P(job.get("prepared_by", ""))]]
    story.append(tbl(jrows, [1.25 * inch, 2.5 * inch, 1.25 * inch, 5.0 * inch], header=False, zebra=True))

    story.append(Paragraph("Dig information", H2))
    drows = [["Dig", "Alignment\nsheet", "Station", "Landowner", "Contact / phone", "Tract",
              "Legal description", "County", "State", "Entry", "Exit"]]
    for d in digs:
        drows.append([P(d["dig"]), P(d.get("alignment_sheet", "")), P(d.get("station", "")), P(d.get("landowner", "")),
                      P(" / ".join(x for x in (d.get("contact", ""), d.get("phone", "")) if x)), P(d.get("tract", "")),
                      P(d.get("legal", "")), P(d.get("county", "")), P(d.get("state", "")),
                      P(d.get("entry", "")), P(d.get("exit", ""))])
    story.append(tbl(drows, [w * inch for w in [0.95, 0.75, 0.65, 1.65, 1.1, 0.55, 1.3, 0.75, 0.75, 0.75, 0.75]]))

    by_cat, by_cover = summarize(features, measures)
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
    notes.append("Areas rounded to the nearest 10 sq ft. Acres = sq ft ÷ 43,560. Areas are measured from field "
                 "GNSS or digitized on imagery as noted per area; this is not a boundary survey.")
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
        story.append(Paragraph(f"Exhibit {chr(65 + i) if i < 26 else i + 1} — {dg}"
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
    data = [["ID", "Dig", "Category", "Land cover", "Area\n(sq ft)", "Method", "Sev.", "Notes"]]
    order = sorted(features.items(), key=lambda kv: (kv[1]["props"].get("dig", ""),
                                                      "DSAX".find(geo.cat_code(kv[1]["props"].get("category"))),
                                                      kv[1]["props"].get("aid", "")))
    for uid, f in order:
        p, m = f["props"], measures[uid]
        data.append([p.get("aid", ""), P(p.get("dig", "")), P(geo.CATEGORIES[geo.cat_code(p.get("category"))]["label"]),
                     P(p.get("land_cover", "")), _fmt(m["reported_sqft"]), P(p.get("method", "")), str(p.get("severity", "") or ""),
                     P(p.get("notes", ""))])
    story.append(tbl(data, [w * inch for w in [0.5, 1.05, 1.45, 1.3, 0.75, 1.2, 0.4, 3.35]]))
    story.append(Spacer(1, 3))
    story.append(Paragraph("Severity: 1 = surface only (vegetation crushed or matted, no ruts) · 2 = rutted or vegetation "
                           "removed, topsoil in place · 3 = excavated, topsoil stripped or mixed. Area = area inside the "
                           "boundary walked with GNSS (access roads: rover held out the window up one side and down the "
                           "other).", S))

    # ---------- improvements ----------
    item_rows = [r for r in (items or []) if str(r.get("Item") or "").strip() and str(r.get("Action") or "").strip()]
    if item_rows:
        story.append(Paragraph("Fences, gates, gravel &amp; drainage", H2))
        cols = ["Dig", "Item", "Action", "Qty", "Unit", "Location / GPS", "Description", "Photo nos."]
        def q(v):
            try:
                return _fmt(float(v)) if str(v).strip() != "" else ""
            except ValueError:
                return str(v)
        data = [cols] + [[P(q(r.get(c, "")) if c == "Qty" else r.get(c, "")) for c in cols] for r in item_rows]
        story.append(tbl(data, [w * inch for w in [1.0, 1.55, 0.85, 0.5, 0.5, 1.4, 3.0, 1.2]]))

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

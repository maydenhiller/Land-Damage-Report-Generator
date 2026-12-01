"""Land Damage Report — Streamlit app.

Upload the dig sheets, alignment sheets, client KMZ and TerraFlex export; dig info fills itself in.
Draw/edit damage areas on satellite imagery, attach photos, and export the PDF report + KMZ.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import date, datetime

import folium
import pandas as pd
import streamlit as st
from branca.element import MacroElement
from folium.plugins import Draw
from jinja2 import Template
from streamlit_folium import st_folium

import geo
import report
import sources

st.set_page_config(page_title="Land Damage Report", page_icon="🗺️", layout="wide")

DIG_FIELDS = ["pipeline", "alignment_sheet", "station", "landowner", "contact", "phone", "tract", "legal",
              "county", "state", "entry", "exit", "lat", "lon"]
AUTO_FIELDS = ["pipeline", "alignment_sheet", "station", "landowner", "legal", "county", "state", "lat", "lon"]
ITEM_COLS = ["Dig", "Item", "Action", "Qty", "Unit", "Location / GPS", "Description", "Photo nos."]
ITEM_TYPES = ["Fence", "Gate / H-brace", "Cattle guard", "Gravel / rock", "Culvert",
              "Water bar / drainage device", "Other"]
ITEM_ACTIONS = ["Damaged", "Removed", "Brought in", "Installed"]


PARSE_VER = 3


def init_state():
    ss = st.session_state
    ss.setdefault("job", {"client": "ONEOK", "crew_lead": "", "prepared_by": "Gibson Integrity"})
    ss.setdefault("digs", {})          # dig no -> record (user edits live here)
    ss.setdefault("dig_auto", {})      # dig no -> last auto-filled values (so edits aren't overwritten)
    ss.setdefault("parsed", {})        # file_id -> parsed content
    ss.setdefault("imported", set())   # TerraFlex file_ids already imported as areas
    ss.setdefault("features", {})      # uid -> {geometry, props}
    ss.setdefault("photos", [])
    ss.setdefault("photo_bytes", {})
    ss.setdefault("items_df", pd.DataFrame(columns=ITEM_COLS))
    ss.setdefault("map_ver", 0)
    ss.setdefault("dig_ver", 0)
    ss.setdefault("last_draw_sig", None)
    ss.setdefault("exhibits", {})
    # when the parsers change (new code deployed), re-read the uploads instead of using old results
    if ss.get("parse_ver") != PARSE_VER:
        ss["parse_ver"] = PARSE_VER
        ss["parsed"] = {}
        ss["_input_sig"] = None


init_state()
S = st.session_state


def bump_map():
    S.map_ver += 1
    S.last_draw_sig = None


def _date(v):
    """Data editor date cells can come back as date, Timestamp or ISO string."""
    if v is None or v == "":
        return None
    try:
        t = pd.to_datetime(v, errors="coerce")
    except Exception:
        return None
    return None if pd.isna(t) else t.date()


def _txt(v) -> str:
    if v is None or (isinstance(v, float) and v != v):
        return ""
    return str(v).strip()


def _num(v) -> float:
    try:
        f = float(v)
        return 0.0 if f != f else f
    except (TypeError, ValueError):
        return 0.0


def find_mapbox_token() -> str:
    """Mapbox token from Streamlit secrets, whatever the key is called (or nested under a section)."""
    try:
        sec = st.secrets.to_dict()
    except Exception:
        return ""

    def walk(d):
        for k, v in d.items():
            if isinstance(v, dict):
                t = walk(v)
                if t:
                    return t
            elif isinstance(v, str) and ("mapbox" in str(k).lower() or v.startswith(("pk.", "sk."))):
                return v.strip()
        return ""
    return walk(sec)


# --------------------------------------------------------------------------------------
# Inputs -> dig records
# --------------------------------------------------------------------------------------
def parse_once(files, kind):
    for f in files or []:
        if f.file_id in S.parsed:
            continue
        try:
            data = f.getvalue()
            if kind == "dig":
                S.parsed[f.file_id] = ("dig", sources.read_dig_sheet(data, f.name))
            elif kind == "align":
                S.parsed[f.file_id] = ("align", sources.read_alignment_sheet(data, f.name))
            else:
                S.parsed[f.file_id] = (kind, geo.read_kml_bytes(data, f.name))
        except Exception as e:
            S.parsed[f.file_id] = ("error", f"{f.name}: {e}")


def active(files, kind):
    return [S.parsed[f.file_id][1] for f in files or [] if S.parsed.get(f.file_id, ("",))[0] == kind]


def client_refs():
    return [r for refs in active(S.get("kmz_up"), "kmz") for r in refs]


def dig_list():
    names = {d["dig"] for d in active(S.get("dig_up"), "dig") if d["dig"] in S.digs}
    key = lambda n: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", n)]  # noqa: E731
    return sorted(names, key=key)


def refresh_digs():
    """Auto-fill each dig from the uploads. A field the user changed keeps the user's value."""
    refs = client_refs()
    points = {r["name"].strip().upper(): r["coords"] for r in refs if r["type"] == "Point" and r["name"]}
    pipe_map = {k.upper(): v for k, v in geo.kmz_dig_pipelines(refs).items()}
    sheets = active(S.get("align_up"), "align")
    changed = False
    for d in active(S.get("dig_up"), "dig"):
        name = d["dig"]
        if not name:
            continue
        auto = {k: "" for k in AUTO_FIELDS}
        auto["station"] = sources.ft_to_station(d["station_ft"])
        pt = points.get(name.upper())
        if pt:
            auto["lon"], auto["lat"] = pt[0], pt[1]
        elif d.get("lat") is not None:
            auto["lat"], auto["lon"] = d["lat"], d["lon"]
        pipe_no = pipe_map.get(name.upper(), "")
        _, found = sources.lookup_alignment(sheets, pipe_no, d["station_ft"])
        auto["pipeline"] = found.get("pipeline") or pipe_no
        for k in ("alignment_sheet", "landowner", "legal"):
            auto[k] = found.get(k, "")
        if auto["lat"] != "":
            auto["county"], auto["state"] = sources.county_state(auto["lat"], auto["lon"])
        if not auto["county"] and found.get("sheet_county"):
            auto["county"], auto["state"] = found["sheet_county"], found.get("sheet_state", "")
        rec = S.digs.setdefault(name, {"dig": name, **{k: "" for k in DIG_FIELDS}, "entry": None, "exit": None})
        prev = S.dig_auto.get(name, {})
        for k, v in auto.items():
            if rec.get(k) in ("", None) or rec.get(k) == prev.get(k):
                if rec.get(k) != v:
                    rec[k] = v
                    changed = True
        S.dig_auto[name] = auto
    if changed:
        S.dig_ver += 1


def dig_point(name):
    d = S.digs.get(name, {})
    return (d["lon"], d["lat"]) if d.get("lat") not in ("", None) else None


def nearest_dig(lon, lat, max_ft=1500.0) -> str:
    best, best_d = "", max_ft
    for name in dig_list():
        p = dig_point(name)
        if p:
            dist = geo.GEOD.line_length([lon, p[0]], [lat, p[1]]) / geo.US_FT
            if dist < best_d:
                best, best_d = name, dist
    return best


def map_refs():
    """Client KMZ geometry plus dig points known only from the dig sheets."""
    refs = list(client_refs())
    names = {r["name"].strip().upper() for r in refs if r["type"] == "Point"}
    for name in dig_list():
        p = dig_point(name)
        if p and name.upper() not in names:
            refs.append({"name": name, "type": "Point", "coords": [p[0], p[1]], "folder": "Digs", "path": []})
    return refs


def next_id(code: str) -> str:
    used = {f["props"].get("aid") for f in S.features.values()}
    n = 1
    while f"{code}{n}" in used:
        n += 1
    return f"{code}{n}"


def new_feature(geometry: dict, code: str, **props) -> str:
    uid = uuid.uuid4().hex[:10]
    base = {"uid": uid, "aid": next_id(code), "category": geo.cat_option(code), "dig": "", "land_cover": "",
            "field_sqft": 0.0, "method": "Digitized on imagery", "severity": 2, "notes": ""}
    base.update(props)
    if not base.get("dig"):
        cx, cy = geo.feature_centroid({"geometry": geometry})
        base["dig"] = nearest_dig(cx, cy)
    S.features[uid] = {"geometry": geometry, "props": base}
    return uid


def import_terraflex(refs):
    digs_upper = {d.upper(): d for d in dig_list()}
    n = 0
    for r in refs:
        if r["type"] != "Polygon":
            continue
        coords = [r["coords"]]
        props = geo.attrs_to_props(r.get("attrs"))
        code = props.pop("category", "D")
        aid = props.pop("aid", None)
        dg = str(props.pop("dig", "") or "").strip()
        props["dig"] = digs_upper.get(dg.upper()) or next(
            (v for k, v in digs_upper.items() if dg and k.endswith(dg.upper())), dg)
        props.setdefault("notes", "")
        uid = new_feature({"type": r["type"], "coordinates": coords}, code, method="GNSS (field walked)", **props)
        if aid and aid not in {f["props"]["aid"] for u, f in S.features.items() if u != uid}:
            S.features[uid]["props"]["aid"] = aid
        n += 1
    return n


def measures():
    return {uid: geo.measure_feature(f) for uid, f in S.features.items()}


# --------------------------------------------------------------------------------------
# Sidebar
# --------------------------------------------------------------------------------------
token = find_mapbox_token()
with st.sidebar:
    st.header("Imagery")
    prov_names = list(geo.PROVIDERS)
    default_prov = prov_names.index("Esri Clarity (sharpest)")
    provider = st.selectbox("Base imagery", prov_names, index=default_prov,
                            help="Esri Clarity is the sharpest here (checked at the Beaver County digs). Mapbox uses the "
                                 "token from the app's Streamlit secrets.")
    if provider.startswith("Mapbox") and not token:
        st.warning("No Mapbox token found in Streamlit secrets.")
    elif provider.startswith("Mapbox"):
        st.caption("Mapbox token loaded from secrets.")
    st.divider()
    st.header("Report logos")
    st.caption("Gibson Integrity logo is always on the PDF. ONEOK's logo is added automatically when the "
               "client is ONEOK; upload a logo here for any other client.")
    logo_up = st.file_uploader("Client logo (PNG/JPG)", type=["png", "jpg", "jpeg"], key="logo_up")
    S["client_logo"] = logo_up.getvalue() if logo_up else None
    st.caption("Work is kept while this page stays open; refreshing clears it.")

st.title("Land Damage Report")
TAB_LABELS = ["1 · Files & digs", "2 · Map & areas", "3 · Fences, gravel & drainage", "4 · Photos", "5 · Report"]
if S.pop("scroll_top", False):
    st.html("<script>(function(){const d=window.parent?window.parent.document:document;"
            "[d.querySelector('[data-testid=\"stMain\"]'),d.querySelector('section.main'),d.documentElement,d.body]"
            ".forEach(e=>{if(e){e.scrollTop=0;}});window.parent&&window.parent.scrollTo(0,0);window.scrollTo(0,0);})()</script>",
            unsafe_allow_javascript=True)
tab_files, tab_map, tab_items, tab_photos, tab_report = st.tabs(TAB_LABELS, key="tab", on_change="rerun")


def _go_next(i):
    S["tab"] = TAB_LABELS[i + 1]
    S["scroll_top"] = True


def next_button(i):
    st.divider()
    _, c = st.columns([4, 1])
    c.button(f"Next: {TAB_LABELS[i + 1]} →", key=f"next_{i}", type="primary", width="stretch",
             on_click=_go_next, args=(i,))

# --------------------------------------------------------------------------------------
# 1. Files & digs
# --------------------------------------------------------------------------------------
with tab_files:
    u1, u2 = st.columns(2)
    dig_up = u1.file_uploader("Dig sheets (.xlsx or .pdf)", type=["xlsx", "xlsm", "pdf"],
                              accept_multiple_files=True, key="dig_up",
                              help="One per dig, Excel or PDF. Dig number comes from the sheet title (A1).")
    align_up = u2.file_uploader("Alignment sheets (.pdf)", type=["pdf"], accept_multiple_files=True, key="align_up",
                                help="Landowner and legal description are read from the sheet covering each dig.")
    u3, u4 = st.columns(2)
    kmz_up = u3.file_uploader("Client KMZ / KML", type=["kmz", "kml"], accept_multiple_files=True, key="kmz_up",
                              help="Pipeline and dig points. Dig coordinates set county and state.")
    tf_up = u4.file_uploader("TerraFlex export (KML / KMZ / Trimble .zip)", type=["kml", "kmz", "zip"],
                             accept_multiple_files=True, key="tf_up",
                             help="Damage Area boundaries walked with the DA2. Imported as damage areas.")
    parse_once(dig_up, "dig")
    parse_once(align_up, "align")
    parse_once(kmz_up, "kmz")
    parse_once(tf_up, "tf")
    for f in (dig_up or []) + (align_up or []) + (kmz_up or []) + (tf_up or []):
        kind, val = S.parsed.get(f.file_id, ("", None))
        if kind == "error":
            st.error(val)
        elif kind == "align" and val.get("warnings"):
            st.warning(f'{f.name}: {" ".join(val["warnings"])}')

    sig = (tuple(f.file_id for f in dig_up or []), tuple(f.file_id for f in align_up or []),
           tuple(f.file_id for f in kmz_up or []))
    if S.get("_input_sig") != sig:
        S["_input_sig"] = sig
        refresh_digs()
        bump_map()
    new_tf = [f for f in tf_up or [] if f.file_id not in S.imported and S.parsed.get(f.file_id, ("",))[0] == "tf"]
    if new_tf:
        n = sum(import_terraflex(S.parsed[f.file_id][1]) for f in new_tf)
        S.imported.update(f.file_id for f in new_tf)
        bump_map()
        st.success(f"Imported {n} damage area(s) from TerraFlex.")

    st.subheader("Job")
    j1, j2, j3 = st.columns(3)
    S.job["client"] = j1.text_input("Client / operator", S.job.get("client", ""))
    S.job["crew_lead"] = j2.text_input("Crew lead", S.job.get("crew_lead", ""))
    S.job["prepared_by"] = j3.text_input("Prepared by", S.job.get("prepared_by", ""))

    st.subheader("Digs")
    names = dig_list()
    if not names:
        st.info("Upload the dig sheets to list the digs.")
    else:
        st.caption("Filled from the uploads; anything not found stays blank. Edit any cell. Station: dig sheet · "
                   "Landowner/legal/alignment sheet: alignment sheets (the ownership and section bounds on the sheet "
                   "that contain the dig station) · County/state: dig coordinates.")
        rows = []
        for n in names:
            d = S.digs[n]
            rows.append({"Dig": n, "Entry date": pd.to_datetime(d["entry"]), "Exit date": pd.to_datetime(d["exit"]), "Pipeline": d["pipeline"], "Alignment sheet": d["alignment_sheet"],
                         "Station": d["station"], "Landowner": d["landowner"], "Contact": d["contact"],
                         "Phone": d["phone"], "Tract": d["tract"], "Legal description": d["legal"],
                         "County": d["county"], "State": d["state"]})
        ddf = pd.DataFrame(rows)
        for c in ("Entry date", "Exit date"):
            ddf[c] = pd.to_datetime(ddf[c], errors="coerce")
        ed = st.data_editor(
            ddf, key=f"digs_{S.dig_ver}_{'|'.join(names)}", hide_index=True, width="stretch", num_rows="fixed",
            disabled=["Dig"],
            column_config={"Entry date": st.column_config.DateColumn(format="MM/DD/YYYY"),
                           "Exit date": st.column_config.DateColumn(format="MM/DD/YYYY"),
                           "Landowner": st.column_config.TextColumn(width="large"),
                           "Legal description": st.column_config.TextColumn(width="medium")})
        colmap = {"Pipeline": "pipeline", "Alignment sheet": "alignment_sheet", "Station": "station",
                  "Landowner": "landowner", "Contact": "contact", "Phone": "phone", "Tract": "tract",
                  "Legal description": "legal", "County": "county", "State": "state"}
        for _, r in ed.iterrows():
            rec = S.digs[r["Dig"]]
            for col, k in colmap.items():
                rec[k] = _txt(r[col])
            for col, k in (("Entry date", "entry"), ("Exit date", "exit")):
                rec[k] = _date(r[col])
        no_pt = [n for n in names if not dig_point(n)]
        if no_pt:
            st.caption(f"No coordinates found for {', '.join(no_pt)} (not in the KMZ and none in the dig sheet).")

# --------------------------------------------------------------------------------------
# 2. Map & areas
# --------------------------------------------------------------------------------------
class FeatureTag(MacroElement):
    """Attach a GeoJSON 'feature' (with our uid) to a Leaflet layer so edits round-trip."""
    _template = Template("""
        {% macro script(this, kwargs) %}
        {{ this._parent.get_name() }}.feature = {"type": "Feature", "properties": {{ this.props|tojson }}};
        {% endmacro %}""")

    def __init__(self, props):
        super().__init__()
        self._name = "FeatureTag"
        self.props = props


def build_map(meas, refs):
    focus = S.get("focus", "All")
    pts = []
    if focus in S.digs and dig_point(focus):
        p = dig_point(focus)
        pts = [list(p)] + [c for f in S.features.values() if f["props"]["dig"] == focus
                           for c in (f["geometry"]["coordinates"][0] if f["geometry"]["type"] == "Polygon"
                                     else f["geometry"]["coordinates"])]
    else:
        sel = [f for f in S.features.values() if f["props"]["aid"] == focus] or list(S.features.values())
        for f in sel:
            g = f["geometry"]
            pts += g["coordinates"][0] if g["type"] == "Polygon" else g["coordinates"]
    if not pts:
        pts = [r["coords"] for r in refs if r["type"] == "Point"] or \
              [c for r in refs if r["type"] != "Point" for c in r["coords"]]
    m = folium.Map(location=[35.5, -97.5], zoom_start=6, tiles=None, max_zoom=21, control_scale=True,
                   zoom_snap=0.25, zoom_delta=0.5, wheel_px_per_zoom_level=240, wheel_debounce_time=80)
    folium.TileLayer(tiles=geo.tile_url(provider, token), attr=geo.PROVIDERS[provider]["attr"],
                     name="Imagery", max_zoom=21, max_native_zoom=geo.PROVIDERS[provider]["max_z"]).add_to(m)
    if pts:
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        pad = 0.0008 if len(pts) == 1 else 0
        m.fit_bounds([[min(ys) - pad, min(xs) - pad], [max(ys) + pad, max(xs) + pad]], padding=(30, 30),
                     max_zoom=19)

    ref_fg = folium.FeatureGroup(name="Client KMZ", control=False)
    for r in refs:
        if r["type"] == "LineString":
            folium.PolyLine([[c[1], c[0]] for c in r["coords"]], color=r.get("color") or "white", weight=3,
                            tooltip=r["name"] or "Pipeline").add_to(ref_fg)
        elif r["type"] == "Polygon":
            folium.Polygon([[c[1], c[0]] for c in r["coords"]], color="#00e5ff", weight=1, fill=False,
                           tooltip=r["name"]).add_to(ref_fg)
        else:
            folium.CircleMarker([r["coords"][1], r["coords"][0]], radius=6, color="black", weight=1,
                                fill=True, fill_color="#00e5ff", fill_opacity=1, tooltip=r["name"]).add_to(ref_fg)
    for ph in S.photos:
        if ph.get("lat") is not None:
            folium.CircleMarker([ph["lat"], ph["lon"]], radius=4, color="black", weight=1, fill=True,
                                fill_color="white", fill_opacity=1,
                                tooltip=f'Photo {ph.get("no")} · {ph.get("area") or ""}').add_to(ref_fg)
    edit_fg = folium.FeatureGroup(name="Damage areas", control=False)
    for uid, f in S.features.items():
        p = f["props"]
        col = geo.CATEGORIES[geo.cat_code(p["category"])]["color"]
        tip = f'{p["aid"]} ({p["dig"] or "no dig"}) – {meas[uid]["reported_sqft"]:,.0f} sq ft'
        g = f["geometry"]
        lyr = folium.Polygon([[c[1], c[0]] for c in g["coordinates"][0]], color=col, weight=3,
                             fill=True, fill_color=col, fill_opacity=0.35, tooltip=tip)
        lyr.add_child(FeatureTag({"uid": uid}))
        lyr.add_to(edit_fg)
    ref_fg.add_to(m)
    edit_fg.add_to(m)
    Draw(feature_group=edit_fg, show_geometry_on_click=False,
         draw_options={"polyline": False,
                       "polygon": {"allowIntersection": False, "showArea": True},
                       "rectangle": {"showArea": False}, "circle": False, "marker": False, "circlemarker": False},
         edit_options={"edit": True, "remove": True}).add_to(m)
    return m


def _flat(coords):
    out = []

    def walk(c):
        if c and isinstance(c[0], (int, float)):
            out.append((float(c[0]), float(c[1])))
        else:
            for x in c:
                walk(x)
    walk(coords)
    return out


def same_geom(a: dict, b: dict, tol: float = 1e-8) -> bool:
    if a["type"] != b["type"]:
        return False
    fa, fb = _flat(a["coordinates"]), _flat(b["coordinates"])
    return len(fa) == len(fb) and all(abs(p[0] - q[0]) <= tol and abs(p[1] - q[1]) <= tol for p, q in zip(fa, fb))


def apply_drawings(drawings, new_code) -> bool:
    """Sync map features (after draw/edit/delete) back into state. Returns True if anything changed."""
    changed = False
    seen = set()
    for feat in drawings:
        g = feat.get("geometry") or {}
        if g.get("type") != "Polygon":
            continue
        geom = {"type": g["type"], "coordinates": g["coordinates"]}
        uid = (feat.get("properties") or {}).get("uid")
        if uid and uid in S.features:
            if not same_geom(S.features[uid]["geometry"], geom):
                S.features[uid]["geometry"] = geom
                changed = True
            seen.add(uid)
        else:
            dup = next((u for u, f in S.features.items() if u not in seen and same_geom(f["geometry"], geom, 1e-7)),
                       None)
            if dup:
                seen.add(dup)
            else:
                seen.add(new_feature(geom, new_code))
                changed = True
    for uid in list(S.features):
        if uid not in seen:
            del S.features[uid]
            changed = True
    return changed


with tab_files:
    next_button(0)


with tab_map:
    refs = map_refs()
    c1, c2 = st.columns([2, 3])
    with c1:
        ids = sorted(f["props"]["aid"] for f in S.features.values())
        S["focus"] = st.selectbox("Zoom to", ["All"] + dig_list() + ids, key="focus_sel",
                                  help="Pick a dig or an area. Zoom in on an area to edit its vertices.")
        new_cat = st.radio("Category for the next shape you draw", geo.CAT_OPTIONS, horizontal=True, key="new_cat")
    with c2:
        st.markdown(
            "**Draw:** polygon ⬠ or rectangle ▭. Access roads come in as walked areas from TerraFlex (rover out "
            "the window up one side, back down the other). New shapes go to the nearest dig.  \n"
            "**Edit:** ✏️ tool → drag vertices → **Save**.  **Delete:** 🗑 tool → click shape → **Save**.")

    meas = measures()
    fmap = build_map(meas, refs)
    out = st_folium(fmap, key=f"map_{S.map_ver}_{S.get('focus', 'All')}", height=620, width="stretch",
                    returned_objects=["all_drawings"])
    if out:
        dr = out.get("all_drawings")
        if dr is not None:
            sig = hashlib.md5(json.dumps(dr, sort_keys=True).encode()).hexdigest()
            if sig != S.last_draw_sig:
                S.last_draw_sig = sig
                if apply_drawings(dr, geo.cat_code(new_cat)):
                    st.rerun()

    st.subheader("Damage areas")
    if not S.features:
        st.info("No areas yet. Upload the TerraFlex export on the Files tab, or draw on the map.")
    else:
        meas = measures()
        rows = []
        for uid, f in S.features.items():
            p, m = f["props"], meas[uid]
            rows.append({
                "uid": uid, "ID": p["aid"], "Dig": p["dig"] or None, "Category": p["category"],
                "Land cover": p["land_cover"] or None,
                "Area (sq ft)": round(m["reported_sqft"]),
                "Method": p["method"], "Severity": int(p["severity"] or 2), "Notes": p["notes"],
            })
        df = pd.DataFrame(rows).set_index("uid")
        edited = st.data_editor(
            df, key=f"areas_{S.map_ver}_{len(df)}_{S.dig_ver}", width="stretch", hide_index=True,
            num_rows="fixed",
            disabled=["Area (sq ft)"],
            column_config={
                "Dig": st.column_config.SelectboxColumn(options=dig_list()),
                "Category": st.column_config.SelectboxColumn(options=geo.CAT_OPTIONS, required=True, width="medium"),
                "Land cover": st.column_config.SelectboxColumn(options=geo.LAND_COVER),
                "Method": st.column_config.SelectboxColumn(
                    options=["GNSS (field walked)", "Digitized on imagery"]),
                "Severity": st.column_config.SelectboxColumn(options=[1, 2, 3], help=(
                    "1 surface only, no ruts · 2 rutted or vegetation removed, topsoil in place · "
                    "3 excavated, topsoil stripped or mixed")),
            })
        changed = False
        for uid, r in edited.iterrows():
            p = S.features[uid]["props"]
            upd = {"aid": _txt(r["ID"]) or p["aid"], "dig": _txt(r["Dig"]),
                   "category": _txt(r["Category"]) or p["category"],
                   "land_cover": _txt(r["Land cover"]),
                   "method": _txt(r["Method"]), "severity": int(_num(r["Severity"]) or 2), "notes": _txt(r["Notes"])}
            if any(p.get(k) != v for k, v in upd.items()):
                p.update(upd)
                changed = True
        if changed:
            st.rerun()

        meas = measures()
        by_cat, by_cover = report.summarize(S.features, meas)
        total = sum(d["sqft"] for d in by_cat.values())
        mc = st.columns(len(by_cat) + 1)
        for i, c in enumerate([c for c in "DSAX" if c in by_cat]):
            mc[i].metric(geo.CATEGORIES[c]["label"], f'{by_cat[c]["sqft"]:,.0f} sq ft')
        mc[-1].metric("Total disturbed", f"{total:,.0f} sq ft", f"{total / geo.SQFT_PER_ACRE:.3f} ac",
                      delta_color="off")

with tab_map:
    next_button(1)


# --------------------------------------------------------------------------------------
# 3. Items
# --------------------------------------------------------------------------------------
with tab_items:
    st.caption("Only list what we damaged or removed (fence, gates, cattle guards) or what we brought in or "
               "installed (gravel, culverts, water bars / drainage). Rows without an Action are left off the report.")
    items_out = st.data_editor(
        S.items_df, key="items_editor", num_rows="dynamic", width="stretch", hide_index=True,
        column_config={"Dig": st.column_config.SelectboxColumn(options=dig_list()),
                       "Item": st.column_config.SelectboxColumn(options=ITEM_TYPES, width="medium"),
                       "Action": st.column_config.SelectboxColumn(options=ITEM_ACTIONS),
                       "Unit": st.column_config.SelectboxColumn(options=["each", "LF", "sq ft", "tons", "CY"]),
                       "Qty": st.column_config.NumberColumn(min_value=0)})
    S["items_current"] = items_out

with tab_items:
    next_button(2)


# --------------------------------------------------------------------------------------
# 4. Photos
# --------------------------------------------------------------------------------------
with tab_photos:
    st.caption("Staking report photos count as the baseline (Stage = Pre). GPS is read from each photo; "
               "photos are tied to the area they fall in or the nearest one within 150 ft.")
    ups = st.file_uploader("Add photos (Solocator originals, JPG or HEIC)",
                           type=["jpg", "jpeg", "png", "heic", "heif"], accept_multiple_files=True, key="photo_up")
    stage_new = st.selectbox("Stage for photos being added", ["Pre (staking / baseline)", "Post (damage)",
                                                              "Restored"], index=1)
    if ups:
        known = {p["name"] for p in S.photos}
        added = 0
        for f in ups:
            if f.name in known:
                continue
            raw = f.getvalue()
            meta = geo.read_photo(raw)
            S.photo_bytes[f.name] = geo.photo_jpeg(raw)
            area = geo.nearest_area(meta["lon"], meta["lat"], S.features) if meta["lat"] is not None else ""
            S.photos.append({"name": f.name, "no": len(S.photos) + 1, "stage": stage_new.split(" ")[0],
                             "area": area, "caption": "", "include": True, **meta})
            added += 1
        if added:
            bump_map()
            st.success(f"Added {added} photo(s).")
    if S.photos:
        if st.button("Re-match photos to nearest area"):
            for p in S.photos:
                if p.get("lat") is not None:
                    p["area"] = geo.nearest_area(p["lon"], p["lat"], S.features)
        pdf = pd.DataFrame(S.photos)
        pdf["GPS"] = pdf.apply(lambda r: "✓" if pd.notna(r.get("lat")) else "none", axis=1)
        view_cols = ["no", "name", "stage", "area", "caption", "include", "dt", "GPS"]
        ed = st.data_editor(pdf[view_cols], key=f"photos_{len(S.photos)}_{S.map_ver}", hide_index=True,
                            width="stretch", disabled=["name", "dt", "GPS"],
                            column_config={"no": st.column_config.NumberColumn("Photo no.", step=1),
                                           "stage": st.column_config.SelectboxColumn(
                                               options=["Pre", "Post", "Restored"]),
                                           "area": st.column_config.SelectboxColumn(
                                               "Area ID", options=[""] + sorted(f["props"]["aid"] for f in
                                                                                S.features.values()))})
        for i, r in ed.iterrows():
            S.photos[i].update({"no": int(r["no"]) if pd.notna(r["no"]) else i + 1,
                                "stage": _txt(r["stage"]) or "Post", "area": _txt(r["area"]),
                                "caption": _txt(r["caption"]), "include": bool(r["include"])})
        thumbs = st.columns(6)
        for i, p in enumerate(S.photos[:24]):
            thumbs[i % 6].image(S.photo_bytes[p["name"]], caption=f'{p["no"]} · {p["area"] or "—"}',
                                width="stretch")

# --------------------------------------------------------------------------------------
# 5. Report
# --------------------------------------------------------------------------------------
def report_basename():
    """Land Damage Report - <line name(s)> Digs"""
    lines = []
    for n in dig_list():
        nm = re.sub(r"^\(\s*\d+\s*\)\s*", "", (S.digs[n].get("pipeline") or "").strip())
        if nm and nm not in lines:
            lines.append(nm)
    name = " & ".join(lines) or (S.job.get("client") or "").strip()
    name = re.sub(r'[\\/:*?"<>|]+', "-", name).strip(" .-")
    if not re.search(r"\bdigs?$", name, re.I):
        name = f"{name} Digs".strip()
    return f"Land Damage Report - {name}"


def auto_download(files):
    """Push each file to the browser as a download (Chrome may ask once to allow multiple downloads)."""
    import base64
    payload = json.dumps([{"n": n, "m": m, "b": base64.b64encode(d).decode()} for n, d, m in files])
    st.html(f"""<script>(function(){{
      const files = {payload};
      files.forEach((f, i) => setTimeout(() => {{
        const bin = atob(f.b), u = new Uint8Array(bin.length);
        for (let k = 0; k < bin.length; k++) u[k] = bin.charCodeAt(k);
        const url = URL.createObjectURL(new Blob([u], {{type: f.m}}));
        const a = document.createElement("a"); a.href = url; a.download = f.n;
        document.body.appendChild(a); a.click(); a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 60000);
      }}, i * 700));
    }})();</script>""", unsafe_allow_javascript=True)


def digs_for_report():
    out = []
    for n in dig_list():
        d = dict(S.digs[n])
        for k in ("entry", "exit"):
            d[k] = d[k].strftime("%m/%d/%Y") if isinstance(d.get(k), date) else ""
        out.append({k: (v if v is not None else "") for k, v in d.items()})
    return out


with tab_photos:
    next_button(3)


with tab_report:
    meas = measures()
    names = dig_list()
    problems = []
    if not names:
        problems.append("No dig sheets uploaded.")
    if not S.features:
        problems.append("No damage areas.")
    for n in names:
        d = S.digs[n]
        if not d.get("entry") or not d.get("exit"):
            problems.append(f"{n}: entry/exit date not set (Files & digs tab).")
        if not d.get("landowner"):
            problems.append(f"{n}: landowner blank.")
    for f in S.features.values():
        p = f["props"]
        if not p.get("dig"):
            problems.append(f'{p["aid"]}: not assigned to a dig.')
        if not p.get("land_cover"):
            problems.append(f'{p["aid"]}: land cover not set.')
    ids = [f["props"]["aid"] for f in S.features.values()]
    for d in {i for i in ids if ids.count(i) > 1}:
        problems.append(f"Duplicate area ID {d}.")
    if problems:
        with st.expander(f"QC — {len(problems)} item(s)", expanded=True):
            for p_ in problems:
                st.write("• " + p_)
    else:
        st.success("QC: no issues found.")

    c1, c2 = st.columns(2)
    ex_provider = c1.selectbox("Exhibit imagery", list(geo.PROVIDERS), index=list(geo.PROVIDERS).index(provider))
    show_ph = c2.checkbox("Show photo points on exhibits", True)

    base = report_basename()
    if st.button("📄 Generate report", type="primary", width="stretch", disabled=not (names or S.features)):
        groups = {n: [u for u, f in S.features.items() if f["props"]["dig"] == n] for n in names}
        loose = [u for u, f in S.features.items() if f["props"]["dig"] not in names]
        if loose:
            groups["Unassigned areas"] = loose
        S.exhibits, S["pdf"] = {}, None
        prog = st.progress(0.0, text="Pulling imagery…")
        msgs = []
        for i, (n, uids) in enumerate(groups.items()):
            prog.progress(i / (len(groups) + 1), text=f"Exhibit {i + 1} of {len(groups)}: {n}")
            if not uids and not dig_point(n):
                continue
            try:
                png, msg = report.render_exhibit(
                    {u: S.features[u] for u in uids}, meas, map_refs(), S.photos, S.job, ex_provider, token,
                    show_photos=show_ph, focus_points=[list(dig_point(n))] if dig_point(n) else None,
                    dig_names=names)
                S.exhibits[n] = png
                if "Missing tiles" in msg:
                    msgs.append(f"{n}: {msg}")
            except Exception as e:
                msgs.append(f"{n}: exhibit failed — {e}")
        prog.progress(len(groups) / (len(groups) + 1), text="Building PDF…")
        try:
            items_df = S.get("items_current", S.items_df)
            S["pdf"] = report.build_pdf(S.job, digs_for_report(), S.features, meas,
                                        [r for r in items_df.fillna("").to_dict("records") if r.get("Item") and r.get("Action")], S.photos, S.exhibits,
                                        S.photo_bytes, client_logo=S.get("client_logo"))
        except Exception as e:
            st.error(f"PDF error: {e}")
        prog.empty()
        S["auto_download"] = bool(S.get("pdf"))
        for m_ in msgs:
            st.warning(m_)

    if S.get("pdf"):
        kmz_bytes = geo.export_kmz(S.features, meas, map_refs(), base)
        rows = []
        for uid, f in S.features.items():
            p, m = f["props"], meas[uid]
            rows.append({"ID": p["aid"], "Dig": p["dig"], "Category": p["category"], "Land cover": p["land_cover"],
                         "Area_sqft": round(m["reported_sqft"]),
                         "Reported_acres": round(m["reported_sqft"] / geo.SQFT_PER_ACRE, 4),
                         "Method": p["method"], "Severity": p["severity"], "Notes": p["notes"]})
        csv_bytes = pd.DataFrame(rows).to_csv(index=False).encode()
        files = [(f"{base}.pdf", S["pdf"], "application/pdf"),
                 (f"{base}.kmz", kmz_bytes, "application/vnd.google-earth.kmz"),
                 (f"{base} - Areas.csv", csv_bytes, "text/csv")]
        if S.pop("auto_download", False):
            auto_download(files)
        st.success("Report ready — the PDF, KMZ and CSV were sent to your Downloads. "
                   "Use the buttons if any were blocked.")
        d1, d2, d3 = st.columns(3)
        for col, (fname, data, mime), lbl in zip((d1, d2, d3), files,
                                                ("⬇️ PDF report", "🌍 KMZ for Google Earth", "📊 Areas (CSV)")):
            col.download_button(lbl, data, fname, mime, width="stretch", type="primary" if mime.endswith("pdf") else "secondary")
        with st.expander("Preview exhibits"):
            for n, png in S.exhibits.items():
                st.markdown(f"**{n}**")
                st.image(png, width="stretch")

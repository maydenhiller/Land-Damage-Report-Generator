"""Land Damage Report — Streamlit app.

Load the client KMZ, draw/edit damage areas and access routes on satellite imagery,
get square footage, attach photos, and export the PDF report + KMZ.
"""
from __future__ import annotations

import hashlib
import io
import json
import uuid
import zipfile

import folium
import pandas as pd
import streamlit as st
from branca.element import MacroElement
from folium.plugins import Draw
from jinja2 import Template
from streamlit_folium import st_folium

import geo
import report

st.set_page_config(page_title="Land Damage Report", page_icon="🗺️", layout="wide")

# --------------------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------------------
JOB_FIELDS = [
    ("report_no", "Report no."), ("client", "Client / operator"),
    ("pipeline", "Pipeline / line no. / size"), ("digs", "Dig no(s). / ILI feature ID"),
    ("landowner", "Landowner (surface owner)"), ("landowner_contact", "Landowner contact & phone"),
    ("landowner_present", "Landowner present at inspection? (Y/N, name)"), ("county_state", "County, State"),
    ("legal", "Legal description (Qtr Sec-Twp-Rge)"), ("tract", "Tract / parcel ID"),
    ("alignment_ref", "Alignment sheet / dig package ref."), ("dates", "Entry / exit dates"),
    ("crew_lead", "Crew lead"), ("prepared_by", "Prepared by"),
]
ITEM_COLS = ["Item", "Location / GPS", "Qty", "Unit", "Description", "Repaired by us", "Photo nos."]
ITEM_TYPES = ["Fence cut / damaged", "Gate / H-brace", "Cattle guard", "Culvert / low-water crossing",
              "Terrace / waterway / drainage", "Drain tile / irrigation line", "Trees removed",
              "Water well / stock tank / pond", "Livestock issue", "Fuel / fluid spill", "Other"]


def init_state():
    ss = st.session_state
    ss.setdefault("job", {k: "" for k, _ in JOB_FIELDS} | {"prepared_by": "Gibson Integrity",
                                                           "restoration_done": "", "restoration_open": ""})
    ss.setdefault("features", {})       # uid -> {geometry, props}
    ss.setdefault("refs", [])           # client KMZ reference geometry
    ss.setdefault("photos", [])         # list of dicts (metadata)
    ss.setdefault("photo_bytes", {})    # name -> resized jpeg bytes
    ss.setdefault("items_df", pd.DataFrame(columns=ITEM_COLS))
    ss.setdefault("items_ver", 0)
    ss.setdefault("map_ver", 0)
    ss.setdefault("last_draw_sig", None)
    ss.setdefault("view", None)          # (center, zoom)
    ss.setdefault("default_width", 12.0)
    ss.setdefault("exhibit", None)


init_state()
S = st.session_state


def bump_map(refit=True):
    S.map_ver += 1
    S.last_draw_sig = None
    if refit:
        S.view = None


def next_id(code: str) -> str:
    used = {f["props"].get("aid") for f in S.features.values()}
    n = 1
    while f"{code}{n}" in used:
        n += 1
    return f"{code}{n}"


def new_feature(geometry: dict, code: str, **props) -> str:
    uid = uuid.uuid4().hex[:10]
    if geometry["type"] == "LineString":
        code = "A"
    base = {"uid": uid, "aid": next_id(code), "category": geo.cat_option(code), "dig": "", "land_cover": "",
            "existing_width_ft": 0.0, "disturbed_width_ft": S.default_width if geometry["type"] == "LineString" else 0.0,
            "field_sqft": 0.0, "method": "Digitized on imagery", "severity": 2, "notes": ""}
    base.update(props)
    S.features[uid] = {"geometry": geometry, "props": base}
    return uid


def measures():
    return {uid: geo.measure_feature(f, S.default_width) for uid, f in S.features.items()}


# --------------------------------------------------------------------------------------
# Project save / load (zip: project.json + photos/)
# --------------------------------------------------------------------------------------
def project_zip() -> bytes:
    data = {"version": 1, "job": S.job, "features": S.features, "refs": S.refs, "photos": S.photos,
            "items": S.get("items_current", S.items_df).fillna("").to_dict("records"), "default_width": S.default_width}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("project.json", json.dumps(data, indent=1))
        for name, b in S.photo_bytes.items():
            z.writestr(f"photos/{name}", b)
    return buf.getvalue()


def load_project(b: bytes):
    with zipfile.ZipFile(io.BytesIO(b)) as z:
        data = json.loads(z.read("project.json"))
        S.photo_bytes = {n[7:]: z.read(n) for n in z.namelist() if n.startswith("photos/") and len(n) > 7}
    S.job = data["job"]
    for k, _ in JOB_FIELDS:
        st.session_state[f"job_{k}"] = S.job.get(k, "")
    S.features = data["features"]
    S.refs = data["refs"]
    S.photos = data["photos"]
    S.items_df = pd.DataFrame(data.get("items") or [], columns=ITEM_COLS)
    S.default_width = float(data.get("default_width", 12.0))
    S.items_ver += 1
    S.view = None
    S.exhibit = None
    bump_map()


# --------------------------------------------------------------------------------------
# Sidebar
# --------------------------------------------------------------------------------------
with st.sidebar:
    st.header("Project")
    up = st.file_uploader("Open saved project (.zip)", type=["zip"], key="proj_up")
    if up is not None and st.session_state.get("_loaded_proj") != up.file_id:
        try:
            load_project(up.getvalue())
            st.session_state["_loaded_proj"] = up.file_id
            st.success("Project loaded.")
        except Exception as e:
            st.error(f"Could not open project: {e}")
    fname = f'DamageReport_{S.job.get("report_no") or "draft"}_{S.job.get("tract") or "tract"}.zip'.replace(" ", "_")
    st.download_button("💾 Save project (.zip)", project_zip(), file_name=fname, mime="application/zip",
                       width="stretch", help="Saves job info, shapes, photos and items. "
                       "Refreshing the page clears unsaved work.")
    st.divider()
    st.header("Imagery")
    provider = st.selectbox("Base imagery", list(geo.PROVIDERS), index=1,
                            help="USGS imagery is public domain (safest for client deliverables). "
                                 "Esri is sharper in most areas. Mapbox needs a token.")
    token = ""
    if provider.startswith("Mapbox"):
        try:
            default_tok = st.secrets.get("MAPBOX_TOKEN", "")
        except Exception:
            default_tok = ""
        token = st.text_input("Mapbox token", value=default_tok, type="password")
    st.divider()
    st.header("Report logos")
    st.caption("Gibson Integrity logo is always on the PDF. ONEOK's logo is added automatically when the "
               "client is ONEOK; upload a logo here for any other client.")
    logo_up = st.file_uploader("Client logo (PNG/JPG)", type=["png", "jpg", "jpeg"], key="logo_up")
    S["client_logo"] = logo_up.getvalue() if logo_up else None
    S.default_width = st.number_input("Default access route width (ft)", 1.0, 100.0, float(S.default_width), 1.0,
                                      help="Applied to new access route lines until you enter a measured width.")

st.title("Land Damage Report")
tab_job, tab_map, tab_items, tab_photos, tab_report = st.tabs(
    ["1 · Job info", "2 · Map & areas", "3 · Fences, gates & items", "4 · Photos", "5 · Report"])

# --------------------------------------------------------------------------------------
# 1. Job info
# --------------------------------------------------------------------------------------
with tab_job:
    st.caption("One report per landowner tract.")
    cols = st.columns(3)
    for i, (k, lab) in enumerate(JOB_FIELDS):
        S.job[k] = cols[i % 3].text_input(lab, S.job.get(k, ""), key=f"job_{k}")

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


def build_map(meas):
    pts = []
    focus = [f for f in S.features.values() if f["props"]["aid"] == S.get("focus")]
    for f in (focus or S.features.values()):
        g = f["geometry"]
        pts += g["coordinates"][0] if g["type"] == "Polygon" else g["coordinates"]
    if not pts:
        pts = [r["coords"] for r in S.refs if r["type"] == "Point"] or \
              [c for r in S.refs if r["type"] != "Point" for c in r["coords"]]
    m = folium.Map(location=[35.5, -97.5], zoom_start=6, tiles=None, max_zoom=21, control_scale=True)
    folium.TileLayer(tiles=geo.tile_url(provider, token), attr=geo.PROVIDERS[provider]["attr"],
                     name="Imagery", max_zoom=21, max_native_zoom=geo.PROVIDERS[provider]["max_z"]).add_to(m)
    if pts:
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        m.fit_bounds([[min(ys), min(xs)], [max(ys), max(xs)]], padding=(30, 30), max_zoom=19)

    ref_fg = folium.FeatureGroup(name="Client KMZ", control=False)
    for r in S.refs:
        if r["type"] == "LineString":
            folium.PolyLine([[c[1], c[0]] for c in r["coords"]], color="white", weight=2, dash_array="8 6",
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
    buf_fg = folium.FeatureGroup(name="Route widths", control=False)
    edit_fg = folium.FeatureGroup(name="Damage areas", control=False)
    for uid, f in S.features.items():
        p = f["props"]
        col = geo.CATEGORIES[geo.cat_code(p["category"])]["color"]
        tip = f'{p["aid"]} – {meas[uid]["reported_sqft"]:,.0f} sq ft'
        g = f["geometry"]
        if g["type"] == "Polygon":
            lyr = folium.Polygon([[c[1], c[0]] for c in g["coordinates"][0]], color=col, weight=3,
                                 fill=True, fill_color=col, fill_opacity=0.35, tooltip=tip)
        else:
            lyr = folium.PolyLine([[c[1], c[0]] for c in g["coordinates"]], color=col, weight=4, tooltip=tip)
            ring = geo.buffer_line(g["coordinates"], meas[uid]["width_used"] or 0)
            if ring:
                folium.Polygon([[c[1], c[0]] for c in ring], color=col, weight=1, fill=True,
                               fill_opacity=0.25, interactive=False).add_to(buf_fg)
        lyr.add_child(FeatureTag({"uid": uid}))
        lyr.add_to(edit_fg)
    ref_fg.add_to(m)
    buf_fg.add_to(m)
    edit_fg.add_to(m)
    Draw(feature_group=edit_fg, show_geometry_on_click=False,
         draw_options={"polyline": {"shapeOptions": {"color": geo.CATEGORIES["A"]["color"], "weight": 4}},
                       "polygon": {"allowIntersection": False, "showArea": True},
                       "rectangle": {"showArea": False}, "circle": False, "marker": False, "circlemarker": False},
         edit_options={"edit": True, "remove": True}).add_to(m)
    return m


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
        if g.get("type") not in ("Polygon", "LineString"):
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


with tab_map:
    c1, c2 = st.columns([2, 3])
    with c1:
        kmz = st.file_uploader("Client KMZ / KML (pipeline, digs) or crew GNSS boundaries",
                               type=["kmz", "kml"], accept_multiple_files=True, key="kmz_up")
        if kmz:
            sig = tuple(f.file_id for f in kmz)
            if S.get("_kmz_sig") != sig:
                parsed = []
                for f in kmz:
                    try:
                        parsed += geo.read_kml_bytes(f.getvalue(), f.name)
                    except Exception as e:
                        st.error(f"{f.name}: {e}")
                S["_kmz_parsed"] = parsed
                S["_kmz_sig"] = sig
            parsed = S.get("_kmz_parsed", [])
            n_pt = sum(r["type"] == "Point" for r in parsed)
            n_ln = sum(r["type"] == "LineString" for r in parsed)
            n_pg = sum(r["type"] == "Polygon" for r in parsed)
            st.caption(f"Found {n_pt} points, {n_ln} lines, {n_pg} polygons.")
            b1, b2 = st.columns(2)
            if b1.button("Show as reference", width="stretch",
                         help="Pipeline centerline and dig points — shown on the map and exhibit, not measured."):
                S.refs = parsed
                bump_map()
                st.rerun()
            imp_cat = st.selectbox("Category for imported shapes (if not in the file's attributes)",
                                   geo.CAT_OPTIONS, key="imp_cat")
            imp_lines = st.checkbox("Also import lines as access-route centerlines", False,
                                    help="Leave off for a client KMZ, or the pipeline centerline comes in as a route.")
            n_imp = n_pg + (n_ln if imp_lines else 0)
            if b2.button(f"Import {n_imp} as damage areas", width="stretch", disabled=n_imp == 0,
                         help="For boundaries the crew walked with the DA2 / TerraFlex and exported as KML."):
                for r in parsed:
                    if r["type"] == "Polygon" or (imp_lines and r["type"] == "LineString"):
                        coords = [r["coords"]] if r["type"] == "Polygon" else r["coords"]
                        props = geo.attrs_to_props(r.get("attrs"))
                        code = props.pop("category", geo.cat_code(imp_cat))
                        aid = props.pop("aid", None)
                        props.setdefault("notes", r["name"])
                        uid = new_feature({"type": r["type"], "coordinates": coords}, code,
                                          method="GNSS (field walked)", **props)
                        used = {f["props"]["aid"] for u, f in S.features.items() if u != uid}
                        if aid and aid not in used:
                            S.features[uid]["props"]["aid"] = aid
                bump_map()
                st.rerun()
    with c2:
        ids = sorted(f["props"]["aid"] for f in S.features.values())
        S["focus"] = st.selectbox("Zoom to", ["All areas"] + ids, key="focus_sel",
                                  help="Zoom in on one area to edit its vertices.")
        new_cat = st.radio("Category for the next shape you draw", geo.CAT_OPTIONS[:2] + geo.CAT_OPTIONS[3:],
                           horizontal=True, key="new_cat",
                           help="Lines are always access routes (A). Draw dig/spoil/other areas with the "
                                "polygon or rectangle tool.")
        st.markdown(
            "**Draw:** polygon ⬠ or rectangle ▭ for dig / spoil / other areas · line ╱ along the center of an "
            "access route (width comes from the table).  \n"
            "**Edit:** the ✏️ tool → drag vertices → **Save**.  **Delete:** 🗑 tool → click shape → **Save**.")

    meas = measures()
    fmap = build_map(meas)
    out = st_folium(fmap, key=f"map_{S.map_ver}", height=620, width="stretch",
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
        st.info("No areas yet. Draw on the map or import the crew's GNSS boundaries above.")
    else:
        meas = measures()
        rows = []
        for uid, f in S.features.items():
            p, m = f["props"], meas[uid]
            is_line = f["geometry"]["type"] == "LineString"
            rows.append({
                "uid": uid, "ID": p["aid"], "Category": p["category"], "Dig no.": p["dig"],
                "Land cover": p["land_cover"] or None,
                "Existing track width (ft)": float(p["existing_width_ft"] or 0) if is_line else None,
                "Disturbed width (ft)": float(p["disturbed_width_ft"] or 0) if is_line else None,
                "Length (ft)": round(m["length_ft"]) if m["length_ft"] else None,
                "Mapped (sq ft)": round(m["mapped_sqft"]),
                "Field-measured (sq ft)": float(p["field_sqft"] or 0),
                "Reported (sq ft)": round(m["reported_sqft"]),
                "Check": ("⚠️ " + f'{m["diff_pct"]:.0f}% diff') if (m["diff_pct"] or 0) > 10 else "",
                "Method": p["method"], "Severity": int(p["severity"] or 2), "Notes": p["notes"],
            })
        df = pd.DataFrame(rows).set_index("uid")
        edited = st.data_editor(
            df, key=f"areas_{S.map_ver}_{len(df)}", width="stretch", hide_index=True,
            num_rows="fixed",
            disabled=["Length (ft)", "Mapped (sq ft)", "Reported (sq ft)", "Check"],
            column_config={
                "Category": st.column_config.SelectboxColumn(options=geo.CAT_OPTIONS, required=True, width="medium"),
                "Land cover": st.column_config.SelectboxColumn(options=geo.LAND_COVER),
                "Method": st.column_config.SelectboxColumn(
                    options=["GNSS (field walked)", "Tape / wheel", "Digitized on imagery"]),
                "Severity": st.column_config.SelectboxColumn(options=[1, 2, 3], help=
                    "1 surface only, no ruts · 2 rutted or vegetation removed, topsoil in place · 3 excavated, topsoil stripped or mixed"),
                "Field-measured (sq ft)": st.column_config.NumberColumn(
                    help="Optional. If entered, this is the reported number; the mapped number is the check."),
                "Disturbed width (ft)": st.column_config.NumberColumn(help="Average of widths taken every 100 ft."),
            })
        changed = False
        for uid, r in edited.iterrows():
            p = S.features[uid]["props"]
            is_line = S.features[uid]["geometry"]["type"] == "LineString"
            upd = {"aid": _txt(r["ID"]) or p["aid"], "category": geo.cat_option("A") if is_line else (_txt(r["Category"]) or p["category"]),
                   "dig": _txt(r["Dig no."]), "land_cover": _txt(r["Land cover"]),
                   "field_sqft": _num(r["Field-measured (sq ft)"]), "method": _txt(r["Method"]),
                   "severity": int(_num(r["Severity"]) or 2), "notes": _txt(r["Notes"])}
            if is_line:
                upd["existing_width_ft"] = _num(r["Existing track width (ft)"])
                upd["disturbed_width_ft"] = _num(r["Disturbed width (ft)"])
            if any(p.get(k) != v for k, v in upd.items()):
                p.update(upd)
                changed = True
        if changed:
            st.rerun()

        meas = measures()
        by_cat, by_cover, route_new = report.summarize(S.features, meas)
        total = sum(d["sqft"] for d in by_cat.values())
        mc = st.columns(len(by_cat) + 1)
        for i, c in enumerate([c for c in "DSAX" if c in by_cat]):
            mc[i].metric(geo.CATEGORIES[c]["label"], f'{by_cat[c]["sqft"]:,.0f} sq ft')
        mc[-1].metric("Total disturbed", f"{total:,.0f} sq ft", f"{total / geo.SQFT_PER_ACRE:.3f} ac",
                      delta_color="off")
        if route_new:
            st.caption(f"Access route area beyond existing track width: {route_new:,.0f} sq ft (part of the total).")

# --------------------------------------------------------------------------------------
# 3. Items
# --------------------------------------------------------------------------------------
with tab_items:
    st.caption("Things paid by count or length rather than area.")
    items_out = st.data_editor(
        S.items_df, key=f"items_{S.items_ver}", num_rows="dynamic", width="stretch", hide_index=True,
        column_config={"Item": st.column_config.SelectboxColumn(options=ITEM_TYPES, width="medium"),
                       "Unit": st.column_config.SelectboxColumn(options=["each", "LF", "sq ft"]),
                       "Qty": st.column_config.NumberColumn(min_value=0),
                       "Repaired by us": st.column_config.TextColumn(help="Y/N and date")})
    S["items_current"] = items_out

# --------------------------------------------------------------------------------------
# 4. Photos
# --------------------------------------------------------------------------------------
with tab_photos:
    st.caption("Staking report photos count as the baseline (Stage = Pre). GPS is read from each photo; "
               "photos are tied to the area they fall in or the nearest one within 150 ft.")
    ups = st.file_uploader("Add photos (Solocator originals, JPG or HEIC)", type=["jpg", "jpeg", "png", "heic", "heif"], accept_multiple_files=True,
                           key="photo_up")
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
            bump_map(refit=False)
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
with tab_report:
    meas = measures()
    problems = []
    if not S.features:
        problems.append("No damage areas.")
    for f in S.features.values():
        p = f["props"]
        if not p.get("land_cover"):
            problems.append(f'{p["aid"]}: land cover not set.')
        if f["geometry"]["type"] == "LineString" and not float(p.get("disturbed_width_ft") or 0):
            problems.append(f'{p["aid"]}: no measured width — using default {S.default_width:g} ft.')
    ids = [f["props"]["aid"] for f in S.features.values()]
    for d in {i for i in ids if ids.count(i) > 1}:
        problems.append(f"Duplicate area ID {d}.")
    for uid, m in meas.items():
        if (m["diff_pct"] or 0) > 10:
            problems.append(f'{S.features[uid]["props"]["aid"]}: field vs mapped area differ by {m["diff_pct"]:.0f}%.')
    for k in ("report_no", "client", "landowner", "tract"):
        if not S.job.get(k):
            problems.append(f"Job info: {dict(JOB_FIELDS)[k]} is blank.")
    if problems:
        with st.expander(f"QC — {len(problems)} item(s) to check", expanded=True):
            for p_ in problems:
                st.write("• " + p_)
    else:
        st.success("QC: no issues found.")

    c1, c2 = st.columns([1, 1])
    with c1:
        S.job["restoration_done"] = st.text_area("Restoration completed", S.job.get("restoration_done", ""),
                                                 placeholder="Ruts bladed, topsoil replaced, seeded (mix/rate), "
                                                             "fence repaired…")
        S.job["restoration_open"] = st.text_area("Restoration still open", S.job.get("restoration_open", ""))
    with c2:
        ex_provider = st.selectbox("Exhibit imagery", list(geo.PROVIDERS),
                                   index=list(geo.PROVIDERS).index(provider))
        show_ph = st.checkbox("Show photo points on exhibit", True)
        if st.button("🛰️ Build aerial exhibit", type="primary", width="stretch"):
            with st.spinner("Pulling imagery and drawing the exhibit…"):
                try:
                    png, msg = report.render_exhibit(S.features, meas, S.refs, S.photos, S.job, ex_provider,
                                                     token, show_photos=show_ph)
                    S.exhibit = png
                    st.caption(msg)
                except Exception as e:
                    st.error(str(e))
    if S.exhibit:
        st.image(S.exhibit, width="stretch")

    base = f'DamageReport_{S.job.get("report_no") or "draft"}_{S.job.get("tract") or "tract"}'.replace(" ", "_")
    d1, d2, d3 = st.columns(3)
    if S.features:
        items_df = S.get("items_current", S.items_df)
        if d1.button("📄 Build PDF report", width="stretch", disabled=S.exhibit is None,
                     help=None if S.exhibit else "Build the aerial exhibit first."):
            try:
                S["pdf"] = report.build_pdf(S.job, S.features, meas, items_df.fillna("").to_dict("records"),
                                            S.photos, S.exhibit, S.photo_bytes,
                                            client_logo=S.get("client_logo"))
            except Exception as e:
                S["pdf"] = None
                d1.error(f"PDF error: {e}")
        if S.get("pdf"):
            d1.download_button("⬇️ Download PDF", S["pdf"], f"{base}.pdf", "application/pdf",
                               width="stretch")
        d2.download_button("🌍 Download KMZ (Google Earth)",
                           geo.export_kmz(S.features, meas, S.refs, base), f"{base}.kmz",
                           "application/vnd.google-earth.kmz", width="stretch")
        rows = []
        for uid, f in S.features.items():
            p, m = f["props"], meas[uid]
            rows.append({"ID": p["aid"], "Category": p["category"], "Dig": p["dig"], "Land cover": p["land_cover"],
                         "Length_ft": round(m["length_ft"] or 0, 1), "Width_ft": m["width_used"],
                         "Mapped_sqft": round(m["mapped_sqft"]), "Field_sqft": p["field_sqft"],
                         "Reported_sqft": round(m["reported_sqft"]),
                         "Reported_acres": round(m["reported_sqft"] / geo.SQFT_PER_ACRE, 4),
                         "Method": p["method"], "Severity": p["severity"], "Notes": p["notes"]})
        d3.download_button("📊 Download areas (CSV)", pd.DataFrame(rows).to_csv(index=False).encode(),
                           f"{base}_areas.csv", "text/csv", width="stretch")

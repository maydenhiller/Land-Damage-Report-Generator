"""Geometry, KML/KMZ, EXIF and imagery helpers for the Land Damage Report app.

All areas/lengths are geodesic (WGS84 ellipsoid) and reported in US survey feet.
"""
from __future__ import annotations

import io
import math
import re
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests
from lxml import etree
from PIL import Image, ImageOps
from pyproj import CRS, Geod, Transformer
from shapely.geometry import LineString, Point, Polygon, shape
from shapely.ops import transform

GEOD = Geod(ellps="WGS84")
US_FT = 1200.0 / 3937.0          # metres per US survey foot
SQFT_PER_M2 = 1.0 / (US_FT ** 2)
SQFT_PER_ACRE = 43560.0

# --------------------------------------------------------------------------------------
# Categories / styling (shared by map, exhibit, KMZ, PDF)
# --------------------------------------------------------------------------------------
CATEGORIES = {
    "D": {"label": "Dig / excavation", "color": "#e53935"},
    "S": {"label": "Spoil / staging / laydown", "color": "#fb8c00"},
    "A": {"label": "Access route / two-track", "color": "#fdd835"},
    "X": {"label": "Other damage", "color": "#d81b60"},
}
CAT_OPTIONS = [f"{k} – {v['label']}" for k, v in CATEGORIES.items()]
LAND_COVER = ["Native range", "Improved pasture / hay", "Cropland", "Timber / brush",
              "Yard / developed", "Lease road / gravel", "Other"]


def cat_code(cat_option: str) -> str:
    return (cat_option or "X")[0]


def cat_option(code: str) -> str:
    return next(o for o in CAT_OPTIONS if o.startswith(code))


# --------------------------------------------------------------------------------------
# Measurements
# --------------------------------------------------------------------------------------
def polygon_sqft(coords) -> float:
    """Geodesic area of a lon/lat ring (list of [lon, lat]) in sq ft."""
    lons = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    area_m2, _ = GEOD.polygon_area_perimeter(lons, lats)
    return abs(area_m2) * SQFT_PER_M2


def line_ft(coords) -> float:
    lons = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    return GEOD.line_length(lons, lats) / US_FT


def _utm_for(lon: float, lat: float) -> CRS:
    zone = int((lon + 180) // 6) + 1
    return CRS.from_epsg((32600 if lat >= 0 else 32700) + zone)


def buffer_line(coords, width_ft: float):
    """Flat-capped buffer of a lon/lat line -> lon/lat polygon ring (for display)."""
    if width_ft <= 0 or len(coords) < 2:
        return None
    lon0, lat0 = coords[0]
    utm = _utm_for(lon0, lat0)
    fwd = Transformer.from_crs("EPSG:4326", utm, always_xy=True).transform
    inv = Transformer.from_crs(utm, "EPSG:4326", always_xy=True).transform
    line_m = transform(fwd, LineString(coords))
    poly = line_m.buffer(width_ft * US_FT / 2.0, cap_style="flat", join_style="mitre", mitre_limit=3)
    poly = transform(inv, poly)
    if poly.geom_type == "MultiPolygon":
        poly = max(poly.geoms, key=lambda p: p.area)
    return [list(c) for c in poly.exterior.coords]


def measure_feature(f: dict, default_route_width: float) -> dict:
    """Return computed quantities for one damage feature."""
    g = f["geometry"]
    p = f["props"]
    out = {"length_ft": None, "mapped_sqft": 0.0, "new_sqft": None, "width_used": None}
    if g["type"] == "Polygon":
        out["mapped_sqft"] = polygon_sqft(g["coordinates"][0])
    elif g["type"] == "LineString":
        length = line_ft(g["coordinates"])
        width = float(p.get("disturbed_width_ft") or 0) or default_route_width
        existing = float(p.get("existing_width_ft") or 0)
        out.update(length_ft=length, width_used=width, mapped_sqft=length * width,
                   new_sqft=length * max(0.0, width - existing))
    override = float(p.get("field_sqft") or 0)
    out["reported_sqft"] = override if override > 0 else out["mapped_sqft"]
    out["diff_pct"] = (abs(override - out["mapped_sqft"]) / out["mapped_sqft"] * 100
                       if override > 0 and out["mapped_sqft"] > 0 else None)
    return out


def feature_centroid(f: dict):
    g = f["geometry"]
    if g["type"] == "Polygon":
        c = Polygon(g["coordinates"][0]).representative_point()
    else:
        ls = LineString(g["coordinates"])
        c = ls.interpolate(0.5, normalized=True)
    return c.x, c.y


def nearest_area(lon: float, lat: float, features: dict, max_ft: float = 150.0):
    """ID of the damage area containing / nearest to a point (within max_ft)."""
    best, best_d = "", max_ft
    pt = Point(lon, lat)
    for f in features.values():
        g = shape(f["geometry"])
        if g.geom_type == "Polygon" and g.contains(pt):
            return f["props"].get("aid", "")
        q = g.exterior if g.geom_type == "Polygon" else g
        np_ = q.interpolate(q.project(pt))
        d = GEOD.line_length([lon, np_.x], [lat, np_.y]) / US_FT
        if d < best_d:
            best, best_d = f["props"].get("aid", ""), d
    return best


# --------------------------------------------------------------------------------------
# KML / KMZ
# --------------------------------------------------------------------------------------
def _local(tag) -> str:
    return tag.split("}")[-1] if isinstance(tag, str) else ""


def _coords(text: str):
    pts = []
    for tok in (text or "").split():
        parts = tok.split(",")
        if len(parts) >= 2:
            try:
                pts.append([float(parts[0]), float(parts[1])])
            except ValueError:
                pass
    return pts


def read_kml_bytes(data: bytes, filename: str = "") -> list[dict]:
    """Parse KML or KMZ into a list of {name, type, coords, folder}."""
    if filename.lower().endswith(".kmz") or data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            # KMZ, or a Trimble Connect export .zip holding .kml / .kmz files
            names = [n for n in z.namelist() if n.lower().endswith((".kml", ".kmz"))]
            names.sort(key=lambda n: (n.lower() != "doc.kml", len(n)))
            out = []
            for n in names:
                out += read_kml_bytes(z.read(n), n)
            return out
    parser = etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False, no_network=True)
    root = etree.fromstring(data, parser=parser)
    if root is None:
        return []
    out = []
    for pm in root.iter():
        if _local(pm.tag) != "Placemark":
            continue
        name = ""
        for ch in pm:
            if _local(ch.tag) == "name":
                name = (ch.text or "").strip()
        attrs = {}
        for e in pm.iter():
            t = _local(e.tag)
            if t == "Data" and e.get("name"):
                val = next((v.text for v in e if _local(v.tag) == "value"), "")
                attrs[e.get("name")] = (val or "").strip()
            elif t == "SimpleData" and e.get("name"):
                attrs[e.get("name")] = (e.text or "").strip()
        path = []
        par = pm.getparent()
        while par is not None:
            if _local(par.tag) in ("Folder", "Document"):
                nm = next(((ch.text or "").strip() for ch in par if _local(ch.tag) == "name"), "")
                path.insert(0, nm)
            par = par.getparent()
        folder = path[-1] if path else ""
        for g in pm.iter():
            t = _local(g.tag)
            if t == "Point":
                c = _coords(next((e.text for e in g.iter() if _local(e.tag) == "coordinates"), ""))
                if c:
                    out.append({"name": name, "type": "Point", "coords": c[0], "folder": folder, "path": path, "attrs": attrs})
            elif t == "LineString":
                c = _coords(next((e.text for e in g.iter() if _local(e.tag) == "coordinates"), ""))
                if len(c) >= 2:
                    out.append({"name": name, "type": "LineString", "coords": c, "folder": folder, "path": path, "attrs": attrs})
            elif t == "Polygon":
                outer = None
                for e in g.iter():
                    if _local(e.tag) == "outerBoundaryIs":
                        outer = next((x.text for x in e.iter() if _local(x.tag) == "coordinates"), "")
                c = _coords(outer)
                if len(c) >= 3:
                    if c[0] != c[-1]:
                        c.append(c[0])
                    out.append({"name": name, "type": "Polygon", "coords": c, "folder": folder, "path": path, "attrs": attrs})
    return out


def _norm(k: str) -> str:
    return re.sub(r"[^a-z]", "", (k or "").lower())


ATTR_KEYS = {
    "aid": ["areaid", "id", "damageid"],
    "category": ["category", "type", "damagetype", "areatype"],
    "dig": ["dig", "digno", "dignumber", "dignum"],
    "land_cover": ["landcover", "cover", "landuse"],
    "severity": ["severity", "sev"],
    "notes": ["notes", "note", "comments", "comment", "description"],
    "existing_width_ft": ["existingwidth", "existingwidthft", "existingtrackwidth"],
    "disturbed_width_ft": ["disturbedwidth", "disturbedwidthft", "width", "widthft", "avgwidth"],
    "field_sqft": ["fieldsqft", "measuredsqft"],
    "rut_in": ["rutdepth", "rutdepthin", "maxrutdepth", "maxrut"],
}


def attrs_to_props(attrs: dict) -> dict:
    """Map TerraFlex / KML attributes onto damage-area fields (case/spacing-insensitive)."""
    norm = {_norm(k): v for k, v in (attrs or {}).items() if str(v).strip() != ""}
    out = {}
    for field, keys in ATTR_KEYS.items():
        for k in keys:
            if k in norm:
                out[field] = norm[k]
                break
    if "category" in out:
        v = str(out["category"]).strip().lower()
        code = None
        if v[:1] in ("d", "s", "a", "x") and (len(v) == 1 or not v[1].isalpha()):
            code = v[0].upper()
        elif "dig" in v or "excav" in v:
            code = "D"
        elif "spoil" in v or "stag" in v or "lay" in v:
            code = "S"
        elif "access" in v or "road" in v or "track" in v or "trail" in v or "route" in v:
            code = "A"
        out["category"] = code or "X"
    if "land_cover" in out:
        v = str(out["land_cover"]).lower()
        kw = [("native", "Native range"), ("range", "Native range"), ("pasture", "Improved pasture / hay"),
              ("hay", "Improved pasture / hay"), ("crop", "Cropland"), ("wheat", "Cropland"),
              ("timber", "Timber / brush"), ("brush", "Timber / brush"), ("tree", "Timber / brush"),
              ("yard", "Yard / developed"), ("lawn", "Yard / developed"), ("develop", "Yard / developed"),
              ("road", "Lease road / gravel"), ("gravel", "Lease road / gravel")]
        out["land_cover"] = next((lc for k, lc in kw if k in v), "Other")
    if "severity" in out:  # accepts "2", "2 - Vegetation removed...", "Sev 3"
        m = re.search(r"[123]", str(out["severity"]))
        if m:
            out["severity"] = int(m.group())
        else:
            out.pop("severity")
    if "rut_in" in out:
        rut = out.pop("rut_in")
        try:
            rut_txt = f"Max rut {float(rut):g} in"
            out["notes"] = f'{out.get("notes", "")}; {rut_txt}'.strip("; ")
        except ValueError:
            pass
    for k in ("existing_width_ft", "disturbed_width_ft", "field_sqft"):
        if k in out:
            try:
                out[k] = float(out[k])
            except ValueError:
                out.pop(k)
    return out


def _kml_color(hex_rgb: str, alpha: int) -> str:
    h = hex_rgb.lstrip("#")
    return f"{alpha:02x}{h[4:6]}{h[2:4]}{h[0:2]}"


def _esc(s) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def export_kmz(features: dict, measures: dict, refs: list[dict], title: str) -> bytes:
    styles = []
    for code, c in CATEGORIES.items():
        styles.append(
            f'<Style id="cat{code}"><LineStyle><color>{_kml_color(c["color"], 255)}</color><width>3</width></LineStyle>'
            f'<PolyStyle><color>{_kml_color(c["color"], 110)}</color></PolyStyle></Style>')
    pms = []
    for uid, f in features.items():
        p, m = f["props"], measures[uid]
        code = cat_code(p.get("category"))
        label = f'{p.get("aid", "")} – {m["reported_sqft"]:,.0f} sf'
        desc = (f'Category: {_esc(p.get("category"))}<br/>Dig: {_esc(p.get("dig"))}<br/>'
                f'Land cover: {_esc(p.get("land_cover"))}<br/>Reported area: {m["reported_sqft"]:,.0f} sq ft'
                f'<br/>Notes: {_esc(p.get("notes"))}')
        g = f["geometry"]
        if g["type"] == "Polygon":
            ring = " ".join(f"{x:.8f},{y:.8f},0" for x, y in g["coordinates"][0])
            geom = f"<Polygon><outerBoundaryIs><LinearRing><coordinates>{ring}</coordinates></LinearRing></outerBoundaryIs></Polygon>"
        else:
            line = " ".join(f"{x:.8f},{y:.8f},0" for x, y in g["coordinates"])
            buf = buffer_line(g["coordinates"], m["width_used"] or 0)
            geom = f"<MultiGeometry><LineString><coordinates>{line}</coordinates></LineString>"
            if buf:
                ring = " ".join(f"{x:.8f},{y:.8f},0" for x, y in buf)
                geom += f"<Polygon><outerBoundaryIs><LinearRing><coordinates>{ring}</coordinates></LinearRing></outerBoundaryIs></Polygon>"
            geom += "</MultiGeometry>"
        pms.append(f'<Placemark><name>{_esc(label)}</name><description><![CDATA[{desc}]]></description>'
                   f'<styleUrl>#cat{code}</styleUrl>{geom}</Placemark>')
    ref_pms = []
    for r in refs:
        if r["type"] == "Point":
            ref_pms.append(f'<Placemark><name>{_esc(r["name"])}</name><Point><coordinates>{r["coords"][0]},{r["coords"][1]},0</coordinates></Point></Placemark>')
        elif r["type"] == "LineString":
            line = " ".join(f"{x},{y},0" for x, y in r["coords"])
            ref_pms.append(f'<Placemark><name>{_esc(r["name"])}</name><styleUrl>#cl</styleUrl><LineString><coordinates>{line}</coordinates></LineString></Placemark>')
    kml = ('<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
           f'<name>{_esc(title)}</name>' + "".join(styles) +
           '<Style id="cl"><LineStyle><color>ffffffff</color><width>2</width></LineStyle></Style>'
           '<Folder><name>Damage areas</name>' + "".join(pms) + '</Folder>'
           '<Folder><name>Client reference (pipeline / digs)</name>' + "".join(ref_pms) + '</Folder>'
           '</Document></kml>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("doc.kml", kml)
    return buf.getvalue()


# --------------------------------------------------------------------------------------
# Photo EXIF
# --------------------------------------------------------------------------------------
def _dms(v, ref):
    try:
        d, m, s = (float(x) for x in v)
    except Exception:
        return None
    dec = d + m / 60 + s / 3600
    return -dec if ref in ("S", "W") else dec


try:  # Solocator / iPhone can save HEIC
    from pillow_heif import register_heif_opener
    register_heif_opener()
except Exception:
    pass


def read_photo(data: bytes) -> dict:
    """Return {lat, lon, dt, heading} from EXIF (any may be None)."""
    out = {"lat": None, "lon": None, "dt": "", "heading": None}
    try:
        im = Image.open(io.BytesIO(data))
        ex = im.getexif()
        gps = ex.get_ifd(0x8825)
        if gps:
            out["lat"] = _dms(gps.get(2), gps.get(1))
            out["lon"] = _dms(gps.get(4), gps.get(3))
            if gps.get(17) is not None:
                out["heading"] = float(gps.get(17))
        sub = ex.get_ifd(0x8769)
        dt = sub.get(36867) or ex.get(306)
        if dt:
            try:
                out["dt"] = datetime.strptime(str(dt), "%Y:%m:%d %H:%M:%S").strftime("%Y-%m-%d %H:%M")
            except ValueError:
                out["dt"] = str(dt)
    except Exception:
        pass
    return out


def photo_jpeg(data: bytes, max_px: int = 1400) -> bytes:
    """Upright, downsized JPEG for the PDF."""
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    im.thumbnail((max_px, max_px))
    b = io.BytesIO()
    im.save(b, "JPEG", quality=82)
    return b.getvalue()


# --------------------------------------------------------------------------------------
# Imagery
# --------------------------------------------------------------------------------------
PROVIDERS = {
    "USGS Imagery (public domain)": {
        "url": "https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}",
        "attr": "Imagery: USGS The National Map", "max_z": 16},
    "Esri World Imagery": {
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        "attr": "Imagery: Esri, Maxar, Earthstar Geographics", "max_z": 19},
    "Mapbox Satellite (token)": {
        "url": "https://api.mapbox.com/styles/v1/mapbox/satellite-v9/tiles/256/{z}/{x}/{y}?access_token={token}",
        "attr": "Imagery: © Mapbox © Maxar", "max_z": 20},
}


def tile_url(provider: str, token: str = "") -> str:
    return PROVIDERS[provider]["url"].replace("{token}", token or "")


def lonlat_to_px(lon: float, lat: float, z: int):
    n = 256 * 2 ** z
    x = (lon + 180.0) / 360.0 * n
    s = math.sin(math.radians(max(-85.0511, min(85.0511, lat))))
    y = (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n
    return x, y


def fetch_mosaic(provider: str, token: str, bbox, max_side_px: int = 2400):
    """Stitch tiles covering bbox=(minlon,minlat,maxlon,maxlat).

    Returns (PIL image, z, x0, y0, ok_tiles, total_tiles); pixel (0,0) == world px (x0,y0) at zoom z.
    """
    minlon, minlat, maxlon, maxlat = bbox
    z = PROVIDERS[provider]["max_z"]
    while z > 1:
        x1, y1 = lonlat_to_px(minlon, maxlat, z)
        x2, y2 = lonlat_to_px(maxlon, minlat, z)
        if max(x2 - x1, y2 - y1) <= max_side_px:
            break
        z -= 1
    x1, y1 = lonlat_to_px(minlon, maxlat, z)
    x2, y2 = lonlat_to_px(maxlon, minlat, z)
    tx0, ty0, tx1, ty1 = int(x1 // 256), int(y1 // 256), int(x2 // 256), int(y2 // 256)
    url = tile_url(provider, token)
    jobs = [(tx, ty) for tx in range(tx0, tx1 + 1) for ty in range(ty0, ty1 + 1)]

    def get(t):
        tx, ty = t
        try:
            r = requests.get(url.format(z=z, x=tx, y=ty), timeout=12,
                             headers={"User-Agent": "LandDamageReport/1.0"})
            if r.status_code == 200 and r.content:
                return t, Image.open(io.BytesIO(r.content)).convert("RGB")
        except Exception:
            pass
        return t, None

    mosaic = Image.new("RGB", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256), (90, 90, 90))
    ok = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        for (tx, ty), im in ex.map(get, jobs):
            if im is not None:
                ok += 1
                mosaic.paste(im.resize((256, 256)), ((tx - tx0) * 256, (ty - ty0) * 256))
    crop = (int(x1 - tx0 * 256), int(y1 - ty0 * 256), int(x2 - tx0 * 256), int(y2 - ty0 * 256))
    return mosaic.crop(crop), z, x1, y1, ok, len(jobs)


def ft_per_px(lat: float, z: int) -> float:
    return 156543.03392804097 * math.cos(math.radians(lat)) / (2 ** z) / US_FT


def kmz_dig_pipelines(refs: list[dict]) -> dict:
    """Map dig/point name -> pipeline number, using KMZ folders like RBB/{Centerline: 10085, Digs: RBB-26-P4}."""
    lines_by_group = {}
    for r in refs:
        if r["type"] == "LineString" and re.fullmatch(r"\d{3,6}", (r["name"] or "").strip()):
            key = tuple(r.get("path", [])[:-1])
            lines_by_group.setdefault(key, set()).add(r["name"].strip())
    out = {}
    for r in refs:
        if r["type"] != "Point":
            continue
        key = tuple(r.get("path", [])[:-1])
        nums = lines_by_group.get(key, set())
        if len(nums) == 1:
            out[r["name"].strip()] = next(iter(nums))
    return out

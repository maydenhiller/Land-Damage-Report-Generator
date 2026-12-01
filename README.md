# Land Damage Report app

Builds the landowner damage deliverable for pipeline digs and access routes:
square footage per area, an aerial exhibit, photo log, and a PDF + KMZ for the client.

## Run it

```bash
pip install -r requirements.txt
streamlit run app.py
```

Deploy like your other Streamlit apps: push this folder to a GitHub repo, then create the app on
Streamlit Community Cloud pointing at `app.py`. For Mapbox imagery, add `MAPBOX_TOKEN = "pk...."`
under the app's **Secrets**. USGS and Esri imagery need no token.

## Workflow

1. **Files & digs.** Each file type has its own upload box:
   - **Dig sheets (.xlsx or .pdf):** one per dig. The dig number comes from the sheet title (A1), the station
     from that dig's row.
   - **Alignment sheets (.pdf):** for each dig, the app finds the sheet whose station range covers it.
     From that sheet it reads the landowner (the ownership band between property-line stations), the
     legal description (the section whose bounds on the sheet contain the dig station) and the sheet number.
   - **Client KMZ:** pipeline and dig points. The dig coordinates set county and state, using US Census
     county boundaries bundled with the app, so no internet is needed. Digs not in the KMZ use coordinates
     interpolated from the dig sheet.
   - **TerraFlex export:** walked Damage Area boundaries (KML/KMZ, or the Trimble .zip). They import
     automatically and are matched to a dig by the form's Dig No (or the nearest dig).
   - The digs table fills itself in. Anything not found stays blank (contact, phone, tract), and every cell
     can be edited. Entry and exit dates are entered per dig.
2. **Map & areas:** review or edit shapes. "Zoom to" jumps to a dig or an area. Hand-drawn shapes are
   assigned to the nearest dig.
3. **Fences, gravel & drainage:** only what we damaged or removed (fence, gates, cattle guards) or brought in / installed (gravel, culverts, water bars). Rows need an Item and an Action to print.
4. **Photos:** Solocator originals. GPS ties each photo to the nearest area.
5. **Report:** look over the QC list, then **Generate report**. It builds one exhibit page per dig and the PDF,
   and downloads the PDF, the KMZ (opens in Google Earth) and the areas CSV, named
   "Land Damage Report - <line name> Digs".

Work is held while the page stays open; refreshing clears it.

**Mapbox:** the token is read from the app's Streamlit secrets under any key containing "mapbox"
(e.g. `MAPBOX_TOKEN = "pk..."` or a `[mapbox]` section). When a token is found, Mapbox is the default imagery.

## TerraFlex setup (DA2 walk-the-edge)

**One-time setup in Trimble Connect (web)**

1. Open the Trimble Connect project, then open (or create) the job's **map workspace**:
   Data Explorer → **Add** → **Create map workspace**. This is the Map Viewer workspace, not a 3D view.
2. In the Map Viewer, add a **New Template** named `Damage Area`:
   - **Geometry Type:** Area
   - **Position averaging:** set a **Distance** (e.g. 3 ft) so vertices log automatically as you walk.
     **Time** (seconds) also works.
   - Clear **Allow digitized positions** so the crew has to walk the boundary.
   - Fields (exact names let the app fill them in on import; spacing and case don't matter):

     | Field name | Type & validation | Choices |
     | --- | --- | --- |
     | Category | Choice, single answer, **Required** | Dig · Spoil / staging · Access route · Other |
     | Dig No | Text, **Required**, max length 12 | |
     | Land Cover | Choice, single answer, **Required**, Show 'Other' on | Native range · Improved pasture / hay · Cropland · Timber / brush · Yard / developed · Lease road / gravel |
     | Severity | Choice, single answer, **Required** | 1 – Surface only (vegetation crushed or matted, no ruts) · 2 – Rutted or vegetation removed, topsoil in place · 3 – Excavated, topsoil stripped or mixed |
     | Notes | Text | |
     | Area ID | Text (optional) | D1, S1… (the app numbers areas if this is blank) |

     No photo field. Photos come from Solocator and are uploaded on the app's Photos tab (set Solocator to
     JPG or HEIC originals so the GPS stays in the file).

   - **When land cover changes, start a new area.** One form = one land cover. Close the current area
     at the cover line (fence, field edge, tree line) and start a new Damage Area form for the other side,
     walking that shared edge again. A dig that straddles pasture and cropland becomes two areas
     (e.g. D1 pasture, D2 cropland) with the same Dig No.

   - **Access roads:** use the same Damage Area form with Category = Access route. Hold the rover out the
     window and drive up one edge of the disturbed road and back down the other, so the walked outline
     covers the actual road width. Start a new form where the land cover changes.

3. For later jobs, link the same template into each new map workspace instead of rebuilding it.

**In the field (TerraFlex + DA2)**: open the job project, tap **Damage Area**, fill in the fields, and
capture the area with GNSS by walking the outer edge of the disturbance. Save, then **Sync**.

**Datum (ONEOK = NAD83):** set the map workspace to NAD83(2011) as the client requests. It doesn't
change anything in the app: the KML export is always WGS84, and the square footage is the same either way.

**Back in the office**: Map Viewer → **Export** → Format **KML** → choose **Selected data** or
**Visible data** (filter by date or layer) → **Export** → download. KML is always WGS84, which is what
the app expects. Unzip it if needed and upload the `.kml`/`.kmz` on the Map & areas tab.

## Notes

- Every PDF page carries the Gibson Integrity logo (left) and the client logo (right). ONEOK's logo is applied
  automatically when the client field says ONEOK; for other clients upload a logo in the sidebar, or add it to
  `assets/` and `CLIENT_LOGOS` in `report.py`.

- Areas are geodesic (WGS84 ellipsoid), in US survey feet. Acres = sq ft ÷ 43,560.
- The exhibit pulls imagery when you click Build. The imagery date varies and the exhibit says so.
  USGS imagery is public domain, which is the safest choice for a client deliverable. Esri is sharper
  in most places. Google Earth imagery can't be pulled into a report like this under Google's terms.
- This is a damage-area measurement, not a boundary survey. Valuation stays with the client.

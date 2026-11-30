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

## Workflow (one report per landowner tract)

1. **Job info**: report no., client, landowner, tract, digs, crew, etc.
2. **Map & areas**
   - Upload the client KMZ, then click **Show as reference**. The pipeline and dig points show on the map
     and exhibit and are not measured.
   - Upload the crew's TerraFlex KML export, then click **Import N as damage areas**. Polygons come in
     with sq ft already calculated. If the template fields below are used, category, dig no., land
     cover, severity and notes come in too.
   - Or draw by hand on the imagery: polygon/rectangle for dig, spoil and other areas, and a line down
     the middle of an access route (area = length × width from the table).
   - Edit: ✏️ tool, drag vertices, then **Save**. Delete: 🗑 tool, click the shape, then **Save**.
     Use **Zoom to** to get close to one area before editing it.
   - Fill in the table: land cover, dig no., route widths, and an optional field-measured sq ft. When a
     field value is entered it becomes the reported number, and a ⚠️ flag shows if it is >10% off the
     mapped number.
3. **Fences, gates & items**: anything paid per item or per foot.
4. **Photos**: GPS is read from each photo, and the photo is tied to the area it falls in (or the
   nearest area within 150 ft). Set the staking-report photos to Stage = Pre.
5. **Report**: review the QC list, then **Build aerial exhibit**, then **Build PDF report**. Download the
   PDF, the KMZ (opens in Google Earth) and the CSV.

Use **Save project (.zip)** in the sidebar before closing. Refreshing the page clears unsaved work.
Reopen the project with **Open saved project**.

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
     (e.g. D1 pasture, D2 cropland) with the same Dig No. Routes work the same way: start a new
     Access Route line where the cover or the disturbed width changes.

3. Optional: add a **Line** template named `Access Route` with `Category` = Access, `Existing Width`
   and `Disturbed Width` (number, ft). Walk the middle of the route. In the app, tick
   **Also import lines as access-route centerlines** when you import.
4. For later jobs, link the same template into each new map workspace instead of rebuilding it.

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

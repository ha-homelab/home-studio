# Curtains, blinds and shutters in Home Studio

Place **Open curtain pair with tiebacks** or **Full closed curtain pair** from
the item library for sliding fabric. Place **Partly lowered roller blind**,
**Venetian blind with tilted slats** or **Louvered window shutter** for a
mounted covering. These designs can remain decorative, or follow a Home
Assistant cover in the published home.

In the item's details:

1. Enter its `cover.*` entity under **Home Assistant**, or leave the entity
   empty while arranging the room.
2. Under **Curtain movement**, choose **Window opening**. This explicitly binds
   the curtain to that window and aligns its position, width, height, and
   rotation. No nearby window is selected automatically.
3. For a curtain pair, choose **Two panels — open from center**, **Gather to the
   left**, or **Gather to the right**. Left and right are viewed from in front
   of the curtain. Check its placement and dimensions after alignment. A blind
   or shutter keeps the movement its design supports and has no direction
   choice.
4. Save and publish. The family view uses Home Assistant's reported position:
   0% is closed and 100% is open. A last known position is labeled as such when
   the device is unavailable. Without a reported or remembered position, the
   design stays at its current appearance; the viewer does not invent a
   measurement.

The editing preview shows the catalog design, rather than a simulated device
position. Changing **Window opening** back to **Decorative only — no window
binding** removes the visual relationship. Change or remove a curtain's
binding before deleting its window, or before assigning a non-cover entity.
Changing to a different type of furniture removes the curtain binding. One
Undo restores both the binding and the alignment made when selecting a window.

Each design moves only the parts its mechanism has. A curtain pair slides its
fabric and pattern while the rail stays fixed. A roller blind retracts the
fabric toward its headrail and carries the hem bar with its lower edge; at 100%
open it keeps a short roll at the headrail instead of collapsing into a line. A
Venetian blind or louvered shutter tilts its slats as it closes and gathers them
toward the headrail as it opens, stacked with a gap so they never intersect; the
frame and headrail stay fixed. When the bound cover reports
`current_tilt_position` and advertises `set_cover_tilt_position` (feature 128),
that tilt owns the louvre angle: 0 closes them and 100 leaves them flat while
the position still drives the drop or the gathered stack. A reported tilt is
never invented from the position, and without one the louvres keep following
the reported position as before. Other
catalog objects remain decorative and are never stretched into a covering.
The state-driven geometry is a visualization, not a physical position sensor or
proof of calibration. Existing cover controls retain their normal permissions.

## Saved format and compatibility

An optional source item field records the explicit relationship:

```json
"curtain": { "opening_id": "living_window", "mode": "pair" }
```

`opening_id` must identify a window on the same floor. `mode` records the
movement the chosen design supports: `pair`, `left`, or `right` for a sliding
curtain pair, `roller` for the roller blind, and `slats` for the Venetian blind
and louvered shutter. The item must use one of those five designs and its
entity must be empty or a `cover.*` ID. Both editor and compiler validate these
rules, and a design rejects a movement it does not have. Projects without the
optional field retain their existing behavior.

Compiled `cover_windows` records address the window by ID and carry the same
`mode`. Normalized furniture meshes carry `curtain_fabric` and `curtain_panel`
tags, including patterned surfaces. Blinds instead tag their moving parts with
`blind_fabric`, `blind_hem`, or `blind_slat`, and each slat keeps its own
geometry batch so it has its own pivot. Rendering keeps those batches separate
from the frame even when their colors match. Existing custom curtain metadata keeps its original rendering
path. Runtime placement messages keep their existing inventory schema; native
placement saves preserve the source project's window binding. Protected
imports retain the installed window binding in the published model.

An older generated home's saved viewer may not support these new catalog
bindings. Publication then reports `unsupported_curtain_runtime` and keeps the
current published home intact. Choose **Decorative only** to publish the other
edits, or update the generated viewer through that home's original build/update
process. Updating the integration alone does not replace a customized viewer
or its saved baseline. Existing commissioned curtain bindings continue using
their original rendering behavior.

Checks use fictional projects and never send device commands:

```sh
node scripts/test-curtain-authoring.mjs
python3 scripts/test-curtain-authoring.py
node scripts/test-curtain-browser.cjs
```

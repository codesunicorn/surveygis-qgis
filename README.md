# SurveyGIS for QGIS

Edit a SurveyGIS project layer in QGIS and sync it both ways. Works in QGIS
3.40 and newer, and in QGIS 4. Tested on 3.44 and 4.4.

## Install

1. `./package.sh` writes `surveygis-qgis-<version>.zip`.
2. In QGIS: **Plugins → Manage and Install Plugins… → Install from ZIP**.
   (The released version is in the same window: search for SurveyGIS.)
3. Open the SurveyGIS panel from the toolbar and sign in. Change the server
   address for a self-hosted installation.
4. Choose organisation, project and layer, then **Add to map**. The project's
   access settings decide what you may do on the map: by default owners,
   administrators and supervisors edit and delete, editors edit but do not
   delete, and surveyors and viewers get the layer read-only.
5. Edit with any QGIS tool and save your edits. Select the layer, then
   **Sync the selected layer**. You see what will be sent before it is sent.

## The attribute form

Field types and required fields come from the layer; labels and drop-down
lists from the layer's published form, where a question's id is the field's
name. It is set when the layer is added; remove the copy and add it again after
changing the form. A required field left empty warns but does not block.

## How it keeps data safe

- The layer is a GeoPackage in your QGIS profile. It is there after a restart
  and works without a network.
- Only a real difference from the downloaded copy is sent, field by field and
  with its type. Deletions are sent only for features that were downloaded, and
  never for features hidden by a filter.
- A feature changed here and on the server is shown for a choice: mine, the
  server's, or later. Nothing is overwritten unasked.
- Every step is recorded as it happens. After a lost connection, sync again:
  nothing is sent twice.
- The password and the session stay in memory. Closing QGIS forgets both. The
  downloaded layer stays on the computer, one copy for each account.

## Limits

- A geometry collection cannot be edited in QGIS; it stays on the server as it is.
- Single sign-on accounts cannot sign in here yet.
- Form responses and photos are not downloaded; use Exports.
- A column deleted in QGIS is not deleted on the server.

## Tests

    python3 -m pytest tests/test_core.py          # no QGIS needed
    SEEDS=20000 python3 -m pytest tests/test_core.py
    QT_QPA_PLATFORM=offscreen python3 tests/test_qgis.py   # with QGIS's Python

## Licence

GPL-2.0-or-later; the full text is in `surveygis/LICENSE`. This covers the plugin only, not the SurveyGIS server or apps.

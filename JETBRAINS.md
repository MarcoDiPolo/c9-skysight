# JetBrains Tooling Workflow — c9-skysight

## Qualifying JetBrains Tool Used
- **IDE**: JetBrains **PyCharm 2026.3.0.2** (project configuration committed under `.idea/`).
- **Inspection Profile**: `Cloud9 Python Inspections` (`.idea/inspectionProfiles/profiles_settings.xml` plus PyCharm built-in HTML/JS/Python analyzers).

## Verified Inspect -> Fix -> Re-Verify Cycle
1. **Baseline PyCharm Inspection (`2026-12-06`)**:
   - Ran PyCharm `2026.3.0.2` static inspection across `c9-skysight`.
   - PyCharm's `HtmlFormInputWithoutLabel` inspection flagged **`4` unlabeled interactive form controls** inside `skysight/static/index.html`.
2. **Targeted Remediation**:
   - Added explicit `<label for="...">` elements linked to each interactive `<select>` and `<input>` control in `skysight/static/index.html` (and preserved them in the static synthetic demo `docs/index.html`).
   - Verified race-free UI state synchronization and repository license compliance (`check-compliance`).
3. **Repeated PyCharm Inspection & Automated Tests**:
   - Re-ran PyCharm `2026.3.0.2` inspection over the updated source: **`0` `HtmlFormInputWithoutLabel` warnings remaining**.
   - Verified automated synthetic unit tests (`python -B -m unittest discover -s tests -v`) and strict GRID data separation.

> Note: This project documents only the JetBrains PyCharm `2026.3.0.2` workflow actually executed and verified; it does not claim unexecuted Junie or JetBrains Air sessions.

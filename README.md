# C9 SkySight

Zero-dependency VALORANT & Game Changers tactical scouting workbench: 3D-to-2D utility placement inference, recurring Sentinel setup clustering, Operator tendency profiler, and one-click Markdown Coach Brief export. Built for **Cloud9 x JetBrains: Sky's The Limit Hackathon 2026** (Category 1 — VAL/GC).

## Interactive Judge Demo (No Install Required)
- **Live Synthetic Demo**: https://marcodipolo.github.io/c9-skysight/
- Uses 100% fictional teams and synthetic coordinates (zero GRID data redistributed) so judges can test all interactive map filters, density heatmap, Operator sightlines, hover tooltips, and Coach Brief export directly in the browser.

## Run Locally on Official GRID Feeds
Requires **Python 3.14+** (uses stdlib `compression.zstd`, zero external runtime packages):
1. Obtain your authorized copy of the official hackathon dataset via https://cloud9.devpost.com/resources. Place `stl-hackathon-2026-grid-starter` beside this repository, or set `STL_DATA_DIR`.
2. Verify repository license hygiene:
   ```bash
   python -B -m skysight check-compliance
   ```
3. Run synthetic unit tests (no GRID files required):
   ```bash
   python -B -m unittest discover -s tests -v
   ```
4. Launch the local interactive workbench:
   ```bash
   python -B -m skysight serve --port 8765
   ```
   Open `http://127.0.0.1:8765` and select any locally available series.

## JetBrains Tooling
Inspected and refined with **JetBrains PyCharm 2026.3.0.2** (`.idea/` profile committed; `HtmlFormInputWithoutLabel` reduced from 4 warnings to 0). See [JETBRAINS.md](JETBRAINS.md).

## License & Data Notice
MIT License covers the original source code only. No GRID or tournament data, caches, exports, or credentials are bundled. Do not expose a local GRID-backed server to the public internet. Observational scouting metrics are exploratory coaching aids, not causal claims.

"""CLI entrypoint for C9 SkySight."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .catalog import GridCatalog
from .engine import analyze_series, build_coach_brief
from .server import create_server


FORBIDDEN_SUFFIXES = {".zst", ".jsonl", ".parquet", ".sqlite", ".duckdb"}
FORBIDDEN_NAMES = {"stl-hackathon-2026-grid-starter", "series.csv"}


def check_compliance(project_root: Path) -> list[str]:
    """Verify no licensed GRID data files or extracts exist inside the project directory."""
    violations: list[str] = []
    for p in project_root.rglob("*"):
        if ".git" in p.parts or "__pycache__" in p.parts or ".pytest_cache" in p.parts:
            continue
        if p.name in FORBIDDEN_NAMES:
            violations.append(str(p.relative_to(project_root)))
        elif p.is_file() and p.suffix.lower() in FORBIDDEN_SUFFIXES:
            violations.append(str(p.relative_to(project_root)))
        elif p.is_dir() and p.name in ("meta", "val", "lol", "val-ability-supplements"):
            violations.append(str(p.relative_to(project_root)))
    return sorted(violations)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="skysight",
        description="C9 SkySight — VALORANT Tactical Scouting, Utility Placement & Operator Profiler",
    )
    parser.add_argument("--data-dir", default=None, help="Path to external stl-hackathon-2026-grid-starter repo")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list-series", help="List VALORANT series from meta/series.csv")
    p_list.add_argument("--local", action="store_true", help="Only show series downloaded locally")
    p_list.add_argument("--cloud9", action="store_true", help="Only show Cloud9 / Cloud9 GC matches")
    p_list.add_argument("--q", default="", help="Filter by team, event, or series ID")
    p_list.add_argument("--limit", type=int, default=20)

    p_analyze = sub.add_parser("analyze", help="Output structured JSON analysis for one series")
    p_analyze.add_argument("series_id", help="GRID series ID")
    p_analyze.add_argument("--out", default=None, help="Optional output path")

    p_report = sub.add_parser("report", help="Render a Markdown tactical coach brief for one series")
    p_report.add_argument("series_id", help="GRID series ID")
    p_report.add_argument("--out", default=None, help="Optional Markdown file path")

    p_serve = sub.add_parser("serve", help="Start the local interactive tactical web workbench")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)

    sub.add_parser("check-compliance", help="Verify zero licensed GRID files reside in the project repo")

    args = parser.parse_args(argv)

    if args.command == "check-compliance":
        root = Path(__file__).resolve().parent.parent
        violations = check_compliance(root)
        if violations:
            print("LICENSE COMPLIANCE FAILED — forbidden data files inside project repo:")
            for v in violations:
                print(f"  - {v}")
            return 2
        print(f"LICENSE COMPLIANCE OK — zero GRID data files inside {root}")
        return 0

    catalog = GridCatalog(args.data_dir)

    if args.command == "list-series":
        rows = catalog.list_series(local_only=args.local, cloud9_only=args.cloud9, team_query=args.q, limit=args.limit)
        for s in rows:
            tag = "LOCAL" if s["has_local_feed"] else "INDEX"
            sup = "+SUP" if s["has_local_supplement"] else ""
            print(f"[{tag}{sup}] {s['series_id']} | {s['scheduled_start']} | {s['teams']} | {s['event']}")
        return 0

    if args.command == "analyze":
        result = analyze_series(catalog, args.series_id)
        raw = json.dumps(result, indent=2, ensure_ascii=False)
        if args.out:
            Path(args.out).write_text(raw, encoding="utf-8")
            print(f"Wrote analysis to {args.out}")
        else:
            print(raw)
        return 0

    if args.command == "report":
        result = analyze_series(catalog, args.series_id)
        md = build_coach_brief(result)
        if args.out:
            Path(args.out).write_text(md, encoding="utf-8")
            print(f"Wrote coach brief to {args.out}")
        else:
            print(md)
        return 0

    if args.command == "serve":
        srv = create_server(args.data_dir, host=args.host, port=args.port)
        print(f"C9 SkySight running on http://{args.host}:{args.port} (STL_DATA_DIR={catalog.data_dir})")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down.")
        finally:
            srv.server_close()
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())

"""Zero-dependency local HTTP workbench for C9 SkySight."""

from __future__ import annotations

import json
import mimetypes
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .catalog import GridCatalog
from .engine import analyze_series, build_coach_brief


STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_server(
    data_dir: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer exposing C9 SkySight API and static frontend."""
    catalog = GridCatalog(data_dir)
    analysis_cache: dict[str, dict[str, Any]] = {}

    def get_analysis(series_id: str) -> dict[str, Any]:
        if series_id not in analysis_cache:
            analysis_cache[series_id] = analyze_series(catalog, series_id)
        return analysis_cache[series_id]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # quiet in tests
            return

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_text(self, text: str, content_type: str = "text/plain; charset=utf-8", status: int = 200) -> None:
            raw = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/api/health":
                self._send_json({
                    "status": "ok",
                    "data_dir": str(catalog.data_dir),
                    "total_val_series": len(catalog.val_series),
                    "local_val_series": sum(1 for s in catalog.val_series if s["has_local_feed"]),
                })
                return

            if path == "/api/series":
                local_only = qs.get("local", ["0"])[0] in ("1", "true", "yes")
                c9_only = qs.get("cloud9", ["0"])[0] in ("1", "true", "yes")
                q = qs.get("q", [""])[0]
                limit = int(qs.get("limit", ["60"])[0])
                self._send_json({
                    "series": catalog.list_series(local_only=local_only, cloud9_only=c9_only, team_query=q, limit=limit),
                })
                return

            if path == "/api/team-meta":
                q = qs.get("q", ["Cloud9"])[0]
                self._send_json(catalog.team_meta_summary(q))
                return

            if path.startswith("/api/series/"):
                parts = [p for p in path.split("/") if p]
                if len(parts) == 3:
                    sid = parts[2]
                    try:
                        self._send_json(get_analysis(sid))
                    except KeyError as exc:
                        self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
                    except FileNotFoundError as exc:
                        self._send_json({"error": str(exc)}, status=HTTPStatus.UNPROCESSABLE_ENTITY)
                    return
                if len(parts) == 4 and parts[3] == "brief":
                    sid = parts[2]
                    try:
                        brief = build_coach_brief(get_analysis(sid))
                        self._send_text(brief, "text/markdown; charset=utf-8")
                    except (KeyError, FileNotFoundError) as exc:
                        self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
                    return

            # Static files
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            file_path = (STATIC_DIR / rel).resolve()
            if not str(file_path).startswith(str(STATIC_DIR.resolve())) or not file_path.is_file():
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
                return
            mime, _ = mimetypes.guess_type(str(file_path))
            data = file_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return ThreadingHTTPServer((host, port), Handler)

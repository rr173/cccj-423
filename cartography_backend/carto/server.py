"""Stdlib JSON HTTP backend for the cartography exercise map.

Run:
    python -m carto.cli serve --root ./cartodata --host 127.0.0.1 --port 8000

The HTTP layer is a thin adapter over ControlPlane; all consistency and crash
semantics live in the domain/storage modules and are covered by tests.
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .control import ControlPlane
from .exam import ExamRequest
from .errors import (
    ConflictError,
    EditionNotPublished,
    NotFoundError,
    PagerCrash,
    ValidationError,
)
from .model import CorrectionRequest


class CartoService:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.control = ControlPlane.bootstrap(self.root)

    def close(self) -> None:
        self.control.close()


class CartoHTTPHandler(BaseHTTPRequestHandler):
    server_version = "CartoBackend/0.1"

    @property
    def service(self) -> CartoService:
        return self.server.carto  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep stdout concise for a teaching/demo backend.
        print(f"[http] {self.address_string()} - {fmt % args}")

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValidationError(f"invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise ValidationError("JSON body must be an object")
        return data

    def _query(self) -> dict[str, str]:
        parsed = urlparse(self.path)
        return {key: values[0] for key, values in parse_qs(parsed.query).items() if values}

    def do_GET(self) -> None:  # noqa: N802
        try:
            path = urlparse(self.path).path.rstrip("/") or "/"
            query = self._query()
            control = self.service.control

            if path == "/health":
                self._send_json(200, {"ok": True, "service": "cartography-backend"})
                return
            if path == "/api/topology":
                self._send_json(200, control.topology.to_dict())
                return
            if path == "/api/units":
                self._send_json(
                    200,
                    {
                        unit_id: {**unit.to_dict(), "current_edition_id": control.unit_editions.get(unit_id)}
                        for unit_id, unit in control.topology.units.items()
                    },
                )
                return
            if path == "/api/status":
                self._send_json(200, control.snapshot_status())
                return
            if path == "/api/corners":
                corner_id = query.get("corner_id")
                if not corner_id:
                    raise ValidationError("corner_id query parameter is required")
                self._send_json(200, control.inspect_corner(corner_id))
                return
            if path.startswith("/api/corrections/"):
                corr_id = path.split("/")[3]
                self._send_json(200, control.correction_view(corr_id))
                return
            if path.startswith("/api/issues/"):
                issue_no = path.split("/")[3]
                edition_id = control.issues.get(issue_no)
                if edition_id is None:
                    raise NotFoundError(f"issue {issue_no!r} is not registered")
                self._send_json(200, {"issue_no": issue_no, "edition_id": edition_id})
                return
            if path.startswith("/api/pagers/") and path.endswith("/status"):
                pager_id = path.split("/")[3]
                if pager_id not in control.pagers:
                    raise NotFoundError(f"unknown pager {pager_id!r}")
                self._send_json(200, control.pagers[pager_id].status())
                return
            if path.startswith("/api/pagers/") and "/cells/" in path and path.endswith("/records"):
                parts = path.split("/")
                pager_id = parts[3]
                cell_id = parts[5]
                if pager_id not in control.pagers:
                    raise NotFoundError(f"unknown pager {pager_id!r}")
                paper = control.query_cell(
                    cell_id,
                    edition_id=query.get("edition"),
                    issue_no=query.get("issue"),
                    slow_seconds=float(query.get("slow", "0") or "0"),
                )
                self._send_json(200, paper)
                return

            self._send_json(404, {"error": "not_found", "path": path})
        except Exception as exc:  # noqa: BLE001 - convert domain errors to HTTP
            self._handle_error(exc)

    def do_POST(self) -> None:  # noqa: N802
        try:
            path = urlparse(self.path).path.rstrip("/") or "/"
            data = self._read_json()
            control = self.service.control

            if path == "/api/corrections":
                request = CorrectionRequest(
                    corner_id=data["corner_id"],
                    operation=data["operation"],
                    expected_cell_id=data["expected_cell_id"],
                    target_cell_id=data.get("target_cell_id"),
                    reason=data.get("reason", ""),
                    idempotency_key=data.get("idempotency_key"),
                )
                auto_apply = bool(data.get("auto_apply", True))
                record = control.submit_correction(request, auto_apply=False)
                if not auto_apply:
                    self._send_json(202, control.correction_view(record.corr_id))
                    return
                try:
                    control.apply_correction(record.corr_id)
                except PagerCrash:
                    self._send_json(503, control.correction_view(record.corr_id))
                    return
                self._send_json(201, control.correction_view(record.corr_id))
                return

            if path == "/api/recover":
                results = control.recover_pending(data.get("corr_id"))
                self._send_json(200, {"recovered": results})
                return

            if path.startswith("/api/corrections/") and path.endswith("/resume"):
                corr_id = path.split("/")[3]
                try:
                    control.recover_pending(corr_id)
                except PagerCrash:
                    self._send_json(503, control.correction_view(corr_id))
                    return
                self._send_json(200, control.correction_view(corr_id))
                return

            if path.startswith("/api/pagers/") and path.endswith("/restart"):
                pager_id = path.split("/")[3]
                self._send_json(200, control.restart_pager(pager_id))
                return

            if path == "/api/issues":
                result = control.register_issue(data["issue_no"], data["edition_id"])
                self._send_json(201, result)
                return

            if path == "/api/exams":
                request = ExamRequest(
                    cells=list(data["cells"]),
                    unit_id=data.get("unit_id"),
                    issue_no=data.get("issue_no"),
                    edition_id=data.get("edition_id"),
                    paper_id=data.get("paper_id"),
                    slow_read_seconds=float(data.get("slow_read_seconds", 0.0)),
                    parallel=bool(data.get("parallel", True)),
                    max_workers=data.get("max_workers"),
                    verify_corr_id=data.get("verify_corr_id"),
                )
                paper = control.build_exam(request)
                self._send_json(201, paper.to_dict())
                return

            if path == "/api/faults":
                pager_id = data["pager_id"]
                point = data["point"]
                op_id = data.get("op_id", "*")
                control.crash_plan.arm(point, op_id)
                self._send_json(202, {"armed": {"pager_id": pager_id, "point": point, "op_id": op_id}})
                return

            self._send_json(404, {"error": "not_found", "path": path})
        except Exception as exc:  # noqa: BLE001
            self._handle_error(exc)

    def _handle_error(self, exc: BaseException) -> None:
        if isinstance(exc, NotFoundError):
            status = 404
        elif isinstance(exc, ConflictError):
            status = 409
        elif isinstance(exc, EditionNotPublished):
            status = 409
        elif isinstance(exc, ValidationError) or isinstance(exc, ValueError):
            status = 400
        elif isinstance(exc, PagerCrash):
            status = 503
        else:
            status = 500
        self._send_json(status, {"error": type(exc).__name__, "message": str(exc)})


def create_server(root: str | Path, host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), CartoHTTPHandler)
    httpd.carto = CartoService(root)  # type: ignore[attr-defined]
    return httpd


def serve(root: str | Path, host: str = "127.0.0.1", port: int = 8000) -> None:
    httpd = create_server(root, host, port)
    service: CartoService = httpd.carto  # type: ignore[attr-defined]
    print(f"Cartography backend listening on http://{host}:{port} (root={Path(root)})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        service.close()

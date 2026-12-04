"""JSON HTTP entry point for make-up testing rounds and group reassignments.

Run:
    python -m carto.makeup_server --root ./distdata --host 127.0.0.1 --port 8020

The data root is the same layout used by ``carto.distribution`` and
``carto.grading``::

    <root>/academy/academy.db     academic-affairs reconciliation
    <root>/academy/grading.db     official grade publications (eligibility source)
    <root>/academy/makeup.db      make-up rounds, reservations, schemes, check-ins

The simulated processing minute is advanced per call: time-sensitive POSTs may
carry a ``minute`` field, or use ``POST /api/makeup/clock`` to move the
monotonic clock explicitly.  Every mutating call is serialised server-side.
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .distribution.academy import Academy
from .distribution.errors import DistributionError
from .makeup import MakeupService


class MakeupHTTPError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class MakeupValidationRequestError(MakeupHTTPError, ValueError):
    """HTTP-layer bad request; also a ValueError so the CLI/error mapper agrees."""


class MakeupServiceAdapter:
    """Owns the durable academy / makeup handles."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.academy = Academy.open(self.root / "academy")
        self.makeup = MakeupService(self.root / "academy")

    def close(self) -> None:
        self.makeup.close()  # closing makeup closes the grading handle it owns
        self.academy.close()


class MakeupHTTPHandler(BaseHTTPRequestHandler):
    server_version = "CartoMakeup/0.1"

    @property
    def adapter(self) -> MakeupServiceAdapter:
        return self.server.app  # type: ignore[attr-defined]

    @property
    def service(self) -> MakeupService:
        return self.adapter.makeup

    def log_message(self, fmt: str, *args: Any) -> None:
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
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise MakeupValidationRequestError(400, f"invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise MakeupValidationRequestError(400, "JSON body must be an object")
        return data

    def _query(self) -> dict[str, str]:
        parsed = urlparse(self.path)
        return {key: values[0] for key, values in parse_qs(parsed.query).items() if values}

    # --------------------------------------------------------------- GET

    def do_GET(self) -> None:  # noqa: N802
        try:
            path = urlparse(self.path).path.rstrip("/") or "/"
            query = self._query()
            svc = self.service

            if path == "/health":
                self._send_json(200, {"ok": True, "service": "cartography-makeup"})
                return
            if path == "/api/makeup/round":
                self._send_json(200, svc.round_view())
                return
            if path == "/api/makeup/eligible":
                self._send_json(200, svc.eligible_students())
                return
            if path == "/api/makeup/seats":
                self._send_json(200, svc.seats())
                return
            if path == "/api/makeup/reservations":
                self._send_json(
                    200,
                    svc.list_reservations(include_closed=query.get("all") == "1"),
                )
                return
            if path.startswith("/api/makeup/reservations/student/"):
                student_id = path.split("/")[5]
                self._send_json(200, svc.reservation_for_student(student_id))
                return
            if path == "/api/makeup/schemes":
                self._send_json(
                    200,
                    svc.list_schemes(pending_only=query.get("pending_only") == "1"),
                )
                return
            if path.startswith("/api/makeup/schemes/"):
                scheme_id = path.split("/")[4]
                self._send_json(200, svc.get_scheme(scheme_id))
                return
            if path == "/api/makeup/checkins":
                self._send_json(200, svc.list_checkins())
                return
            if path.startswith("/api/makeup/checkins/student/"):
                student_id = path.split("/")[5]
                self._send_json(200, svc.checkin_for_student(student_id))
                return
            if path == "/api/makeup/events":
                self._send_json(200, svc.events())
                return

            self._send_json(404, {"error": "not_found", "path": path})
        except Exception as exc:  # noqa: BLE001
            self._handle_error(exc)

    # -------------------------------------------------------------- POST

    def do_POST(self) -> None:  # noqa: N802
        try:
            path = urlparse(self.path).path.rstrip("/") or "/"
            data = self._read_json()
            svc = self.service
            minute = data.get("minute")

            if path == "/api/makeup/clock":
                self._send_json(200, svc.advance_clock(int(data["minute"])))
                return

            if path == "/api/makeup/round":
                result = svc.open_round(
                    publication_no=data["publication_no"],
                    total_cutoff=int(data["total_cutoff"]),
                    seats=data["seats"],
                    round_id=data.get("round_id"),
                    now=minute,
                )
                self._send_json(201, result)
                return

            if path == "/api/makeup/reservations":
                result = svc.book_seat(
                    student_id=data["student_id"],
                    seat_no=data["seat_no"],
                    now=minute,
                )
                self._send_json(201, result)
                return

            if path.endswith("/cancel") and path.startswith("/api/makeup/reservations/student/"):
                student_id = path.split("/")[5]
                result = svc.cancel_reservation(student_id=student_id, now=minute)
                self._send_json(200, result)
                return

            if path == "/api/makeup/schemes":
                result = svc.create_group_reassignment(
                    submissions=data["submissions"],
                    deadline_minute=int(data["deadline_minute"]),
                    scheme_id=data.get("scheme_id"),
                    now=minute,
                )
                self._send_json(201 if result.get("scheme_created") else 200, result)
                return

            if path.startswith("/api/makeup/schemes/") and path.endswith("/confirmations"):
                scheme_id = path.split("/")[4]
                result = svc.confirm_scheme(
                    scheme_id=scheme_id,
                    student_id=data["student_id"],
                    now=minute,
                )
                self._send_json(200, result)
                return

            if path.startswith("/api/makeup/schemes/") and path.endswith("/rejections"):
                scheme_id = path.split("/")[4]
                result = svc.reject_scheme(
                    scheme_id=scheme_id,
                    student_id=data["student_id"],
                    now=minute,
                )
                self._send_json(200, result)
                return

            if path == "/api/makeup/checkins":
                result = svc.check_in(
                    student_id=data["student_id"],
                    voucher_no=data["voucher_no"],
                    now=minute,
                )
                self._send_json(201 if not result.get("replayed") else 200, result)
                return

            self._send_json(404, {"error": "not_found", "path": path})
        except Exception as exc:  # noqa: BLE001
            self._handle_error(exc)

    def _handle_error(self, exc: BaseException) -> None:
        if isinstance(exc, MakeupValidationRequestError):
            self._send_json(exc.status, {"error": "BadRequest", "message": str(exc)})
            return
        if isinstance(exc, DistributionError):
            # 409 = durable state/rule conflict; 400 = shape/value errors that
            # also inherit ValueError.
            status = 400 if isinstance(exc, ValueError) else 409
        else:
            status = 500
        self._send_json(status, {"error": type(exc).__name__, "message": str(exc)})


def create_server(root: str | Path, host: str = "127.0.0.1", port: int = 8020) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), MakeupHTTPHandler)
    httpd.app = MakeupServiceAdapter(root)  # type: ignore[attr-defined]
    return httpd


def serve(root: str | Path, host: str = "127.0.0.1", port: int = 8020) -> None:
    httpd = create_server(root, host, port)
    adapter: MakeupServiceAdapter = httpd.app  # type: ignore[attr-defined]
    print(f"Cartography make-up backend listening on http://{host}:{port} (root={Path(root)})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        adapter.close()


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="carto-makeup-server")
    parser.add_argument("--root", default="./distdata")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8020)
    args = parser.parse_args(argv)
    serve(args.root, args.host, args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""JSON HTTP entry point for grading, errata, review and result publication.

Run:
    python -m carto.grading_server --root ./distdata --host 127.0.0.1 --port 8010

The data root is the same layout used by ``carto.distribution``::

    <root>/academy/academy.db     academic-affairs reconciliation + grading.db
    <root>/rooms/<room>/room.db   autonomous room nodes (used to simulate the
                                  paper handout and confirm issuance)

Grading only ever scores a roll academic affairs has confirmed as issued to a
student, so a fresh root needs the distribution subsystem to be provisioned
and its room bundles ingested first (see the CLI/README examples).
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
from .distribution.room import RoomNode
from .grading import GradingService


class GradingHTTPError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class GradingValidationRequestError(GradingHTTPError, ValueError):
    """HTTP-layer bad request; also a ValueError so the CLI/error mapper agrees."""


class GradingServiceAdapter:
    """Owns the durable academy / grading handles and the room nodes."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.academy = Academy.open(self.root / "academy")
        self.grading = GradingService(self.root / "academy", academy=self.academy)
        self._rooms: dict[str, RoomNode] = {}

    # -- rooms: simulated paper handout ------------------------------------

    def room(self, room_id: str) -> RoomNode:
        if room_id not in self._rooms:
            self._rooms[room_id] = RoomNode.open(self.root / "rooms" / room_id)
        return self._rooms[room_id]

    def nearby_rooms(self) -> list[str]:
        rooms_dir = self.root / "rooms"
        if not rooms_dir.exists():
            return []
        return sorted(
            path.name for path in rooms_dir.iterdir()
            if (path / "room.db").exists()
        )

    def close(self) -> None:
        for node in self._rooms.values():
            node.close()
        self.grading.close()


class GradingHTTPHandler(BaseHTTPRequestHandler):
    server_version = "CartoGrading/0.1"

    @property
    def service(self) -> GradingServiceAdapter:
        return self.server.app  # type: ignore[attr-defined]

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
            raise GradingValidationRequestError(400, f"invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise GradingValidationRequestError(400, "JSON body must be an object")
        return data

    def _query(self) -> dict[str, str]:
        parsed = urlparse(self.path)
        return {key: values[0] for key, values in parse_qs(parsed.query).items() if values}

    # --------------------------------------------------------------- GET

    def do_GET(self) -> None:  # noqa: N802
        try:
            path = urlparse(self.path).path.rstrip("/") or "/"
            query = self._query()
            app = self.service
            grading = app.grading

            if path == "/health":
                self._send_json(200, {"ok": True, "service": "cartography-grading"})
                return
            if path == "/api/questions":
                self._send_json(200, grading.questions())
                return
            if path.startswith("/api/answer-sheets/"):
                roll_no = path.split("/")[3]
                self._send_json(200, grading.answer_sheet(roll_no))
                return
            if path.startswith("/api/rules/"):
                # /api/rules/{rule_id} or /api/rules/{issue}/{edition}
                parts = path.split("/")
                if len(parts) == 4 and parts[3]:
                    self._send_json(200, grading.rule_view(parts[3]))
                    return
                if len(parts) == 5:
                    self._send_json(200, grading.active_rule(parts[3], parts[4]))
                    return
                raise GradingValidationRequestError(400, "use /api/rules/{rule_id} or /api/rules/{issue}/{edition}")
            if path == "/api/errata":
                self._send_json(
                    200,
                    grading.errata_for(query.get("issue_no"), query.get("map_edition_id")),
                )
                return
            if path.startswith("/api/errata/"):
                self._send_json(200, grading.erratum_view(path.split("/")[3]))
                return
            if path.startswith("/api/reviews/round/"):
                self._send_json(200, grading.review_view(path.split("/")[4]))
                return
            if path.startswith("/api/reviews/"):
                self._send_json(200, grading.reviews_for(path.split("/")[3]))
                return
            if path.startswith("/api/scores/"):
                self._send_json(200, grading.grade_sheet(path.split("/")[3]))
                return
            if path.startswith("/api/batches/"):
                self._send_json(200, grading.batch_view(path.split("/")[3]))
                return
            if path.startswith("/api/publications/"):
                self._send_json(200, grading.publication_view(path.split("/")[3]))
                return
            if path == "/api/students/confirmed-issuance":
                roll_no = query.get("roll_no")
                if not roll_no:
                    raise GradingValidationRequestError(400, "roll_no query parameter is required")
                confirmed = app.academy.confirmed_issuance(roll_no)
                if confirmed is None:
                    self._send_json(
                        404,
                        {
                            "roll_no": roll_no,
                            "confirmed": False,
                            "message": "该卷号尚无教务已确认的发卷记录",
                        },
                    )
                    return
                self._send_json(200, {"confirmed": True, **confirmed})
                return
            if path == "/api/rooms":
                self._send_json(200, {"rooms": app.nearby_rooms()})
                return
            if path.startswith("/api/rooms/"):
                parts = path.split("/")
                room_id = parts[3]
                node = app.room(room_id)
                if len(parts) == 5 and parts[4] == "ledger":
                    self._send_json(200, node.ledger_events())
                    return
                if len(parts) == 5 and parts[4] == "students":
                    self._send_json(200, node.list_students())
                    return
                if len(parts) == 5 and parts[4] == "rolls":
                    self._send_json(200, node.list_rolls())
                    return
                self._send_json(200, node.status())
                return

            self._send_json(404, {"error": "not_found", "path": path})
        except Exception as exc:  # noqa: BLE001
            self._handle_error(exc)

    # -------------------------------------------------------------- POST

    def do_POST(self) -> None:  # noqa: N802
        try:
            path = urlparse(self.path).path.rstrip("/") or "/"
            data = self._read_json()
            app = self.service
            grading = app.grading

            if path == "/api/questions":
                self._send_json(201, grading.register_questions(data["questions"]))
                return

            if path == "/api/answer-sheets":
                result = grading.register_answer_sheet(
                    roll_no=data["roll_no"],
                    answers=data.get("answers", {}),
                    caller_ref=data.get("caller_ref"),
                )
                self._send_json(200 if result["replayed"] else 201, result)
                return

            if path == "/api/rules":
                result = grading.create_rule(
                    issue_no=data["issue_no"],
                    map_edition_id=data["map_edition_id"],
                    full_scores=data.get("full_scores"),
                    mappings=data.get("mappings"),
                    note=data.get("note", ""),
                )
                self._send_json(201, result)
                return

            if path.startswith("/api/rules/") and path.endswith("/corrections"):
                issue_no = path.split("/")[3]
                map_edition_id = path.split("/")[4]
                result = grading.correct_rule(
                    issue_no=issue_no,
                    map_edition_id=map_edition_id,
                    full_scores=data.get("full_scores"),
                    mappings=data.get("mappings"),
                    note=data.get("note", ""),
                    author=data.get("author", "academic-affairs"),
                )
                self._send_json(201, result)
                return

            if path == "/api/reviews":
                result = grading.request_review(
                    roll_no=data["roll_no"],
                    question_no=data["question_no"],
                    requested_by=data.get("requested_by", "teacher"),
                )
                self._send_json(201, result)
                return

            if path.startswith("/api/reviews/round/") and path.endswith("/reopen"):
                round_id = path.split("/")[4]
                previous = grading.review_view(round_id)
                result = grading.reopen_review(
                    roll_no=previous["roll_no"],
                    question_no=previous["question_no"],
                    requested_by=data.get("requested_by", "teacher"),
                )
                self._send_json(201, result)
                return

            if path.startswith("/api/reviews/round/") and path.endswith("/decide"):
                round_id = path.split("/")[4]
                result = grading.decide_review(
                    round_id=round_id,
                    score=data["score"],
                    decided_by=data["decided_by"],
                    note=data.get("note", ""),
                )
                self._send_json(200, result)
                return

            if path == "/api/batches":
                result = grading.prepare_batch(
                    rolls=data["rolls"],
                    publication_no=data["publication_no"],
                    batch_id=data.get("batch_id"),
                )
                self._send_json(201, result)
                return

            if path == "/api/publications":
                result = grading.publish_batch(
                    publication_no=data["publication_no"],
                    rolls=data.get("rolls"),
                    batch_id=data.get("batch_id"),
                    require_stable=bool(data.get("require_stable", True)),
                )
                self._send_json(201, result)
                return

            # -- simulated room paper handout (to obtain a confirmed issuance) --

            if path == "/api/rooms/issue":
                node = app.room(data["room_id"])
                result = node.issue_paper(
                    caller_ref=data["caller_ref"],
                    student_id=data["student_id"],
                    issue_no=data["issue_no"],
                    roll_no=data["roll_no"],
                )
                self._send_json(201, result)
                return

            if path == "/api/rooms/transfer":
                node = app.room(data["room_id"])
                result = node.transfer_out(
                    caller_ref=data["caller_ref"],
                    student_id=data["student_id"],
                    to_room=data["to_room"],
                )
                self._send_json(201, result)
                return

            if path == "/api/rooms/receive":
                node = app.room(data["room_id"])
                result = node.receive_handoff(
                    caller_ref=data["caller_ref"],
                    envelope_path=data["envelope_path"],
                )
                self._send_json(201, result)
                return

            if path == "/api/rooms/export":
                node = app.room(data["room_id"])
                self._send_json(201, {"bundle_path": str(node.export_bundle())})
                return

            if path == "/api/academy/ingest":
                self._send_json(200, app.academy.ingest_bundle_file(data["bundle_path"]))
                return

            self._send_json(404, {"error": "not_found", "path": path})
        except Exception as exc:  # noqa: BLE001
            self._handle_error(exc)

    def _handle_error(self, exc: BaseException) -> None:
        if isinstance(exc, GradingValidationRequestError):
            self._send_json(exc.status, {"error": "BadRequest", "message": str(exc)})
            return
        # 409 = a durable rule/state conflict (duplicate, pending review, changed
        # basis, conflict on the original sheet, etc.).
        if isinstance(exc, DistributionError):
            status = 409
        elif isinstance(exc, ValueError):
            status = 400
        else:
            status = 500
        self._send_json(status, {"error": type(exc).__name__, "message": str(exc)})


def create_server(root: str | Path, host: str = "127.0.0.1", port: int = 8010) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), GradingHTTPHandler)
    httpd.app = GradingServiceAdapter(root)  # type: ignore[attr-defined]
    return httpd


def serve(root: str | Path, host: str = "127.0.0.1", port: int = 8010) -> None:
    httpd = create_server(root, host, port)
    app: GradingServiceAdapter = httpd.app  # type: ignore[attr-defined]
    print(f"Cartography grading backend listening on http://{host}:{port} (root={Path(root)})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        app.close()


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="carto-grading-server")
    parser.add_argument("--root", default="./distdata")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args(argv)
    serve(args.root, args.host, args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from carto.server import create_server  # noqa: E402


class HttpApiTests(unittest.TestCase):
    def test_http_exam_correction_and_pinned_issue(self) -> None:
        with tempfile.TemporaryDirectory(prefix="carto-http-test-") as tmp:
            server = create_server(tmp, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, name="carto-http-test", daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"

            def call(method: str, path: str, body=None):
                data = None if body is None else json.dumps(body).encode("utf-8")
                request = urllib.request.Request(
                    base + path,
                    data=data,
                    method=method,
                    headers={"Content-Type": "application/json"},
                )
                try:
                    with urllib.request.urlopen(request, timeout=10) as response:
                        return response.status, json.loads(response.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            try:
                status, health = call("GET", "/health")
                self.assertEqual(status, 200)
                self.assertTrue(health["ok"])

                status, exam0 = call(
                    "POST",
                    "/api/exams",
                    {"cells": ["A1", "A2", "B1", "B2"], "unit_id": "U-PUZZLE"},
                )
                self.assertEqual(status, 201)
                self.assertEqual(exam0["edition_id"], "v0")

                status, correction = call(
                    "POST",
                    "/api/corrections",
                    {
                        "corner_id": "C-ALPHA",
                        "operation": "MOVE",
                        "expected_cell_id": "A1",
                        "target_cell_id": "B2",
                    },
                )
                self.assertEqual(status, 201)
                self.assertEqual(correction["phase"], "COMMITTED")
                corr_id = correction["correction"]["corr_id"]

                status, view = call("GET", f"/api/corrections/{corr_id}")
                self.assertEqual(status, 200)
                self.assertEqual(view["effective"], True)

                status, exam1 = call(
                    "POST",
                    "/api/exams",
                    {
                        "cells": ["A1", "A2", "B1", "B2"],
                        "unit_id": "U-PUZZLE",
                        "verify_corr_id": corr_id,
                    },
                )
                self.assertEqual(status, 201)
                locations = {item["corner_id"]: item["cell_id"] for item in exam1["items"]}
                self.assertEqual(locations["C-ALPHA"], "B2")

                status, old_exam = call(
                    "POST",
                    "/api/exams",
                    {"cells": ["A1", "A2", "B1", "B2"], "issue_no": "ISSUE-PRINT-001"},
                )
                self.assertEqual(status, 201)
                self.assertEqual(old_exam["edition_id"], "v0")
                old_locations = {item["corner_id"]: item["cell_id"] for item in old_exam["items"]}
                self.assertEqual(old_locations["C-ALPHA"], "A1")

                status, missing = call("POST", "/api/exams", {"cells": ["A1"]})
                self.assertEqual(status, 400)
            finally:
                server.shutdown()
                server.server_close()
                server.carto.close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)

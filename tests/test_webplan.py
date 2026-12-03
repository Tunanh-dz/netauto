"""Ngày 39: /api/plan trả kế hoạch có cấu trúc khi trang yêu cầu (structured=true). Chỉ chạy khi có fastapi."""
import json
import os
import tempfile
import unittest

try:
    from fastapi.testclient import TestClient
    HAVE = True
except ImportError:
    HAVE = False

from netauto import db, webdata

TOKEN = "t0k3n"
PLAN = {"items": [{"node": "sw1", "action": "remove", "kind": "vlan-extra", "target": "eth1 vid 50",
                   "command": "bridge vlan del dev eth1 vid 50", "channel": "shell", "reason": ""}],
        "summary": {"devices": 1, "ok": 20, "add": 0, "remove": 1, "blocked": 0, "unknown": 0, "has_changes": True},
        "devices": [{"node": "sw1", "ok": 20, "add": 0, "remove": 1, "blocked": 0, "unknown": 0}]}


class FakeRunner:
    def __init__(self, text):
        self.text, self.calls = text, []

    def run_plan(self, node, db_path):
        self.calls.append(("plan", node))
        return 2, "== sw1: ..."

    def run_plan_json(self, node, timeout_s=None):
        self.calls.append(("plan_json", node))
        return 2, self.text

    def run_apply(self, node, db_path):
        return 0, "xong"


@unittest.skipUnless(HAVE, "cần: pip install fastapi uvicorn httpx")
class TestStructuredPlan(unittest.TestCase):
    def make(self, text):
        self.tmp = tempfile.TemporaryDirectory()
        path = os.path.join(self.tmp.name, "t.db")
        conn = db.connect(path)
        webdata.ensure_all(conn)
        conn.close()
        from netauto import web
        self.runner = FakeRunner(text)
        return TestClient(web.create_app(path, token=TOKEN, runner=self.runner), base_url="http://127.0.0.1:8000")

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, client, body):
        return client.post("/api/plan", json=body, headers={"X-NetAuto-Token": TOKEN})

    def test_structured_returns_the_parsed_plan(self):
        client = self.make("cảnh báo lẻ\n" + json.dumps(PLAN, ensure_ascii=False) + "\n")
        body = self.post(client, {"node": "sw1", "structured": True}).json()
        self.assertEqual(self.runner.calls, [("plan_json", "sw1")])
        self.assertEqual(body["exit_code"], 2)
        self.assertEqual(body["plan"], PLAN)

    def test_plain_request_is_unchanged(self):
        client = self.make("")
        body = self.post(client, {"node": None}).json()
        self.assertEqual(self.runner.calls, [("plan", None)])
        self.assertNotIn("plan", body)

    def test_unreadable_output_keeps_the_text_for_the_reader(self):
        client = self.make("Traceback: lỗi gì đó")
        body = self.post(client, {"structured": True}).json()
        self.assertIsNone(body["plan"])
        self.assertIn("Traceback", body["output"])


if __name__ == "__main__":
    unittest.main()

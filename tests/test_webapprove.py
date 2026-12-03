"""Ngày 40: duyệt gỡ phần thừa ngay trên web (apply --prune), có kiểm tra rủi ro ở MÁY CHỦ.

- Gỡ chỉ cho từng thiết bị (không gỡ cả mạng một lần).
- Trước khi gỡ, máy chủ tự lập kế hoạch cho thiết bị đó và tính rủi ro; rủi ro cao thì phải gửi đúng tên
  thiết bị trong confirm_text, nếu không thì từ chối (trang web không thể bỏ qua bước này).
- /api/plan dạng có cấu trúc trả thêm rủi ro của từng mục.
Chỉ chạy khi có fastapi.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    HAVE = True
except ImportError:
    HAVE = False

from netauto import db, webdata

TOKEN = "t0k3n"
FIXTURE = str(Path(__file__).resolve().parent / "fixtures" / "network_base.yml")


def plan_with(*items):
    return json.dumps({"items": [dict(channel="shell", reason="", command="c", **i) for i in items],
                       "summary": {"devices": 1, "ok": 0, "add": 0, "remove": len(items), "blocked": 0, "unknown": 0,
                                   "has_changes": True},
                       "devices": []}, ensure_ascii=False)


LOW = plan_with({"node": "sw1", "action": "remove", "kind": "vlan-extra", "target": "eth1 vid 50"})
HIGH = plan_with({"node": "r1", "action": "remove", "kind": "ospf-extra", "target": "network 10.9.9.0/30 area 0"})


class FakeRunner:
    def __init__(self, plan_text):
        self.plan_text, self.calls = plan_text, []

    def run_plan(self, node, db_path):
        return 2, "x"

    def run_plan_json(self, node, timeout_s=None):
        self.calls.append(("plan_json", node))
        return 2, self.plan_text

    def run_apply(self, node, db_path, prune=False):
        self.calls.append(("apply", node, prune))
        return 0, "xong"


@unittest.skipUnless(HAVE, "cần: pip install fastapi uvicorn httpx")
class TestApprove(unittest.TestCase):
    def make(self, plan_text):
        self.tmp = tempfile.TemporaryDirectory()
        path = os.path.join(self.tmp.name, "t.db")
        conn = db.connect(path)
        webdata.ensure_all(conn)
        conn.close()
        from netauto import web
        self.runner = FakeRunner(plan_text)
        return TestClient(web.create_app(path, token=TOKEN, runner=self.runner, intent_path=FIXTURE),
                          base_url="http://127.0.0.1:8000")

    def tearDown(self):
        self.tmp.cleanup()

    def apply(self, client, **body):
        return client.post("/api/apply", json={"confirm": True, **body}, headers={"X-NetAuto-Token": TOKEN})

    def test_prune_needs_a_single_device(self):
        client = self.make(LOW)
        r = self.apply(client, prune=True)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.runner.calls, [])

    def test_low_risk_prune_runs_after_one_confirmation(self):
        client = self.make(LOW)
        r = self.apply(client, node="sw1", prune=True)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.runner.calls, [("plan_json", "sw1"), ("apply", "sw1", True)])

    def test_high_risk_prune_is_refused_without_typing_the_device(self):
        client = self.make(HIGH)
        r = self.apply(client, node="r1", prune=True)
        self.assertEqual(r.status_code, 400)
        self.assertIn("r1", r.json()["detail"])
        r = self.apply(client, node="r1", prune=True, confirm_text="r2")
        self.assertEqual(r.status_code, 400)
        self.assertNotIn(("apply", "r1", True), self.runner.calls)

    def test_high_risk_prune_runs_when_the_device_is_typed(self):
        client = self.make(HIGH)
        r = self.apply(client, node="r1", prune=True, confirm_text=" r1 ")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn(("apply", "r1", True), self.runner.calls)

    def test_plain_apply_is_unchanged(self):
        client = self.make(LOW)
        r = self.apply(client, node="sw1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.runner.calls, [("apply", "sw1", False)])

    def test_structured_plan_carries_the_risk(self):
        client = self.make(HIGH)
        body = client.post("/api/plan", json={"node": "r1", "structured": True},
                           headers={"X-NetAuto-Token": TOKEN}).json()
        self.assertEqual(body["risk"]["level"], "high")
        self.assertEqual(body["risk"]["confirm_word"], "r1")
        self.assertEqual(body["risk"]["items"][0]["level"], "high")


if __name__ == "__main__":
    unittest.main()

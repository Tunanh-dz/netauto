"""Ngày 37: các đường API của "Nạp intent". Chỉ chạy khi đã cài fastapi và httpx."""
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    HAVE = True
except ImportError:
    HAVE = False

from netauto import db, intentload, webdata

FIXTURES = Path(__file__).resolve().parent / "fixtures"
BASE = (FIXTURES / "network_base.yml").read_text(encoding="utf-8")
LAB = (FIXTURES / "topology_base.clab.yml").read_text(encoding="utf-8")
TOKEN = "t0k3n"


class FakeRunner:
    """Thay cho netauto.actions: không chạy tiến trình thật."""
    def __init__(self):
        self.applied = []

    def run_plan_intent(self, path, timeout_s=None):
        return 2, "+ kế hoạch giả"

    def run_apply(self, node, db_path, timeout_s=None, prune=False):
        self.applied.append(prune)
        return 0, "xong"

    def __getattr__(self, name):                  # các hàm khác dùng bản thật
        from netauto import actions
        return getattr(actions, name)


@unittest.skipUnless(HAVE, "cần: pip install fastapi uvicorn httpx")
class TestIntentApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.db_path = os.path.join(d, "t.db")
        self.intent_path = os.path.join(d, "network.yml")
        self.lab_path = os.path.join(d, "lab.yml")
        Path(self.intent_path).write_text(BASE, encoding="utf-8")
        Path(self.lab_path).write_text(LAB, encoding="utf-8")
        conn = db.connect(self.db_path)
        webdata.ensure_all(conn)
        conn.close()
        from netauto import web
        self.runner = FakeRunner()
        # base_url phải là máy cục bộ: thao tác ghi bị chặn nếu Host không phải 127.0.0.1/localhost
        self.client = TestClient(web.create_app(self.db_path, token=TOKEN, runner=self.runner,
                                                intent_path=self.intent_path, lab_path=self.lab_path),
                                 base_url="http://127.0.0.1:8000")
        self.h = {"X-NetAuto-Token": TOKEN}
        up = mock.patch("netauto.flowcheck.verify", return_value={"ok": True, "up": 4, "total": 4, "down": [], "waited_s": 0.0})
        self.flows = up.start()
        self.addCleanup(up.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_current_intent_and_versions(self):
        body = self.client.get("/api/intent").json()
        self.assertEqual(body["text"], BASE)
        self.assertEqual(body["sha"], intentload.sha(BASE))
        self.assertEqual(body["versions"], [])

    def test_write_from_another_host_is_refused(self):
        r = self.client.post("/api/intent/preview", json={"text": BASE}, headers={**self.h, "Host": "evil.example"})
        self.assertEqual(r.status_code, 403)

    def test_preview_needs_the_token(self):
        self.assertEqual(self.client.post("/api/intent/preview", json={"text": BASE}).status_code, 403)

    def test_preview_returns_changes_without_writing(self):
        new = BASE.replace("vlans: [10, 30]", "vlans: [10, 30, 99]")
        r = self.client.post("/api/intent/preview", json={"text": new}, headers=self.h)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["changes"])
        self.assertEqual(body["plan"]["exit_code"], 2)
        self.assertEqual(Path(self.intent_path).read_text(encoding="utf-8"), BASE)

    def test_load_requires_confirm(self):
        r = self.client.post("/api/intent/load", json={"text": BASE}, headers=self.h)
        self.assertEqual(r.status_code, 400)

    def test_load_writes_and_lists_the_version(self):
        new = BASE.replace("vlans: [10, 30]", "vlans: [10, 30, 99]")
        self.assertEqual(self.client.post("/api/intent/load", json={"text": new, "confirm": True}, headers=self.h).status_code, 409)
        base = self.client.post("/api/intent/preview", json={"text": new}, headers=self.h).json()["current_sha"]
        r = self.client.post("/api/intent/load", json={"text": new, "confirm": True, "note": "thử", "base_sha": base}, headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(Path(self.intent_path).read_text(encoding="utf-8"), new)
        versions = self.client.get("/api/intent").json()["versions"]
        self.assertEqual(len(versions), 2)
        got = self.client.get(f"/api/intent/versions/{versions[0]['id']}").json()
        self.assertEqual(got["text"], new)

    def test_unknown_version_is_404(self):
        self.assertEqual(self.client.get("/api/intent/versions/999").status_code, 404)


if __name__ == "__main__":
    unittest.main()

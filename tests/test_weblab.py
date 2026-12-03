"""Ngày 41: các đường /api/lab (gây lỗi để đo từ web). Chỉ chạy khi có fastapi.

- Không bật chế độ lab: các đường này không tồn tại (404), kể cả với quản trị.
- Bật: đọc trạng thái; bắt đầu phải gửi confirm=true; lý do từ chối trả 409, yêu cầu sai trả 400;
  bắt đầu và dừng đều ghi nhật ký kiểm toán.
"""
import os
import tempfile
import unittest

try:
    from fastapi.testclient import TestClient
    HAVE = True
except ImportError:
    HAVE = False

from netauto import db, labjobs, webdata

TOKEN = "t0k3n"
HDR = {"X-NetAuto-Token": TOKEN}


class FakeLab:
    Refused = labjobs.Refused

    def __init__(self, refuse=None):
        self.refuse, self.started, self.stopped = refuse, [], 0

    def ensure_schema(self, conn):
        labjobs.ensure_schema(conn)

    def status(self, conn, db_path):
        return {"enabled": True, "ready": True, "why": "", "faults": labjobs.fault_options(), "job": None}

    def start(self, conn, db_path, spec, actor):
        if self.refuse:
            raise labjobs.Refused(self.refuse)
        job = labjobs.validate(spec)
        self.started.append((job, actor))
        return dict(job, id=7, status="running")

    def stop(self, conn):
        if self.refuse:
            raise labjobs.Refused(self.refuse)
        self.stopped += 1
        return {"id": 7, "status": "running", "stopping": True}


@unittest.skipUnless(HAVE, "cần: pip install fastapi uvicorn httpx")
class TestLabRoutes(unittest.TestCase):
    def make(self, lab_mode=True, lab=None):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "t.db")
        conn = db.connect(self.path)
        webdata.ensure_all(conn)
        conn.close()
        from netauto import web
        self.lab = lab or FakeLab()
        return TestClient(web.create_app(self.path, token=TOKEN, lab_mode=lab_mode, lab=self.lab),
                          base_url="http://127.0.0.1:8000")

    def tearDown(self):
        self.tmp.cleanup()

    def audit_results(self):
        conn = db.connect(self.path)
        try:
            return [r[0] for r in conn.execute("SELECT result FROM audit ORDER BY id")]
        finally:
            conn.close()

    def test_routes_do_not_exist_without_lab_mode(self):
        client = self.make(lab_mode=False)
        self.assertEqual(client.get("/api/lab").status_code, 404)
        r = client.post("/api/lab/start", json={"kind": "single", "faults": ["r1-subif-down"], "confirm": True},
                        headers=HDR)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.lab.started, [])

    def test_status(self):
        client = self.make()
        body = client.get("/api/lab").json()
        self.assertTrue(body["enabled"])
        self.assertEqual(len(body["faults"]), len(labjobs.LABELS))

    def test_start_needs_confirm_and_token(self):
        client = self.make()
        spec = {"kind": "single", "faults": ["r1-subif-down"], "remediate": True}
        self.assertEqual(client.post("/api/lab/start", json=spec, headers=HDR).status_code, 400)
        self.assertEqual(client.post("/api/lab/start", json=dict(spec, confirm=True)).status_code, 403)
        r = client.post("/api/lab/start", json=dict(spec, confirm=True), headers=HDR)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["job"]["id"], 7)
        self.assertEqual(self.lab.started[0][0]["faults"], ["r1-subif-down"])
        self.assertIn("ĐO LƯỜNG BẮT ĐẦU", self.audit_results())

    def test_bad_request_is_400_and_refusal_is_409(self):
        client = self.make()
        r = client.post("/api/lab/start", json={"kind": "batch", "faults": [], "runs": 1, "confirm": True}, headers=HDR)
        self.assertEqual(r.status_code, 400)
        client = self.make(lab=FakeLab(refuse="đang có sự cố mở."))
        r = client.post("/api/lab/start", json={"kind": "single", "faults": ["r1-subif-down"], "confirm": True},
                        headers=HDR)
        self.assertEqual(r.status_code, 409)
        self.assertIn("sự cố mở", r.json()["detail"])
        self.assertNotIn("ĐO LƯỜNG BẮT ĐẦU", self.audit_results())

    def test_stop_is_recorded(self):
        client = self.make()
        r = client.post("/api/lab/stop", json={}, headers=HDR)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.lab.stopped, 1)
        self.assertIn("ĐO LƯỜNG DỪNG", self.audit_results())


if __name__ == "__main__":
    unittest.main()

"""Ngày 68: xem web từ thiết bị khác qua HTTPS. Phần được kiểm là CỬA VÀO: ai được vào, vào bằng địa chỉ nào."""
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from netauto import auth, lan, maintenance

try:
    from fastapi.testclient import TestClient
    HAVE = True
except ImportError:
    HAVE = False

ROOT = Path(__file__).resolve().parent.parent
SERVER, PHONE, PW = "192.168.1.5", "192.168.1.77", "mat-khau-dai-1"


def scope(host=f"{SERVER}:8443", client=PHONE, path="/"):
    return {"type": "http", "path": path, "headers": [(b"host", host.encode())], "client": (client, 5000), "server": (SERVER, 8443)}


class TestDoor(unittest.TestCase):
    def test_a_device_in_the_same_network_gets_in(self):
        self.assertIsNone(lan.refusal(scope()))

    def test_internet_addresses_are_refused(self):
        for ip in ("8.8.8.8", "", "khong-phai-ip"):
            self.assertEqual(lan.refusal(scope(client=ip))[0], 403, ip)

    def test_only_the_ip_it_is_connected_to(self):
        # DNS rebinding: trang lạ trỏ tên miền của nó về IP nội bộ; Host khi đó là tên miền
        for host in ("evil.example:8443", "127.0.0.1:8443", "localhost", "192.168.1.6:8443", "", "[::1", "192.168.1.5.evil.example"):
            self.assertEqual(lan.refusal(scope(host=host))[0], 403, host)

    def test_api_docs_are_closed_because_they_need_no_login(self):
        for path in ("/docs", "/docs/", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
            self.assertEqual(lan.refusal(scope(path=path))[0], 404, path)


class TestLimiter(unittest.TestCase):
    def test_blocks_one_device_for_a_while(self):
        now = [0.0]
        lim = lan.LoginLimiter(clock=lambda: now[0])
        for _ in range(lan.LOGIN_FAILS):
            self.assertFalse(lim.blocked(PHONE))
            lim.failed(PHONE)
        self.assertTrue(lim.blocked(PHONE))
        self.assertFalse(lim.blocked("192.168.1.78"))
        now[0] = lan.LOGIN_WINDOW_S + 1
        self.assertFalse(lim.blocked(PHONE))

    def test_the_device_is_stopped_before_the_account_is_locked(self):
        self.assertLess(lan.LOGIN_FAILS, auth.MAX_FAILS)

    def test_success_clears_the_count(self):
        lim = lan.LoginLimiter()
        for _ in range(lan.LOGIN_FAILS - 1):
            lim.failed(PHONE)
        lim.passed(PHONE)
        lim.failed(PHONE)
        self.assertFalse(lim.blocked(PHONE))


class TestSwitch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"NETAUTO_LAN_DIR": os.path.join(self.tmp.name, "lan")})
        self.env.start()
        self.out = []

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_off_by_default(self):
        self.assertFalse(lan.enabled())
        lan.main(["status"], say=self.out.append)
        self.assertIn("đang tắt", self.out[0])

    def test_missing_certificate_does_not_raise(self):
        self.assertIsNone(lan.start(object(), say=self.out.append))
        self.assertIn("thiếu chứng chỉ", self.out[0])

    @unittest.skipUnless(shutil.which("openssl"), "cần openssl")
    def test_enable_makes_a_private_key_only_the_owner_can_read(self):
        with mock.patch.object(lan, "addresses", lambda: [("wlp1s0", SERVER)]):
            self.assertEqual(lan.main(["enable"], say=self.out.append), 0)
            first = lan.cert_info()
            self.assertEqual(lan.main(["enable"], say=self.out.append), 0)
        self.assertTrue(lan.enabled())
        self.assertEqual(lan.key_path().stat().st_mode & 0o777, 0o600)
        self.assertEqual(lan.folder().stat().st_mode & 0o777, 0o700)
        self.assertEqual(first["ips"], [SERVER])
        self.assertFalse(first["expiring"])
        self.assertEqual(lan.cert_info()["fingerprint"], first["fingerprint"])        # bật lại không đổi chứng chỉ
        self.assertIn(f"https://{SERVER}:8443", "\n".join(self.out))
        with mock.patch.object(lan, "addresses", lambda: [("wlp1s0", "10.0.0.9")]):    # sang mạng khác
            lan.main(["enable"], say=self.out.append)
        self.assertEqual(lan.cert_info()["ips"], ["10.0.0.9"])
        lan.main(["disable"], say=self.out.append)
        self.assertFalse(lan.enabled())

    def test_docker_and_lab_interfaces_are_not_offered(self):
        data = [{"ifname": n, "addr_info": [{"local": ip}]} for n, ip in (
            ("lo", "127.0.0.1"), ("docker0", "172.17.0.1"), ("br-abc", "172.20.20.1"), ("wlp1s0", SERVER), ("ppp0", "8.8.4.4"))]
        run = mock.Mock(return_value=mock.Mock(stdout=json.dumps(data)))
        self.assertEqual(lan.addresses(run), [("wlp1s0", SERVER)])


@unittest.skipUnless(HAVE, "cần: pip install fastapi uvicorn httpx")
class TestThroughTheApp(unittest.TestCase):
    def setUp(self):
        from netauto import web, webdata
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "t.db")
        conn = auth.connect(self.path)
        webdata.ensure_all(conn)
        for name, role in (("an", "admin"), ("chi", "viewer")):
            auth.create_user(conn, name, PW, role, maintenance.now())
        conn.close()
        self.app = web.create_app(self.path, token="tok", auth_enabled=True)

        def from_phone(app):
            async def wrapped(s, receive, send):
                await app({**s, "client": (PHONE, 5000), "server": (SERVER, 8443)} if s["type"] == "http" else s, receive, send)
            return wrapped
        self.phone = TestClient(from_phone(lan.Gate(self.app)), base_url=f"https://{SERVER}:8443")
        self.bare = TestClient(from_phone(self.app), base_url=f"http://{SERVER}:8443")      # không qua cửa

    def tearDown(self):
        self.tmp.cleanup()

    def login(self, client, name="chi", pw=PW):
        return client.post("/api/login", json={"username": name, "password": pw})

    def test_rights_follow_the_account_not_the_device(self):
        r = self.login(self.phone)
        self.assertEqual(r.status_code, 200, r.text)
        for flag in ("secure", "httponly", "samesite=strict"):
            self.assertIn(flag, r.headers["set-cookie"].lower())
        self.assertEqual(self.phone.get("/api/me").json()["role"], "viewer")
        h = {"X-NetAuto-Token": "tok"}
        self.assertEqual(self.phone.post("/api/users/an/disable", headers=h).status_code, 403)
        self.assertEqual(self.login(self.phone, "an").status_code, 200)
        self.assertEqual(self.phone.post("/api/users/chi/disable", headers=h).status_code, 200)
        self.assertEqual(self.phone.post("/api/users/chi/enable").status_code, 403)        # vẫn cần mã của trang

    def test_without_the_door_other_hosts_still_cannot_log_in(self):
        self.assertEqual(self.login(self.bare).status_code, 403)
        fake = self.bare.post("/api/login", json={"username": "chi", "password": PW}, headers={"netauto_lan": "1", "netauto-lan": "1"})
        self.assertEqual(fake.status_code, 403)

    def test_a_guessing_device_cannot_lock_the_admin_out(self):
        for _ in range(lan.LOGIN_FAILS):
            self.assertEqual(self.login(self.phone, "an", "sai").status_code, 401)
        self.assertEqual(self.login(self.phone, "an").status_code, 429)
        local = TestClient(self.app, base_url="http://127.0.0.1:8000")
        r = self.login(local, "an")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("secure", r.headers["set-cookie"].lower())       # HTTP trên chính máy này

    def test_the_audit_log_says_which_device(self):
        self.login(self.phone)
        conn = sqlite3.connect(self.path)
        table = next(t for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%audit%'"))
        self.assertIn(PHONE, str(conn.execute(f"SELECT * FROM {table}").fetchall()))
        conn.close()

    def test_pages_are_not_cached_or_framed(self):
        r = self.phone.get("/")
        self.assertEqual((r.status_code, r.headers["cache-control"], r.headers["x-frame-options"]), (200, "no-store", "DENY"))


class TestPhoneLayout(unittest.TestCase):
    def test_narrow_screens(self):
        page = (ROOT / "src/netauto/static/index.html").read_text(encoding="utf-8")
        self.assertIn("grid-template-rows: auto 1fr", page)
        self.assertIn(".chgcols { grid-template-columns: minmax(0, 1fr); }", page)
        self.assertIn("nav.scrollLeft +=", page)


if __name__ == "__main__":
    unittest.main()

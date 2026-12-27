"""Ngày 69: triển khai cả mạng từ intent khi thiết bị còn trắng cấu hình.

Lớp đầu chạy TRỌN đường thật (collector, plan, apply trong tiến trình con, services, check, probe); chỉ lệnh `docker`
là giả (tests/fakelab/docker). Đó là bằng chứng rằng intent đủ để cấu hình cả mạng, không cần lab/configs/*.sh.
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from netauto import bringup, db, maintenance, webdata

ROOT = Path(__file__).resolve().parent.parent
FAKE = Path(__file__).resolve().parent / "fakelab"


def blank_state() -> dict:
    topo = yaml.safe_load((ROOT / "lab/topology.clab.yml").read_text(encoding="utf-8"))["topology"]
    links = [[*a.split(":"), *b.split(":")] for a, b in (x["endpoints"] for x in topo["links"])]
    nodes = {n: {"ifaces": {}, "vlans": {}, "frr": "", "fwd": 0, "files": {}, "dnsmasq": False, "leases": {}} for n in topo["nodes"]}
    for a, p, b, q in links:
        for n, i in ((a, p), (b, q)):
            nodes[n]["ifaces"][i] = {"up": True, "addrs": [], "mac": "aa", "parent": None}
    return {"nodes": nodes, "links": links}


class TestFromNothing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.state, self.db = self.dir / "state.json", str(self.dir / "t.db")
        self.state.write_text(json.dumps(blank_state()), encoding="utf-8")
        self.env = mock.patch.dict(os.environ, {"FAKELAB_STATE": str(self.state), "PATH": f"{FAKE}:{os.environ['PATH']}",
                                                "PYTHONPATH": str(ROOT / "src")})
        self.env.start()
        if shutil.which("docker") != str(FAKE / "docker"):            # tuyệt đối không để test này chạm lab thật
            self.env.stop()
            self.tmp.cleanup()
            self.fail("tests/fakelab/docker không chạy được (thiếu quyền thực thi?): chmod +x tests/fakelab/docker")
        self.cwd = os.getcwd()
        os.chdir(ROOT)
        conn = db.connect(self.db)
        webdata.ensure_all(conn)
        maintenance.open_window(conn, "x", bringup.BLANK_REASON, maintenance.ALL, 900)
        conn.close()
        self.out = []

    def tearDown(self):
        os.chdir(self.cwd)
        self.env.stop()
        self.tmp.cleanup()

    def run_it(self, *args):
        return bringup.main([*args, "--db", self.db, "--out-dir", str(self.dir), "--verify-timeout", "1"],
                            say=self.out.append, sleep=lambda s: None)

    def nodes(self):
        return json.loads(self.state.read_text(encoding="utf-8"))["nodes"]

    def test_blank_network_to_all_flows_up(self):
        before = self.nodes()
        self.assertEqual(self.run_it(), 2)                          # xem trước không đổi gì
        self.assertEqual(self.nodes(), before)
        self.assertEqual(self.run_it("--yes"), 0, "\n".join(self.out))
        text = "\n".join(self.out)
        self.assertIn("luồng thông 0/4 → 4/4", text)
        after = self.nodes()
        self.assertEqual(after["laptop-khach"]["ifaces"]["eth1"]["addrs"], ["192.168.30.100/24"])
        self.assertEqual(sorted(after["sw1"]["vlans"]["eth1"]), ["10", "30"])
        report = json.loads(next(self.dir.glob("bringup_*.json")).read_text(encoding="utf-8"))
        self.assertTrue(report["ok"])
        self.assertEqual((report["before"]["flows_up"], report["after"]["flows_up"]), (0, 4))
        self.assertGreater(report["applied_steps"], 50)
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT count(*) FROM maintenance WHERE closed_at IS NULL").fetchone()[0], 0)
        conn.close()
        self.assertEqual(self.run_it(), 0)                          # làm lại: không còn gì để làm


def view(up=4, findings=(), todo=None, blocked=()):
    return {"flows_up": up, "flows": 4, "bad_flows": [], "todo": todo or {}, "blocked": list(blocked), "findings": list(findings)}


class TestRollbackHonesty(TestFromNothing):
    """Chạy trọn `netauto.apply` thật, một bước bị hỏng giữa chừng, và lab giả không hiểu vài lệnh hoàn tác."""
    test_blank_network_to_all_flows_up = None

    def test_a_rollback_with_failed_commands_is_never_called_restored(self):
        with mock.patch.dict(os.environ, {"FAKELAB_FAIL": "addr add 192.168.99.10/24"}):
            cp = subprocess.run([sys.executable, "-m", "netauto.apply", "--yes", "--verify-timeout", "1", "--db", self.db,
                                 "--audit-db", self.db], capture_output=True, text=True)
        self.assertEqual(cp.returncode, 4, cp.stdout + cp.stderr)
        self.assertIn("HOÀN TÁC CHƯA TRỌN", cp.stdout)
        self.assertNotIn("ĐÃ KHÔI PHỤC", cp.stdout)
        conn = sqlite3.connect(self.db)
        result, detail = conn.execute("SELECT result, detail FROM audit ORDER BY id DESC LIMIT 1").fetchone()
        conn.close()
        detail = json.loads(detail)
        self.assertEqual((result, detail["recovered"]), ("HOÀN TÁC CHƯA TRỌN", False))
        self.assertTrue(any(not u["ok"] for u in detail["undo"]))
        self.assertTrue(any("lệnh hoàn tác lỗi" in p for p in detail["problems"]))


class TestHonesty(unittest.TestCase):
    """Không báo thành công khi chưa kiểm chứng xong."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db, self.out, self.ran = os.path.join(self.tmp.name, "t.db"), [], []

    def tearDown(self):
        self.tmp.cleanup()

    def go(self, views, apply=(0, "  XONG   a\n"), services=0, args=("--yes",)):
        left = list(views)

        def run_apply(node, path):
            self.ran.append("apply")
            return apply

        def up(intent, say):
            self.ran.append("services")
            return services
        flow = SimpleNamespace(received=5, loss_pct=0, rtt_avg=0.1, src="a", dst="b")
        return bringup.main([*args, "--db", self.db, "--out-dir", self.tmp.name, "--verify-timeout", "0"], say=self.out.append,
                            look=lambda: left.pop(0) if len(left) > 1 else left[0], probe=lambda: [flow], run_apply=run_apply,
                            services_up=up, sleep=lambda s: None)

    def open_windows(self):
        conn = sqlite3.connect(self.db)
        n = conn.execute("SELECT count(*) FROM maintenance WHERE closed_at IS NULL").fetchone()[0]
        conn.close()
        return n

    def test_one_flow_still_down_is_not_a_success(self):
        self.assertEqual(self.go([view(0), view(3)]), 1)
        self.assertIn("CHƯA ĐẠT", "\n".join(self.out))
        self.assertEqual(self.open_windows(), 1)                    # còn dở: đừng báo động dồn dập

    def test_flows_up_but_config_still_differs_is_not_a_success(self):
        self.assertEqual(self.go([view(0), view(4, findings=["srv: dnsmasq không chạy"])]), 1)
        self.assertIn("dnsmasq không chạy", "\n".join(self.out))

    def test_a_failed_step_stops_before_dhcp(self):
        self.assertEqual(self.go([view(0)], apply=(4, "  LỖI    bridge br0\n")), 4)
        self.assertEqual(self.ran, ["apply"])
        self.assertEqual(self.go([view(0)], services=4), 4)

    def test_missing_hardware_is_reported_not_attempted(self):
        self.assertEqual(self.go([view(0, blocked=["sw1 eth9: cổng không tồn tại"])]), 3)
        self.assertEqual(self.ran, [])

    def test_preview_never_runs_anything(self):
        self.assertEqual(self.go([view(0)], args=()), 2)
        self.assertEqual((self.ran, self.go([view(4)], args=())), ([], 0))

    def test_every_run_is_audited(self):
        self.go([view(0), view(4)])
        self.go([view(0), view(3)])
        conn = sqlite3.connect(self.db)
        table = next(t for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%audit%'"))
        text = str(conn.execute(f"SELECT * FROM {table}").fetchall())
        conn.close()
        self.assertIn("'TRIỂN KHAI TỪ INTENT'", text)
        self.assertIn("'TRIỂN KHAI TỪ INTENT LỖI'", text)

    def test_the_audit_names_the_person_at_the_terminal_and_the_real_duration(self):
        env = {k: v for k, v in os.environ.items() if k != "NETAUTO_ACTOR"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("getpass.getuser", return_value="tuananh"), \
                mock.patch("time.monotonic", side_effect=(x * 10.0 for x in range(1000))):
            self.go([view(0), view(4)])
        conn = sqlite3.connect(self.db)
        actor, took = conn.execute("SELECT actor, duration_s FROM audit WHERE result = 'TRIỂN KHAI TỪ INTENT'").fetchone()
        conn.close()
        self.assertEqual(actor, "tuananh")
        self.assertGreater(took, 0)

    def test_only_its_own_windows_are_closed(self):
        conn = db.connect(self.db)
        maintenance.ensure_schema(conn)
        maintenance.open_window(conn, "an", "thay dây", maintenance.ALL, 900)
        conn.close()
        self.assertEqual(self.go([view(0), view(4)]), 0)
        self.assertEqual(self.open_windows(), 1)


class TestLabScript(unittest.TestCase):
    def setUp(self):
        text = (ROOT / "scripts/lab.sh").read_text(encoding="utf-8")
        self.body = re.search(r"^  blank\)(.*?);;", text, re.S | re.M).group(1)

    def test_blank_lab_gets_no_handwritten_config(self):
        code = "\n".join(line.split(" #")[0] for line in self.body.splitlines())
        self.assertNotIn("setup.sh", code)
        self.assertIn("containerlab deploy", code)

    def test_monitoring_is_told_before_the_lab_goes_away_and_stays_quiet(self):
        self.assertLess(self.body.index("maintenance start"), self.body.index("containerlab destroy"))
        self.assertIn(f'--reason "{bringup.BLANK_REASON}"', self.body)
        self.assertNotIn("window_start", self.body)                 # window_start tự đóng khi script thoát


if __name__ == "__main__":
    unittest.main()

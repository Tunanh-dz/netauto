"""Gói 2 (28/12): trạng thái và số liệu nói đúng thứ đã đo."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from netauto import db, service, webdata

PAGE = (Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html").read_text(encoding="utf-8")


def fn(name):
    return re.search(r"\nfunction " + name + r"\(.*?\n}(?=\n)|\nfunction " + name + r"\([^\n]*}(?=\n)", PAGE, re.S).group(0)


class TestHolder(unittest.TestCase):
    """Hỏi bộ tự khắc phục có chạy không mà KHÔNG xin khóa của nó."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = self.tmp.name + "/a.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_running_only_while_the_lock_is_held(self):
        self.assertEqual(service.holder(self.db, "remediation")["state"], "stopped")
        with service.InstanceLock(self.db, "remediation"):
            self.assertEqual(service.holder(self.db, "remediation")["state"], "running")
            self.assertEqual(service.holder(self.db)["state"], "stopped")                    # khóa của giám sát là khóa khác
        self.assertEqual(service.holder(self.db, "remediation")["state"], "stopped")

    def test_unreadable_table_is_unknown_not_stopped(self):
        with service.InstanceLock(self.db, "remediation"):
            pass
        self.assertEqual(service.holder(self.db, "remediation", locks="/khong/co")["state"], "unknown")

    def test_asking_never_takes_the_lock(self):
        import inspect
        self.assertNotIn("flock(", inspect.getsource(service.holder))


class TestSelfFix(unittest.TestCase):
    def ask(self, monitor="alive", svc="running", breaker=False, windows=(), on=True):
        return webdata.self_fix(monitor, {"state": svc, "pid": 1}, breaker, list(windows), {"on": on})

    def test_forest_takes_part_only_when_everything_runs(self):
        self.assertTrue(self.ask()["rf_active"])
        for over in ({"monitor": "dead"}, {"svc": "stopped"}, {"on": False}):
            self.assertFalse(self.ask(**over)["rf_active"], over)
        self.assertIsNone(self.ask(svc="unknown")["rf_active"])
        self.assertTrue(self.ask(svc="stopped")["rf_compatible"])                            # khớp mạng nhưng không tham gia

    def test_policy(self):
        self.assertTrue(self.ask()["policy_allows"])
        self.assertFalse(self.ask(breaker=True)["policy_allows"])
        self.assertFalse(self.ask(monitor="stopped")["policy_allows"])
        self.assertFalse(self.ask(windows=[{"nodes": "*"}])["policy_allows"])
        part = self.ask(windows=[{"nodes": "r1"}])
        self.assertTrue(part["policy_allows"])
        self.assertIn("r1", part["policy_note"])

    def test_status_carries_it(self):
        with tempfile.TemporaryDirectory() as d:
            conn = db.connect(d + "/a.db")
            webdata.ensure_all(conn)
            got = webdata.overview(conn, db_path=d + "/a.db")["self_fix"]
            conn.close()
        self.assertEqual((got["service"], got["policy_allows"], got["rf_active"]), ("stopped", False, False))


@unittest.skipUnless(shutil.which("node"), "cần node")
class TestKinds(unittest.TestCase):
    def test_a_fix_is_named_after_its_flow_measurement(self):
        out = "x\n--- KIỂM CHỨNG (chờ tối đa 30 giây) ---\n  %s luồng thông, không luồng nào xấu đi.\n"
        js = fn("fixFacts") + fn("fixedKind") + "\nconsole.log(JSON.stringify(%s.map(fixedKind)))" % json.dumps([out % "4/4", out % "0/4", out % "2/4", "không có số đo"])
        got = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(got), ["fixed", "fixedpart", "fixedpart", "fixedcfg"])


class TestPage(unittest.TestCase):
    def test_not_through_is_not_called_a_failure(self):
        row = re.search(r"  fixedpart: \[.*", PAGE).group(0)
        self.assertIn("Không phải sửa thất bại", row)
        self.assertNotIn('"ok"', row)
        self.assertIn('["part", "Chưa thông hết"]', PAGE)

    def test_old_numbers_never_look_current(self):
        for name in ("nodeState", "laneState"):
            self.assertIn('if (staleInfo()) return "na"', fn(name))
        self.assertIn('value: "Chưa rõ"', fn("renderOverviewKpis"))
        self.assertIn("staleInfo()", fn("renderHealth"))
        self.assertIn("!staleInfo()", fn("renderDhcp"))

    def test_the_lab_time_is_named_for_what_it_measures(self):
        self.assertNotIn("ạng khỏe lại sau", PAGE)
        self.assertNotIn("giây: mạng khỏe lại", PAGE)

    def test_account_changes_ask_first(self):
        js = fn("userRow")
        self.assertEqual(js.count("askFirst("), 2)
        self.assertIn("sel.value = u.role;", js)

    def test_long_list_is_paged_and_searchable(self):
        self.assertIn("shown.slice(from, from + fxView.size)", fn("renderFixes"))
        self.assertIn('id="fx-find"', PAGE)
        self.assertNotIn("remediations?limit=200", PAGE)


if __name__ == "__main__":
    unittest.main()

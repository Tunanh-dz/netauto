"""Gói 1 (28/12): việc đổi mạng chạy từ web để lại dấu vết trên máy chủ; bản xem trước cũ không áp dụng được."""
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from netauto import db, webdata, webops

try:
    from fastapi.testclient import TestClient
    HAVE = True
except ImportError:
    HAVE = False
PAGE = (Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html").read_text(encoding="utf-8")


def fn(name):
    m = re.search(r"\n(?:function|async function) " + name + r"\(.*?(?=\n(?:function|var|//|async) )", PAGE, re.S)
    return m.group(0)


class TestLog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "t.db")
        self.conn = db.connect(self.db)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_a_run_cut_by_a_restart_is_unknown_never_success(self):
        t = webops.Tracker(lambda: db.connect(self.db), "lan-1")
        t.begin("add", "Thêm phòng Kho", "web:admin")
        self.assertEqual(t.view(self.conn)["running"]["title"], "Thêm phòng Kho")
        after = webops.Tracker(lambda: db.connect(self.db), "lan-2").view(self.conn)
        self.assertIsNone(after["running"])
        self.assertEqual(after["last"]["state"], "unknown")
        self.assertIn("chưa rõ kết quả", after["last"]["message"])

    def test_the_result_kept_is_the_one_returned(self):
        t = webops.Tracker(lambda: db.connect(self.db), "a")
        op = t.begin("remove", "Xóa phòng", "web:admin")
        t.end("partial", "CHƯA hoàn tất", {"ok": False, "partial": True, "steps": [{"label": "x", "ok": True}]})
        got = webops.get(self.conn, op, "a")
        self.assertEqual((got["state"], got["result"]["partial"]), ("partial", True))
        self.assertIsNone(webops.get(self.conn, 99, "a"))

    def test_lock_still_works_when_the_database_cannot_be_written(self):
        def broken():
            raise OSError("đầy đĩa")
        t = webops.Tracker(broken, "a")
        self.assertIsNone(t.begin("add", "x", "web:a"))
        self.assertEqual(t.now["state"], "running")
        t.end("ok", "")
        self.assertIsNone(t.now)

    def test_states_follow_what_the_run_reported(self):
        self.assertEqual([webops.state_of(x) for x in ({"ok": True}, {"ok": False, "partial": True}, {"ok": False})], ["ok", "partial", "failed"])

    def test_sync_code_ignores_items_that_are_already_right(self):
        add = {"node": "r1", "action": "add", "kind": "addr", "target": "eth1", "command": "ip a"}
        ok = {"node": "r1", "action": "ok", "kind": "port-up", "target": "eth2"}
        self.assertEqual(webops.sync_fingerprint({"items": [add, ok]}), webops.sync_fingerprint({"items": [add]}))
        self.assertNotEqual(webops.sync_fingerprint({"items": [add]}), webops.sync_fingerprint({"items": [{**add, "node": "r2"}]}))


@unittest.skipUnless(HAVE, "cần: pip install fastapi uvicorn httpx")
class TestSync(unittest.TestCase):
    def setUp(self):
        from netauto import web
        self.tmp = tempfile.TemporaryDirectory()
        path = os.path.join(self.tmp.name, "t.db")
        conn = db.connect(path)
        webdata.ensure_all(conn)
        conn.close()
        test = self
        self.items, self.applied = [{"node": "r1", "action": "add", "kind": "addr", "target": "eth1", "command": "ip a"}], []

        class Runner:
            def run_plan_json(self, node):
                return 2, json.dumps({"items": test.items, "summary": {}, "devices": []})

            def run_apply(self, node, db_path):
                test.applied.append(node)
                return 0, "HỘI TỤ"
        self.c = TestClient(web.create_app(path, token="t", runner=Runner()), base_url="http://127.0.0.1:8000")

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, path, body):
        return self.c.post(path, json=body, headers={"X-NetAuto-Token": "t"})

    def test_a_stale_plan_is_refused_and_a_fresh_one_runs(self):
        from unittest import mock
        with mock.patch("netauto.web.risk.assess_plan", return_value={"level": "low"}):
            sha = self.post("/api/plan", {"node": None, "structured": True}).json()["plan_sha"]
        self.items[0] = {**self.items[0], "target": "eth9"}
        r = self.post("/api/apply", {"confirm": True, "plan_sha": sha})
        self.assertEqual((r.status_code, self.applied), (409, []))
        self.items[0] = {**self.items[0], "target": "eth1"}
        self.assertEqual(self.post("/api/apply", {"confirm": True, "plan_sha": sha}).status_code, 200)
        self.assertEqual(self.applied, [None])
        self.assertEqual(self.c.get("/api/status").json()["operation"]["last"]["kind"], "sync")


class TestPage(unittest.TestCase):
    def test_adding_and_removing_are_separate_jobs(self):
        self.assertIn('data-dept="add"', PAGE)
        self.assertIn('data-dept="remove"', PAGE)
        self.assertNotIn('setFlow("add"', fn("drFinish") + fn("previewRemoval"))
        self.assertNotIn('"remove"', fn("dpFinish"))

    def test_confirm_sends_what_was_asked_not_what_is_in_the_form_now(self):
        js = PAGE[PAGE.index("function initDepartment()"):PAGE.index("// ---- 32F")]
        self.assertIn("asked = dpValues()", js)
        self.assertNotIn("dpPlanned = dpValues()", js)
        self.assertIn("plan_sha: d.plan_sha", js)

    def test_every_late_answer_is_checked(self):
        for name, key in (("runPlan", "seq.plan"), ("previewRemoval", "seq.dr")):
            self.assertIn("mine !== " + key, fn(name))
        self.assertGreaterEqual(fn("aiAsk").count("seq[key] !== mine"), 2)
        self.assertGreaterEqual(PAGE.count('mine !== seq["in"]'), 4)
        self.assertGreaterEqual(PAGE.count("mine !== seq.dp"), 2)

    def test_changes_only_go_through_the_lock(self):
        for path in ("/api/department", "/api/department/remove", "/api/intent/load", "/api/apply"):
            self.assertNotIn(f'postJSON("{path}"', PAGE)
            self.assertIn(f'"{path}", ', PAGE)
        self.assertIn("if (opLocked()) return;", fn("runChange"))

    def test_a_lost_connection_is_not_called_a_failure(self):
        self.assertIn("e.status && e.status < 500", fn("runChange"))
        self.assertIn("chưa rõ kết quả", fn("drawOpBar"))

    def test_waiting_for_the_assistant_can_be_cancelled_and_is_limited(self):
        js = fn("aiAsk")
        for x in ("Hủy chờ", "Đã chờ", "tối đa", "ctl.abort()"):
            self.assertIn(x, js)


if __name__ == "__main__":
    unittest.main()

"""Ngày 36: dữ liệu web cho "Cách khắc phục" và cảnh báo sự cố mới trên mọi tab (chỉ đọc)."""
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    HAVE = True
except ImportError:
    HAVE = False

from netauto import db, service, webdata

NOW = "2026-01-02T12:00:00+07:00"
T_NOW = datetime.fromisoformat(NOW)
FIXTURE = str(Path(__file__).resolve().parent / "fixtures" / "network_base.yml")


def ago(seconds):
    return (T_NOW - timedelta(seconds=seconds)).isoformat(timespec="seconds")


def make_conn():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, taken_at TEXT, "
                 "devices INTEGER, reachable INTEGER, errors INTEGER, data TEXT)")
    webdata.ensure_all(conn)
    return conn


def add(conn, node, check, kind, opened_ago=100, closed_ago=None, severity="critical", message="m",
        scope="10", root_id=None):
    cur = conn.execute(
        "INSERT INTO incidents (node, check_code, severity, kind, message, opened_at, opened_snapshot, "
        "closed_at, close_reason, scope, root_id) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
        (node, check, severity, kind, message, ago(opened_ago),
         None if closed_ago is None else ago(closed_ago), None if closed_ago is None else "resolved",
         scope, root_id))
    conn.commit()
    return cur.lastrowid


def advice(conn, incident_id):
    return webdata.incident_advice(conn, incident_id, now=NOW, intent_path=FIXTURE)


class TestIncidentAdvice(unittest.TestCase):
    def test_unknown_incident_gives_none(self):
        self.assertIsNone(advice(make_conn(), 999))

    def test_open_extra_vlan_needs_approval_and_says_why_it_was_skipped(self):
        conn = make_conn()
        i = add(conn, "sw1", "switch.trunk", "extra", severity="warning",
                message="trunk eth1 có VLAN 50 thừa", scope="50")
        a = advice(conn, i)
        self.assertEqual(a["incident"]["id"], i)
        self.assertEqual(a["incident"]["node"], "sw1")
        self.assertEqual(a["label"], "approve")
        self.assertEqual(a["decision"]["action"], "skip")
        self.assertIn("danh sách tự sửa", a["decision"]["why"])
        self.assertTrue(any("--prune" in (s.get("cmd") or "") for s in a["steps"]))

    def test_open_whitelisted_incident_old_enough_will_be_fixed(self):
        conn = make_conn()
        i = add(conn, "r1", "router.subinterface", "down", opened_ago=100)
        a = advice(conn, i)
        self.assertEqual(a["label"], "auto")
        self.assertEqual(a["decision"]["action"], "fix")

    def test_closed_incident_has_advice_but_no_live_decision(self):
        conn = make_conn()
        i = add(conn, "r1", "router.subinterface", "down", opened_ago=100, closed_ago=50)
        a = advice(conn, i)
        self.assertEqual(a["label"], "auto")
        self.assertIsNone(a["decision"])
        self.assertFalse(a["incident"]["open"])

    def test_symptom_has_no_decision_of_its_own(self):
        conn = make_conn()
        root = add(conn, "r1", "router.subinterface", "down")
        s = add(conn, "r2", "router.route", "missing", root_id=root)
        a = advice(conn, s)
        self.assertEqual(a["label"], "symptom")
        self.assertIsNone(a["decision"])
        self.assertEqual(a["incident"]["root_id"], root)

    def test_says_the_fixer_is_paused_when_the_monitor_is_not_running(self):
        conn = make_conn()                                  # chưa có heartbeat: giám sát chưa từng chạy
        a = advice(conn, add(conn, "r1", "router.subinterface", "down"))
        self.assertIn("giám sát", a["paused"])

    def test_not_paused_while_the_monitor_beats(self):
        conn = make_conn()
        service.beat(conn, 1, ago(3), 5)
        a = advice(conn, add(conn, "r1", "router.subinterface", "down"))
        self.assertIsNone(a["paused"])

    def test_json_ready(self):
        conn = make_conn()
        json.dumps(advice(conn, add(conn, "sw1", "switch.access", "extra", scope="50")))


class TestEventLabel(unittest.TestCase):
    def test_each_event_card_carries_its_label(self):
        conn = make_conn()
        add(conn, "sw1", "switch.trunk", "extra", scope="50")
        add(conn, "r1", "router.subinterface", "down")
        events = webdata.incident_events(conn, now=NOW, intent_path=FIXTURE)["events"]
        self.assertEqual({e["check_code"]: e["label"] for e in events},
                         {"switch.trunk": "approve", "router.subinterface": "auto"})


class TestLatestOpen(unittest.TestCase):
    def test_no_open_incident(self):
        conn = make_conn()
        add(conn, "r1", "router.subinterface", "down", closed_ago=10)
        self.assertIsNone(webdata.overview(conn, NOW)["latest_open"])

    def test_newest_open_root_for_the_alert_on_every_tab(self):
        conn = make_conn()
        old = add(conn, "r1", "router.subinterface", "down", opened_ago=300)
        new = add(conn, "sw1", "switch.trunk", "extra", opened_ago=20, severity="warning",
                  message="trunk eth1 có VLAN 50 thừa", scope="50")
        add(conn, "r2", "router.route", "missing", opened_ago=5, root_id=old)      # triệu chứng: không tính
        got = webdata.overview(conn, NOW)["latest_open"]
        self.assertEqual(got["id"], new)
        self.assertEqual((got["node"], got["severity"], got["message"]),
                         ("sw1", "warning", "trunk eth1 có VLAN 50 thừa"))


@unittest.skipUnless(HAVE, "cần: pip install fastapi uvicorn httpx")
class TestAdviceApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = os.path.join(self.tmp.name, "t.db")
        conn = db.connect(path)
        conn.execute("CREATE TABLE IF NOT EXISTS snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, taken_at TEXT, "
                     "devices INTEGER, reachable INTEGER, errors INTEGER, data TEXT)")
        webdata.ensure_all(conn)
        self.id = add(conn, "sw1", "switch.trunk", "extra", scope="50")
        conn.close()
        from netauto import web
        self.client = TestClient(web.create_app(path, intent_path=FIXTURE))

    def tearDown(self):
        self.tmp.cleanup()

    def test_answers_with_label_and_steps(self):
        r = self.client.get(f"/api/incidents/{self.id}/advice")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["label"], "approve")
        self.assertTrue(body["steps"])

    def test_unknown_incident_is_404(self):
        self.assertEqual(self.client.get("/api/incidents/99999/advice").status_code, 404)

    def test_read_only(self):
        self.assertEqual(self.client.post(f"/api/incidents/{self.id}/advice").status_code, 405)


if __name__ == "__main__":
    unittest.main()

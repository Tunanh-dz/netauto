"""Ngày 62: web không được chậm dần khi lịch sử sự cố dài ra, và trang không được gọi chồng khi máy chủ chậm."""
import sqlite3
import unittest
from pathlib import Path

from netauto import incidents, probe, webdata

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"

OLD_INCIDENTS = """CREATE TABLE incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT, node TEXT NOT NULL, check_code TEXT NOT NULL, severity TEXT NOT NULL,
    kind TEXT NOT NULL, message TEXT NOT NULL, opened_at TEXT NOT NULL, opened_snapshot INTEGER NOT NULL,
    closed_at TEXT, closed_snapshot INTEGER)"""


def plan_of(conn, sql, args=()):
    return " | ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, args))


class TestIndexes(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)

    def test_open_event_query_looks_up_symptoms_by_index(self):
        """Tìm triệu chứng của một sự cố phải tra chỉ mục, không quét cả bảng cho từng sự cố."""
        webdata.ensure_all(self.conn)
        plan = plan_of(self.conn, f"SELECT id FROM incidents WHERE {webdata._IS_ROOT} AND {webdata._EVENT_OPEN}")
        self.assertIn("ix_incidents_root", plan)

    def test_probes_of_one_snapshot_use_an_index(self):
        webdata.ensure_all(self.conn)
        plan = plan_of(self.conn, "SELECT src, dst FROM probes WHERE snapshot_id = ?", (1,))
        self.assertIn("ix_probes_snapshot", plan)

    def test_very_old_database_is_upgraded_then_indexed(self):
        """CSDL cũ chưa có cột root_id: phải thêm cột trước rồi mới tạo chỉ mục, và không mất dữ liệu."""
        self.conn.execute(OLD_INCIDENTS)
        self.conn.execute("INSERT INTO incidents (node, check_code, severity, kind, message, opened_at, opened_snapshot) "
                          "VALUES ('r1', 'router.uplink', 'critical', 'down', 'eth2', '2026-12-01T00:00:00+07:00', 1)")
        incidents.ensure_schema(self.conn)
        names = {r[1] for r in self.conn.execute("PRAGMA index_list(incidents)")}
        self.assertIn("ix_incidents_root", names)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0], 1)

    def test_schema_can_run_again_and_again(self):
        """Web gọi ensure_all ở mỗi yêu cầu: chạy lại không được lỗi, không tạo thêm chỉ mục."""
        for _ in range(3):
            incidents.ensure_schema(self.conn)
            probe.ensure_schema(self.conn)
        self.assertEqual(len(list(self.conn.execute("PRAGMA index_list(incidents)"))), 1)
        self.assertEqual(len(list(self.conn.execute("PRAGMA index_list(probes)"))), 1)


class TestPage(unittest.TestCase):
    def setUp(self):
        self.html = PAGE.read_text(encoding="utf-8")

    def body(self, name, length=900):
        start = self.html.index("function " + name)
        return self.html[start:start + length]

    def test_timer_waits_for_the_previous_refresh(self):
        self.assertIn("setInterval(tick, REFRESH_MS)", self.html)
        self.assertIn("refreshBusy", self.body("tick()"))

    def test_busy_flag_is_released_on_success_and_on_error(self):
        self.assertGreaterEqual(self.body("refresh()", 1200).count("refreshBusy--"), 2)

    def test_a_stuck_request_does_not_freeze_the_page_forever(self):
        self.assertIn("REFRESH_STUCK_MS", self.body("tick()"))

    def test_changing_tab_still_refreshes_at_once(self):
        self.assertIn('addEventListener("hashchange", function () { applyHashView(); showTab(); refresh(); })', self.html)

    def test_incident_tab_says_it_is_loading(self):
        self.assertIn("Đang tải danh sách sự cố", self.body("evSetView"))


if __name__ == "__main__":
    unittest.main()

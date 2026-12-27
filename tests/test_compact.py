"""Ngày 58b: snapshot lưu nén; lệnh nén snapshot cũ không làm mất hay đổi dữ liệu."""
import json
import os
import tempfile
import unittest
from unittest import mock
import zlib
from pathlib import Path

from netauto import audit, compact, dataset, db, probe, rca_live, service
from netauto.intent import load_intent
from test_monitor_services import full_snapshot

ROOT = Path(__file__).resolve().parent.parent
INTENT = load_intent(str(ROOT / "intent" / "network.yml"))


def legacy_insert(conn, data: dict) -> int:
    """Ghi kiểu cũ (trước ngày 58b): chuỗi JSON."""
    cur = conn.execute("INSERT INTO snapshots (taken_at, devices, reachable, errors, data) VALUES (?, ?, ?, ?, ?)",
                       (data["taken_at"], len(data["devices"]), 1, 0, json.dumps(data, ensure_ascii=False)))
    conn.commit()
    return cur.lastrowid


def snap(i: int) -> dict:
    s = full_snapshot()
    s["taken_at"] = f"2026-12-20T10:{i // 60:02d}:{i % 60:02d}+07:00"
    return s


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "t.db")
        self.conn = db.connect(self.path)
        self.audit = []

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def record(self, db_path, result, detail):
        self.audit.append((result, detail))
        return len(self.audit)

    def run_main(self, *args, **kw):
        lines = []
        code = compact.main(["--db", self.path, *args], record=self.record, say=lines.append, **kw)
        return code, "\n".join(lines)

    def raw(self):
        return self.conn.execute("SELECT id, taken_at, typeof(data), data FROM snapshots ORDER BY id").fetchall()


class TestStorage(Base):
    def test_new_snapshots_are_stored_compressed_and_read_back_equal(self):
        s = snap(1)
        sid = db.save_snapshot(self.conn, s)
        kind, size = self.conn.execute("SELECT typeof(data), length(data) FROM snapshots WHERE id = ?",
                                       (sid,)).fetchone()
        self.assertEqual(kind, "blob")
        self.assertLess(size, len(json.dumps(s, ensure_ascii=False).encode()) / 3)
        self.assertEqual(db.latest_snapshot(self.conn), s)

    def test_old_text_snapshots_still_read(self):
        s = snap(2)
        legacy_insert(self.conn, s)
        self.assertEqual(db.latest_snapshot(self.conn), s)
        self.assertEqual(db.decode_data(json.dumps(s)), s)

    def test_readers_of_the_ai_work_on_a_mix_of_old_and_new_rows(self):
        probe.ensure_schema(self.conn)
        a = legacy_insert(self.conn, snap(1))
        b = db.save_snapshot(self.conn, snap(2))
        win = dataset.window(self.conn, {"before_snapshot": 0, "restored_at": "2026-12-21T00:00:00+07:00"})
        self.assertEqual([(sid, data) for sid, _, data in win], [(a, snap(1)), (b, snap(2))])
        with mock.patch("netauto.dataset.round_complete", return_value=True):      # snapshot rút gọn của test: không có đủ thiết bị
            steps = rca_live.steps_from(self.conn, INTENT, a)
        self.assertEqual([sid for sid, _ in steps], [a, b])
        self.assertEqual(steps[0][1], steps[1][1])


class TestCompress(Base):
    def fill(self, n_old=5, n_new=2):
        for i in range(n_old):
            legacy_insert(self.conn, snap(i))
        for i in range(n_new):
            db.save_snapshot(self.conn, snap(100 + i))

    def test_dry_run_changes_nothing(self):
        self.fill()
        before = self.raw()
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(self.raw(), before)
        self.assertIn("Snapshot chưa nén: 5", out)
        self.assertIn("--yes", out)
        self.assertEqual(self.audit, [])

    def test_compress_keeps_ids_times_and_content(self):
        self.fill()
        before = [(sid, t, db.decode_data(d)) for sid, t, _, d in self.raw()]
        code, out = self.run_main("--yes", "--batch", "2")
        self.assertEqual(code, 0, out)
        after = self.raw()
        self.assertEqual({k for _, _, k, _ in after}, {"blob"})
        self.assertEqual([(sid, t, db.decode_data(d)) for sid, t, _, d in after], before)
        self.assertEqual(self.audit[0][0], "NÉN SNAPSHOT")
        self.assertEqual(self.audit[0][1]["rows"], 5)
        self.assertLess(self.audit[0][1]["bytes_after"], self.audit[0][1]["bytes_before"])

    def test_running_again_does_nothing(self):
        self.fill()
        self.run_main("--yes")
        code, out = self.run_main("--yes")
        self.assertEqual(code, 0)
        self.assertIn("Không còn snapshot nào chưa nén", out)
        self.assertEqual(len(self.audit), 1)

    def test_a_row_that_does_not_round_trip_is_never_overwritten(self):
        self.fill(n_old=3, n_new=0)
        before = self.raw()
        real = zlib.decompress
        compact.zlib.decompress = lambda b: b"hong"
        try:
            with self.assertRaises(ValueError):
                compact.compress_batch(self.conn)
        finally:
            compact.zlib.decompress = real
        self.assertEqual(self.raw(), before)


class TestVacuum(Base):
    def setUp(self):
        super().setUp()
        for i in range(300):
            legacy_insert(self.conn, snap(i))

    def test_vacuum_gives_space_back(self):
        size = os.path.getsize(self.path)
        code, out = self.run_main("--yes", "--vacuum")
        self.assertEqual(code, 0, out)
        self.assertLess(os.path.getsize(self.path), size / 2)
        self.assertEqual([r for r, _ in self.audit], ["NÉN SNAPSHOT", "THU GỌN CSDL"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM snapshots").fetchone()[0], 300)

    def test_vacuum_refused_while_the_monitor_runs(self):
        with service.InstanceLock(self.path):
            code, out = self.run_main("--yes", "--vacuum")
        self.assertEqual(code, compact.EXIT_REFUSED)
        self.assertIn("netauto-monitor", out)
        self.assertEqual([r for r, _ in self.audit], ["NÉN SNAPSHOT"])      # nén vẫn xong, chỉ không thu gọn

    def test_vacuum_refused_without_room(self):
        code, out = self.run_main("--yes", "--vacuum", disk_free=lambda p: 10 * 2 ** 20)
        self.assertEqual(code, compact.EXIT_REFUSED)
        self.assertIn("cần khoảng", out)

    def test_the_locks_are_given_back(self):
        self.run_main("--yes", "--vacuum")
        with service.InstanceLock(self.path):            # monitor khởi động lại được ngay
            pass


class TestAuditReal(Base):
    def test_real_audit_entry_keeps_the_chain(self):
        legacy_insert(self.conn, snap(1))
        code = compact.main(["--db", self.path, "--yes"], say=lambda s: None)
        self.assertEqual(code, 0)
        c = audit.connect(self.path)
        try:
            row = c.execute("SELECT result, detail FROM audit ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(row["result"], "NÉN SNAPSHOT")
            self.assertEqual(json.loads(row["detail"])["rows"], 1)
            self.assertEqual(audit.verify(c), (True, None, ""))
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()

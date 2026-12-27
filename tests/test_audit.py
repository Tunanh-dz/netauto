import json
import os
import tempfile
import threading
import unittest
from unittest import mock

from netauto import audit
from netauto.intent import INTENT_PATH


def entry(result="THÀNH CÔNG", code=0, detail=None):
    return audit.new_entry(INTENT_PATH, {"r1"}, False, result, code, 1.234, detail or {"steps": []})


class TestAudit(unittest.TestCase):
    def setUp(self):
        self.conn = audit.connect(":memory:")

    def test_chain_of_records_is_valid(self):
        for r in ("THÀNH CÔNG", "HOÀN TÁC", "TỪ CHỐI"):
            audit.record(self.conn, entry(r))
        self.assertEqual(audit.verify(self.conn), (True, None, ""))

    def test_first_record_links_to_genesis(self):
        audit.record(self.conn, entry())
        row = self.conn.execute("SELECT prev_hash FROM audit WHERE id = 1").fetchone()
        self.assertEqual(row["prev_hash"], audit.GENESIS)

    def test_edited_record_is_detected(self):
        for _ in range(3):
            audit.record(self.conn, entry())
        self.conn.execute("UPDATE audit SET result = 'ĐÃ SỬA' WHERE id = 2")
        ok, bad_id, reason = audit.verify(self.conn)
        self.assertEqual((ok, bad_id), (False, 2))
        self.assertIn("sửa", reason)

    def test_two_writers_at_once_do_not_fork_the_chain(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.db")
            audit.connect(path).close()

            def write():
                c = audit.connect(path)
                for _ in range(15):
                    audit.record(c, entry())
                c.close()
            threads = [threading.Thread(target=write) for _ in range(4)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            c = audit.connect(path)
            self.assertEqual(c.execute("SELECT count(*) FROM audit").fetchone()[0], 60)
            self.assertTrue(audit.verify(c)[0])
            c.close()

    def test_deleted_middle_record_is_detected(self):
        for _ in range(3):
            audit.record(self.conn, entry())
        self.conn.execute("DELETE FROM audit WHERE id = 2")
        ok, bad_id, reason = audit.verify(self.conn)
        self.assertEqual((ok, bad_id), (False, 3))
        self.assertIn("xóa", reason)

    def test_entry_fields(self):
        e = audit.new_entry(INTENT_PATH, None, True, "HOÀN TÁC", 4, 2.345, {"a": "ă"})
        self.assertEqual(len(e["intent_sha"]), 12)
        self.assertEqual((e["nodes"], e["prune"], e["duration_s"]), ("tất cả", 1, 2.35))
        self.assertTrue(e["actor"])
        self.assertEqual(json.loads(e["detail"]), {"a": "ă"})

    def test_unwritable_location_fails_before_any_change(self):
        with self.assertRaises(OSError):
            audit.connect("/proc/netauto-khong-ghi-duoc/audit.db")


    def test_actor_comes_from_environment_when_set(self):
        with mock.patch.dict(os.environ, {"NETAUTO_ACTOR": "netauto-remediation"}):
            e = audit.new_entry(INTENT_PATH, None, False, "THÀNH CÔNG", 0, 1.0, {})
        self.assertEqual(e["actor"], "netauto-remediation")

    def test_actor_defaults_to_the_login_user(self):
        env = {k: v for k, v in os.environ.items() if k != "NETAUTO_ACTOR"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("getpass.getuser", return_value="tuananh"):
            self.assertEqual(audit.actor(), "tuananh")


if __name__ == "__main__":
    unittest.main()
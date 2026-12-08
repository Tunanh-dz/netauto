"""Ngày 41: gây lỗi để đo từ web (chỉ ở chế độ lab). Phần quyết định, không cần lab hay Docker.

Web không tự gây lỗi: nó chạy đúng bộ tiêm lỗi netauto.injector trong một tiến trình con ("đợt đo").
"""
import os
import signal
import tempfile
import unittest

from netauto import auth, db, injections, injector, labjobs

AT = "2026-12-04T10:00:00.000+07:00"


def clean(conn, at):
    return 1


def dirty(conn, at):
    raise injector.NotClean("đang có sự cố mở.")


class TestSwitchAndLabels(unittest.TestCase):
    def test_lab_mode_is_off_unless_the_flag_is_set(self):
        self.assertFalse(labjobs.enabled({}))
        self.assertFalse(labjobs.enabled({"NETAUTO_LAB_MODE": "0"}))
        self.assertTrue(labjobs.enabled({"NETAUTO_LAB_MODE": "1"}))

    def test_every_fault_has_a_plain_vietnamese_label(self):
        self.assertEqual(set(labjobs.LABELS), set(injections.FAULTS))
        names = [f["name"] for f in labjobs.fault_options()]
        self.assertEqual(sorted(names), sorted(injections.FAULTS))
        self.assertEqual(names[0], "r1-subif-down")          # lỗi dùng cho cảnh demo đứng đầu danh sách
        self.assertTrue(all(f["label"] and f["node"] for f in labjobs.fault_options()))

    def test_only_admin_reaches_the_lab_routes_even_for_reading(self):
        for method, path in (("GET", "/api/lab"), ("POST", "/api/lab/start"), ("POST", "/api/lab/stop")):
            self.assertEqual(auth.required_role(method, path), "admin", path)


class TestValidate(unittest.TestCase):
    def test_single_is_exactly_one_fault_once(self):
        job = labjobs.validate({"kind": "single", "faults": ["r1-subif-down"], "runs": 7, "remediate": True})
        self.assertEqual(job, {"kind": "single", "faults": ["r1-subif-down"], "runs": 1, "remediate": True})
        with self.assertRaises(ValueError):
            labjobs.validate({"kind": "single", "faults": ["r1-subif-down", "r2-subif-down"]})

    def test_batch_limits(self):
        ok = labjobs.validate({"kind": "batch", "faults": ["r1-subif-down", "r2-subif-down"], "runs": 3})
        self.assertEqual((ok["runs"], ok["remediate"]), (3, False))
        for bad in ({"kind": "batch", "faults": [], "runs": 2},
                    {"kind": "batch", "faults": ["r1-subif-down"], "runs": 0},
                    {"kind": "batch", "faults": ["r1-subif-down"], "runs": labjobs.RUNS_MAX + 1},
                    {"kind": "batch", "faults": sorted(injections.FAULTS), "runs": 7},       # 63 > 60
                    {"kind": "batch", "faults": ["khong-co"], "runs": 1},
                    {"kind": "other", "faults": ["r1-subif-down"], "runs": 1}):
            with self.assertRaises(ValueError, msg=bad):
                labjobs.validate(bad)

    def test_remediate_is_refused_for_perf_faults(self):
        """Ngày 48: lỗi hiệu năng không có cách tự sửa; đo tự sửa với nó chỉ ra số liệu sai."""
        with self.assertRaises(ValueError):
            labjobs.validate({"kind": "single", "faults": ["r1-uplink-delay"], "remediate": True})
        ok = labjobs.validate({"kind": "single", "faults": ["r1-uplink-delay"]})
        self.assertFalse(ok["remediate"])

    def test_argv_is_what_a_person_would_type(self):
        single = labjobs.validate({"kind": "single", "faults": ["r1-subif-down"], "remediate": True})
        self.assertEqual(labjobs.argv_for(single, "d.db"),
                         ["--fault", "r1-subif-down", "--runs", "1", "--yes", "--db", "d.db", "--remediate"])
        batch = labjobs.validate({"kind": "batch", "faults": ["r1-subif-down", "r2-subif-down"], "runs": 2})
        argv = labjobs.argv_for(batch, "d.db")
        self.assertEqual(argv.count("--fault"), 2)
        self.assertNotIn("--remediate", argv)
        self.assertIn("--jitter", argv)                # đợt đo lệch pha với chu kỳ giám sát


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "t.db")
        self.conn = db.connect(self.path)
        labjobs.ensure_schema(self.conn)
        self.spawned, self.killed, self.live = [], [], set()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def spawn(self, job_id, db_path):
        self.spawned.append((job_id, db_path))
        self.live.add(4321)
        return 4321

    def start(self, spec, check=clean, remediation=lambda p: True):
        return labjobs.start(self.conn, self.path, spec, "web:an", at=AT, spawn_fn=self.spawn, check=check,
                             remediation=remediation, is_alive=lambda pid: pid in self.live)

    def status(self, check=clean):
        return labjobs.status(self.conn, self.path, at=AT, check=check, remediation=lambda p: True,
                              is_alive=lambda pid: pid in self.live)


SINGLE = {"kind": "single", "faults": ["r1-subif-down"], "remediate": True}


class TestStart(Base):
    def test_starts_a_background_job_and_remembers_where_it_began(self):
        injections.start_injection(self.conn, injections.FAULTS["r2-subif-down"], AT, 1)   # lần đo cũ
        job = self.start(SINGLE)
        self.assertEqual(job["status"], "running")
        self.assertEqual((job["pid"], job["total"], job["actor"]), (4321, 1, "web:an"))
        self.assertEqual(job["first_injection"], 1)          # lần đo cũ không tính vào đợt này
        self.assertEqual(self.spawned, [(job["id"], self.path)])

    def test_refuses_when_the_network_is_not_clean(self):
        with self.assertRaises(labjobs.Refused) as ctx:
            self.start(SINGLE, check=dirty)
        self.assertIn("sự cố mở", str(ctx.exception))
        self.assertEqual(self.spawned, [])

    def test_refuses_self_healing_when_remediation_is_not_running(self):
        with self.assertRaises(labjobs.Refused) as ctx:
            self.start(SINGLE, remediation=lambda p: False)
        self.assertIn("tự sửa", str(ctx.exception))
        self.start(dict(SINGLE, remediate=False), remediation=lambda p: False)      # chỉ đo phát hiện: được

    def test_one_job_at_a_time(self):
        self.start(SINGLE)
        with self.assertRaises(labjobs.Refused):
            self.start(SINGLE)

    def test_a_dead_job_is_marked_lost_and_does_not_block(self):
        self.start(SINGLE)
        self.live.clear()                                    # tiến trình con chết mà không kịp ghi kết quả
        self.assertEqual(labjobs.latest(self.conn)["status"], "running")
        self.start(SINGLE)
        statuses = [r[0] for r in self.conn.execute("SELECT status FROM lab_jobs ORDER BY id")]
        self.assertEqual(statuses, ["lost", "running"])


class TestStop(Base):
    def test_stop_sends_ctrl_c_so_the_injector_restores_the_fault(self):
        job = self.start(SINGLE)
        out = labjobs.stop(self.conn, kill=lambda pid, sig: self.killed.append((pid, sig)),
                           is_alive=lambda pid: pid in self.live)
        self.assertEqual(self.killed, [(4321, signal.SIGINT)])
        self.assertTrue(out["stopping"])
        self.assertEqual(out["id"], job["id"])

    def test_nothing_to_stop(self):
        with self.assertRaises(labjobs.Refused):
            labjobs.stop(self.conn, kill=lambda *a: None, is_alive=lambda pid: False)


class TestStatus(Base):
    def test_progress_counts_only_this_jobs_injections(self):
        injections.start_injection(self.conn, injections.FAULTS["r2-subif-down"], AT, 1)
        job = self.start({"kind": "batch", "faults": ["r1-subif-down"], "runs": 3})
        a = injections.start_injection(self.conn, injections.FAULTS["r1-subif-down"], AT, 1)
        injections.mark_status(self.conn, a, "detected", None, "2026-12-04T10:00:05.500+07:00")
        b = injections.start_injection(self.conn, injections.FAULTS["r1-subif-down"], AT, 1)
        s = self.status()
        self.assertFalse(s["ready"])                          # đang có đợt chạy
        j = s["job"]
        self.assertEqual((j["id"], j["started"], j["done"], j["total"]), (job["id"], 2, 1, 3))
        self.assertEqual(j["current"]["id"], b)
        self.assertEqual([r["id"] for r in j["items"]], [a, b])
        self.assertEqual(j["summary"]["detected"], 1)
        self.assertEqual(j["labels"], [labjobs.LABELS["r1-subif-down"]])

    def test_ready_reason_comes_from_the_injector_clean_check(self):
        s = self.status(check=dirty)
        self.assertFalse(s["ready"])
        self.assertIn("sự cố mở", s["why"])
        self.assertIsNone(s["job"])
        self.assertTrue(self.status()["ready"])


class TestChild(Base):
    def test_exit_code_of_the_injector_becomes_the_job_status(self):
        cases = {injector.EXIT_OK: "done", injector.EXIT_REFUSED: "refused",
                 injector.EXIT_RECOVERY: "failed", injector.EXIT_INTERRUPTED: "stopped"}
        for code, want in cases.items():
            job = self.start(SINGLE)
            seen = []

            def fake(argv, code=code):
                seen.append(argv)
                print("Kế hoạch: 1 vòng × 1 lỗi")
                return code
            self.assertEqual(labjobs.run_job(self.conn, job["id"], self.path, inject_main=fake), want)
            row = labjobs.get(self.conn, job["id"])
            self.assertEqual((row["status"], row["exit_code"]), (want, code))
            self.assertIn("Kế hoạch", row["log"])
            self.assertEqual(seen[0], labjobs.argv_for(row, self.path))
            self.live.clear()

    def test_unexpected_error_is_recorded_not_swallowed(self):
        job = self.start(SINGLE)

        def boom(argv):
            raise RuntimeError("hỏng")
        self.assertEqual(labjobs.run_job(self.conn, job["id"], self.path, inject_main=boom), "failed")
        self.assertIn("hỏng", labjobs.get(self.conn, job["id"])["log"])


if __name__ == "__main__":
    unittest.main()

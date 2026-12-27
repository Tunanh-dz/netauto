"""Ngày 52: phanh an toàn. AI chỉ được CHẶN một lần sửa, không bao giờ tự ra lệnh sửa."""
import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

from netauto import audit, incidents, maintenance, rca_live, service
from netauto import remediation as rem

T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
NOW = (T0 + timedelta(seconds=100)).isoformat(timespec="seconds")


def inc(i, node="r1", code="router.subinterface", kind="down"):
    return {"id": i, "node": node, "check_code": code, "kind": kind,
            "opened_at": T0.isoformat(timespec="seconds"), "root_id": None}


def held(row):
    return rca_live.VETO_PREFIX + " thử" if row["id"] == 1 else None


class TestDecideWithVeto(unittest.TestCase):
    def test_both_modules_use_the_same_prefix(self):
        self.assertEqual(rem.VETO_PREFIX, rca_live.VETO_PREFIX)

    def test_a_held_incident_is_skipped_with_the_ai_reason(self):
        d = rem.decide([inc(1)], [], NOW, veto=held)
        self.assertEqual([(x.action, x.why) for x in d], [("skip", rca_live.VETO_PREFIX + " thử")])

    def test_the_next_incident_gets_its_turn_when_the_first_is_held(self):
        """Phanh không làm kẹt cả hàng đợi: AI chặn #1 thì bộ tự sửa chuyển sang #2."""
        d = rem.decide([inc(1), inc(2, node="h-sales", code="host.interface")], [], NOW, veto=held)
        self.assertEqual([(x.incident_id, x.action) for x in d], [(1, "skip"), (2, "fix")])

    def test_veto_is_only_asked_about_incidents_that_would_be_fixed(self):
        asked = []
        def veto(row):
            asked.append(row["id"])
            return None
        rows = [inc(1), inc(2, code="router.ospf", kind="missing")]   # #2 không thuộc danh sách tự sửa
        rem.decide(rows, [], NOW, veto=veto)
        self.assertEqual(asked, [1])

    def test_without_veto_nothing_changes(self):
        self.assertEqual(rem.decide([inc(1)], [], NOW)[0].action, "fix")


class TestCycleWithAi(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "t.db")
        conn = incidents.connect(self.path)
        opened = (datetime.now().astimezone() - timedelta(seconds=60)).isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO incidents (id, node, check_code, severity, kind, message, opened_at, "
            "opened_snapshot) VALUES (1, 'r1', 'router.subinterface', 'critical', 'down', 'm', ?, 1)",
            (opened,))
        conn.commit()
        service.ensure_schema(conn)
        service.beat(conn, 1, datetime.now().astimezone().isoformat(timespec="seconds"), 5)
        conn.close()
        self.calls, self.asked = [], []

    def tearDown(self):
        self.dir.cleanup()

    def run_fake(self, node, db):
        self.calls.append(node)
        c = sqlite3.connect(self.path)
        c.execute("UPDATE incidents SET closed_at = '2026-01-01T00:00:00+00:00' WHERE id = 1")
        c.commit()
        c.close()
        return 0, "Nhật ký kiểm toán: #7 (X)"

    def ai_says(self, verdict, confidence=0.95, label="r1-subif-addr-del"):
        def ai(conn, rows, db_path):
            self.asked.append([r["id"] for r in rows])
            return {r["id"]: {"label": label, "confidence": confidence, "verdict": verdict,
                              "sure": confidence >= rca_live.MIN_CONFIDENCE} for r in rows}, None
        return ai

    def cycle(self, ai, policy=rem.POLICY):
        conn = incidents.connect(self.path)
        maintenance.ensure_schema(conn)
        rem.ensure_schema(conn)
        try:
            return rem.cycle(conn, self.path, run=self.run_fake, sleep=lambda s: None,
                             policy=policy, ai=ai)
        finally:
            conn.close()

    def test_ai_disagreeing_holds_the_fix_and_says_why(self):
        res, note = self.cycle(self.ai_says(rca_live.DISAGREE))
        self.assertIsNone(res)
        self.assertEqual(self.calls, [])
        self.assertIn("#1", note)
        self.assertIn("r1-subif-addr-del", note)

    def test_ai_agreeing_lets_the_fix_run(self):
        res, _ = self.cycle(self.ai_says(rca_live.AGREE, label="r1-subif-down"))
        self.assertEqual((res["outcome"], self.calls), ("fixed", ["r1"]))

    def test_an_unsure_ai_does_not_hold(self):
        res, _ = self.cycle(self.ai_says(rca_live.DISAGREE, confidence=0.3))
        self.assertEqual(self.calls, ["r1"])

    def test_a_crashing_ai_never_stops_the_fixer(self):
        """Phanh hỏng thì bộ tự sửa chạy như trước Ngày 52 (an toàn của nó không dựa vào AI)."""
        def boom(conn, rows, db_path):
            raise RuntimeError("mô hình hỏng")
        res, _ = self.cycle(boom)
        self.assertEqual(self.calls, ["r1"])

    def test_the_brake_can_be_turned_off(self):
        res, _ = self.cycle(self.ai_says(rca_live.DISAGREE),
                            policy=rem.Policy(ai_brake=False))
        self.assertEqual(self.calls, ["r1"])
        self.assertEqual(self.asked, [])

    def test_ai_is_only_asked_about_root_incidents_it_could_matter_for(self):
        conn = sqlite3.connect(self.path)
        conn.execute(
            "INSERT INTO incidents (id, node, check_code, severity, kind, message, opened_at, "
            "opened_snapshot, root_id) VALUES (2, 'r2', 'router.route', 'critical', 'missing', 'm', "
            "'2026-01-01T00:00:00+00:00', 1, 1)")
        conn.commit()
        conn.close()
        self.cycle(self.ai_says(rca_live.AGREE, label="r1-subif-down"))
        self.assertEqual(self.asked, [[1]])

    def test_default_ai_without_a_model_behaves_as_before(self):
        conn = incidents.connect(self.path)
        maintenance.ensure_schema(conn)
        rem.ensure_schema(conn)
        try:
            res, _ = rem.cycle(conn, self.path, run=self.run_fake, sleep=lambda s: None)
        finally:
            conn.close()
        self.assertEqual(self.calls, ["r1"])


class TestEvidence(TestCycleWithAi):
    """P1: AI nói gì và bộ tự sửa quyết gì phải còn lại trong CSDL, đúng lúc đó."""

    def rows(self):
        c = sqlite3.connect(self.path)
        try:
            return c.execute("SELECT incident_id, stage, decision, label, confidence, intent_sha FROM ai_opinions ORDER BY id").fetchall()
        finally:
            c.close()

    def audits(self):
        c = sqlite3.connect(self.path)
        try:
            return c.execute("SELECT actor, nodes, detail FROM audit WHERE result = ?", (rem.HOLD_RESULT,)).fetchall()
        except sqlite3.OperationalError:
            return []
        finally:
            c.close()

    def test_a_fix_leaves_the_first_opinion_and_the_decision(self):
        def run(node, db):
            self.assertEqual([r[2] for r in self.rows()], [None, "fix"])      # đã lưu TRƯỚC khi chạy lệnh
            return TestCycleWithAi.run_fake(self, node, db)
        self.run_fake = run
        self.cycle(self.ai_says(rca_live.AGREE, label="r1-subif-down"))
        rows = self.rows()
        self.assertEqual([r[:4] for r in rows], [(1, "first", None, "r1-subif-down"), (1, "decision", "fix", "r1-subif-down")])
        self.assertEqual((rows[1][4], len(rows[1][5])), (0.95, 12))
        self.assertEqual(self.audits(), [])

    def test_a_long_hold_is_one_decision_and_one_audit_line(self):
        for _ in range(4):
            self.cycle(self.ai_says(rca_live.DISAGREE))
        self.assertEqual([r[1:3] for r in self.rows()], [("first", None), ("decision", "hold")])
        audits = self.audits()
        self.assertEqual([a[:2] for a in audits], [("netauto-remediation", "r1")])
        self.assertIn("0.95", audits[0][2])
        c = audit.connect(self.path)
        self.assertTrue(audit.verify(c)[0])
        c.close()

    def test_changing_its_mind_is_a_new_row_and_the_old_one_stays(self):
        self.cycle(self.ai_says(rca_live.DISAGREE))
        self.cycle(self.ai_says(rca_live.DISAGREE, confidence=0.4))
        self.assertEqual([r[2] for r in self.rows()], [None, "hold", "fix"])
        self.assertEqual([r[4] for r in self.rows()], [0.95, 0.95, 0.4])

    def test_no_opinion_is_recorded_as_no_opinion(self):
        self.cycle(lambda conn, rows, db: ({}, "chưa có mô hình"))
        c = sqlite3.connect(self.path)
        self.assertEqual(c.execute("SELECT stage, decision, label, note FROM ai_opinions").fetchall(),
                         [("decision", "fix", None, "chưa có mô hình")])
        c.close()

    def test_rows_cannot_be_rewritten(self):
        self.cycle(self.ai_says(rca_live.DISAGREE))
        c = sqlite3.connect(self.path)
        for sql in ("UPDATE ai_opinions SET confidence = 1", "DELETE FROM ai_opinions"):
            with self.assertRaises(sqlite3.DatabaseError):
                c.execute(sql)
        c.close()

    def test_a_failing_evidence_store_never_stops_the_fixer(self):
        with mock.patch("netauto.aistore.add", side_effect=sqlite3.OperationalError("đĩa đầy")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.cycle(self.ai_says(rca_live.AGREE, label="r1-subif-down"))
        self.assertEqual(self.calls, ["r1"])
        self.assertIn("không lưu được bằng chứng AI", out.getvalue())


class TestLoopStartupLine(unittest.TestCase):
    def test_the_log_says_whether_the_brake_has_a_model(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.db")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rem.run_loop(path, interval=0, count=1, sleep=lambda s: None)
            self.assertIn("Phanh AI", buf.getvalue())
            self.assertIn("--train", buf.getvalue())


if __name__ == "__main__":
    unittest.main()

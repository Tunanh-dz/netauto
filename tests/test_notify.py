"""34A: thông báo sự cố ra điện thoại. Không cần mạng, không cần lab: người gửi được thay bằng đồ giả."""
import contextlib
import io
import json
import re
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from netauto import incidents, maintenance
from netauto import notify as nt
from netauto import remediation as rem

T0 = datetime(2026, 11, 26, 10, 0, 0, tzinfo=timezone.utc)


def ts(seconds):
    return (T0 + timedelta(seconds=seconds)).isoformat(timespec="seconds")


class FakeSender:
    def __init__(self, fail=0):
        self.sent, self.fail = [], fail

    def send(self, title, message, priority=3, tags=""):
        if self.fail:
            self.fail -= 1
            raise nt.NotifyError("mất mạng")
        self.sent.append({"title": title, "message": message, "priority": priority, "tags": tags})


def make_conn():
    conn = incidents.connect(":memory:")
    rem.ensure_schema(conn)
    nt.ensure_schema(conn)
    return conn


def add_incident(conn, i, opened, node="r1", code="router.subinterface", sev="critical",
                 closed=None, reason=None, root=None, subject="", message="eth1.10 down"):
    conn.execute(
        "INSERT INTO incidents (id, node, check_code, severity, kind, message, opened_at, "
        "opened_snapshot, closed_at, close_reason, root_id, subject) "
        "VALUES (?, ?, ?, ?, 'down', ?, ?, 1, ?, ?, ?, ?)",
        (i, node, code, sev, message, ts(opened), ts(closed) if closed is not None else None,
         reason, root, subject))
    conn.commit()


def add_fix(conn, i, started, finished, outcome, node="r1", incident=1):
    conn.execute(
        "INSERT INTO remediations (id, incident_id, node, check_code, started_at, finished_at, "
        "outcome, exit_code, detail, audit_id) VALUES (?, ?, ?, 'router.subinterface', ?, ?, ?, 0, '', ?)",
        (i, incident, node, ts(started), ts(finished) if finished is not None else None, outcome, 7))
    conn.commit()


class TestCollect(unittest.TestCase):
    def collect(self, conn, since=-1, was_open=False, now=1000):
        return nt.collect_events(conn, ts(since), breaker_was_open=was_open, now=ts(now))

    def test_new_critical_root_incident_becomes_an_event(self):
        conn = make_conn()
        add_incident(conn, 1, 10)
        ev, _ = self.collect(conn)
        self.assertEqual([(e.key, e.kind, e.priority) for e in ev], [("inc-open:1", "incident_open", 4)])
        self.assertIn("NGHIÊM TRỌNG", ev[0].title)
        self.assertIn("r1", ev[0].title)

    def test_warning_is_priority_3(self):
        conn = make_conn()
        add_incident(conn, 1, 10, sev="warning", code="perf.flow")
        ev, _ = self.collect(conn)
        self.assertEqual(ev[0].priority, 3)
        self.assertIn("CẢNH BÁO", ev[0].title)

    def test_symptom_incidents_are_not_reported(self):
        conn = make_conn()
        add_incident(conn, 1, 10)
        add_incident(conn, 2, 10, code="router.route", root=1)
        ev, _ = self.collect(conn)
        self.assertEqual([e.key for e in ev], ["inc-open:1"])

    def test_events_before_the_baseline_are_ignored(self):
        conn = make_conn()
        add_incident(conn, 1, 10)
        add_incident(conn, 2, 500)
        ev, _ = self.collect(conn, since=100)
        self.assertEqual([e.key for e in ev], ["inc-open:2"])

    def test_resolved_only_for_reason_resolved(self):
        conn = make_conn()
        add_incident(conn, 1, 10, closed=40, reason="resolved")
        add_incident(conn, 2, 10, closed=40, reason="escalated", code="a")
        add_incident(conn, 3, 10, closed=40, reason="cleared_during_gap", code="b")
        ev, _ = self.collect(conn)
        kinds = sorted((e.key, e.kind) for e in ev)
        self.assertIn(("inc-close:1", "incident_resolved"), kinds)
        self.assertNotIn("inc-close:2", [k for k, _ in kinds])
        self.assertNotIn("inc-close:3", [k for k, _ in kinds])

    def test_resolved_text_has_duration(self):
        conn = make_conn()
        add_incident(conn, 1, 10, closed=135, reason="resolved")
        ev, _ = self.collect(conn)
        done = [e for e in ev if e.kind == "incident_resolved"][0]
        self.assertIn("2 phút 05 giây", done.body)

    def test_fix_results_every_outcome_but_reset_and_running(self):
        conn = make_conn()
        for i, o in enumerate(("fixed", "ineffective", "failed", "rolled_back", "refused"), start=1):
            add_fix(conn, i, 20, 30, o)
        add_fix(conn, 6, 20, 30, "reset")
        add_fix(conn, 7, 20, None, None)
        ev, _ = self.collect(conn, now=40)
        fixes = [e for e in ev if e.kind == "fix_result"]
        self.assertEqual(sorted(e.key for e in fixes), [f"fix:{i}" for i in range(1, 6)])
        ok = [e for e in fixes if e.key == "fix:1"][0]
        self.assertEqual(ok.priority, 3)
        bad = [e for e in fixes if e.key == "fix:3"][0]
        self.assertEqual(bad.priority, 4)

    def test_breaker_event_only_on_transition(self):
        conn = make_conn()
        for i in (1, 2, 3):
            add_fix(conn, i, 10 * i, 10 * i + 5, "failed")
        ev, is_open = self.collect(conn, was_open=False, now=100)
        self.assertTrue(is_open)
        self.assertEqual([e.key for e in ev if e.kind == "breaker_open"], ["breaker:3"])
        ev2, is_open2 = self.collect(conn, was_open=True, now=100)
        self.assertTrue(is_open2)
        self.assertEqual([e for e in ev2 if e.kind == "breaker_open"], [])

    def test_breaker_closed_after_reset(self):
        conn = make_conn()
        for i in (1, 2, 3):
            add_fix(conn, i, 10 * i, 10 * i + 5, "failed")
        add_fix(conn, 4, 50, 50, "reset")
        ev, is_open = self.collect(conn, now=100)
        self.assertFalse(is_open)
        self.assertEqual([e for e in ev if e.kind == "breaker_open"], [])


class TestOutbox(unittest.TestCase):
    def test_same_event_is_queued_once(self):
        conn = make_conn()
        add_incident(conn, 1, 10)
        ev, _ = nt.collect_events(conn, ts(0), breaker_was_open=False, now=ts(20))
        self.assertEqual(nt.enqueue(conn, ev, ts(20)), 1)
        self.assertEqual(nt.enqueue(conn, ev, ts(25)), 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0], 1)

    def test_flapping_incident_is_not_announced_again_within_cooldown(self):
        conn = make_conn()
        add_incident(conn, 1, 10, closed=40, reason="resolved")
        add_incident(conn, 2, 60)                # cùng node, cùng lỗi, mở lại sau 20 giây
        ev, _ = nt.collect_events(conn, ts(0), breaker_was_open=False, now=ts(70))
        nt.enqueue(conn, ev, ts(70))
        rows = dict(conn.execute("SELECT event_key, status FROM notifications").fetchall())
        self.assertEqual(rows["inc-open:1"], "pending")
        self.assertEqual(rows["inc-open:2"], "suppressed")

    def test_same_fault_after_cooldown_is_announced_again(self):
        conn = make_conn()
        add_incident(conn, 1, 10)
        nt.enqueue(conn, nt.collect_events(conn, ts(0), breaker_was_open=False, now=ts(20))[0], ts(20))
        add_incident(conn, 2, 20 + nt.COOLDOWN_S + 5)
        late = 20 + nt.COOLDOWN_S + 10
        nt.enqueue(conn, nt.collect_events(conn, ts(0), breaker_was_open=False, now=ts(late))[0], ts(late))
        self.assertEqual(conn.execute(
            "SELECT status FROM notifications WHERE event_key = 'inc-open:2'").fetchone()[0], "pending")

    def test_no_resolved_message_for_incident_that_was_never_announced(self):
        conn = make_conn()
        add_incident(conn, 1, -50, closed=40, reason="resolved")   # mở trước mốc: chưa từng báo "mới"
        ev, _ = nt.collect_events(conn, ts(0), breaker_was_open=False, now=ts(50))
        self.assertEqual(nt.enqueue(conn, ev, ts(50)), 0)

    def test_open_then_resolved_both_sent(self):
        conn = make_conn()
        sender = FakeSender()
        nt.baseline(conn, ts(0))
        add_incident(conn, 1, 10)
        nt.cycle(conn, sender, ts(15))
        conn.execute("UPDATE incidents SET closed_at = ?, close_reason = 'resolved' WHERE id = 1", (ts(45),))
        conn.commit()
        nt.cycle(conn, sender, ts(50))
        self.assertEqual(len(sender.sent), 2)
        self.assertIn("sự cố mới", sender.sent[0]["title"])
        self.assertIn("đã được giải quyết", sender.sent[1]["title"])


class TestSending(unittest.TestCase):
    def setUp(self):
        self.conn = make_conn()
        nt.baseline(self.conn, ts(0))

    def queue(self, n, now=20):
        for i in range(1, n + 1):
            add_incident(self.conn, i, 10, node=f"r{i}", code=f"c{i}")
        return nt.enqueue(self.conn, nt.collect_events(self.conn, ts(0), breaker_was_open=False,
                                                       now=ts(now))[0], ts(now))

    def test_sent_once_and_marked(self):
        sender = FakeSender()
        self.queue(1)
        r = nt.send_pending(self.conn, sender, ts(21))
        self.assertEqual((r["sent"], len(sender.sent)), (1, 1))
        nt.send_pending(self.conn, sender, ts(30))
        self.assertEqual(len(sender.sent), 1, "tin đã gửi không được gửi lại")

    def test_failure_is_retried_with_backoff_then_succeeds(self):
        sender = FakeSender(fail=1)
        self.queue(1)
        r = nt.send_pending(self.conn, sender, ts(21))
        self.assertEqual((r["sent"], r["failed_now"]), (0, 1))
        again = nt.send_pending(self.conn, sender, ts(22))      # chưa đến hạn thử lại
        self.assertEqual((again["sent"], again["failed_now"]), (0, 0))
        later = nt.send_pending(self.conn, sender, ts(21 + nt.BACKOFF_S[0] + 1))
        self.assertEqual(later["sent"], 1)
        row = self.conn.execute("SELECT status, attempts FROM notifications").fetchone()
        self.assertEqual(row, ("sent", 2))

    def test_gives_up_after_max_attempts(self):
        sender = FakeSender(fail=999)
        self.queue(1)
        now = ts(21)
        for _ in range(nt.MAX_ATTEMPTS + 2):
            nt.send_pending(self.conn, sender, now)
            row = self.conn.execute("SELECT next_try_at FROM notifications").fetchone()
            now = row[0] or now             # đi đúng theo lịch thử lại, như dịch vụ thật
        status, attempts = self.conn.execute("SELECT status, attempts FROM notifications").fetchone()
        self.assertEqual((status, attempts), ("failed", nt.MAX_ATTEMPTS))

    def test_stale_message_is_dropped_not_sent(self):
        sender = FakeSender()
        self.queue(1)
        r = nt.send_pending(self.conn, sender, ts(20 + nt.EXPIRE_S + 60))
        self.assertEqual((r["expired"], len(sender.sent)), (1, 0))

    def test_many_events_are_merged_into_one_message(self):
        sender = FakeSender()
        self.queue(nt.BATCH_MAX + 1)
        r = nt.send_pending(self.conn, sender, ts(21))
        self.assertEqual(r["sent"], nt.BATCH_MAX + 1)
        self.assertEqual(len(sender.sent), 1)
        self.assertIn(f"{nt.BATCH_MAX + 1} sự kiện mới", sender.sent[0]["title"])
        self.assertEqual(sender.sent[0]["priority"], 4)

    def test_few_events_are_sent_separately(self):
        sender = FakeSender()
        self.queue(nt.BATCH_MAX)
        nt.send_pending(self.conn, sender, ts(21))
        self.assertEqual(len(sender.sent), nt.BATCH_MAX)


class TestCycle(unittest.TestCase):
    def test_first_cycle_does_not_replay_history(self):
        conn = make_conn()
        add_incident(conn, 1, -100)
        add_fix(conn, 1, -90, -80, "fixed")
        sender = FakeSender()
        r = nt.cycle(conn, sender, ts(0))
        self.assertEqual((r["queued"], sender.sent), (0, []))

    def test_old_open_breaker_is_not_announced_when_enabling(self):
        conn = make_conn()
        for i in (1, 2, 3):
            add_fix(conn, i, -100 + i, -90 + i, "failed")
        sender = FakeSender()
        nt.cycle(conn, sender, ts(0))
        self.assertEqual(sender.sent, [])

    def test_breaker_announced_when_it_trips_after_enabling(self):
        conn = make_conn()
        sender = FakeSender()
        nt.cycle(conn, sender, ts(0))
        for i in (1, 2, 3):
            add_fix(conn, i, 10 * i, 10 * i + 5, "failed")
        nt.cycle(conn, sender, ts(60))
        titles = " | ".join(s["title"] for s in sender.sent)
        self.assertIn("CẦU CHÌ NGẮT", titles)
        n = len(sender.sent)
        nt.cycle(conn, sender, ts(70))
        self.assertEqual(len(sender.sent), n, "cầu chì vẫn ngắt thì không báo lại")

    def test_restart_does_not_duplicate(self):
        conn = make_conn()
        sender = FakeSender()
        nt.cycle(conn, sender, ts(0))
        add_incident(conn, 1, 10)
        nt.cycle(conn, sender, ts(15))
        nt.cycle(conn, sender, ts(20))       # giống tiến trình mới khởi động lại: đọc lại từ CSDL
        self.assertEqual(len(sender.sent), 1)


class FakeResp:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestNtfySender(unittest.TestCase):
    def test_posts_utf8_json_with_vietnamese_text(self):
        seen = {}

        def opener(req, timeout):
            seen["url"], seen["data"] = req.full_url, json.loads(req.data.decode("utf-8"))
            seen["headers"] = dict(req.header_items())
            return FakeResp()

        s = nt.NtfySender(nt.Config("https://ntfy.example/", "abc123xyz"), opener=opener)
        s.send("Sự cố mới", "Cổng eth1.10 đang tắt", 4, "rotating_light,warning")
        self.assertEqual(seen["url"], "https://ntfy.example/")
        self.assertEqual(seen["data"], {"topic": "abc123xyz", "title": "Sự cố mới",
                                        "message": "Cổng eth1.10 đang tắt", "priority": 4,
                                        "tags": ["rotating_light", "warning"]})
        self.assertNotIn("Authorization", seen["headers"])

    def test_token_goes_in_authorization_header(self):
        seen = {}

        def opener(req, timeout):
            seen.update(dict(req.header_items()))
            return FakeResp()

        nt.NtfySender(nt.Config("https://x", "t", "tk_secret"), opener=opener).send("a", "b")
        self.assertEqual(seen["Authorization"], "Bearer tk_secret")

    def test_network_errors_become_notify_error(self):
        def down(req, timeout):
            raise urllib.error.URLError("Name or service not known")

        def refused(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 403, "no", {}, None)

        for opener in (down, refused):
            with self.assertRaises(nt.NotifyError):
                nt.NtfySender(nt.Config("https://x", "t"), opener=opener).send("a", "b")

    def test_error_message_never_contains_the_topic_or_token(self):
        def down(req, timeout):
            raise urllib.error.URLError("boom")

        try:
            nt.NtfySender(nt.Config("https://x", "SECRETTOPIC", "SECRETTOKEN"), opener=down).send("a", "b")
        except nt.NotifyError as e:
            self.assertNotIn("SECRET", str(e))


class TestConfigAndCli(unittest.TestCase):
    def test_config_from_env(self):
        c = nt.load_config({"NETAUTO_NTFY_TOPIC": " my-topic-1234 "})
        self.assertEqual((c.server, c.topic, c.enabled), ("https://ntfy.sh", "my-topic-1234", True))
        self.assertFalse(nt.load_config({}).enabled)

    def test_topic_is_masked_when_printed(self):
        c = nt.Config("https://ntfy.sh", "very-long-secret-topic-9f3a")
        self.assertNotIn("secret", c.masked_topic())

    def run_cli(self, argv, sender=None, env=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nt.main(argv + ["--db", ":memory:"], sender=sender, env=env or {})
        return code, out.getvalue(), err.getvalue()

    def test_without_topic_exit_2_with_hint(self):
        code, _, err = self.run_cli([])
        self.assertEqual(code, 2)
        self.assertIn("NETAUTO_NTFY_TOPIC", err)

    def test_test_message_ok_and_fail(self):
        env = {"NETAUTO_NTFY_TOPIC": "abcdef123456"}
        s = FakeSender()
        code, out, _ = self.run_cli(["--test"], sender=s, env=env)
        self.assertEqual((code, len(s.sent)), (0, 1))
        self.assertNotIn("abcdef123456", out)
        code, _, err = self.run_cli(["--test"], sender=FakeSender(fail=1), env=env)
        self.assertEqual(code, 1)
        self.assertIn("GỬI LỖI", err)

    def test_status_works_without_topic(self):
        code, out, _ = self.run_cli(["--status"])
        self.assertEqual(code, 0)
        self.assertIn("CHƯA CẤU HÌNH", out)

    def test_loop_runs_count_cycles_and_returns_0(self):
        conn_path = ":memory:"
        s = FakeSender()
        cfg = nt.Config("https://x", "abcdef123456")
        slept = []
        with contextlib.redirect_stdout(io.StringIO()):
            code = nt.run_loop(conn_path, cfg, 1, 3, sender=s, sleep=slept.append,
                               now=lambda: ts(0))
        self.assertEqual((code, slept), (0, [1, 1]))


class TestUnitFile(unittest.TestCase):
    unit = (Path(__file__).resolve().parent.parent / "scripts" / "netauto-notify.service")
    example = (Path(__file__).resolve().parent.parent / "scripts" / "notify.env.example")

    def test_unit_has_sections_and_runs_the_loop(self):
        t = self.unit.read_text(encoding="utf-8")
        for sec in ("[Unit]", "[Service]", "[Install]"):
            self.assertIn(sec, t)
        self.assertRegex(t, r"ExecStart=/usr/bin/python3 -m netauto\.notify --loop")
        self.assertRegex(t, r"EnvironmentFile=-%h/netauto/notify\.env")
        self.assertRegex(t, r"RestartPreventExitStatus=2")

    def test_example_env_has_no_real_secret(self):
        t = self.example.read_text(encoding="utf-8")
        self.assertRegex(t, r"NETAUTO_NTFY_TOPIC=")
        self.assertNotRegex(t, r"NETAUTO_NTFY_TOPIC=\S{12,}")


if __name__ == "__main__":
    unittest.main()

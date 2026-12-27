"""Ngày 67: nạp intent làm đổi DHCP/DNS. Trước đây máy chủ DHCP giữ nguyên cấu hình cũ mà không ai báo.

Máy chủ giả mô phỏng ba điều đã đo với dnsmasq thật: máy khách giữ địa chỉ cũ tới khi xin lại; địa chỉ giữ chỗ
đang bị máy khác thuê thì không cấp; cấu hình sai thì dịch vụ không chạy.
"""
import os
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

import yaml

from netauto import intentload, maintenance, svcchange
from netauto.intent import validate_intent
from netauto.transport import Result
from test_intentai import BASE

LAB = yaml.safe_dump({"topology": {
    "nodes": {n: {} for n in ("r1", "r2", "sw1", "sw2", "h-sales", "h-guest", "h-eng", "h-mgmt")},
    "links": [{"endpoints": e} for e in (["r1:eth1", "sw1:eth1"], ["r2:eth1", "sw2:eth1"], ["r1:eth2", "r2:eth2"],
              ["sw1:eth2", "h-sales:eth1"], ["sw1:eth3", "h-guest:eth1"], ["sw2:eth2", "h-eng:eth1"], ["sw2:eth3", "h-mgmt:eth1"])]}})
OLD = yaml.safe_load(BASE)
NOW = 1000.0
KHACH, ENG, IN = "02:00:00:30:01:01", "02:00:00:20:01:01", "02:00:00:10:00:50"
POOL30 = "30: {start: 192.168.30.100, end: 192.168.30.199}"
NEW_TEXT = BASE.replace(POOL30, "30: {start: 192.168.30.50, end: 192.168.30.90}")
RESERVED = BASE.replace('mac: "02:00:00:30:01:01"}', 'mac: "02:00:00:30:01:01", ip: 192.168.30.60}')


def lease(ip, mac, name="*", expires=9e12):
    return {"ip": ip, "mac": mac, "name": name, "expires": expires}


class Net:
    """Ba máy khách; `on_renew` quyết định địa chỉ mới khi máy khách khởi động lại udhcpc."""

    def __init__(self, **ips):
        self.ip = {"may-in": "192.168.10.50", "laptop-khach": "192.168.30.102", "laptop-eng": "192.168.20.122", **ips}
        self.renewed, self.on_renew, self.leases = [], {}, ""

    def run(self, node, cmd, timeout=10):
        if cmd[:3] == ["ip", "-4", "-o"]:
            ip = self.ip.get(node)
            return Result(True, f"2: eth1    inet {ip}/24 scope global eth1\n" if ip else "", "", 0)
        if cmd[0] == "cat":
            return Result(True, self.leases, "", 0)
        if "udhcpc -i eth1" in cmd[-1]:
            self.renewed.append(node)
            answers = self.on_renew.get(node, [self.ip[node]])
            self.ip[node] = answers.pop(0) if len(answers) > 1 else answers[0]
        return Result(True, "", "", 0)


class TestImpact(unittest.TestCase):
    def impact(self, text, leases):
        return svcchange.impact(OLD, yaml.safe_load(text), leases, NOW)

    def test_a_managed_client_outside_the_new_range_is_announced(self):
        r = self.impact(NEW_TEXT, [lease("192.168.30.102", KHACH, "laptop-khach")])
        self.assertEqual(r["blockers"], [])
        self.assertTrue(any("laptop-khach đang dùng 192.168.30.102" in n for n in r["notes"]))

    def test_a_reserved_address_leased_to_someone_else_blocks(self):
        r = self.impact(RESERVED, [lease("192.168.30.60", "02:aa:aa:aa:aa:aa", "may-la")])
        self.assertEqual(len(r["blockers"]), 1)
        self.assertIn("may-la", r["blockers"][0])
        self.assertEqual(self.impact(RESERVED, [lease("192.168.30.60", KHACH)])["blockers"], [])
        self.assertEqual(self.impact(RESERVED, [lease("192.168.30.60", "02:aa:aa:aa:aa:aa", expires=5)])["blockers"], [])

    def test_a_range_too_small_for_the_current_machines_blocks(self):
        tiny = BASE.replace(POOL30, "30: {start: 192.168.30.50, end: 192.168.30.51}")
        r = self.impact(tiny, [lease(f"192.168.30.{n}", f"02:aa:aa:aa:aa:{n}") for n in (110, 111, 112)])
        self.assertTrue(any("Không đủ" in b for b in r["blockers"]))

    def test_nothing_to_do_when_dhcp_does_not_change(self):
        renamed = yaml.safe_load(BASE.replace("name: Guest", "name: Khach"))
        self.assertEqual(svcchange.changed(OLD, renamed), [])
        self.assertIsNone(svcchange.preview(OLD, renamed, run=None))

    def test_preview_only_reads(self):
        net, cmds = Net(), []
        svcchange.preview(OLD, yaml.safe_load(NEW_TEXT), run=lambda n, c: cmds.append(c) or net.run(n, c), now=NOW)
        self.assertEqual({c[0] for c in cmds}, {"cat"})


class TestSettle(unittest.TestCase):
    def settle(self, net, text, push=None, **kw):
        clock = iter(range(1000))
        return svcchange.settle(yaml.safe_load(text), intent_path="x", db_path="y", push=push or (lambda i, d: (0, "")),
                                run=net.run, sleep=lambda s: None, clock=lambda: next(clock), **kw)

    def test_only_affected_clients_ask_again_and_are_read_back(self):
        net = Net()
        net.on_renew["laptop-khach"] = ["192.168.30.55"]
        r = self.settle(net, NEW_TEXT)
        self.assertTrue(r["ok"], r)
        self.assertEqual(net.renewed, ["laptop-khach"])
        self.assertIn("192.168.30.102 → 192.168.30.55", r["steps"][-1][0])

    def test_a_client_that_keeps_the_old_address_is_a_failure(self):
        r = self.settle(Net(), NEW_TEXT)
        self.assertFalse(r["ok"])
        self.assertIn("không đúng intent", r["steps"][-1][0])

    def test_no_client_is_touched_when_the_server_refuses_the_config(self):
        net = Net()
        r = self.settle(net, NEW_TEXT, push=lambda i, d: (4, "bad dhcp-range"))
        self.assertFalse(r["ok"])
        self.assertEqual(net.renewed, [])

    def test_a_client_that_was_already_off_is_not_blamed(self):
        net = Net(**{"laptop-khach": None})
        self.assertTrue(self.settle(net, NEW_TEXT)["ok"])
        self.assertEqual(net.renewed, [])

    def test_an_exception_becomes_a_failed_step(self):
        def push(i, d):
            raise OSError("không có docker")
        self.assertFalse(self.settle(Net(), NEW_TEXT, push=push)["ok"])


class TestLoad(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.intent, self.lab = d / "network.yml", d / "lab.yml"
        self.intent.write_text(BASE, encoding="utf-8")
        self.lab.write_text(LAB, encoding="utf-8")
        self.conn = sqlite3.connect(d / "t.db")
        maintenance.ensure_schema(self.conn)
        intentload.ensure_schema(self.conn)
        self.log, self.audits, self.good = [], [], [True, True]
        up = mock.patch("netauto.flowcheck.verify", return_value={"ok": True, "up": 4, "total": 4, "down": [], "waited_s": 0.0})
        self.flows = up.start()
        self.addCleanup(up.stop)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def load(self, text, blockers=(), **kw):
        service = {"nodes": ["srv"], "diff": "", "notes": [], "blockers": list(blockers)}

        def settle(new, *, intent_path, db_path, force=()):
            open_windows = len(maintenance.windows_at(self.conn, maintenance.now()))
            self.log.append(("service", Path(intent_path).read_text(encoding="utf-8") == text, tuple(force), open_windows))
            ok = self.good.pop(0)
            return {"ok": ok, "steps": [("Cập nhật DHCP/DNS", ok, "")], "renewed": ["laptop-khach"]}
        svc = SimpleNamespace(preview=lambda a, b: service if svcchange.changed(a, b) else None, settle=settle)

        def apply(node, db_path, prune=False):
            self.log.append(("apply",))
            return 0, ""
        return intentload.load(text, conn=self.conn, db_path="x", intent_path=str(self.intent), lab_path=str(self.lab),
                               run_apply=apply, record=lambda p, r, n, d: self.audits.append((r, d)), svc=svc, **kw)

    def test_dhcp_is_updated_after_the_devices_inside_maintenance(self):
        r = self.load(NEW_TEXT)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.log, [("apply",), ("service", True, (), 1)])
        self.assertIn("Cập nhật DHCP/DNS", [s["label"] for s in r["steps"]])

    def test_a_change_without_dhcp_does_not_touch_the_server(self):
        self.assertTrue(self.load(BASE.replace("name: Guest", "name: Khach"))["ok"])
        self.assertEqual(self.log, [("apply",)])

    def test_failure_restores_intent_and_service(self):
        self.good = [False, True]
        r = self.load(NEW_TEXT)
        self.assertEqual((r["ok"], r["stage"]), (False, "dịch vụ"))
        self.assertEqual(self.intent.read_text(encoding="utf-8"), BASE)
        self.assertEqual(self.log[-1], ("service", False, ("laptop-khach",), 1))      # quay lại cũng nằm trong bảo trì
        self.assertEqual(self.audits[-1][0], "NẠP INTENT LỖI")
        self.assertTrue(all(w["closed_at"] for w in maintenance.list_windows(self.conn)))
        self.assertNotIn(intentload.sha(NEW_TEXT), [v["sha"] for v in intentload.list_versions(self.conn)])

    def test_failure_that_cannot_be_undone_says_so(self):
        self.good = [False, False]
        self.assertIn("chưa trọn vẹn", self.load(NEW_TEXT)["advice"])

    def test_blockers_stop_before_anything_changes(self):
        r = self.load(NEW_TEXT, blockers=["đang bị thuê"])
        self.assertEqual((r["ok"], r["stage"], self.log), (False, "dịch vụ", []))
        self.assertEqual(self.intent.read_text(encoding="utf-8"), BASE)

    def test_an_intent_changed_by_someone_else_is_not_overwritten(self):
        r = self.load(NEW_TEXT, base_sha="0" * 64)
        self.assertFalse(r["ok"])
        self.assertIn("người khác", r["message"])
        self.assertEqual(self.log, [])
        self.assertTrue(self.load(NEW_TEXT, base_sha=intentload.sha(BASE))["ok"])


class TestReadableDiff(unittest.TestCase):
    def test_a_range_change_is_one_short_line(self):
        self.assertEqual([c["text"] for c in intentload.diff(OLD, yaml.safe_load(NEW_TEXT))],
                         ["Đổi dải DHCP VLAN 30: 192.168.30.100–192.168.30.199 → 192.168.30.50–192.168.30.90"])

    def test_lease_and_reservation(self):
        joined = " ".join(c["text"] for c in intentload.diff(OLD, yaml.safe_load(RESERVED.replace("lease: 24h", "lease: 8h"))))
        self.assertIn("24h → 8h", joined)
        self.assertIn("laptop-khach: ip thêm 192.168.30.60", joined)


class TestIntentRules(unittest.TestCase):
    """Trước ngày 67 những intent này được coi là hợp lệ."""

    def errors(self, a, b):
        self.assertIn(a, BASE)
        return " ".join(validate_intent(yaml.safe_load(BASE.replace(a, b))))

    def test_reserved_address_must_be_free(self):
        mac = 'mac: "02:00:00:30:01:01"}'
        for ip, who in (("192.168.30.1", "gateway"), ("192.168.30.10", "h-guest"), ("192.168.30.255", "broadcast"),
                        ("192.168.30.0", "địa chỉ mạng")):
            self.assertIn(who, self.errors(mac, mac[:-1] + f", ip: {ip}}}"), ip)

    def test_range_must_leave_out_broadcast(self):
        self.assertIn("broadcast", self.errors("192.168.30.199", "192.168.30.255"))

    def test_lease_format(self):
        self.assertIn("lease", self.errors("lease: 24h", "lease: abc"))
        for good in ("8h", "30m", "3600", "infinite"):
            self.assertEqual(self.errors("lease: 24h", f"lease: {good}"), "", good)


if __name__ == "__main__":
    unittest.main()

"""Gói 3 (28/12): bảo trì mở giữa vòng quét, và các lỗi hiển thị thấy khi thử trên lab."""
import contextlib
import copy
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from netauto import incidents, maintenance as m, monitor, probe
from netauto.check import Finding
from netauto.collector import Snapshot
from netauto.intent import INTENT_PATH, load_intent
from test_goi2 import PAGE, fn

AT, OPEN, DONE = ("2026-12-28T20:29:%02d+07:00" % s for s in (47, 48, 52))
OLD = {"vlans": {10: {"name": "Sales"}, 45: {"name": "kiem thu"}},
       "hosts": {"h-sales": {"vlan": 10}, "h-kiem-thu": {"vlan": 45}},
       "probes": [{"src": "h-sales", "dst": "h-eng"}, {"src": "h-kiem-thu", "dst": "h-sales"}]}
NEW = {"vlans": {10: {"name": "Sales"}}, "hosts": {"h-sales": {"vlan": 10}}, "probes": [{"src": "h-sales", "dst": "h-eng"}]}


def win(nodes="*", opened=OPEN, i=219):
    return {"id": i, "nodes": nodes, "opened_at": opened, "expires_at": "2026-12-28T20:44:48+07:00", "closed_at": None, "close_reason": None}


def flow(a, b, scope):
    return Finding(a, "perf.flow", "critical", "down", f"luồng {a} → {b} mất kết nối", f"{a}→{b}", scope)


GONE = flow("h-kiem-thu", "h-sales", (10, 45))                 # đúng sự cố #5727
REAL = flow("h-sales", "h-eng", (10, 20))
PORT = Finding("h-sales", "host.interface", "critical", "down", "eth1 không UP", scope=(10,))
SUB45 = Finding("r1", "router.subinterface", "critical", "missing", "thiếu eth1.45", scope=(45,))


class TestMidScan(unittest.TestCase):
    def split(self, found, windows, newer=NEW, done=DONE):
        a, h = m.split_midscan(found, windows, AT, done, OLD, newer)
        return [f.message for f in a], [(f.message, w) for f, w in h]

    def test_the_removed_machine_is_held_and_nothing_else(self):
        self.assertEqual(self.split([GONE, REAL, PORT, SUB45], [win()]),
                         ([REAL.message, PORT.message], [(GONE.message, 219), (SUB45.message, 219)]))

    def test_whole_network_window_without_any_change_hides_nothing(self):
        self.assertEqual(self.split([GONE, REAL, PORT], [win()], newer=OLD)[1], [])

    def test_named_devices_are_held_but_not_their_neighbours(self):
        active, held = self.split([Finding("r1", "router.ospf", "critical", "missing", "mất OSPF", scope=(10, 45)), REAL], [win("r1,sw1", i=220)], newer=OLD)
        self.assertEqual((active, held), ([REAL.message], [("mất OSPF", 220)]))

    def test_window_outside_the_scan_changes_nothing(self):
        for opened in (AT, "2026-12-28T20:29:53+07:00"):       # trước đó đã có luật cũ lo; sau khi quét xong thì không liên quan
            self.assertEqual(self.split([GONE], [win(opened=opened)])[1], [], opened)
        self.assertEqual(self.split([GONE], [])[1], [])

    def test_renaming_a_room_does_not_hide_its_faults(self):
        newer = copy.deepcopy(OLD)
        newer["vlans"][10]["name"] = "Kinh doanh"
        self.assertEqual(self.split([PORT, REAL], [win()], newer=newer)[1], [])


class TestLoop(unittest.TestCase):
    """Chạy vòng giám sát thật; web mở bảo trì và gỡ phòng đúng lúc đang đo ping."""
    def run_once(self, change, broken):
        with tempfile.TemporaryDirectory() as tmp:
            path, dbp = tmp + "/network.yml", tmp + "/a.db"
            data = load_intent(INTENT_PATH)
            data["hosts"]["h-kiem-thu"] = {"vlan": 10, "ip": "192.168.10.45/24"}
            data["probes"].append({"src": "h-kiem-thu", "dst": "h-sales"})
            Path(path).write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
            clock = iter(["2026-12-28T20:29:52+07:00"] * 20)

            def probes(intent):
                if change:
                    c = incidents.connect(dbp)
                    m.ensure_schema(c)
                    m.open_window(c, "web:admin", "Xóa phòng ban kiem thu", m.ALL, at=OPEN)
                    c.close()
                    shutil.copy(INTENT_PATH, path)
                return [probe.ProbeResult(a, b, ip, 5, 0 if (a, b) in broken else 5, 0.1, 0.1, 0.1) for a, b, ip in probe.flows_from_intent(intent)]
            with patch.object(monitor, "collect_all", lambda: Snapshot(taken_at=AT, devices=[])), patch.object(monitor, "check_snapshot", lambda d, i: []), \
                    patch.object(monitor.probe, "run_probes", probes), patch.object(monitor.maintenance, "now", lambda: next(clock)), contextlib.redirect_stdout(io.StringIO()):
                monitor.run_monitor(5, 1, dbp, path)
            c = incidents.connect(dbp)
            try:
                return [r["message"] for r in incidents.open_incidents(c)]
            finally:
                c.close()

    def test_removed_room_makes_no_false_incident(self):
        self.assertEqual(self.run_once(True, {("h-kiem-thu", "h-sales")}), [])

    def test_a_real_fault_in_the_same_scan_is_still_reported(self):
        self.assertEqual(self.run_once(True, {("h-kiem-thu", "h-sales"), ("h-guest", "h-mgmt")}), ["luồng h-guest → h-mgmt mất kết nối"])

    def test_without_maintenance_the_same_fault_is_reported(self):
        self.assertEqual(self.run_once(False, {("h-kiem-thu", "h-sales")}), ["luồng h-kiem-thu → h-sales mất kết nối"])


class TestPage(unittest.TestCase):
    def test_returning_to_the_tab_asks_the_server_at_once(self):
        tail = PAGE[PAGE.index('addEventListener("visibilitychange"'):]
        self.assertLess(tail.index("takeOperation("), tail.index("then(tick)"))

    def test_steps_not_reached_forget_the_dropped_plan(self):
        self.assertIn("(i <= f.at && f.notes[i])", fn("drawFlow"))

    def test_nothing_green_on_dhcp_when_the_monitor_is_off(self):
        self.assertIn('old ? "" : c.dns_ok', fn("renderDhcpTables"))

    def test_sync_is_green_only_after_reading_back(self):
        js = fn("planFinish")
        self.assertIn('setFlow("plan", 5, "now", "Đang đọc lại thiết bị"', js)
        self.assertNotIn('"plan", 5, "ok"', js)
        self.assertIn('left ? "warn" : "ok"', fn("planFlow"))


if __name__ == "__main__":
    unittest.main()

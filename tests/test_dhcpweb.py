"""Ngày 58: "Tạo phòng ban" tự lo DHCP/DNS (dải cấp phát, relay, tên miền) và tab DHCP/DNS trên web."""
import os
import tempfile
import unittest
from pathlib import Path

import yaml

from netauto import db, department, deptexec, maintenance, webdata
from netauto.intent import validate_intent
from test_deptexec import Fake
from test_monitor_services import full_snapshot

ROOT = Path(__file__).resolve().parent.parent
INTENT_PATH = str(ROOT / "intent" / "network.yml")
INTENT = (ROOT / "intent" / "network.yml").read_text(encoding="utf-8")
LAB = (ROOT / "lab" / "topology.clab.yml").read_text(encoding="utf-8")


UP = lambda path, host=None: {"ok": True, "up": 1, "total": 1, "down": [], "waited_s": 0.0}


class TestRelayLine(unittest.TestCase):
    LINE = "  relay: {r1: [10, 30], r2: [20]}   # ghi chú"

    def test_add_to_an_existing_router_keeps_the_comment(self):
        self.assertEqual(department._relay_edit(self.LINE, "r1", 40, add=True),
                         "  relay: {r1: [10, 30, 40], r2: [20]}   # ghi chú")

    def test_add_a_router_that_had_no_relay(self):
        self.assertEqual(department._relay_edit("  relay: {r1: [10]}", "r2", 50, add=True),
                         "  relay: {r1: [10], r2: [50]}")

    def test_dropping_the_last_vlan_drops_the_router(self):
        self.assertEqual(department._relay_drop(self.LINE, 20), "  relay: {r1: [10, 30]}   # ghi chú")


class TestPlan(unittest.TestCase):
    def plan(self, name="Kế toán", vlan=40, router="r1"):
        p = department.plan_department(INTENT, LAB, name, vlan, router)
        self.assertTrue(p["ok"], p["errors"])
        return p

    def test_a_new_department_gets_a_pool_a_relay_and_a_name(self):
        p = self.plan()
        new = yaml.safe_load(p["intent_text"])
        self.assertEqual(new["services"]["dhcp"]["pools"][40], {"start": "192.168.40.100", "end": "192.168.40.199"})
        self.assertEqual(new["services"]["relay"]["r1"], [10, 30, 40])
        self.assertEqual(validate_intent(new), [])
        self.assertTrue(any("h-ke-toan.congty.local" in s for s in p["summary"]))
        self.assertEqual(p["spec"]["port"], "eth6")                 # eth4, eth5 đã có máy khách DHCP

    def test_a_department_on_r2(self):
        new = yaml.safe_load(self.plan("Kho", 50, "r2")["intent_text"])
        self.assertEqual(new["services"]["relay"]["r2"], [20, 50])

    def test_without_services_nothing_about_dhcp_is_added(self):
        base = (ROOT / "tests" / "fixtures" / "network_base.yml").read_text(encoding="utf-8")
        lab = (ROOT / "tests" / "fixtures" / "topology_base.clab.yml").read_text(encoding="utf-8")
        p = department.plan_department(base, lab, "Kế toán", 40, "r1")
        self.assertTrue(p["ok"], p["errors"])
        self.assertIsNone(p["spec"]["dhcp"])
        self.assertFalse(any("DHCP" in s for s in p["summary"]))

    def test_removal_gives_back_exactly_the_original_files(self):
        p = self.plan()
        rm = department.plan_removal(p["intent_text"], p["lab_text"], 40)
        self.assertTrue(rm["ok"], rm["errors"])
        self.assertTrue(rm["spec"]["dhcp"])
        self.assertEqual((rm["intent_text"], rm["lab_text"]), (INTENT, LAB))

    def test_a_vlan_with_dhcp_clients_is_not_removed_from_the_web(self):
        p = self.plan()
        text = p["intent_text"].replace("  laptop-eng:   {vlan: 20,", "  laptop-eng:   {vlan: 40,")
        rm = department.plan_removal(text, p["lab_text"], 40)
        self.assertFalse(rm["ok"])
        self.assertIn("máy khách DHCP", rm["errors"][0])


class TestExec(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.ip, self.lp, self.db = os.path.join(d, "n.yml"), os.path.join(d, "l.yml"), os.path.join(d, "t.db")
        Path(self.ip).write_text(INTENT, encoding="utf-8")
        Path(self.lp).write_text(LAB, encoding="utf-8")
        self.conn = db.connect(self.db)
        maintenance.ensure_schema(self.conn)
        self.plan = department.plan_department(INTENT, LAB, "Kế toán", 40, "r1")
        self.pushed = []

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def push(self, code):
        def fn(intent_path, db_path):
            self.pushed.append((intent_path, db_path, Path(intent_path).read_text(encoding="utf-8")))
            return code, "Nhật ký kiểm toán: #9 (THÀNH CÔNG)" if code == 0 else "srv: LỖI"
        return fn

    def create(self, code=0):
        fake = Fake()
        return deptexec.create_department(self.plan, conn=self.conn, db_path=self.db, intent_path=self.ip,
                                          lab_path=self.lp, run_cmd=fake.cmd, run_apply=fake.apply,
                                          record=fake.record, push=self.push(code), verify=UP), fake

    def test_dhcp_is_pushed_after_apply_with_the_new_intent(self):
        res, fake = self.create()
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(self.pushed), 1)
        self.assertEqual(self.pushed[0][:2], (self.ip, self.db))
        self.assertIn("40: {start: 192.168.40.100", self.pushed[0][2])      # intent mới đã được ghi trước
        labels = [s["label"] for s in res["steps"]]
        self.assertLess(next(i for i, l in enumerate(labels) if l.startswith("Áp dụng")),
                        next(i for i, l in enumerate(labels) if l.startswith("Cập nhật DHCP/DNS")))
        self.assertEqual(res["advice"], "")

    def test_a_failed_dhcp_push_keeps_the_department_and_says_what_to_run(self):
        res, fake = self.create(code=4)
        self.assertEqual((res["ok"], res["partial"]), (False, True))       # đã tạo, nhưng không được nói là xong
        self.assertIn("CHƯA hoàn tất", res["message"])
        self.assertIn(deptexec.SERVICES_ADVICE, res["advice"])
        self.assertEqual(fake.audit[-1][0], "THÊM PHÒNG BAN CHƯA HOÀN TẤT")
        self.assertIn("40: {name: Kế toán", Path(self.ip).read_text(encoding="utf-8"))   # không hoàn tác

    def test_removal_with_a_failed_dhcp_push_is_not_reported_as_done(self):
        self.create()
        rm = department.plan_removal(Path(self.ip).read_text(encoding="utf-8"),
                                     Path(self.lp).read_text(encoding="utf-8"), 40)
        fake = Fake()
        res = deptexec.remove_department(rm, conn=self.conn, db_path=self.db, intent_path=self.ip, lab_path=self.lp,
                                         run_cmd=fake.cmd, run_apply=lambda node, db, prune=False: (0, ""),
                                         record=fake.record, push=self.push(4))
        self.assertEqual((res["ok"], res["partial"]), (False, True))
        self.assertEqual(fake.audit[-1][0], "XÓA PHÒNG BAN CHƯA HOÀN TẤT")

    def test_removal_pushes_too(self):
        self.create()
        rm = department.plan_removal(Path(self.ip).read_text(encoding="utf-8"),
                                     Path(self.lp).read_text(encoding="utf-8"), 40)
        fake = Fake()
        res = deptexec.remove_department(rm, conn=self.conn, db_path=self.db, intent_path=self.ip, lab_path=self.lp,
                                         run_cmd=fake.cmd, run_apply=lambda node, db, prune=False: (0, ""),
                                         record=fake.record,
                                         push=self.push(0))
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(self.pushed), 2)
        self.assertNotIn("40: {start:", self.pushed[1][2])


class TestDhcpView(unittest.TestCase):
    NOW = "2026-12-22T16:00:00+07:00"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(os.path.join(self.tmp.name, "t.db"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def view(self, **broken):
        snap = full_snapshot(**broken)
        srv = next(d for d in snap["devices"] if d["node"] == "srv")
        srv["service"]["leases"] = [
            {"expires": 1798013651, "mac": "02:00:00:30:01:01", "ip": "192.168.30.102", "name": "laptop-khach"},
            {"expires": 1798013619, "mac": "02:00:00:10:00:50", "ip": "192.168.10.50", "name": "may-in"}]
        db.save_snapshot(self.conn, snap)
        return webdata.dhcp_view(self.conn, INTENT_PATH, now=self.NOW)

    def test_server_relays_pools_and_leases(self):
        v = self.view()
        self.assertTrue(v["enabled"])
        self.assertEqual((v["server"]["running"], v["server"]["dns_ok"]), (True, True))
        self.assertEqual([(r["router"], r["vlans"], r["running"]) for r in v["relays"]],
                         [("r1", [10, 30], True), ("r2", [20], True)])
        pools = {p["vlan"]: p for p in v["pools"]}
        self.assertEqual((pools[30]["used"], pools[30]["size"], pools[30]["relay"]), (1, 100, "r1"))
        self.assertEqual(pools[10]["used"], 0)                        # .50 là giữ chỗ, ngoài dải
        self.assertEqual(pools[99]["relay"], "cùng mạng với máy chủ")
        self.assertEqual([(l["ip"], l["kind"], l["vlan"]) for l in v["leases"]],
                         [("192.168.10.50", "giữ chỗ", 10), ("192.168.30.102", "dải cấp phát", 30)])

    def test_clients_and_names(self):
        v = self.view(**{"may-in": lambda d: d["service"].update(dns=None)})
        c = {x["name"]: x for x in v["clients"]}
        self.assertEqual((c["may-in"]["ip"], c["may-in"]["reserved"], c["may-in"]["dns_ok"]),
                         ("192.168.10.50", "192.168.10.50", False))
        names = {r["name"]: r for r in v["records"]}
        self.assertEqual(names["h-eng.congty.local"]["source"], "intent")
        self.assertEqual(names["laptop-khach.congty.local"], {"name": "laptop-khach.congty.local",
                                                              "ip": "192.168.30.102", "source": "tự đăng ký qua DHCP"})

    def test_a_dead_server_and_relay_show_up(self):
        v = self.view(srv=lambda d: d["service"].update(dnsmasq=False, dns=None),
                      r2=lambda d: d["service"].update(dnsmasq=False))
        self.assertEqual((v["server"]["running"], v["server"]["dns_ok"]), (False, False))
        self.assertFalse(next(r for r in v["relays"] if r["router"] == "r2")["running"])

    def test_no_services_no_tab_content(self):
        p = os.path.join(self.tmp.name, "n.yml")
        Path(p).write_text((ROOT / "tests" / "fixtures" / "network_base.yml").read_text(encoding="utf-8"),
                           encoding="utf-8")
        self.assertEqual(webdata.dhcp_view(self.conn, p), {"enabled": False})


class TestPage(unittest.TestCase):
    def test_the_tab_exists_and_reads_the_api(self):
        html = (ROOT / "src" / "netauto" / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-tab="dhcp"', html)
        self.assertIn('id="tab-dhcp"', html)
        self.assertIn("dhcp: refreshDhcp", html)
        self.assertIn('getJSON("/api/dhcp")', html)
        self.assertNotIn("innerHTML", html)


if __name__ == "__main__":
    unittest.main()

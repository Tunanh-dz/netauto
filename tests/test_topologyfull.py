"""Ngày 63: /api/topology đủ 12 thiết bị, kèm chi tiết để bấm xem (interface, VLAN, giờ cập nhật) và số thống kê.

Mọi giá trị lấy từ intent, file lab, snapshot mới nhất và sự cố đang mở. Thiếu dữ liệu thì để trống, không đoán."""
import json
import sqlite3
import unittest

from netauto import db, webdata

T = "2026-01-01T10:00:00+07:00"


def make_conn():
    conn = sqlite3.connect(":memory:")
    webdata.ensure_all(conn)
    return conn


def add_incident(conn, node, message, *, scope="10", root=None, check="router.subinterface", kind="down",
                 severity="critical", closed=None):
    cur = conn.execute(
        "INSERT INTO incidents (node, check_code, severity, kind, message, opened_at, opened_snapshot, scope, root_id, closed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)", (node, check, severity, kind, message, T, scope, root, closed))
    conn.commit()
    return cur.lastrowid


def device(node, role, interfaces=(), vlans=(), reachable=True):
    return {"node": node, "role": role, "collected_at": T, "reachable": reachable, "routes": [], "ospf_neighbors": [],
            "errors": [], "vlans": list(vlans),
            "interfaces": [{"name": n, "state": s, "addresses": list(a), "mac": None, "parent": None} for n, s, a in interfaces]}


def topo(conn, now=T):
    return webdata.topology(conn, now=now, lab_path="lab/topology.clab.yml")


def node(d, name):
    return next(n for n in d["nodes"] if n["name"] == name)


def link(d, a, b):
    return next(l for l in d["links"] if {l["a"], l["b"]} == {a, b})


class TestEveryDevice(unittest.TestCase):
    def setUp(self):
        self.d = topo(make_conn())

    def test_server_and_dhcp_clients_are_on_the_map(self):
        roles = {n["name"]: n["role"] for n in self.d["nodes"]}
        self.assertEqual(roles["srv"], "server")
        for name in ("may-in", "laptop-khach", "laptop-eng"):
            self.assertEqual(roles[name], "client")
        self.assertEqual(len(roles), 12)
        self.assertEqual(len(self.d["links"]), 11)

    def test_every_end_device_knows_its_vlan_and_department(self):
        self.assertEqual((node(self.d, "may-in")["vlan"], node(self.d, "may-in")["group"]), (10, "Sales"))
        self.assertEqual((node(self.d, "srv")["vlan"], node(self.d, "srv")["group"]), (99, "Management"))
        self.assertIsNone(node(self.d, "r1")["vlan"])

    def test_links_say_which_vlans_they_carry(self):
        self.assertEqual(link(self.d, "r1", "sw1")["vlans"], [10, 30])
        self.assertEqual(link(self.d, "sw1", "may-in")["vlans"], [10])
        self.assertEqual(link(self.d, "r1", "r2")["vlans"], [])

    def test_without_a_snapshot_details_are_empty_not_invented(self):
        n = node(self.d, "r1")
        self.assertIsNone(n["reachable"])
        self.assertIsNone(n["updated_at"])
        self.assertEqual(n["interfaces"], [])
        self.assertIsNone(self.d["stats"]["reachable"])


class TestDetailsFromSnapshot(unittest.TestCase):
    def setUp(self):
        self.conn = make_conn()
        db.save_snapshot(self.conn, {"taken_at": T, "devices": [
            device("r1", "router", [("lo", "UNKNOWN", []), ("eth0", "UP", ["172.20.20.9/24"]), ("eth1.10", "DOWN", ["192.168.10.1/24"])]),
            device("sw1", "switch", [("eth2", "UP", [])],
                   [{"port": "eth2", "vlans": [{"vid": 10, "pvid": True, "untagged": True}]}]),
            device("may-in", "client", reachable=False)]})
        self.d = topo(self.conn)

    def test_interfaces_without_loopback_and_management_port(self):
        self.assertEqual(node(self.d, "r1")["interfaces"],
                         [{"name": "eth1.10", "state": "DOWN", "addresses": ["192.168.10.1/24"], "vlans": []}])

    def test_switch_ports_show_their_vlans(self):
        self.assertEqual(node(self.d, "sw1")["interfaces"][0]["vlans"], [10])

    def test_reachability_and_time_come_from_the_snapshot(self):
        self.assertTrue(node(self.d, "r1")["reachable"])
        self.assertFalse(node(self.d, "may-in")["reachable"])
        self.assertEqual(node(self.d, "r1")["updated_at"], T)
        self.assertEqual((self.d["stats"]["reachable"], self.d["stats"]["devices"]), (2, 12))

    def test_link_ends_show_the_port_state(self):
        l = link(self.d, "sw1", "h-sales")
        self.assertEqual({l["a_state"], l["b_state"]}, {"UP", None})

    def test_json_ready(self):
        json.dumps(self.d)


class TestIncidentOnTheMap(unittest.TestCase):
    def setUp(self):
        self.conn = make_conn()
        self.root = add_incident(self.conn, "r1", "eth1.10 không UP (trạng thái DOWN)")
        add_incident(self.conn, "r2", "thiếu route OSPF tới 192.168.10.0/24 (VLAN 10)", root=self.root, check="router.route", kind="missing")
        add_incident(self.conn, "h-sales", "luồng h-sales → h-eng mất kết nối", root=self.root, check="perf.flow", scope="10,20")

    def test_root_cause_is_told_apart_from_the_affected_devices(self):
        d = topo(self.conn)
        self.assertTrue(node(d, "r1")["root"])
        self.assertFalse(node(d, "r2")["root"])
        self.assertFalse(node(d, "h-sales")["root"])
        self.assertFalse(node(d, "sw1")["root"])

    def test_only_the_broken_vlan_of_the_trunk_is_marked(self):
        l = link(topo(self.conn), "r1", "sw1")
        self.assertEqual((l["status"], l["vlans_down"]), ("bad", [10]))

    def test_stats_count_only_the_vlans_of_root_causes(self):
        s = topo(self.conn)["stats"]
        self.assertEqual((s["vlans_affected"], s["links"], s["links_bad"]), ([10], 11, 1))

    def test_a_dead_port_takes_down_every_vlan_of_the_link(self):
        conn = make_conn()
        add_incident(conn, "h-sales", "eth1 không UP", check="host.interface")
        self.assertEqual(link(topo(conn), "sw1", "h-sales")["vlans_down"], [10])

    def test_device_being_fixed_right_now(self):
        self.conn.execute("INSERT INTO remediations (incident_id, node, check_code, started_at) VALUES (?, 'r1', 'router.subinterface', ?)",
                          (self.root, T))
        self.assertEqual(topo(self.conn)["fixing"], "r1")

    def test_an_interrupted_fix_from_long_ago_is_not_shown_as_running(self):
        self.conn.execute("INSERT INTO remediations (incident_id, node, check_code, started_at) VALUES (?, 'r1', 'router.subinterface', ?)",
                          (self.root, T))
        self.assertIsNone(topo(self.conn, now="2026-01-01T11:00:00+07:00")["fixing"])

    def test_finished_fix_is_not_running(self):
        self.conn.execute("INSERT INTO remediations (incident_id, node, check_code, started_at, finished_at, outcome) "
                          "VALUES (?, 'r1', 'router.subinterface', ?, ?, 'fixed')", (self.root, T, T))
        self.assertIsNone(topo(self.conn)["fixing"])


if __name__ == "__main__":
    unittest.main()

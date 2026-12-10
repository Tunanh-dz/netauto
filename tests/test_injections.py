import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

from netauto import injections as inj

INJ = {"id": 1, "node": "r1", "expect_check": "router.subinterface",
       "injected_at": "2026-01-01T10:00:03.500+00:00", "before_snapshot": 10}


def row(i, node="r1", check="router.subinterface", snap=11, opened="2026-01-01T10:00:09+00:00"):
    return {"id": i, "node": node, "check_code": check, "opened_snapshot": snap,
            "opened_at": opened}


class TestFindDetection(unittest.TestCase):
    def test_matches_node_check_and_later_snapshot(self):
        self.assertEqual(inj.find_detection(INJ, [row(5)])["id"], 5)

    def test_other_node_does_not_match(self):
        self.assertIsNone(inj.find_detection(INJ, [row(5, node="r2")]))

    def test_other_check_does_not_match(self):
        self.assertIsNone(inj.find_detection(INJ, [row(5, check="router.route")]))

    def test_incident_opened_before_injection_does_not_match(self):
        self.assertIsNone(inj.find_detection(INJ, [row(5, snap=10)]))

    def test_earliest_wins(self):
        self.assertEqual(inj.find_detection(INJ, [row(7, snap=13), row(6, snap=11)])["id"], 6)


class TestSeconds(unittest.TestCase):
    def test_normal(self):
        self.assertAlmostEqual(inj.detection_seconds(INJ, row(5)), 5.5)

    def test_never_negative(self):
        early = row(5, opened="2026-01-01T10:00:03+00:00")   # làm tròn xuống, sớm hơn lúc gây lỗi
        self.assertEqual(inj.detection_seconds(INJ, early), 0.0)


class TestSummarize(unittest.TestCase):
    def test_stats(self):
        rows = [{"status": "detected", "seconds": 4.0, "observed_seconds": 1.0},
                {"status": "detected", "seconds": 8.0, "observed_seconds": 3.0},
                {"status": "missed", "seconds": None}, {"status": "invalid", "seconds": None}]
        s = inj.summarize(rows)
        self.assertEqual((s["runs"], s["detected"], s["missed"], s["invalid"]), (3, 2, 1, 1))
        self.assertAlmostEqual(s["rate"], 2 / 3)
        self.assertEqual((s["min"], s["max"], s["mean"], s["median"]), (4.0, 8.0, 6.0, 6.0))
        self.assertEqual((s["obs_mean"], s["obs_max"]), (2.0, 3.0))
    def test_fix_stats_only_count_fixed_runs(self):
        rows = [{"status": "detected", "seconds": 4.0, "fix_seconds": 20.0, "closed_at": "x"},
                {"status": "detected", "seconds": 5.0, "fix_seconds": 30.0, "closed_at": "x"},
                {"status": "detected", "seconds": 6.0, "fix_seconds": None, "closed_at": None,
                 "mode_remediate": True},
                {"status": "missed", "seconds": None, "fix_seconds": None, "closed_at": None}]
        s = inj.summarize(rows)
        self.assertEqual(s["fixed"], 2)
        self.assertEqual((s["fix_min"], s["fix_max"], s["fix_mean"], s["fix_median"]),
                         (20.0, 30.0, 25.0, 25.0))

    def test_no_fix_stats_in_detection_only_runs(self):
        s = inj.summarize([{"status": "detected", "seconds": 4.0, "fix_seconds": None,
                            "closed_at": None, "observed_seconds": 1.0}])
        self.assertNotIn("fix_mean", s)
        self.assertEqual(s["fixed"], 0)

    def test_empty(self):
        s = inj.summarize([])
        self.assertEqual(s["runs"], 0)
        self.assertIsNone(s["rate"])


class TestDb(unittest.TestCase):
    def test_lifecycle(self):
        conn = sqlite3.connect(":memory:")
        inj.ensure_schema(conn)
        f = inj.FAULTS["r1-subif-down"]
        i = inj.start_injection(conn, f, "2026-01-01T10:00:03.500+00:00", 10)
        # snapshot thấy lỗi lúc :09, nhưng cảnh báo có mặt trong DB lúc :14.5 (sau khi ping xong)
        inj.mark_status(conn, i, "detected", row(5), seen_at="2026-01-01T10:00:14.500+00:00")
        inj.mark_restored(conn, i, "2026-01-01T10:01:00+00:00")
        r = inj.list_injections(conn)[0]
        self.assertEqual((r["status"], r["incident_id"], r["fault"]), ("detected", 5, f.name))
        self.assertAlmostEqual(r["observed_seconds"], 5.5)
        self.assertAlmostEqual(r["seconds"], 11.0)

    def test_old_table_gets_seen_at_column(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE injections (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                     "fault TEXT NOT NULL, node TEXT NOT NULL, expect_check TEXT NOT NULL, "
                     "injected_at TEXT NOT NULL, before_snapshot INTEGER NOT NULL, restored_at TEXT, "
                     "status TEXT NOT NULL DEFAULT 'running', incident_id INTEGER, detected_at TEXT)")
        inj.ensure_schema(conn)
        i = inj.start_injection(conn, inj.FAULTS["r1-subif-down"], "2026-01-01T10:00:00+00:00", 1)
        inj.mark_status(conn, i, "detected", row(5), seen_at="2026-01-01T10:00:08+00:00")
        self.assertAlmostEqual(inj.list_injections(conn)[0]["seconds"], 8.0)

    def test_fix_seconds_from_closed_at(self):
        conn = sqlite3.connect(":memory:")
        inj.ensure_schema(conn)
        f = inj.FAULTS["r1-subif-down"]
        i = inj.start_injection(conn, f, "2026-01-01T10:00:03.500+00:00", 10)
        inj.mark_status(conn, i, "detected", row(5), seen_at="2026-01-01T10:00:08+00:00")
        inj.mark_closed(conn, i, "2026-01-01T10:00:23.500+00:00")
        r = inj.list_injections(conn)[0]
        self.assertAlmostEqual(r["fix_seconds"], 20.0)

    def test_open_row_has_no_fix_seconds(self):
        conn = sqlite3.connect(":memory:")
        inj.ensure_schema(conn)
        inj.start_injection(conn, inj.FAULTS["r1-subif-down"], "2026-01-01T10:00:00+00:00", 1)
        self.assertIsNone(inj.list_injections(conn)[0]["fix_seconds"])

    def test_old_table_gets_closed_at_column(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE injections (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                     "fault TEXT NOT NULL, node TEXT NOT NULL, expect_check TEXT NOT NULL, "
                     "injected_at TEXT NOT NULL, before_snapshot INTEGER NOT NULL, restored_at TEXT, "
                     "status TEXT NOT NULL DEFAULT 'running', incident_id INTEGER, detected_at TEXT, "
                     "seen_at TEXT)")
        inj.ensure_schema(conn)
        i = inj.start_injection(conn, inj.FAULTS["r1-subif-down"], "2026-01-01T10:00:00+00:00", 1)
        inj.mark_closed(conn, i, "2026-01-01T10:00:30+00:00")
        self.assertAlmostEqual(inj.list_injections(conn)[0]["fix_seconds"], 30.0)

    def test_every_fault_has_matching_inject_and_restore(self):
        for f in inj.FAULTS.values():
            self.assertNotEqual(f.inject, f.restore, f.name)
            if f.inject[:3] == ("ip", "link", "set"):           # lỗi tắt/bật cổng
                self.assertEqual(f.inject[4], "down", f.name)
                if f.restore[:3] == ("ip", "link", "set"):
                    self.assertEqual(f.inject[3], f.restore[3], f.name)     # cùng cổng
                    self.assertEqual(f.restore[4], "up", f.name)
                else:                                       # khôi phục nhiều lệnh, chạy qua sh -c
                    self.assertEqual(f.restore[:2], ("sh", "-c"), f.name)
                    self.assertIn(f"ip link set {f.inject[3]} up", f.restore[2], f.name)


class TestExtendedFaults(unittest.TestCase):
    """Ngày 35: mỗi loại lỗi mới trong danh sách tự sửa có một lỗi để đo."""

    NEW = {"r1-subif-addr-del", "r1-uplink-addr-del", "sw1-access-vlan-del",
           "sw1-trunk-vlan-del", "h-sales-eth1-down", "h-sales-gw-del"}

    def test_original_three_faults_are_unchanged(self):
        f = inj.FAULTS
        self.assertEqual(f["r1-subif-down"].inject, ("ip", "link", "set", "eth1.10", "down"))
        self.assertEqual(f["r2-subif-down"].inject, ("ip", "link", "set", "eth1.20", "down"))
        self.assertEqual(f["r1-uplink-down"].inject, ("ip", "link", "set", "eth2", "down"))

    def test_new_faults_exist(self):
        self.assertTrue(self.NEW <= set(inj.FAULTS), self.NEW - set(inj.FAULTS))

    def test_every_fault_targets_a_node_and_check_that_can_be_fixed(self):
        from netauto import remediation as rem
        from netauto.intent import load_intent
        intent = load_intent()
        nodes = {*intent["routers"], *intent["switches"], *intent["hosts"]}
        codes = {code for code, _ in rem.REMEDIABLE}
        for f in inj.FAULTS.values():
            if f.perf:                      # Ngày 48: lỗi hiệu năng cố ý không có cách tự sửa
                continue
            self.assertIn(f.node, nodes, f.name)
            self.assertIn(f.expect_check, codes, f.name)

    def test_addresses_and_ports_come_from_intent(self):
        from netauto.intent import load_intent
        intent = load_intent()
        gw10 = intent["vlans"][10]["gateway"]
        self.assertEqual(inj.FAULTS["r1-subif-addr-del"].inject,
                         ("ip", "addr", "del", f"{gw10}/24", "dev", "eth1.10"))
        self.assertEqual(inj.FAULTS["r1-subif-addr-del"].restore,
                         ("ip", "addr", "add", f"{gw10}/24", "dev", "eth1.10"))
        up = intent["routers"]["r1"]["uplink"]
        self.assertEqual(inj.FAULTS["r1-uplink-addr-del"].inject,
                         ("ip", "addr", "del", up["ip"], "dev", up["port"]))
        sw = intent["switches"]["sw1"]
        port = next(p for p, v in sw["access"].items() if v == 10)
        self.assertEqual(inj.FAULTS["sw1-access-vlan-del"].inject,
                         ("bridge", "vlan", "del", "dev", port, "vid", "10"))
        self.assertEqual(inj.FAULTS["sw1-access-vlan-del"].restore,
                         ("bridge", "vlan", "add", "dev", port, "vid", "10", "pvid", "untagged"))
        self.assertEqual(inj.FAULTS["sw1-trunk-vlan-del"].inject,
                         ("bridge", "vlan", "del", "dev", sw["trunk"]["port"], "vid", "30"))
        self.assertEqual(inj.FAULTS["sw1-trunk-vlan-del"].restore,
                         ("bridge", "vlan", "add", "dev", sw["trunk"]["port"], "vid", "30"))

    def test_host_link_down_restore_also_restores_default_route(self):
        # tắt cổng làm kernel xóa default route; chỉ bật lại cổng thì mạng vẫn hỏng
        from netauto.intent import load_intent
        intent = load_intent()
        gw = intent["vlans"][10]["gateway"]
        f = inj.FAULTS["h-sales-eth1-down"]
        self.assertEqual(f.inject, ("ip", "link", "set", "eth1", "down"))
        self.assertEqual(f.restore[:2], ("sh", "-c"))
        self.assertIn("ip link set eth1 up", f.restore[2])
        self.assertIn(f"ip route replace default via {gw}", f.restore[2])
        g = inj.FAULTS["h-sales-gw-del"]
        self.assertEqual(g.inject, ("ip", "route", "del", "default"))
        self.assertEqual(g.restore, ("ip", "route", "replace", "default", "via", gw))

    def test_expected_check_per_fault(self):
        want = {"r1-subif-addr-del": "router.subinterface", "r1-uplink-addr-del": "router.uplink",
                "sw1-access-vlan-del": "switch.access", "sw1-trunk-vlan-del": "switch.trunk",
                "h-sales-eth1-down": "host.interface", "h-sales-gw-del": "host.gateway"}
        for name, code in want.items():
            self.assertEqual(inj.FAULTS[name].expect_check, code, name)


if __name__ == "__main__":
    unittest.main()

NOW = datetime(2026, 1, 1, 10, 5, 0, tzinfo=timezone.utc)     # 5 phút sau lần gây lỗi cuối


class TestPurge(unittest.TestCase):
    """26A/26B: xóa các dòng đo cũ (đo thử, đo lỗi, lần chạy bị ngắt) trước khi đo chính thức."""

    def make(self):
        conn = sqlite3.connect(":memory:")
        inj.ensure_schema(conn)
        fault = inj.FAULTS["r1-subif-down"]
        ids = [inj.start_injection(conn, fault, "2026-01-01T10:00:0%d.000+00:00" % i, 1)
               for i in range(3)]
        inj.mark_status(conn, ids[0], "detected")
        inj.mark_status(conn, ids[1], "missed")
        return conn, ids

    def test_purge_removes_finished_rows_and_keeps_fresh_running(self):
        conn, ids = self.make()
        self.assertEqual(inj.purge(conn, now=NOW), 2)
        left = [r["id"] for r in inj.list_injections(conn, 50)]
        self.assertEqual(left, [ids[2]])                 # dòng "running" còn mới được giữ lại

    def test_purge_removes_stale_running_row(self):
        conn, ids = self.make()
        later = NOW + timedelta(hours=2)                 # dòng running đã treo hơn 1 giờ
        self.assertEqual(inj.purge(conn, now=later), 3)
        self.assertEqual(inj.list_injections(conn, 50), [])

    def test_stale_threshold_is_configurable(self):
        conn, ids = self.make()
        self.assertEqual(inj.purge(conn, now=NOW, stale_s=60), 3)   # 5 phút > 60 giây

    def test_purge_before_id_only_removes_older(self):
        conn, ids = self.make()
        self.assertEqual(inj.purge(conn, before_id=ids[1], now=NOW), 1)
        left = sorted(r["id"] for r in inj.list_injections(conn, 50))
        self.assertEqual(left, [ids[1], ids[2]])

    def test_count_matches_what_purge_deletes(self):
        conn, ids = self.make()
        n = inj.count_purgeable(conn, now=NOW)
        self.assertEqual(n, inj.purge(conn, now=NOW))

    def test_purge_on_empty_table(self):
        conn = sqlite3.connect(":memory:")
        inj.ensure_schema(conn)
        self.assertEqual(inj.purge(conn, now=NOW), 0)


class TestPerfFaults(unittest.TestCase):
    """Ngày 48: lỗi hiệu năng bằng tc netem: không cổng nào tắt, chỉ chậm hoặc mất gói một phần."""

    PERF = {"r1-uplink-delay", "r1-uplink-loss", "sw1-trunk-delay", "h-sales-eth1-loss"}

    def test_the_four_perf_faults_exist_and_are_marked(self):
        self.assertEqual({n for n, f in inj.FAULTS.items() if f.perf}, self.PERF)
        self.assertEqual(sorted(inj.CONFIG_FAULTS), sorted(set(inj.FAULTS) - self.PERF))
        self.assertEqual(sorted(inj.PERF_FAULTS), sorted(self.PERF))

    def test_perf_faults_use_netem_and_restore_the_same_port(self):
        for name in self.PERF:
            f = inj.FAULTS[name]
            self.assertEqual(f.inject[:3], ("tc", "qdisc", "replace"), name)
            self.assertEqual(f.inject[3:5], ("dev", f.inject[4]), name)
            self.assertIn("netem", f.inject, name)
            self.assertEqual(f.restore, ("tc", "qdisc", "del", "dev", f.inject[4], "root"), name)

    def test_perf_faults_are_detected_as_a_slow_flow_on_a_host(self):
        from netauto import remediation as rem
        from netauto.intent import load_intent
        hosts = set(load_intent()["hosts"])
        fixable = {code for code, _ in rem.REMEDIABLE}
        for name in self.PERF:
            f = inj.FAULTS[name]
            self.assertEqual(f.expect_check, "perf.flow", name)
            self.assertIn(f.detect_node, hosts, name)
            self.assertNotIn("perf.flow", fixable)     # tự sửa không bao giờ đụng tới lỗi hiệu năng

    def test_config_faults_detect_on_their_own_node(self):
        for f in inj.FAULTS.values():
            if not f.perf:
                self.assertEqual(f.where_detected, f.node, f.name)
        self.assertEqual(inj.FAULTS["r1-uplink-delay"].where_detected, "h-sales")

    def test_find_detection_looks_on_the_detect_node(self):
        f = inj.FAULTS["r1-uplink-delay"]
        rec = {"id": 1, "node": f.where_detected, "expect_check": f.expect_check, "before_snapshot": 5}
        rows = [{"id": 7, "node": "r1", "check_code": "perf.flow", "opened_snapshot": 6},
                {"id": 8, "node": "h-sales", "check_code": "perf.flow", "opened_snapshot": 7}]
        self.assertEqual(inj.find_detection(rec, rows)["id"], 8)


class TestDoubleFaults(unittest.TestCase):
    """Ngày 49: lỗi kép = hai lỗi đã có, lỗi thứ hai gây sau lỗi thứ nhất một khoảng thời gian."""

    PAIRS = {("r2-subif-down", "sw1-trunk-vlan-del"), ("r1-subif-addr-del", "sw1-access-vlan-del"),
             ("sw1-trunk-vlan-del", "r1-uplink-delay"), ("r1-uplink-loss", "h-sales-eth1-loss")}

    def test_the_four_pairs_exist_with_readable_names(self):
        got = {(f.name.split("+")[0], f.second.name) for f in inj.DOUBLES.values()}
        self.assertEqual(got, self.PAIRS)
        for name, f in inj.DOUBLES.items():
            a, b = name.split("+")
            self.assertEqual(f.inject, inj.FAULTS[a].inject)
            self.assertEqual(f.second, inj.FAULTS[b])
            self.assertEqual(f.second_after_s, inj.DOUBLE_AFTER_S)

    def test_doubles_are_kept_apart_from_single_faults(self):
        """Không lẫn vào --all, danh sách tự sửa hay khu gây lỗi trên web."""
        self.assertTrue(set(inj.DOUBLES).isdisjoint(inj.FAULTS))
        for name in inj.DOUBLES:
            self.assertIs(inj.fault_by_name(name), inj.DOUBLES[name])
        self.assertIs(inj.fault_by_name("r1-subif-down"), inj.FAULTS["r1-subif-down"])
        with self.assertRaises(KeyError):
            inj.fault_by_name("khong-co")

    def test_the_two_faults_of_a_pair_touch_different_things(self):
        """Khôi phục lỗi này không được vô tình gỡ lỗi kia."""
        for f in inj.DOUBLES.values():
            first = (f.node, f.inject[f.inject.index("dev") + 1] if "dev" in f.inject else f.inject[3])
            second = (f.second.node, f.second.inject[f.second.inject.index("dev") + 1]
                      if "dev" in f.second.inject else f.second.inject[3])
            self.assertNotEqual(first, second, f.name)

    def test_single_faults_have_no_second(self):
        for f in inj.FAULTS.values():
            self.assertIsNone(f.second, f.name)


class TestFollowSuccessor(unittest.TestCase):
    """Ngày 50: sự cố đổi mức độ (chập chờn → mất kết nối) bị đóng và thay bằng sự cố mới (successor_id).
    Đó vẫn là cùng một vấn đề, không phải có người sửa."""

    def setUp(self):
        import sqlite3
        from netauto import incidents
        self.conn = sqlite3.connect(":memory:")
        incidents.ensure_schema(self.conn)

    def add(self, succ=None):
        cur = self.conn.execute("INSERT INTO incidents (node, check_code, severity, kind, message, opened_at, "
                                "opened_snapshot, successor_id) VALUES ('h-sales', 'perf.flow', 'warning', "
                                "'degraded', 'x', '2026-12-10T00:00:00+07:00', 1, ?)", (succ,))
        return cur.lastrowid

    def test_follows_the_chain_to_the_last_incident(self):
        c = self.add()
        b = self.add(c)
        a = self.add(b)
        self.assertEqual(inj.follow_successor(self.conn, a), c)
        self.assertEqual(inj.follow_successor(self.conn, c), c)

    def test_a_loop_in_the_chain_does_not_hang(self):
        a = self.add()
        b = self.add(a)
        self.conn.execute("UPDATE incidents SET successor_id = ? WHERE id = ?", (b, a))
        self.assertIn(inj.follow_successor(self.conn, a), (a, b))

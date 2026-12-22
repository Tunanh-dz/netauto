"""Ngày 45: xuất mẫu huấn luyện từ các lần thu dữ liệu (injections mode = 'collect').
Ngày 46: đặc trưng theo kiểu lỗi, bỏ vòng lẫn lúc khôi phục, mẫu 'normal' cắt từ lịch sử."""
import contextlib
import copy
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta

from netauto import dataset, db, health, incidents, injections, probe
from netauto.check import check_snapshot
from netauto.intent import load_intent

INTENT = load_intent()
T0 = datetime.fromisoformat("2026-12-08T09:00:00+07:00")
FLOWS = probe.flows_from_intent(INTENT)


def iso(seconds, ms=False):
    return (T0 + timedelta(seconds=seconds)).isoformat(timespec="milliseconds" if ms else "seconds")


def healthy_devices():
    """Snapshot khỏe dựng từ intent: mọi kiểm tra đều đạt."""
    devs = []
    vlans = INTENT["vlans"]
    for r, spec in INTENT["routers"].items():
        ifaces = [{"name": f'{spec["trunk_port"]}.{vid}', "state": "UP",
                   "addresses": [f'{v["gateway"]}/24']}
                  for vid, v in vlans.items() if v["router"] == r]
        ifaces.append({"name": spec["uplink"]["port"], "state": "UP",
                       "addresses": [spec["uplink"]["ip"]]})
        routes = [{"dst": v["subnet"], "protocol": "ospf"} for v in vlans.values() if v["router"] != r]
        nbrs = [{"router_id": n, "state": "Full/-"} for n in spec["ospf"]["neighbors"]]
        devs.append({"node": r, "reachable": True, "errors": [], "interfaces": ifaces,
                     "routes": routes, "ospf_neighbors": nbrs})
    for s, spec in INTENT["switches"].items():
        ports = [{"port": spec["trunk"]["port"],
                  "vlans": [{"vid": v, "pvid": False, "untagged": False} for v in spec["trunk"]["vlans"]]}]
        ports += [{"port": p, "vlans": [{"vid": v, "pvid": True, "untagged": True}]}
                  for p, v in spec["access"].items()]
        devs.append({"node": s, "reachable": True, "errors": [], "interfaces": [], "routes": [],
                     "vlans": ports})
    for h, spec in INTENT["hosts"].items():
        gw = vlans[spec["vlan"]]["gateway"]
        devs.append({"node": h, "reachable": True, "errors": [],
                     "interfaces": [{"name": "eth1", "state": "UP", "addresses": [spec["ip"]]}],
                     "routes": [{"dst": "default", "gateway": gw}]})
    return devs


def snapshot(at, r1_subif_down=False, trunk_extra=False, r1_subif_addr_del=False):
    devs = healthy_devices()
    if r1_subif_down or r1_subif_addr_del:
        r1 = next(d for d in devs if d["node"] == "r1")
        sub = next(i for i in r1["interfaces"] if i["name"] == "eth1.10")
        if r1_subif_down:
            sub["state"] = "DOWN"
        else:
            sub["addresses"] = []
    if trunk_extra:
        sw1 = next(d for d in devs if d["node"] == "sw1")
        sw1["vlans"][0]["vlans"].append({"vid": 20, "pvid": False, "untagged": False})
    return {"taken_at": at, "devices": devs}


def probe_rows(down=()):
    """Kết quả ping 4 luồng; luồng trong `down` mất hết gói."""
    out = []
    for src, dst, ip in FLOWS:
        if (src, dst) in down:
            out.append(probe.ProbeResult(src, dst, ip, 5, 0))
        else:
            out.append(probe.ProbeResult(src, dst, ip, 5, 5, 0.1, 0.2, 0.3))
    return out


SALES_DOWN = (("h-sales", "h-eng"), ("h-sales", "h-guest"))


class Lab:
    """CSDL tạm với snapshot, probes và injections giống như monitor + bộ tiêm lỗi để lại."""

    def __init__(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "t.db")
        self.conn = db.connect(self.path)
        injections.ensure_schema(self.conn)
        probe.ensure_schema(self.conn)

    def close(self):
        self.conn.close()
        self.dir.cleanup()

    def snap(self, at, fault=False, probes=True):
        sid = db.save_snapshot(self.conn, snapshot(at, r1_subif_down=fault))
        if probes:
            probe.save_probes(self.conn, sid, at, probe_rows(SALES_DOWN if fault else ()))
        return sid

    def collect_run(self, start, hold=30, steps=5, mode="collect", restored=True, dirty_at=None,
                    status="detected"):
        """Một lần gây lỗi r1-subif-down lúc `start` giây; monitor chụp mỗi 6 giây."""
        before = self.snap(iso(start - 4))
        inj = injections.start_injection(self.conn, injections.FAULTS["r1-subif-down"],
                                         iso(start, ms=True), before, mode)
        for k in range(steps):
            self.snap(iso(start + 2 + 6 * k), fault=True)
        injections.mark_status(self.conn, inj, status, seen_at=iso(start + 3))
        if dirty_at is not None:
            injections.mark_closed(self.conn, inj, iso(start + dirty_at))
        if restored:
            injections.mark_restored(self.conn, inj, iso(start + hold, ms=True))
        self.snap(iso(start + hold + 2))          # sau khi khôi phục: không thuộc mẫu
        self.conn.commit()
        return inj


class TestFeatureNames(unittest.TestCase):
    def test_names_follow_the_intent(self):
        names = dataset.feature_names(INTENT)
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(len(names), 69)            # 60 (kiểm tra, thiết bị, kiểu lỗi) + 4 luồng × 2 + sức khỏe
        self.assertIn("router.subinterface@r1:down", names)
        self.assertIn("router.subinterface@r1:wrong", names)
        self.assertIn("switch.trunk@sw2:extra", names)
        self.assertIn("host.gateway@h-mgmt:wrong", names)
        self.assertNotIn("router.ospf@r1:down", names)   # kiểm tra OSPF chỉ có kiểu 'missing'
        self.assertIn("loss@h-sales>h-eng", names)
        self.assertIn("rtt@h-eng>h-mgmt", names)
        self.assertEqual(names[-1], "health")

    def test_every_kind_the_checks_can_emit_has_a_column(self):
        """Mọi (kiểm tra, kiểu) mà check.py có thể sinh ra đều phải có cột, nếu không sẽ mất thông tin."""
        import re
        src = open(os.path.join(os.path.dirname(dataset.__file__), "check.py"), encoding="utf-8").read()
        emitted = set(re.findall(r'Finding\([^,]+,\s*"([a-z.]+)",\s*"[a-z]+",\s*"([a-z]+)"', src))
        emitted.discard(("device.unknown", "extra"))       # thiết bị lạ không thuộc intent: không có cột
        # Ngày 57: DHCP/DNS cố ý nằm ngoài bộ đặc trưng (step_vector dùng check_snapshot(services=False))
        emitted = {p for p in emitted if not p[0].startswith(("service.", "client."))}
        known = {(c, k) for _, checks in dataset.CHECK_KINDS for c, kinds in checks for k in kinds}
        self.assertTrue(emitted)
        self.assertEqual(emitted - known, set())


class TestStepVector(unittest.TestCase):
    def vec(self, snap, probes):
        return dict(zip(dataset.feature_names(INTENT), dataset.step_vector(snap, probes, INTENT)))

    def test_the_healthy_snapshot_is_really_healthy(self):
        self.assertEqual(check_snapshot(snapshot(iso(0)), INTENT, services=False), [])

    def test_healthy_network_is_all_zero_and_full_health(self):
        v = self.vec(snapshot(iso(0)), probe_rows())
        self.assertTrue(all(v[n] == 0.0 for n in v if not n.startswith(("rtt@", "health"))))
        self.assertEqual(v["health"], 1.0)
        self.assertAlmostEqual(v["rtt@h-sales>h-eng"], 0.2)

    def test_r1_subif_down_lights_up_its_check_and_the_two_sales_flows(self):
        v = self.vec(snapshot(iso(0), r1_subif_down=True), probe_rows(SALES_DOWN))
        self.assertEqual(v["router.subinterface@r1:down"], 1.0)
        self.assertEqual(v["router.subinterface@r1:wrong"], 0.0)
        self.assertEqual(v["router.subinterface@r2:down"], 0.0)
        self.assertEqual(v["loss@h-sales>h-eng"], 1.0)
        self.assertEqual(v["loss@h-sales>h-guest"], 1.0)
        self.assertEqual(v["loss@h-guest>h-mgmt"], 0.0)
        self.assertEqual(v["rtt@h-sales>h-eng"], 0.0)      # mất hết gói: không có RTT
        self.assertEqual(v["health"], 0.5)                 # 100 - 20 - 2 × 15

    def test_a_warning_counts_half(self):
        v = self.vec(snapshot(iso(0), trunk_extra=True), probe_rows())
        self.assertEqual(v["switch.trunk@sw1:extra"], 0.5)

    def test_subif_down_and_subif_addr_del_no_longer_look_the_same(self):
        """Ngày 45 gộp hai lỗi này thành một vector; Ngày 46 tách bằng kiểu lỗi."""
        down = self.vec(snapshot(iso(0), r1_subif_down=True), probe_rows(SALES_DOWN))
        gone = self.vec(snapshot(iso(0), r1_subif_addr_del=True), probe_rows(SALES_DOWN))
        self.assertEqual(gone["router.subinterface@r1:wrong"], 1.0)
        self.assertEqual(gone["router.subinterface@r1:down"], 0.0)
        self.assertNotEqual(down, gone)

    def test_a_missing_probe_counts_as_a_lost_flow(self):
        v = self.vec(snapshot(iso(0)), probe_rows()[1:])
        self.assertEqual(v["loss@h-sales>h-eng"], 1.0)


class TestBuild(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def build(self, **kw):
        return dataset.build(self.lab.conn, INTENT, **kw)

    def test_one_collect_run_becomes_one_sample(self):
        inj = self.lab.collect_run(start=100)
        ds = self.build()
        self.assertEqual(len(ds["samples"]), 1)
        s = ds["samples"][0]
        self.assertEqual((s["injection_id"], s["label"], s["node"]), (inj, "r1-subif-down", "r1"))
        self.assertEqual(len(s["steps"]), 5)               # đúng 5 vòng trong 30 giây giữ lỗi
        ts = [st["t"] for st in s["steps"]]
        self.assertEqual(ts, sorted(ts))
        self.assertTrue(all(len(st["x"]) == len(ds["feature_names"]) for st in s["steps"]))

    def test_snapshots_outside_the_window_are_left_out(self):
        self.lab.collect_run(start=100)
        s = self.build()["samples"][0]
        names = self.build()["feature_names"]
        i = names.index("router.subinterface@r1:down")
        self.assertTrue(all(st["x"][i] == 1.0 for st in s["steps"]))   # không lẫn ảnh chụp lúc khỏe

    def test_a_snapshot_stamped_just_before_the_inject_still_belongs_to_the_sample(self):
        """Snapshot ghi giờ tròn giây, lúc BẮT ĐẦU thu thập: có thể ghi sớm hơn lúc gây lỗi
        dù đã nhìn thấy lỗi. Nó vẫn thuộc mẫu vì có sau snapshot 'trước khi gây lỗi'."""
        before = self.lab.snap(iso(96))
        inj = injections.start_injection(self.lab.conn, injections.FAULTS["r1-subif-down"],
                                         iso(100.6, ms=True), before, "collect")
        early = self.lab.snap(iso(100), fault=True)        # 100 < 100.6
        for k in range(3):
            self.lab.snap(iso(106 + 6 * k), fault=True)
        injections.mark_status(self.lab.conn, inj, "detected", seen_at=iso(103))
        injections.mark_restored(self.lab.conn, inj, iso(130.6, ms=True))
        s = self.build()["samples"][0]
        self.assertEqual(s["steps"][0]["snapshot_id"], early)
        self.assertLess(s["steps"][0]["t"], 0)

    def test_a_snapshot_taken_right_before_the_restore_is_left_out(self):
        """Snapshot bắt đầu chụp < 2 giây trước lúc khôi phục đọc được trạng thái ĐANG GỠ lỗi (Ngày 45, #171)."""
        before = self.lab.snap(iso(96))
        inj = injections.start_injection(self.lab.conn, injections.FAULTS["r1-subif-down"],
                                         iso(100, ms=True), before, "collect")
        kept = [self.lab.snap(iso(102 + 6 * k), fault=True) for k in range(4)]   # 102 .. 120
        late = self.lab.snap(iso(129), fault=True)                               # 1 giây trước khôi phục
        injections.mark_status(self.lab.conn, inj, "detected", seen_at=iso(103))
        injections.mark_restored(self.lab.conn, inj, iso(130, ms=True))
        ids = [st["snapshot_id"] for st in self.build(normal=0)["samples"][0]["steps"]]
        self.assertEqual(ids, kept)
        self.assertNotIn(late, ids)

    def test_a_sample_with_a_monitoring_gap_is_skipped(self):
        """Ngày 48: máy ngủ giữa lúc giữ lỗi: hai vòng liên tiếp cách nhau quá xa thì bỏ mẫu."""
        before = self.lab.snap(iso(96))
        inj = injections.start_injection(self.lab.conn, injections.FAULTS["r1-subif-down"],
                                         iso(100, ms=True), before, "collect")
        for at in (102, 108, 114, 1400):                   # vòng cuối sau khi máy thức dậy
            self.lab.snap(iso(at), fault=True)
        injections.mark_status(self.lab.conn, inj, "detected", seen_at=iso(103))
        injections.mark_restored(self.lab.conn, inj, iso(1410, ms=True))
        self.assertIn(inj, self.build(normal=0)["skipped"]["có khoảng trống"])

    def _run_with_incident(self, replaced):
        """Lần thu có sự cố khớp bị đóng ở giây 12; replaced=True: có sự cố thay thế (đổi mức độ)."""
        incidents.ensure_schema(self.lab.conn)
        before = self.lab.snap(iso(96))
        inj = injections.start_injection(self.lab.conn, injections.FAULTS["r1-uplink-loss"],
                                         iso(100, ms=True), before, "collect")
        for k in range(5):
            self.lab.snap(iso(102 + 6 * k), fault=True)
        ins = ("INSERT INTO incidents (node, check_code, severity, kind, message, opened_at, opened_snapshot, "
               "closed_at, successor_id) VALUES ('h-sales', 'perf.flow', ?, ?, 'x', ?, 1, ?, ?)")
        new = self.lab.conn.execute(ins, ("critical", "down", iso(112), iso(140), None)).lastrowid if replaced else None
        old = self.lab.conn.execute(ins, ("warning", "degraded", iso(103), iso(112), new)).lastrowid
        injections.mark_status(self.lab.conn, inj, "detected", {"id": old, "opened_at": iso(103)}, iso(104))
        injections.mark_closed(self.lab.conn, inj, iso(112))
        injections.mark_restored(self.lab.conn, inj, iso(130, ms=True))
        self.lab.conn.commit()
        return inj

    def test_an_incident_replaced_by_a_heavier_one_is_not_dirty(self):
        """Ngày 50: cứu các mẫu như #628, #770, #773: sự cố đổi mức độ chứ không ai sửa."""
        inj = self._run_with_incident(replaced=True)
        ds = self.build(normal=0)
        self.assertEqual([s["injection_id"] for s in ds["samples"]], [inj])
        self.assertNotIn(inj, ds["skipped"]["bẩn"])

    def test_an_incident_closed_for_good_is_still_dirty(self):
        inj = self._run_with_incident(replaced=False)
        self.assertIn(inj, self.build(normal=0)["skipped"]["bẩn"])

    def test_dirty_runs_are_skipped_with_a_reason(self):
        dirty = self.lab.collect_run(start=100, dirty_at=12)
        ds = self.build()
        self.assertEqual(ds["samples"], [])
        self.assertIn(dirty, ds["skipped"]["bẩn"])

    def test_unfinished_runs_are_skipped(self):
        cut = self.lab.collect_run(start=100, restored=False, status="running")
        self.assertIn(cut, self.build()["skipped"]["chưa xong"])

    def test_too_few_steps_are_skipped(self):
        short = self.lab.collect_run(start=100, hold=8, steps=1)
        ds = self.build(min_steps=3)
        self.assertIn(short, ds["skipped"]["quá ít vòng"])
        self.assertEqual(len(self.build(min_steps=1)["samples"]), 1)

    def test_detect_and_remediate_runs_are_not_training_data(self):
        self.lab.collect_run(start=100, mode="detect")
        self.lab.collect_run(start=300, mode="remediate")
        ds = self.build()
        self.assertEqual(ds["samples"], [])
        self.assertEqual(sum(len(v) for v in ds["skipped"].values()), 0)

    def test_result_is_json_ready(self):
        self.lab.collect_run(start=100)
        json.dumps(self.build())


class TestCli(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()
        self.inj = self.lab.collect_run(start=100)

    def tearDown(self):
        self.lab.close()

    def run_main(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = dataset.main(argv + ["--db", self.lab.path])
        return code, buf.getvalue()

    def test_preview_writes_nothing(self):
        code, out = self.run_main([])
        self.assertEqual(code, 0)
        self.assertIn("r1-subif-down", out)
        self.assertIn("XEM TRƯỚC", out)

    def test_out_writes_a_loadable_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sub", "ds.json")
            code, out = self.run_main(["--out", path])
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as fh:
                ds = json.load(fh)
        self.assertEqual(len(ds["samples"]), 1)
        self.assertEqual(ds["feature_names"], dataset.feature_names(INTENT))

    def test_show_prints_a_slow_flow(self):
        """Ngày 48: lỗi trễ không làm kiểm tra nào lỗi; --show phải in độ trễ vượt ngưỡng."""
        before = self.lab.snap(iso(296))
        inj = injections.start_injection(self.lab.conn, injections.FAULTS["r1-uplink-delay"],
                                         iso(300, ms=True), before, "collect")
        for k in range(4):
            at = iso(302 + 6 * k)
            sid = db.save_snapshot(self.lab.conn, snapshot(at))
            rows = [probe.ProbeResult(s, d, ip, 5, 5, 50.0, 50.4, 51.0) if (s, d) == ("h-sales", "h-eng")
                    else probe.ProbeResult(s, d, ip, 5, 5, 0.1, 0.2, 0.3) for s, d, ip in FLOWS]
            probe.save_probes(self.lab.conn, sid, at, rows)
        injections.mark_status(self.lab.conn, inj, "detected", seen_at=iso(305))
        injections.mark_restored(self.lab.conn, inj, iso(330, ms=True))
        self.lab.conn.commit()
        code, out = self.run_main(["--show", str(inj)])
        self.assertIn("rtt@h-sales>h-eng=50ms", out)
        self.assertNotIn("rtt@h-eng>h-mgmt", out)

    def test_show_prints_the_timeline_of_one_run(self):
        code, out = self.run_main(["--show", str(self.inj)])
        self.assertEqual(code, 0)
        self.assertIn("router.subinterface@r1:down", out)
        self.assertIn("h-sales>h-eng", out)
        self.assertNotIn("router.subinterface@r2", out)     # chỉ in những gì khác bình thường


class TestNormalSamples(unittest.TestCase):
    """Mẫu 'normal' cắt từ những đoạn monitor chạy lúc mạng khỏe: không gây lỗi, không sự cố, không bảo trì."""

    def setUp(self):
        self.lab = Lab()
        health.ensure_schema(self.lab.conn)
        incidents.ensure_schema(self.lab.conn)

    def tearDown(self):
        self.lab.close()

    def healthy_run(self, start, n, gap=7, maintenance=False):
        ids = []
        for k in range(n):
            at = iso(start + gap * k)
            sid = self.lab.snap(at)
            if maintenance:
                health.save_health(self.lab.conn, sid, at, {"score": 100, "grade": "TỐT", "critical": 0,
                                                            "warning": 0, "flows_down": 0,
                                                            "flows_degraded": 0}, maintenance_id=1)
            ids.append(sid)
        return ids

    def normals(self, **kw):
        return [s for s in dataset.build(self.lab.conn, INTENT, **kw)["samples"] if s["label"] == "normal"]

    def test_healthy_history_gives_normal_samples_of_five_steps(self):
        ids = self.healthy_run(0, 12)
        self.lab.collect_run(start=400)
        got = self.normals(normal=2)
        self.assertEqual(len(got), 2)
        self.assertTrue(all(len(s["steps"]) == dataset.NORMAL_STEPS for s in got))
        used = [st["snapshot_id"] for s in got for st in s["steps"]]
        self.assertEqual(len(used), len(set(used)))                 # hai mẫu không dùng chung snapshot
        self.assertTrue(set(used) <= set(ids))
        self.assertIsNone(got[0]["injection_id"])

    def test_auto_count_matches_the_fault_classes(self):
        self.healthy_run(0, 30)
        self.lab.collect_run(start=400)
        self.lab.collect_run(start=600)
        self.assertEqual(len(self.normals()), 2)                    # bằng số mẫu của nhãn lỗi (trung vị)
        self.assertEqual(self.normals(normal=0), [])

    def test_no_collect_run_means_no_normal_samples(self):
        self.healthy_run(0, 30)
        self.assertEqual(self.normals(normal=3), [])

    def test_an_open_incident_spoils_the_window(self):
        ids = self.healthy_run(0, 10)
        self.lab.conn.execute("INSERT INTO incidents (node, check_code, severity, kind, message, opened_at, "
                              "opened_snapshot, closed_at) VALUES ('r1', 'router.ospf', 'critical', 'missing', "
                              "'x', ?, 1, ?)", (iso(15), iso(40)))
        self.lab.collect_run(start=400)
        used = {st["snapshot_id"] for s in self.normals(normal=5) for st in s["steps"]}
        self.assertTrue(used.isdisjoint(ids[2:6]))                  # các snapshot 14..35 giây nằm trong sự cố

    def test_snapshots_around_an_injection_are_not_normal(self):
        self.lab.collect_run(start=0)
        after = self.healthy_run(40, 10)                            # ngay sau khi khôi phục: mạng đang hồi phục
        later = self.healthy_run(400, 10)
        used = {st["snapshot_id"] for s in self.normals(normal=5) for st in s["steps"]}
        self.assertTrue(used.isdisjoint(after))
        self.assertTrue(used and used <= set(later))

    def test_a_monitoring_gap_breaks_the_window(self):
        self.healthy_run(0, 3)
        self.healthy_run(300, 3)                                    # 3 + 3 vòng nhưng cách nhau 5 phút
        self.lab.collect_run(start=900)
        self.assertEqual(self.normals(normal=3), [])

    def test_maintenance_snapshots_are_not_normal(self):
        self.healthy_run(0, 10, maintenance=True)
        self.lab.collect_run(start=400)
        self.assertEqual(self.normals(normal=3), [])

    def test_history_long_before_the_collection_is_ignored(self):
        self.healthy_run(-3 * 86400, 10)                            # 3 ngày trước: intent có thể đã khác
        self.lab.collect_run(start=400)
        self.assertEqual(self.normals(normal=3), [])

    def test_summary_lists_the_normal_class(self):
        self.healthy_run(0, 12)
        self.lab.collect_run(start=400)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            dataset.main(["--db", self.lab.path, "--normal", "2"])
        self.assertIn("normal", buf.getvalue())

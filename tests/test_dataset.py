"""Ngày 45: xuất mẫu huấn luyện từ các lần thu dữ liệu (injections mode = 'collect')."""
import contextlib
import copy
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta

from netauto import dataset, db, injections, probe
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


def snapshot(at, r1_subif_down=False, trunk_extra=False):
    devs = healthy_devices()
    if r1_subif_down:
        r1 = next(d for d in devs if d["node"] == "r1")
        next(i for i in r1["interfaces"] if i["name"] == "eth1.10")["state"] = "DOWN"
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
        self.assertEqual(len(names), 37)            # 28 kiểm tra + 4 luồng × 2 + điểm sức khỏe
        self.assertIn("router.subinterface@r1", names)
        self.assertIn("switch.trunk@sw2", names)
        self.assertIn("host.gateway@h-mgmt", names)
        self.assertIn("loss@h-sales>h-eng", names)
        self.assertIn("rtt@h-eng>h-mgmt", names)
        self.assertEqual(names[-1], "health")


class TestStepVector(unittest.TestCase):
    def vec(self, snap, probes):
        return dict(zip(dataset.feature_names(INTENT), dataset.step_vector(snap, probes, INTENT)))

    def test_the_healthy_snapshot_is_really_healthy(self):
        self.assertEqual(check_snapshot(snapshot(iso(0)), INTENT), [])

    def test_healthy_network_is_all_zero_and_full_health(self):
        v = self.vec(snapshot(iso(0)), probe_rows())
        self.assertTrue(all(v[n] == 0.0 for n in v if not n.startswith(("rtt@", "health"))))
        self.assertEqual(v["health"], 1.0)
        self.assertAlmostEqual(v["rtt@h-sales>h-eng"], 0.2)

    def test_r1_subif_down_lights_up_its_check_and_the_two_sales_flows(self):
        v = self.vec(snapshot(iso(0), r1_subif_down=True), probe_rows(SALES_DOWN))
        self.assertEqual(v["router.subinterface@r1"], 1.0)
        self.assertEqual(v["router.subinterface@r2"], 0.0)
        self.assertEqual(v["loss@h-sales>h-eng"], 1.0)
        self.assertEqual(v["loss@h-sales>h-guest"], 1.0)
        self.assertEqual(v["loss@h-guest>h-mgmt"], 0.0)
        self.assertEqual(v["rtt@h-sales>h-eng"], 0.0)      # mất hết gói: không có RTT
        self.assertEqual(v["health"], 0.5)                 # 100 - 20 - 2 × 15

    def test_a_warning_counts_half(self):
        v = self.vec(snapshot(iso(0), trunk_extra=True), probe_rows())
        self.assertEqual(v["switch.trunk@sw1"], 0.5)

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
        i = names.index("router.subinterface@r1")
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

    def test_show_prints_the_timeline_of_one_run(self):
        code, out = self.run_main(["--show", str(self.inj)])
        self.assertEqual(code, 0)
        self.assertIn("router.subinterface@r1", out)
        self.assertIn("h-sales>h-eng", out)
        self.assertNotIn("router.subinterface@r2", out)     # chỉ in những gì khác bình thường

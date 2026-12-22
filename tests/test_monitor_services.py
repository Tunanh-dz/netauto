"""Ngày 57: giám sát DHCP/DNS. Thu thập (máy chủ, relay trên router, máy khách), kiểm tra, xếp tầng
gốc / hệ quả, và quan trọng nhất: AI vẫn chỉ nhìn phần lõi như lúc huấn luyện."""
import copy
import hashlib
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from netauto import collector, dataset, fixadvice, rootcause, services, webdata
from netauto import remediation as rem
from netauto.check import check_snapshot
from netauto.inventory import full_inventory, service_extras
from netauto.transport import Result
from test_dataset import INTENT, iso, probe_rows, snapshot

SRV_IP = "192.168.99.53"


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def iface(name, *addrs):
    return {"name": name, "state": "UP", "parent": None, "addresses": list(addrs), "mac": None}


def full_snapshot(**broken):
    """Snapshot khỏe của cả lab Ngày 55+: phần lõi + srv + relay trên r1/r2 + 3 máy khách.
    broken: tên → hàm sửa dict của thiết bị đó (để làm hỏng có chủ đích)."""
    snap = snapshot(iso(0))
    devs = {d["node"]: d for d in snap["devices"]}
    for r in ("r1", "r2"):
        devs[r]["service"] = {"dnsmasq": True, "config_sha": sha(services.relay_conf(INTENT, r))}
    devs["srv"] = {"node": "srv", "role": "server", "collected_at": iso(0), "reachable": True,
                   "interfaces": [iface("eth1", "192.168.99.53/24")], "routes": [], "vlans": [],
                   "ospf_neighbors": [], "errors": [], "ospf_facts": None, "ip_forward": None,
                   "service": {"dnsmasq": True, "config_sha": sha(services.server_conf(INTENT)),
                               "dns": SRV_IP, "leases": []}}
    for name, ip in (("may-in", "192.168.10.50/24"), ("laptop-khach", "192.168.30.102/24"),
                     ("laptop-eng", "192.168.20.122/24")):
        devs[name] = {"node": name, "role": "client", "collected_at": iso(0), "reachable": True,
                      "interfaces": [iface("eth1", ip)], "routes": [], "vlans": [], "ospf_neighbors": [],
                      "errors": [], "ospf_facts": None, "ip_forward": None, "service": {"dns": SRV_IP}}
    for node, fn in broken.items():
        fn(devs[node])
    snap["devices"] = list(devs.values())
    return snap


def pairs(findings):
    return sorted((f.node, f.check, f.kind, f.severity) for f in findings)


def set_service(**kv):
    return lambda d: d["service"].update(kv)


def set_addr(*addrs):
    return lambda d: d.update(interfaces=[iface("eth1", *addrs)])


class TestChecks(unittest.TestCase):
    def check(self, **broken):
        return pairs(check_snapshot(full_snapshot(**broken), INTENT))

    def test_a_healthy_lab_has_no_findings(self):
        self.assertEqual(self.check(), [])

    def test_dnsmasq_down_is_one_finding_not_three(self):
        """Tiến trình chết thì DNS và cấu hình không còn ý nghĩa: chỉ báo một lỗi."""
        got = self.check(srv=set_service(dnsmasq=False))
        self.assertEqual(got, [("srv", "service.dhcp", "down", "critical")])

    def test_dns_no_answer_and_wrong_answer(self):
        self.assertEqual(self.check(srv=set_service(dns=None)), [("srv", "service.dns", "down", "critical")])
        self.assertEqual(self.check(srv=set_service(dns="192.168.30.10")),
                         [("srv", "service.dns", "wrong", "critical")])

    def test_config_drift_on_the_server_is_a_warning(self):
        self.assertEqual(self.check(srv=set_service(config_sha="cu")),
                         [("srv", "service.config", "wrong", "warning")])

    def test_server_address_and_reachability(self):
        self.assertEqual(self.check(srv=set_addr()), [("srv", "service.address", "wrong", "critical")])
        self.assertEqual(self.check(srv=lambda d: d.update(reachable=False)),
                         [("srv", "service.reachable", "down", "critical")])
        snap = full_snapshot()
        snap["devices"] = [d for d in snap["devices"] if d["node"] != "srv"]
        self.assertEqual(pairs(check_snapshot(snap, INTENT)), [("srv", "service.reachable", "missing", "critical")])

    def test_relay_down_covers_only_its_vlans(self):
        f = check_snapshot(full_snapshot(r1=set_service(dnsmasq=False)), INTENT)
        self.assertEqual(pairs(f), [("r1", "service.relay", "down", "critical")])
        self.assertEqual(f[0].scope, (10, 30))
        self.assertEqual(self.check(r2=set_service(config_sha="cu")), [("r2", "service.relay", "wrong", "warning")])

    def test_client_without_address(self):
        got = self.check(**{"laptop-eng": lambda d: d.update(interfaces=[iface("eth1")], service={"dns": None})})
        self.assertEqual(got, [("laptop-eng", "client.lease", "missing", "critical")])

    def test_client_with_a_wrong_address(self):
        self.assertEqual(self.check(**{"laptop-eng": set_addr("192.168.30.150/24")}),
                         [("laptop-eng", "client.lease", "wrong", "critical")])
        self.assertEqual(self.check(**{"may-in": set_addr("192.168.10.120/24")}),       # lệch giữ chỗ
                         [("may-in", "client.lease", "wrong", "critical")])
        self.assertEqual(self.check(**{"laptop-khach": set_addr("192.168.30.20/24")}),  # ngoài dải
                         [("laptop-khach", "client.lease", "wrong", "warning")])

    def test_client_dns_and_reachability(self):
        self.assertEqual(self.check(**{"may-in": set_service(dns=None)}),
                         [("may-in", "client.dns", "down", "critical")])
        self.assertEqual(self.check(**{"may-in": lambda d: d.update(reachable=False)}),
                         [("may-in", "client.reachable", "down", "critical")])

    def test_without_services_in_the_intent_the_server_is_an_unknown_device(self):
        d = copy.deepcopy(INTENT)
        del d["services"], d["clients"]
        got = pairs(check_snapshot(full_snapshot(), d))
        self.assertIn(("srv", "device.unknown", "extra", "warning"), got)
        self.assertFalse([p for p in got if p[1].startswith(("service.", "client."))])


class TestAiStillSeesOnlyTheCore(unittest.TestCase):
    """Thêm DHCP/DNS không được làm lệch mô hình đã huấn luyện ở Ngày 52."""

    def test_core_mode_ignores_services_and_does_not_call_them_unknown(self):
        broken = full_snapshot(srv=set_service(dnsmasq=False), r1=set_service(dnsmasq=False))
        self.assertEqual(check_snapshot(broken, INTENT, services=False), [])

    def test_the_vector_is_the_same_whatever_happens_to_dhcp(self):
        healthy = dataset.step_vector(full_snapshot(), probe_rows(), INTENT)
        broken = dataset.step_vector(full_snapshot(srv=set_service(dnsmasq=False),
                                                   **{"may-in": set_service(dns=None)}), probe_rows(), INTENT)
        old_style = dataset.step_vector(snapshot(iso(0)), probe_rows(), INTENT)   # snapshot trước Ngày 55
        self.assertEqual(healthy, broken)
        self.assertEqual(healthy, old_style)
        self.assertEqual(healthy[-1], 1.0)                                         # sức khỏe 100


class TestLayers(unittest.TestCase):
    def roots(self, rows):
        return rootcause.assign_roots([dict(r, opened_snapshot=1) for r in rows])

    def test_routing_is_below_the_relay_and_the_relay_below_the_client(self):
        rows = [{"id": 1, "check_code": "router.ospf", "scope": "10,20,30,99"},
                {"id": 2, "check_code": "service.relay", "scope": "10,30"},
                {"id": 3, "check_code": "client.lease", "scope": "10"}]
        self.assertEqual(self.roots(rows), {1: None, 2: 1, 3: 1})

    def test_a_dead_server_is_the_root_of_client_dns_failures(self):
        rows = [{"id": 1, "check_code": "service.dhcp", "scope": "10,20,30,99"},
                {"id": 2, "check_code": "client.dns", "scope": "20"},
                {"id": 3, "check_code": "client.dns", "scope": "30"}]
        self.assertEqual(self.roots(rows), {1: None, 2: 1, 3: 1})

    def test_a_client_problem_is_never_the_parent_of_a_flow_problem(self):
        """Máy khách ở tầng trên cùng: lỗi của nó không bao giờ "giải thích" lỗi của mạng.
        (Chiều ngược lại có thể gán nhầm nếu hai việc trùng lúc: hạn chế đã biết của luật tầng.)"""
        rows = [{"id": 1, "check_code": "client.reachable", "scope": "10"},
                {"id": 2, "check_code": "perf.flow", "scope": "10"}]
        self.assertIsNone(self.roots(rows)[2])


class FakeRun:
    def __init__(self, missing=()):
        self.missing = set(missing)

    def __call__(self, node, cmd, timeout=10):
        if cmd == services.DNSMASQ_ALIVE:
            return Result(node not in self.missing, "7\n", "", 0 if node not in self.missing else 1)
        if cmd[0] == "sha256sum":
            return Result(True, f"abc123  {cmd[1]}\n", "", 0)
        if cmd[0] == "dig":
            return Result(True, f"{SRV_IP}\n", "", 0)
        if cmd[0] == "cat":
            return Result(True, "1798013651 02:00:00:30:01:01 192.168.30.102 laptop-khach 01:02\n", "", 0)
        if cmd[:2] == ["ip", "-j"]:
            return Result(True, "[]", "", 0)
        return Result(True, "", "", 0)


@unittest.skipUnless(shutil.which("pgrep") and shutil.which("awk"), "cần pgrep và awk")
class TestZombieIsNotAlive(unittest.TestCase):
    """Ngày 57b, đúng sự cố thật: `pkill dnsmasq` trên srv để lại zombie, pgrep vẫn thấy, monitor tưởng
    dnsmasq còn sống. Chạy thật lệnh kiểm tra với một tiến trình tên lạ (không đụng dnsmasq của máy)."""

    def test_a_live_process_counts_a_zombie_does_not(self):
        with tempfile.TemporaryDirectory() as d:
            exe = os.path.join(d, "netautoz9")
            shutil.copy(shutil.which("sleep"), exe)
            cmd = services.alive_cmd("netautoz9")
            self.assertNotEqual(subprocess.run(cmd).returncode, 0)            # chưa có tiến trình nào
            proc = subprocess.Popen([exe, "30"])
            try:
                time.sleep(0.2)
                self.assertEqual(subprocess.run(cmd).returncode, 0)           # đang sống
                os.kill(proc.pid, signal.SIGKILL)
                time.sleep(0.3)                                              # chưa wait(): thành zombie
                found = subprocess.run(["pgrep", "-x", "netautoz9"], capture_output=True)
                self.assertEqual(found.returncode, 0, "pgrep trần vẫn thấy zombie")
                self.assertNotEqual(subprocess.run(cmd).returncode, 0)        # lệnh mới thì không
            finally:
                proc.kill()
                proc.wait()


class TestCollector(unittest.TestCase):
    def test_server_relay_and_client_data(self):
        with patch.object(collector, "run", FakeRun()):
            srv = collector.collect_device("srv", "server", {"dns_server": SRV_IP, "dns_name": "srv.congty.local"})
            r1 = collector.collect_device("r1", "router", {"relay": True})
            cli = collector.collect_device("may-in", "client", {"dns_name": "srv.congty.local"})
            sw1 = collector.collect_device("sw1", "switch")
        self.assertEqual(srv.service, {"dnsmasq": True, "config_sha": "abc123", "dns": SRV_IP,
                                       "leases": [{"expires": 1798013651, "mac": "02:00:00:30:01:01",
                                                   "ip": "192.168.30.102", "name": "laptop-khach"}]})
        self.assertEqual(r1.service, {"dnsmasq": True, "config_sha": "abc123"})
        self.assertEqual(cli.service, {"dns": SRV_IP})
        self.assertIsNone(sw1.service)

    def test_a_dead_dnsmasq_is_data_not_a_collection_error(self):
        with patch.object(collector, "run", FakeRun(missing={"srv"})):
            srv = collector.collect_device("srv", "server", {"dns_server": SRV_IP, "dns_name": "srv.congty.local"})
        self.assertFalse(srv.service["dnsmasq"])
        self.assertEqual(srv.errors, [])

    def test_the_default_collection_covers_the_whole_lab(self):
        self.assertEqual(len(full_inventory(INTENT)), 12)
        extras = service_extras(INTENT)
        self.assertEqual(set(extras), {"srv", "r1", "r2", "may-in", "laptop-khach", "laptop-eng"})
        with patch.object(collector, "run", FakeRun()):
            snap = collector.collect_all()
        with_service = {d.node for d in snap.devices if d.service is not None}
        self.assertEqual(with_service, set(extras))


class TestWebAndAdvice(unittest.TestCase):
    def test_new_checks_have_their_own_groups(self):
        self.assertEqual(webdata.category_of("service.dhcp"), "service")
        self.assertEqual(webdata.category_of("client.lease"), "client")

    def test_advice_points_to_netauto_services(self):
        a = fixadvice.advice({"node": "srv", "check_code": "service.dhcp", "kind": "down", "scope": "10"}, INTENT)
        self.assertEqual(a["label"], "human")
        self.assertIn("python3 -m netauto.services --push --yes", [s["cmd"] for s in a["steps"]])
        c = fixadvice.advice({"node": "may-in", "check_code": "client.lease", "kind": "missing", "scope": "10"},
                             INTENT)
        self.assertTrue(any("dhcp.log" in (s["cmd"] or "") for s in c["steps"]))

    def test_the_fixer_leaves_dhcp_to_people(self):
        row = {"id": 1, "node": "srv", "check_code": "service.dhcp", "kind": "down",
               "opened_at": iso(0), "root_id": None}
        d = rem.decide([row], [], iso(100))
        self.assertEqual(d[0].action, "skip")
        self.assertIn("netauto.services", d[0].why)


if __name__ == "__main__":
    unittest.main()

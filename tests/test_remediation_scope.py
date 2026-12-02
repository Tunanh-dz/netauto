"""Phạm vi tự sửa (Ngày 35): danh sách trắng phải khớp với những gì apply thật sự sửa được.

Ba ràng buộc được khóa bằng test:
  1. Mỗi cặp (kiểm tra, kiểu lỗi) trong REMEDIABLE: check thật sự báo được cặp đó VÀ plan cho ra
     ít nhất một bước thêm mà apply chạy không cần --prune. Nếu không, bộ tự sửa sẽ "sửa" mà
     không có gì thay đổi (kết quả ineffective, tính vào cầu chì).
  2. Không cặp nào có kiểu "extra": gỡ thứ thừa luôn cần --prune, tức luôn cần người.
  3. Mọi cặp mà check.py và perf.py có thể báo đều phải được xếp vào đúng một nơi: danh sách
     trắng hoặc NOT_REMEDIABLE (kèm lý do). Thêm một kiểm tra mới mà quên phân loại thì test đỏ.
"""
import re
import unittest
from pathlib import Path

from netauto import apply as apply_mod
from netauto import check, perf
from netauto import remediation as rem
from netauto.intent import load_intent
from netauto.plan import build_plan

# Intent cố định (4 VLAN) thay vì intent thật: các thiết bị giả bên dưới dựng theo mạng gốc,
# nên thêm phòng ban vào intent/network.yml không được làm đỏ các test này.
INTENT = load_intent(str(Path(__file__).resolve().parent / "fixtures" / "network_base.yml"))


def iface(name, addrs=(), state="UP", parent=None):
    return {"name": name, "state": state, "parent": parent, "addresses": list(addrs)}


def vlans(ports):
    return [{"port": p, "vlans": [{"vid": v, "pvid": pv, "untagged": pv} for v, pv in entries]}
            for p, entries in ports.items()]


def device(node, interfaces, routes=(), ports=None, neighbors=()):
    return {"node": node, "reachable": True, "interfaces": list(interfaces),
            "routes": list(routes), "vlans": vlans(ports or {}),
            "ospf_neighbors": list(neighbors)}


def r1(drop=None, down=None, no_addr=None):
    spec = {"eth1.10": (["192.168.10.1/24"], "eth1"), "eth1.30": (["192.168.30.1/24"], "eth1"),
            "eth2": (["10.0.12.1/30"], None)}
    ifaces = [iface("eth1")]
    for name, (addrs, parent) in spec.items():
        if name == drop:
            continue
        ifaces.append(iface(name, [] if name == no_addr else addrs,
                            "DOWN" if name == down else "UP", parent))
    return device("r1", ifaces,
                  routes=[{"dst": "192.168.20.0/24", "protocol": "ospf"},
                          {"dst": "192.168.99.0/24", "protocol": "ospf"}],
                  neighbors=[{"router_id": "2.2.2.2", "state": "Full/-"}])


GOOD_SW1 = {"eth1": [(10, False), (30, False)], "eth2": [(10, True)],
            "eth3": [(30, True)], "br0": [(1, True)]}


def sw1(**changes):
    ports = {p: list(v) for p, v in GOOD_SW1.items()}
    ports.update(changes)
    return device("sw1", [iface(n) for n in ("br0", "eth1", "eth2", "eth3")], ports=ports)


def h_sales(state="UP", addrs=("192.168.10.10/24",), routes=({"dst": "default", "gateway": "192.168.10.1"},)):
    return device("h-sales", [iface("eth1", addrs, state)], routes=list(routes))


# (kiểm tra, kiểu lỗi) -> thiết bị bị lỗi đúng kiểu đó
CASES = {
    ("router.subinterface", "down"): r1(down="eth1.10"),
    ("router.subinterface", "missing"): r1(drop="eth1.10"),
    ("router.subinterface", "wrong"): r1(no_addr="eth1.10"),
    ("router.uplink", "down"): r1(down="eth2"),
    ("router.uplink", "wrong"): r1(no_addr="eth2"),
    ("switch.trunk", "missing"): sw1(eth1=[(10, False)]),
    ("switch.access", "missing"): sw1(eth2=[]),
    ("switch.access", "wrong"): sw1(eth2=[(10, False)]),
    ("host.interface", "down"): h_sales(state="DOWN", routes=()),
    ("host.interface", "wrong"): h_sales(addrs=(), routes=()),
    ("host.gateway", "wrong"): h_sales(routes=()),
}

CHECKERS = {"router": check.check_router, "switch": check.check_switch, "host": check.check_host}


def findings_of(dev):
    node = dev["node"]
    kind = "router" if node in INTENT["routers"] else "switch" if node in INTENT["switches"] else "host"
    return CHECKERS[kind](node, dev, INTENT)


def pairs_in_source(module):
    text = Path(module.__file__).read_text(encoding="utf-8")
    found = re.findall(r'Finding\(\s*[^,]+,\s*"([\w.]+)",\s*"\w+",\s*"(\w+)"', text)
    return set(found)


class TestWhitelistMatchesApply(unittest.TestCase):
    def test_cases_cover_exactly_the_whitelist(self):
        self.assertEqual(set(CASES), set(rem.REMEDIABLE))

    def test_check_reports_each_whitelisted_pair(self):
        for (code, kind), dev in CASES.items():
            got = {(f.check, f.kind) for f in findings_of(dev)}
            self.assertIn((code, kind), got, f"check không báo {code}/{kind}")

    def test_plan_has_a_step_apply_runs_without_prune(self):
        for (code, kind), dev in CASES.items():
            items = build_plan(INTENT, {"devices": [dev]}, nodes={dev["node"]})
            chosen = apply_mod.select_items(items, prune=False)
            doable = [i for i in chosen if i.action in ("add", "remove")]
            self.assertTrue(doable, f"apply không có việc gì để sửa {code}/{kind}")
            self.assertFalse([i for i in items if i.action == "blocked"],
                             f"{code}/{kind} bị chặn do hạ tầng")

    def test_no_whitelisted_pair_needs_removal(self):
        for code, kind in rem.REMEDIABLE:
            self.assertNotEqual(kind, "extra", (code, kind))
        for (code, kind), dev in CASES.items():
            items = build_plan(INTENT, {"devices": [dev]}, nodes={dev["node"]})
            doable = apply_mod.select_items(items, prune=False)
            for i in doable:
                self.assertNotIn(i.kind, apply_mod.PRUNE_KINDS, (code, kind))


class TestEveryPairIsClassified(unittest.TestCase):
    def test_all_reportable_pairs_are_classified_exactly_once(self):
        reportable = pairs_in_source(check) | pairs_in_source(perf)
        self.assertGreaterEqual(len(reportable), 20)           # regex còn bắt được
        fixable, refused = set(rem.REMEDIABLE), set(rem.NOT_REMEDIABLE)
        self.assertFalse(fixable & refused, "một cặp nằm ở cả hai nơi")
        self.assertEqual(reportable, fixable | refused,
                         "có cặp check chưa được phân loại, hoặc phân loại thừa")

    def test_every_refusal_has_a_reason(self):
        for pair, why in rem.NOT_REMEDIABLE.items():
            self.assertIsInstance(why, str, pair)
            self.assertGreater(len(why.strip()), 10, pair)

    def test_missing_physical_port_is_refused_not_whitelisted(self):
        # cổng vật lý (eth2 của r1) mất thì apply chặn: bộ tự sửa chỉ nhận về "refused"
        dev = r1(drop="eth2")
        items = build_plan(INTENT, {"devices": [dev]}, nodes={"r1"})
        self.assertTrue([i for i in items if i.action == "blocked"])
        self.assertNotIn(("router.uplink", "missing"), rem.REMEDIABLE)
        self.assertIn(("router.uplink", "missing"), rem.NOT_REMEDIABLE)

    def test_removals_are_refused_because_of_prune(self):
        for pair in (("switch.trunk", "extra"), ("switch.access", "extra")):
            self.assertIn("prune", rem.NOT_REMEDIABLE[pair])


class TestDecideWithExtendedList(unittest.TestCase):
    NOW = "2026-01-01T10:01:40+00:00"

    def row(self, i, node, code, kind):
        return {"id": i, "node": node, "check_code": code, "kind": kind,
                "opened_at": "2026-01-01T10:00:00+00:00", "root_id": None}

    def test_every_whitelisted_pair_is_fixed(self):
        for (code, kind), dev in CASES.items():
            d = rem.decide([self.row(1, dev["node"], code, kind)], [], self.NOW)
            self.assertEqual(d[0].action, "fix", (code, kind))

    def test_refused_pair_says_why(self):
        d = rem.decide([self.row(1, "sw1", "switch.access", "extra")], [], self.NOW)
        self.assertEqual(d[0].action, "skip")
        self.assertIn("danh sách tự sửa", d[0].why)
        self.assertIn("prune", d[0].why)

    def test_refused_pair_without_reason_still_skips(self):
        d = rem.decide([self.row(1, "r1", "made.up", "kind")], [], self.NOW)
        self.assertEqual(d[0].action, "skip")
        self.assertIn("danh sách tự sửa", d[0].why)


if __name__ == "__main__":
    unittest.main()

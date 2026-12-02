"""Ngày 36: "Cách khắc phục" cho từng sự cố (hàm thuần, không đụng DB hay thiết bị).

Ràng buộc được khóa bằng test:
  1. Mỗi cặp (mã kiểm tra, kiểu lỗi) có đúng một nhãn: Tự sửa, Cần duyệt, Cần người, Triệu chứng.
     Nhãn Tự sửa trùng khớp danh sách trắng của bộ tự sửa (không có hai nguồn sự thật).
  2. Mỗi nhãn có các bước cụ thể, có lệnh chép được, đúng thiết bị của sự cố.
  3. Chỉ nhãn Cần duyệt mới gợi ý --prune (gỡ cấu hình luôn cần người quyết).
"""
import unittest
from pathlib import Path

from netauto import fixadvice as fa
from netauto import remediation as rem
from netauto.intent import load_intent

INTENT = load_intent(str(Path(__file__).resolve().parent / "fixtures" / "network_base.yml"))


def incident(node, code, kind, message="m", scope="10"):
    return {"id": 7, "node": node, "check_code": code, "kind": kind, "message": message, "scope": scope}


def cmds(adv):
    return [s["cmd"] for s in adv["steps"] if s.get("cmd")]


ALL_PAIRS = set(rem.REMEDIABLE) | set(rem.NOT_REMEDIABLE)


class TestClassify(unittest.TestCase):
    def test_whitelist_is_exactly_the_auto_label(self):
        auto = {p for p in ALL_PAIRS if fa.classify(*p) == "auto"}
        self.assertEqual(auto, set(rem.REMEDIABLE))

    def test_every_known_pair_has_one_of_four_labels(self):
        for p in ALL_PAIRS:
            self.assertIn(fa.classify(*p), fa.LABELS, p)

    def test_removing_extra_vlans_needs_approval(self):
        self.assertEqual(fa.classify("switch.trunk", "extra"), "approve")
        self.assertEqual(fa.classify("switch.access", "extra"), "approve")

    def test_routes_and_ping_flows_are_symptoms(self):
        self.assertEqual(fa.classify("router.route", "missing"), "symptom")
        self.assertEqual(fa.classify("perf.flow", "down"), "symptom")
        self.assertEqual(fa.classify("perf.flow", "degraded"), "symptom")

    def test_infrastructure_and_unknown_devices_need_a_person(self):
        for p in [("router.uplink", "missing"), ("host.interface", "missing"), ("device.reachable", "down"),
                  ("device.reachable", "missing"), ("device.unknown", "extra"), ("router.ospf", "missing"),
                  ("switch.trunk", "wrong")]:
            self.assertEqual(fa.classify(*p), "human", p)

    def test_unknown_pair_falls_back_to_a_person(self):
        self.assertEqual(fa.classify("something.new", "odd"), "human")

    def test_labels_have_vietnamese_names(self):
        self.assertEqual(fa.LABELS, {"auto": "Tự sửa", "approve": "Cần duyệt",
                                     "human": "Cần người", "symptom": "Triệu chứng"})


class TestAdvice(unittest.TestCase):
    def test_every_pair_gives_summary_and_at_least_one_step(self):
        for code, kind in ALL_PAIRS:
            adv = fa.advice(incident("sw1", code, kind), INTENT)
            self.assertTrue(adv["summary"], (code, kind))
            self.assertTrue(adv["steps"], (code, kind))
            for s in adv["steps"]:
                self.assertTrue(s["text"], (code, kind))
            self.assertEqual(adv["label"], fa.classify(code, kind))
            self.assertEqual(adv["label_text"], fa.LABELS[adv["label"]])

    def test_only_approval_suggests_prune(self):
        for code, kind in ALL_PAIRS:
            adv = fa.advice(incident("sw1", code, kind), INTENT)
            has_prune = any("--prune" in c for c in cmds(adv))
            self.assertEqual(has_prune, adv["label"] == "approve", (code, kind))

    def test_approval_previews_before_applying(self):
        adv = fa.advice(incident("sw1", "switch.trunk", "extra", "trunk eth1 có VLAN 50 thừa", "50"), INTENT)
        c = cmds(adv)
        self.assertIn("python3 -m netauto.apply --node sw1 --prune", c)
        self.assertIn("python3 -m netauto.apply --node sw1 --prune --yes", c)
        self.assertLess(c.index("python3 -m netauto.apply --node sw1 --prune"),
                        c.index("python3 -m netauto.apply --node sw1 --prune --yes"))

    def test_auto_fix_explains_waiting_and_gives_manual_fallback(self):
        adv = fa.advice(incident("r1", "router.subinterface", "down"), INTENT)
        self.assertIn("15 giây", " ".join(s["text"] for s in adv["steps"]))
        self.assertIn("python3 -m netauto.apply --node r1", cmds(adv))
        self.assertIn("python3 -m netauto.apply --node r1 --yes", cmds(adv))

    def test_refusal_reason_comes_from_remediation(self):
        adv = fa.advice(incident("sw1", "switch.trunk", "extra"), INTENT)
        self.assertEqual(adv["why"], rem.NOT_REMEDIABLE[("switch.trunk", "extra")])
        self.assertIsNone(fa.advice(incident("r1", "router.subinterface", "down"), INTENT)["why"])

    def test_missing_physical_port_means_redeploying_the_lab(self):
        adv = fa.advice(incident("h-sales", "host.interface", "missing"), INTENT)
        self.assertTrue(any("containerlab redeploy" in c for c in cmds(adv)))

    def test_unreachable_device_points_at_its_container(self):
        adv = fa.advice(incident("r2", "device.reachable", "down"), INTENT)
        self.assertTrue(any("clab-entlab-r2" in c for c in cmds(adv)))

    def test_ospf_checks_the_neighbour_table(self):
        adv = fa.advice(incident("r1", "router.ospf", "missing"), INTENT)
        self.assertTrue(any("show ip ospf neighbor" in c and "clab-entlab-r1" in c for c in cmds(adv)))

    def test_trunk_flags_use_the_trunk_port_of_the_intent_and_the_vlan_in_scope(self):
        adv = fa.advice(incident("sw1", "switch.trunk", "wrong", scope="30"), INTENT)
        joined = " ".join(cmds(adv))
        self.assertIn("bridge vlan del dev eth1 vid 30", joined)
        self.assertIn("bridge vlan add dev eth1 vid 30", joined)
        self.assertNotIn("pvid", joined)

    def test_symptom_points_to_the_root_cause(self):
        adv = fa.advice(incident("r2", "router.route", "missing"), INTENT)
        self.assertIn("gốc", adv["summary"])
        self.assertIn("python3 -m netauto.plan --node r2", cmds(adv))

    def test_decision_of_the_remediation_service_is_passed_through(self):
        d = {"action": "skip", "why": "đang bảo trì, không can thiệp"}
        adv = fa.advice(incident("r1", "router.subinterface", "down"), INTENT, decision=d)
        self.assertEqual(adv["decision"], d)
        self.assertIsNone(fa.advice(incident("r1", "router.subinterface", "down"), INTENT)["decision"])

    def test_unknown_pair_still_gives_a_safe_preview(self):
        adv = fa.advice(incident("r1", "something.new", "odd"), INTENT)
        self.assertEqual(cmds(adv), ["python3 -m netauto.plan --node r1"])


if __name__ == "__main__":
    unittest.main()

"""Ngày 40 (giao diện mới, bước 3): mức rủi ro và phạm vi ảnh hưởng của từng mục trong kế hoạch.

Hàm thuần, tính từ intent: không đụng thiết bị. Ba mức:
  Cao        - chạm vào liên lạc giữa hai router (cổng uplink, OSPF) hoặc việc chuyển tiếp gói của router
  Trung bình - cổng ra (gateway) của một VLAN trên router; gỡ IP/giao diện con thừa trên router; bridge của switch
  Thấp       - VLAN trên cổng switch, thay đổi trên máy trạm, gỡ VLAN không có trong intent
Phạm vi ảnh hưởng = các luồng đo (probes) đi qua phần bị thay đổi.
"""
import unittest
from pathlib import Path

from netauto import risk
from netauto.intent import load_intent

INTENT = load_intent(str(Path(__file__).resolve().parent / "fixtures" / "network_base.yml"))
CROSS = ["h-guest → h-mgmt", "h-sales → h-eng"]          # luồng đi qua liên kết r1-r2


def item(node, action, kind, target, command="cmd"):
    return {"node": node, "action": action, "kind": kind, "target": target, "command": command,
            "channel": "vtysh" if kind.startswith("ospf") else "shell", "reason": ""}


def level(*args):
    return risk.assess(item(*args), INTENT)


class TestLevels(unittest.TestCase):
    def test_uplink_of_a_router_is_high_and_hits_flows_between_routers(self):
        r = level("r1", "add", "addr", "eth2", "ip addr add 10.0.12.1/30 dev eth2")
        self.assertEqual(r["level"], "high")
        self.assertEqual(sorted(r["flows"]), CROSS)

    def test_ospf_is_high(self):
        self.assertEqual(level("r2", "add", "ospf", "config")["level"], "high")
        self.assertEqual(level("r2", "remove", "ospf-extra", "network 10.9.9.0/30 area 0")["level"], "high")

    def test_packet_forwarding_is_high_and_hits_every_flow_through_the_router(self):
        r = level("r1", "add", "sysctl", "net.ipv4.ip_forward")
        self.assertEqual(r["level"], "high")
        self.assertIn("h-sales → h-guest", r["flows"])         # cùng r1, định tuyến giữa VLAN

    def test_gateway_of_a_vlan_is_mid_and_hits_that_vlans_flows(self):
        r = level("r1", "add", "addr", "eth1.10", "ip addr add 192.168.10.1/24 dev eth1.10")
        self.assertEqual(r["level"], "mid")
        self.assertEqual(sorted(r["flows"]), ["h-sales → h-eng", "h-sales → h-guest"])

    def test_extra_address_on_a_router_is_mid(self):
        self.assertEqual(level("r1", "remove", "addr-extra", "eth1.10 192.168.10.7/24")["level"], "mid")

    def test_extra_vlan_on_a_switch_is_low_with_no_flow(self):
        r = level("sw1", "remove", "vlan-extra", "eth1 vid 50", "bridge vlan del dev eth1 vid 50")
        self.assertEqual(r["level"], "low")
        self.assertEqual(r["flows"], [])
        self.assertIn("không có trong intent", r["why"])

    def test_vlan_on_a_switch_port_is_low_but_names_its_flows(self):
        r = level("sw1", "add", "vlan-trunk", "eth1 vid 30")
        self.assertEqual(r["level"], "low")
        self.assertEqual(r["flows"], ["h-guest → h-mgmt", "h-sales → h-guest"])

    def test_bridge_of_a_switch_is_mid(self):
        self.assertEqual(level("sw2", "add", "bridge", "br0")["level"], "mid")

    def test_host_changes_are_low_and_hit_only_that_host(self):
        r = level("h-eng", "add", "default-route", "eth1", "ip route replace default via 192.168.20.1")
        self.assertEqual(r["level"], "low")
        self.assertEqual(sorted(r["flows"]), ["h-eng → h-mgmt", "h-sales → h-eng"])

    def test_every_result_has_a_vietnamese_label_and_reason(self):
        for args in [("r1", "add", "addr", "eth2"), ("r1", "add", "subif", "eth1.30"), ("h-x", "add", "addr", "eth1")]:
            r = level(*args)
            self.assertEqual(r["label"], risk.LABELS[r["level"]])
            self.assertTrue(r["why"])
        self.assertEqual(risk.LABELS, {"low": "Thấp", "mid": "Trung bình", "high": "Cao"})


class TestPlan(unittest.TestCase):
    PLAN = {"items": [item("sw1", "ok", "vlan-trunk", "eth1 vid 10"),
                      item("sw1", "remove", "vlan-extra", "eth1 vid 50"),
                      item("r1", "add", "addr", "eth2")],
            "summary": {}, "devices": []}

    def test_one_entry_per_item_and_none_for_items_already_right(self):
        r = risk.assess_plan(self.PLAN, INTENT)
        self.assertEqual(len(r["items"]), 3)
        self.assertIsNone(r["items"][0])
        self.assertEqual(r["items"][1]["level"], "low")

    def test_overall_level_is_the_worst_and_per_device_levels_are_kept(self):
        r = risk.assess_plan(self.PLAN, INTENT)
        self.assertEqual(r["level"], "high")
        self.assertEqual(r["nodes"], {"sw1": "low", "r1": "high"})
        self.assertEqual(sorted(r["flows"]), CROSS)

    def test_nothing_to_change_is_low(self):
        r = risk.assess_plan({"items": [self.PLAN["items"][0]], "summary": {}, "devices": []}, INTENT)
        self.assertEqual((r["level"], r["flows"]), ("low", []))

    def test_confirm_word_is_the_device_or_whole_network(self):
        self.assertEqual(risk.confirm_word("r1"), "r1")
        self.assertEqual(risk.confirm_word(None), "toàn mạng")


if __name__ == "__main__":
    unittest.main()

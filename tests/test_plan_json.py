"""Ngày 39 (giao diện mới, bước 2): kế hoạch dạng dữ liệu có cấu trúc (plan --json) cho trang web.

Web không còn phải đọc chữ dòng lệnh: mỗi mục có thiết bị, loại việc, đối tượng, lệnh, lý do; kèm tổng theo
thiết bị và toàn mạng. Mã thoát giữ nguyên như bản chữ (0 = khớp, 2 = có việc).
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from netauto import plan
from netauto.plan import PlanItem

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = str(ROOT / "tests" / "fixtures" / "network_base.yml")

ITEMS = [
    PlanItem("sw1", "ok", "vlan-trunk", "eth1 vid 10", "bridge vlan add dev eth1 vid 10"),
    PlanItem("sw1", "remove", "vlan-extra", "eth1 vid 50", "bridge vlan del dev eth1 vid 50", reason="VLAN không có trong intent"),
    PlanItem("r1", "add", "addr", "eth2", "ip addr add 10.0.12.1/30 dev eth2"),
    PlanItem("r1", "ok", "port-up", "eth2", "ip link set eth2 up"),
    PlanItem("r1", "unknown", "ospf", "config", "router ospf", "vtysh", "snapshot chưa đọc được cấu hình OSPF"),
    PlanItem("h-x", "blocked", "device", "h-x", "", reason="thiết bị không truy cập được"),
]


class TestPlanJson(unittest.TestCase):
    def test_every_item_keeps_all_fields(self):
        data = plan.plan_json(ITEMS)
        self.assertEqual(len(data["items"]), len(ITEMS))
        first = data["items"][1]
        self.assertEqual(first, {"node": "sw1", "action": "remove", "kind": "vlan-extra", "target": "eth1 vid 50",
                                 "command": "bridge vlan del dev eth1 vid 50", "channel": "shell",
                                 "reason": "VLAN không có trong intent"})

    def test_summary_counts_the_whole_network(self):
        s = plan.plan_json(ITEMS)["summary"]
        self.assertEqual(s, {"devices": 3, "ok": 2, "add": 1, "remove": 1, "blocked": 1, "unknown": 1,
                             "has_changes": True})

    def test_per_device_counts_in_plan_order(self):
        devices = plan.plan_json(ITEMS)["devices"]
        self.assertEqual([d["node"] for d in devices], ["sw1", "r1", "h-x"])
        self.assertEqual(devices[1], {"node": "r1", "ok": 1, "add": 1, "remove": 0, "blocked": 0, "unknown": 1})

    def test_matching_network_has_no_changes(self):
        s = plan.plan_json([ITEMS[0], ITEMS[3]])["summary"]
        self.assertFalse(s["has_changes"])
        self.assertEqual(s["add"] + s["remove"] + s["blocked"], 0)

    def test_it_is_plain_json(self):
        json.dumps(plan.plan_json(ITEMS), ensure_ascii=False)


class TestPlanJsonCli(unittest.TestCase):
    def run_cli(self, *args):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        return subprocess.run([sys.executable, "-m", "netauto.plan", *args], capture_output=True, text=True,
                              env=env, cwd=str(ROOT), timeout=60)

    def test_json_flag_prints_one_json_line_and_keeps_the_exit_code(self):
        with tempfile.TemporaryDirectory() as d:
            snap = os.path.join(d, "snap.json")
            Path(snap).write_text(json.dumps({"taken_at": "2026-01-01T00:00:00+07:00", "devices": []}), encoding="utf-8")
            cp = self.run_cli("--intent", FIXTURE, "--snapshot", snap, "--json")
        self.assertEqual(cp.returncode, 2)                        # mọi thiết bị không truy cập được: bị chặn
        last = [line for line in cp.stdout.splitlines() if line.strip()][-1]
        data = json.loads(last)
        self.assertEqual(data["summary"]["blocked"], data["summary"]["devices"])
        self.assertNotIn("KẾT LUẬN", cp.stdout)                   # không trộn bản chữ vào

    def test_node_filter_works_with_json(self):
        with tempfile.TemporaryDirectory() as d:
            snap = os.path.join(d, "snap.json")
            Path(snap).write_text(json.dumps({"taken_at": "x", "devices": []}), encoding="utf-8")
            cp = self.run_cli("--intent", FIXTURE, "--snapshot", snap, "--json", "--node", "sw1")
        data = json.loads(cp.stdout.strip().splitlines()[-1])
        self.assertEqual([d["node"] for d in data["devices"]], ["sw1"])


if __name__ == "__main__":
    unittest.main()

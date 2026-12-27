import unittest
from types import SimpleNamespace

from netauto.apply import apply_node, group_by_node, select_items, to_units, undo_verdict
from netauto.intent import load_intent
from netauto.plan import PlanItem

INTENT = load_intent()      # chạy từ thư mục ~/netauto


def item(action, kind="subif", target="eth1.10", command="ip link set eth1.10 up",
         channel="shell", node="r1"):
    return PlanItem(node, action, kind, target, command, channel)


def fake_run(results):
    """Hàm run giả: trả lần lượt các kết quả (ok, stdout, stderr) và ghi lại các lệnh đã gọi."""
    queue, calls = list(results), []

    def run(node, argv, timeout=20):
        calls.append((node, argv))
        ok, out, err = queue.pop(0)
        return SimpleNamespace(ok=ok, stdout=out, stderr=err, returncode=0 if ok else 1)
    run.calls = calls
    return run


OK = (True, "", "")
ADDRS = ('[{"ifname": "lo", "addr_info": []}, {"ifname": "eth1", "addr_info": [{"family": "inet", '
         '"local": "192.168.10.10", "prefixlen": 24}]}]')


class TestSelect(unittest.TestCase):
    def test_prune_kinds_need_flag(self):
        items = [item("ok"), item("add"),
                 item("unknown", "ospf", "router", "router ospf", "vtysh"),
                 item("remove", "vlan-del-default"), item("remove", "vlan-extra")]
        self.assertEqual([i.kind for i in select_items(items)],
                         ["subif", "ospf", "vlan-del-default"])
        self.assertEqual(len(select_items(items, prune=True)), 4)

    def test_nodes_ordered_switch_router_host(self):
        items = [item("add", node="h-sales"), item("add", node="r1"), item("add", node="sw1")]
        self.assertEqual(list(group_by_node(items, INTENT)), ["sw1", "r1", "h-sales"])

    def test_vtysh_lines_grouped_into_one_unit(self):
        vt = dict(kind="ospf", channel="vtysh")
        items = [item("add"), item("unknown", target="a", command="router ospf", **vt),
                 item("unknown", target="b", command=" network x area 0", **vt), item("add")]
        self.assertEqual([(c, len(g)) for c, g in to_units(items)],
                         [("shell", 1), ("vtysh", 2), ("shell", 1)])


class TestApplyNode(unittest.TestCase):
    def test_command_is_split_into_argv(self):
        run = fake_run([OK])
        apply_node("sw1", [item("add", command="bridge vlan add dev eth3 vid 30 pvid untagged")], run)
        self.assertEqual(run.calls[0][1], ["bridge", "vlan", "add", "dev", "eth3", "vid", "30",
                                           "pvid", "untagged"])

    def test_already_exists_is_tolerated_and_continues(self):
        run = fake_run([(False, "", "RTNETLINK answers: File exists"), OK])
        out = apply_node("r1", [item("add"), item("add", target="eth1.30")], run)
        self.assertEqual([o.status for o in out], ["exists", "done"])

    def addr(self, seen, command="ip addr add 192.168.10.10/24 dev eth1", why="Error: ipv4: Address already assigned."):
        run = fake_run([(False, "", why), seen])
        return apply_node("h-sales", [item("add", "addr", "eth1", command)], run)[0], run

    def test_address_already_assigned_is_only_believed_after_reading_the_port(self):
        out, run = self.addr((True, ADDRS, ""))
        self.assertEqual(out.status, "exists")
        self.assertEqual(run.calls[1][1], ["ip", "-j", "addr"])

    def test_address_on_another_port_or_with_another_prefix_is_still_a_failure(self):
        for command in ("ip addr add 192.168.10.10/24 dev eth2", "ip addr add 192.168.10.10/25 dev eth1",
                        "ip addr add 192.168.10.1/24 dev eth1"):
            self.assertEqual(self.addr((True, ADDRS, ""), command)[0].status, "failed", command)

    def test_an_unreadable_port_is_a_failure_not_a_guess(self):
        for seen in ((False, "", "timeout"), (True, "không phải JSON", "")):
            self.assertEqual(self.addr(seen)[0].status, "failed")

    def test_file_exists_for_an_address_is_checked_too(self):
        self.assertEqual(self.addr((True, "[]", ""), why="RTNETLINK answers: File exists")[0].status, "failed")

    def test_real_failure_stops_the_node(self):
        run = fake_run([OK, (False, "", "Cannot find device"), OK])
        out = apply_node("r1", [item("add"), item("add", target="b"), item("add", target="c")], run)
        self.assertEqual([o.status for o in out], ["done", "failed"])
        self.assertEqual(len(run.calls), 2)

    def test_vtysh_sent_as_one_session(self):
        vt = dict(kind="ospf", channel="vtysh")
        items = [item("unknown", command="router ospf", **vt),
                 item("unknown", command=" ospf router-id 1.1.1.1", **vt)]
        run = fake_run([OK])
        out = apply_node("r1", items, run)
        self.assertEqual(out[0].status, "done")
        self.assertEqual(run.calls[0][1], ["vtysh", "-c", "configure terminal",
                                           "-c", "router ospf", "-c", "ospf router-id 1.1.1.1"])

    def test_vtysh_percent_error_is_failure_even_with_exit_0(self):
        items = [item("unknown", kind="ospf", command="bad cmd", channel="vtysh")]
        out = apply_node("r1", items, fake_run([(True, "% Unknown command: bad\n", "")]))
        self.assertEqual(out[0].status, "failed")

    def test_vtysh_missing_conf_warning_is_not_failure(self):
        items = [item("unknown", kind="ospf", command="router ospf", channel="vtysh")]
        warn = "% Can't open configuration file /etc/frr/vtysh.conf due to 'No such file or directory'.\n"
        self.assertEqual(apply_node("r1", items, fake_run([(True, warn, "")]))[0].status, "done")
        both = warn + "% Unknown command: x\n"
        out = apply_node("r1", items, fake_run([(True, both, "")]))
        self.assertEqual((out[0].status, out[0].detail), ("failed", "% Unknown command: x"))
        
    def test_vtysh_semicolon_command_is_split_into_lines(self):
        items = [item("remove", kind="ospf-extra", channel="vtysh",
                      command="router ospf; no network 1.1.1.0/24 area 0; exit")]
        run = fake_run([OK])
        apply_node("r1", items, run)
        self.assertEqual(run.calls[0][1], ["vtysh", "-c", "configure terminal", "-c", "router ospf",
                                           "-c", "no network 1.1.1.0/24 area 0", "-c", "exit"])


class TestUndoVerdict(unittest.TestCase):
    """Chỉ được nói "đã khôi phục" khi mọi lệnh hoàn tác chạy được VÀ đọc lại thiết bị thấy giống lúc đầu."""
    BEFORE = [item("add"), item("ok", target="eth1.30")]
    GOOD = [{"node": "r1", "command": "ip link del eth1.10", "ok": True}]

    def test_everything_back_is_recovered(self):
        v = undo_verdict(self.GOOD, [], self.BEFORE, list(self.BEFORE), [])
        self.assertEqual(v, {"recovered": True, "problems": [], "unverified": []})

    def test_a_failed_undo_command_is_not_recovered_even_if_flows_are_up(self):
        v = undo_verdict([dict(self.GOOD[0], ok=False)], [], self.BEFORE, self.BEFORE, [])
        self.assertFalse(v["recovered"])
        self.assertIn("ip link del eth1.10", v["problems"][0])

    def test_a_device_that_still_differs_is_not_recovered(self):
        v = undo_verdict(self.GOOD, [], self.BEFORE, [item("ok"), item("ok", target="eth1.30")], [])
        self.assertFalse(v["recovered"])
        self.assertEqual(v["problems"], ["còn khác lúc đầu: r1 subif eth1.10"])

    def test_a_device_that_cannot_be_read_again_is_not_recovered(self):
        self.assertFalse(undo_verdict(self.GOOD, [], self.BEFORE, None, [])["recovered"])

    def test_a_broken_flow_is_not_recovered(self):
        flow = SimpleNamespace(src="h-a", dst="h-b")
        self.assertFalse(undo_verdict(self.GOOD, [], self.BEFORE, self.BEFORE, [flow])["recovered"])

    def test_ospf_is_reported_as_unverified_not_as_fine(self):
        v = undo_verdict(self.GOOD, [item("unknown", "ospf", channel="vtysh")], self.BEFORE, self.BEFORE, [])
        self.assertEqual((v["recovered"], v["unverified"]), (True, ["ospf"]))


if __name__ == "__main__":
    unittest.main()
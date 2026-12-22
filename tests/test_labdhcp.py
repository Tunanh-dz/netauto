"""Ngày 55: DHCP + DNS trong lab. Các file lab viết tay phải khớp intent (Ngày 56 sẽ sinh chúng từ intent),
và intent kiểm tra được những sai lầm hay gặp: dải cấp phát trùng địa chỉ tĩnh, thiếu relay, MAC sai..."""
import copy
import ipaddress
import re
import unittest
from pathlib import Path

import yaml

from netauto.intent import load_intent, validate_intent

ROOT = Path(__file__).resolve().parent.parent
LAB = ROOT / "lab"
INTENT = load_intent(str(ROOT / "intent" / "network.yml"))
TOPO = yaml.safe_load((LAB / "topology.clab.yml").read_text(encoding="utf-8"))
SVC, CLIENTS = INTENT["services"], INTENT["clients"]
SRV = SVC["server"]
SRV_IP = str(ipaddress.ip_interface(SRV["ip"]).ip)


def text(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def conf_lines(rel):
    return [ln.split("#")[0].strip() for ln in text(rel).splitlines() if ln.split("#")[0].strip()]


class TestImages(unittest.TestCase):
    def test_two_dockerfiles_add_dnsmasq(self):
        frr = text("lab/images/frr-relay/Dockerfile")
        self.assertIn("FROM quay.io/frrouting/frr:10.4.5", frr)
        self.assertIn("apk add --no-cache dnsmasq", frr)
        srv = text("lab/images/srv/Dockerfile")
        self.assertRegex(srv, r"FROM alpine:3\.20")
        for pkg in ("dnsmasq", "iproute2", "bind-tools"):
            self.assertIn(pkg, srv)

    def test_lab_sh_builds_them_and_topology_uses_them(self):
        lab = text("scripts/lab.sh")
        self.assertIn("netauto/frr-relay:1=lab/images/frr-relay", lab)
        self.assertIn("netauto/srv:1=lab/images/srv", lab)
        self.assertIn("build)", lab)
        nodes = TOPO["topology"]["nodes"]
        for r in INTENT["routers"]:
            self.assertEqual(nodes[r]["image"], "netauto/frr-relay:1", r)
        self.assertEqual(nodes[SRV["node"]]["image"], "netauto/srv:1")


class TestCabling(unittest.TestCase):
    def test_every_end_device_sits_on_a_port_of_its_own_vlan(self):
        """Dây trong topology và cổng access trong intent phải nói cùng một điều."""
        vlan_of = {h: s["vlan"] for h, s in INTENT["hosts"].items()}
        vlan_of |= {c: s["vlan"] for c, s in CLIENTS.items()}
        vlan_of[SRV["node"]] = SRV["vlan"]
        seen = set()
        for link in TOPO["topology"]["links"]:
            ends = dict(e.split(":", 1) for e in link["endpoints"])
            sw = next((n for n in ends if n in INTENT["switches"]), None)
            dev = next((n for n in ends if n in vlan_of), None)
            if sw and dev:
                access = INTENT["switches"][sw]["access"]
                self.assertEqual(access.get(ends[sw]), vlan_of[dev], f"{sw}:{ends[sw]} ↔ {dev}")
                seen.add(dev)
        self.assertEqual(seen, set(vlan_of))

    def test_switch_scripts_configure_every_access_port_of_the_intent(self):
        for sw, spec in INTENT["switches"].items():
            script = text(f"lab/configs/{sw}.sh")
            ports = re.search(r"for p in ([^;]+); do", script).group(1).split()
            self.assertEqual(set(ports), {spec["trunk"]["port"], *spec["access"]}, sw)
            for port, vid in spec["access"].items():
                self.assertIn(f"bridge vlan add dev {port} vid {vid} pvid untagged", script, f"{sw} {port}")


class TestServerConfig(unittest.TestCase):
    LINES = conf_lines("lab/configs/srv-dnsmasq.conf")

    def test_one_range_and_one_router_option_per_pool(self):
        for vid, pool in SVC["dhcp"]["pools"].items():
            net = ipaddress.ip_network(INTENT["vlans"][vid]["subnet"])
            self.assertIn(f"dhcp-range=set:v{vid},{pool['start']},{pool['end']},{net.netmask},"
                          f"{SVC['dhcp']['lease']}", self.LINES)
            self.assertIn(f"dhcp-option=tag:v{vid},option:router,{INTENT['vlans'][vid]['gateway']}",
                          self.LINES)
        self.assertEqual(sum(ln.startswith("dhcp-range=") for ln in self.LINES), len(SVC["dhcp"]["pools"]))

    def test_dns_server_domain_and_listening_only_on_the_lab_port(self):
        for line in (f"dhcp-option=option:dns-server,{SRV_IP}", f"domain={SVC['domain']}",
                     f"local=/{SVC['domain']}/", "interface=eth1", "bind-interfaces", "no-resolv"):
            self.assertIn(line, self.LINES)

    def test_reservations_are_exactly_the_clients_with_an_ip(self):
        want = {f"dhcp-host={s['mac']},{c},{s['ip']}" for c, s in CLIENTS.items() if "ip" in s}
        got = {ln for ln in self.LINES if ln.startswith("dhcp-host=")}
        self.assertEqual(got, want)

    def test_every_static_machine_and_gateway_has_a_name(self):
        d = SVC["domain"]
        want = {f"host-record={h}.{d},{ipaddress.ip_interface(s['ip']).ip}" for h, s in INTENT["hosts"].items()}
        want.add(f"host-record={SRV['node']}.{d},{SRV_IP}")
        want |= {f"host-record=gw-vlan{v}.{d},{s['gateway']}" for v, s in INTENT["vlans"].items()}
        self.assertEqual({ln for ln in self.LINES if ln.startswith("host-record=")}, want)

    def test_server_script_matches_the_intent(self):
        script = text("lab/configs/srv.sh")
        self.assertIn(f"ip link set eth1 address {SRV['mac']}", script)
        self.assertIn(f"ip addr replace {SRV['ip']} dev eth1", script)
        gw = INTENT["vlans"][SRV["vlan"]]["gateway"]
        self.assertIn(f"ip route replace default via {gw}", script,
                      "srv cần route về các relay ở mạng khác")
        bind = TOPO["topology"]["nodes"][SRV["node"]]["binds"]
        self.assertIn("configs/srv-dnsmasq.conf:/etc/dnsmasq.conf", bind)


class TestRelays(unittest.TestCase):
    def test_each_router_relays_exactly_its_vlans_to_the_server(self):
        for router in INTENT["routers"]:
            lines = conf_lines(f"lab/configs/{router}-relay.conf")
            vids = SVC["relay"].get(router, [])
            want = {f"dhcp-relay={INTENT['vlans'][v]['gateway']},{SRV_IP}" for v in vids}
            self.assertEqual({ln for ln in lines if ln.startswith("dhcp-relay=")}, want, router)
            self.assertEqual({ln for ln in lines if ln.startswith("interface=")},
                             {f"interface={INTENT['routers'][router]['trunk_port']}.{v}" for v in vids}, router)
            self.assertIn("port=0", lines, f"{router}: relay không được làm DNS")
            self.assertFalse(any(ln.startswith("dhcp-range=") for ln in lines),
                             f"{router}: relay không được tự cấp địa chỉ")
            self.assertIn(f"configs/{router}-relay.conf:/etc/dnsmasq-relay.conf",
                          TOPO["topology"]["nodes"][router]["binds"])


class TestClients(unittest.TestCase):
    def test_setup_starts_every_client_with_its_intent_mac(self):
        setup = text("lab/setup.sh")
        found = dict(re.findall(r"^client (\S+)\s+(\S+)\s*$", setup, re.M))
        self.assertEqual(found, {c: s["mac"] for c, s in CLIENTS.items()})
        self.assertIn("-x hostname:$1", setup, "hostname gửi lên để srv tự đăng ký tên DNS")

    def test_order_is_server_then_relays_then_clients(self):
        setup = text("lab/setup.sh")
        self.assertLess(setup.index("configs/srv.sh"), setup.index("dnsmasq-relay.conf"))
        self.assertLess(setup.index("dnsmasq-relay.conf"), setup.index("\nclient may-in"))

    def test_udhcpc_script_sets_address_route_and_resolver(self):
        script = text("lab/configs/udhcpc.sh")
        for piece in ("bound|renew)", "deconfig)", 'ip addr replace "$ip/${mask:-24}"',
                      "ip route replace default via", "/etc/resolv.conf", "search $domain"):
            self.assertIn(piece, script)

    def test_verify_checks_the_reservation_and_both_relays(self):
        verify = text("scripts/verify.sh")
        self.assertIn("192.168.10.50/24", verify)
        self.assertIn("relay r1", verify)
        self.assertIn("relay r2", verify)
        self.assertIn("dig +short @192.168.99.53", verify)


class TestIntentValidation(unittest.TestCase):
    def setUp(self):
        self.d = copy.deepcopy(INTENT)

    def errs(self):
        return validate_intent(self.d)

    def test_the_real_intent_is_valid(self):
        self.assertEqual(self.errs(), [])

    def test_without_services_and_clients_it_is_still_valid(self):
        del self.d["services"], self.d["clients"]
        self.assertEqual(self.errs(), [])

    def test_clients_need_a_server(self):
        del self.d["services"]
        self.assertTrue(any("thiếu mục services" in e for e in self.errs()))

    def test_a_pool_that_covers_a_static_host_is_refused(self):
        self.d["services"]["dhcp"]["pools"][10] = {"start": "192.168.10.2", "end": "192.168.10.99"}
        self.assertTrue(any("host h-sales" in e and "dải cấp phát" in e for e in self.errs()))

    def test_a_pool_that_covers_the_gateway_is_refused(self):
        self.d["services"]["dhcp"]["pools"][20] = {"start": "192.168.20.1", "end": "192.168.20.50"}
        self.assertTrue(any("gateway" in e for e in self.errs()))

    def test_a_pool_outside_its_subnet_is_refused(self):
        self.d["services"]["dhcp"]["pools"][30] = {"start": "192.168.31.100", "end": "192.168.31.199"}
        self.assertTrue(any("không nằm trong" in e for e in self.errs()))

    def test_a_pool_without_relay_is_refused(self):
        self.d["services"]["relay"]["r1"] = [10]
        self.assertTrue(any("VLAN 30" in e and "chưa có relay" in e for e in self.errs()))

    def test_relay_must_sit_on_the_gateway_router(self):
        self.d["services"]["relay"]["r1"] = [10, 30, 20]
        self.assertTrue(any("relay phải đặt ở đó" in e for e in self.errs()))

    def test_relay_for_the_server_vlan_is_pointless(self):
        self.d["services"]["relay"]["r2"] = [20, 99]
        self.assertTrue(any("không cần relay" in e for e in self.errs()))

    def test_reserved_ip_inside_the_pool_or_outside_the_subnet_is_refused(self):
        self.d["clients"]["may-in"]["ip"] = "192.168.10.150"
        self.assertTrue(any("nằm trong dải cấp phát" in e for e in self.errs()))
        self.d["clients"]["may-in"]["ip"] = "192.168.20.50"
        self.assertTrue(any("không nằm trong" in e for e in self.errs()))

    def test_bad_or_duplicate_mac_is_refused(self):
        self.d["clients"]["laptop-eng"]["mac"] = "02:00:00:10:00:50"
        self.assertTrue(any("trùng với may-in" in e for e in self.errs()))
        self.d["clients"]["laptop-eng"]["mac"] = "02-00-00-20-01-01"
        self.assertTrue(any("mac không hợp lệ" in e for e in self.errs()))

    def test_unquoted_mac_that_yaml_turned_into_a_number_is_caught(self):
        """MAC toàn chữ số ≤ 59 không có ngoặc kép, vd 12:34:56:12:34:56: YAML 1.1 đọc thành số cơ số 60."""
        loaded = yaml.safe_load("m: 12:34:56:12:34:56")["m"]
        self.assertIsInstance(loaded, int)
        self.d["clients"]["laptop-eng"]["mac"] = loaded
        self.assertTrue(any("mac không hợp lệ" in e for e in self.errs()))

    def test_client_names_must_not_clash(self):
        self.d["clients"]["h-sales"] = {"vlan": 10, "mac": "02:00:00:10:00:99"}
        self.assertTrue(any("client h-sales: tên trùng" in e for e in self.errs()))


if __name__ == "__main__":
    unittest.main()

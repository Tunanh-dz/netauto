"""So sánh snapshot (thực tế) với intent (mong muốn), trả về các finding.

Chạy: python3 -m netauto.check [--snapshot file.json] [--intent file.yml]
"""
import argparse
import hashlib
import ipaddress
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from netauto.collector import collect_all
from netauto.intent import INTENT_PATH, load_intent


@dataclass
class Finding:
    node: str
    check: str      # mã kiểm tra, ví dụ router.subinterface
    severity: str   # critical | warning
    kind: str       # missing | wrong | extra | down
    message: str
    subject: str = ""      # đối tượng cụ thể, ví dụ "h-a→h-b" (để nhận ra nâng/hạ mức)
    scope: tuple = ()      # các VLAN bị ảnh hưởng (để nhóm theo nguyên nhân gốc)


def _want_ip(vlan: dict) -> str:
    return f'{vlan["gateway"]}/{ipaddress.ip_network(vlan["subnet"]).prefixlen}'


def check_router(node, device, intent):
    spec = intent["routers"][node]
    ifaces = {i["name"]: i for i in device["interfaces"]}
    out = []
    every = tuple(sorted(intent["vlans"]))     # lỗi liên kết giữa hai router ảnh hưởng mọi VLAN

    for vid, vlan in intent["vlans"].items():
        if vlan["router"] == node:
            name = f'{spec["trunk_port"]}.{vid}'
            iface = ifaces.get(name)
            if iface is None:
                out.append(Finding(node, "router.subinterface", "critical", "missing",
                                   f"thiếu {name} (gateway của VLAN {vid})", scope=(vid,)))
                continue
            if iface["state"] != "UP":
                out.append(Finding(node, "router.subinterface", "critical", "down",
                                   f"{name} không UP (trạng thái {iface['state']})", scope=(vid,)))
            if _want_ip(vlan) not in iface["addresses"]:
                out.append(Finding(node, "router.subinterface", "critical", "wrong",
                                   f"{name} thiếu IP {_want_ip(vlan)}", scope=(vid,)))
        else:
            learned = any(r["dst"] == vlan["subnet"] and r["protocol"] == "ospf"
                          for r in device["routes"])
            if not learned:
                out.append(Finding(node, "router.route", "critical", "missing",
                                   f"thiếu route OSPF tới {vlan['subnet']} (VLAN {vid})", scope=(vid,)))

    up = spec["uplink"]
    iface = ifaces.get(up["port"])
    if iface is None:
        out.append(Finding(node, "router.uplink", "critical", "missing", f"thiếu {up['port']}", scope=every))
    else:
        if iface["state"] != "UP":
            out.append(Finding(node, "router.uplink", "critical", "down", f"{up['port']} không UP", scope=every))
        if up["ip"] not in iface["addresses"]:
            out.append(Finding(node, "router.uplink", "critical", "wrong",
                               f"{up['port']} thiếu IP {up['ip']}", scope=every))

    for rid in spec["ospf"]["neighbors"]:
        full = any(n["router_id"] == rid and n["state"].startswith("Full")
                   for n in device["ospf_neighbors"])
        if not full:
            out.append(Finding(node, "router.ospf", "critical", "missing",
                               f"hàng xóm OSPF {rid} không ở trạng thái Full", scope=every))
    return out


def check_switch(node, device, intent):
    spec = intent["switches"][node]
    ports = {p["port"]: {v["vid"]: v for v in p["vlans"]} for p in device["vlans"]}
    out = []

    trunk = spec["trunk"]
    have = ports.get(trunk["port"], {})
    for vid in trunk["vlans"]:
        if vid not in have:
            out.append(Finding(node, "switch.trunk", "critical", "missing",
                               f"trunk {trunk['port']} thiếu VLAN {vid}", scope=(vid,)))
    for vid, v in have.items():
        if vid not in trunk["vlans"]:
            out.append(Finding(node, "switch.trunk", "warning", "extra",
                               f"trunk {trunk['port']} có VLAN {vid} thừa", scope=(vid,)))
        elif v["pvid"] or v["untagged"]:
            out.append(Finding(node, "switch.trunk", "warning", "wrong",
                               f"trunk {trunk['port']} VLAN {vid} bị đặt PVID/untagged", scope=(vid,)))

    for port, want in spec["access"].items():
        have = ports.get(port, {})
        v = have.get(want)
        if v is None:
            out.append(Finding(node, "switch.access", "critical", "missing",
                               f"access {port} thiếu VLAN {want}", scope=(want,)))
        elif not (v["pvid"] and v["untagged"]):
            out.append(Finding(node, "switch.access", "critical", "wrong",
                               f"access {port} VLAN {want} thiếu PVID/untagged", scope=(want,)))
        for vid in have:
            if vid != want:
                out.append(Finding(node, "switch.access", "warning", "extra",
                                   f"access {port} có VLAN {vid} thừa", scope=(vid,)))
    return out


def check_host(node, device, intent):
    spec = intent["hosts"][node]
    vlan = intent["vlans"][spec["vlan"]]
    ifaces = {i["name"]: i for i in device["interfaces"]}
    out = []

    iface = ifaces.get("eth1")
    if iface is None:
        out.append(Finding(node, "host.interface", "critical", "missing", "thiếu eth1",
                           scope=(spec["vlan"],)))
    else:
        if iface["state"] != "UP":
            out.append(Finding(node, "host.interface", "critical", "down", "eth1 không UP",
                               scope=(spec["vlan"],)))
        if spec["ip"] not in iface["addresses"]:
            out.append(Finding(node, "host.interface", "critical", "wrong",
                               f"eth1 thiếu IP {spec['ip']}",
                               scope=(spec["vlan"],)))

    gw_ok = any(r["dst"] == "default" and r["gateway"] == vlan["gateway"]
                for r in device["routes"])
    if not gw_ok:
        out.append(Finding(node, "host.gateway", "critical", "wrong",
                           f"default route không đi qua gateway {vlan['gateway']}",
                           scope=(spec["vlan"],)))
    return out
def _node_scope(node: str, intent: dict) -> tuple:
    """VLAN bị ảnh hưởng khi thiết bị này mất: host = VLAN của nó, switch = VLAN nó mang,
    router = mọi VLAN (vì mọi luồng liên VLAN đều đi qua router)."""
    if node in intent["hosts"]:
        return (intent["hosts"][node]["vlan"],)
    if node in intent["switches"]:
        sw = intent["switches"][node]
        return tuple(sorted(set(sw["trunk"]["vlans"]) | set(sw["access"].values())))
    return tuple(sorted(intent["vlans"]))

ROLES = [("routers", check_router), ("switches", check_switch), ("hosts", check_host)]


# ---------------------------------------------------------------- Ngày 57: DHCP + DNS
def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_server(node, device, intent):
    from netauto import services                 # nạp chậm: services cần intent đầy đủ
    svc = intent["services"]
    scope = tuple(sorted(svc["dhcp"]["pools"]))
    want_ip, dns_ip = svc["server"]["ip"], str(ipaddress.ip_interface(svc["server"]["ip"]).ip)
    out = []
    eth1 = {i["name"]: i for i in device["interfaces"]}.get("eth1")
    if eth1 is None or want_ip not in eth1["addresses"]:
        out.append(Finding(node, "service.address", "critical", "wrong",
                           f"máy chủ thiếu địa chỉ {want_ip} trên eth1: relay không gửi tới được", scope=scope))
    s = device.get("service") or {}
    if not s.get("dnsmasq"):
        out.append(Finding(node, "service.dhcp", "critical", "down",
                           "dnsmasq không chạy: máy mới không xin được địa chỉ, không tra được tên miền "
                           "(máy đang có địa chỉ vẫn dùng được tới khi hết hạn thuê)", scope=scope))
        return out
    name = f"{svc['server']['node']}.{svc['domain']}"
    if s.get("dns") is None:
        out.append(Finding(node, "service.dns", "critical", "down", f"tra {name} trên máy chủ không có trả lời",
                           scope=scope))
    elif s["dns"] != dns_ip:
        out.append(Finding(node, "service.dns", "critical", "wrong", f"tra {name} ra {s['dns']}, phải là {dns_ip}",
                           scope=scope))
    if s.get("config_sha") != _sha(services.server_conf(intent)):
        out.append(Finding(node, "service.config", "warning", "wrong",
                           "cấu hình dnsmasq trên máy chủ lệch intent (xem: python3 -m netauto.services)",
                           scope=scope))
    return out


def check_relay(node, device, intent):
    from netauto import services
    vids = services.relay_vlans(intent, node)
    s = device.get("service") or {}
    if not s.get("dnsmasq"):
        return [Finding(node, "service.relay", "critical", "down",
                        f"relay DHCP không chạy: máy ở VLAN {', '.join(map(str, vids))} không xin được địa chỉ",
                        scope=tuple(vids))]
    if s.get("config_sha") != _sha(services.relay_conf(intent, node)):
        return [Finding(node, "service.relay", "warning", "wrong",
                        "cấu hình relay lệch intent (xem: python3 -m netauto.services)", scope=tuple(vids))]
    return []


def check_client(node, device, intent):
    spec = intent["clients"][node]
    vid, scope = spec["vlan"], (spec["vlan"],)
    net = ipaddress.ip_network(intent["vlans"][vid]["subnet"])
    eth1 = {i["name"]: i for i in device["interfaces"]}.get("eth1") or {"addresses": []}
    addrs = [ipaddress.ip_interface(a) for a in eth1["addresses"] if ":" not in a]
    if not addrs:
        return [Finding(node, "client.lease", "critical", "missing", "chưa xin được địa chỉ IP qua DHCP",
                        scope=scope)]
    ip = addrs[0].ip
    out = []
    if ip not in net:
        out.append(Finding(node, "client.lease", "critical", "wrong", f"nhận {ip}, không thuộc mạng {net}",
                           scope=scope))
    elif "ip" in spec and str(ip) != str(spec["ip"]):
        out.append(Finding(node, "client.lease", "critical", "wrong",
                           f"nhận {ip} thay vì địa chỉ giữ chỗ {spec['ip']} (MAC hoặc giữ chỗ sai?)", scope=scope))
    elif "ip" not in spec:
        pool = intent["services"]["dhcp"]["pools"][vid]
        if not ipaddress.ip_address(str(pool["start"])) <= ip <= ipaddress.ip_address(str(pool["end"])):
            out.append(Finding(node, "client.lease", "warning", "wrong",
                               f"nhận {ip}, ngoài dải cấp phát {pool['start']}–{pool['end']} (có người đặt tay?)",
                               scope=scope))
    if not (device.get("service") or {}).get("dns"):
        out.append(Finding(node, "client.dns", "critical", "down",
                           "không tra được tên miền qua DNS mà DHCP cấp", scope=scope))
    return out


def check_services(devices: dict, intent: dict) -> list[Finding]:
    svc = intent.get("services")
    if not svc:
        return []
    srv = svc["server"]["node"]
    scope = tuple(sorted(svc["dhcp"]["pools"]))
    dev = devices.get(srv)
    if dev is None:
        out = [Finding(srv, "service.reachable", "critical", "missing", "máy chủ DHCP/DNS không có trong snapshot",
                       scope=scope)]
    elif not dev["reachable"]:
        out = [Finding(srv, "service.reachable", "critical", "down", "không truy cập được máy chủ DHCP/DNS",
                       scope=scope)]
    else:
        out = check_server(srv, dev, intent)
    for router, vids in sorted((svc.get("relay") or {}).items()):
        dev = devices.get(router)
        if vids and dev and dev["reachable"]:            # router mất kết nối đã có device.reachable
            out += check_relay(router, dev, intent)
    for name, spec in sorted((intent.get("clients") or {}).items()):
        dev = devices.get(name)
        if dev is None:
            out.append(Finding(name, "client.reachable", "critical", "missing", "máy khách không có trong snapshot",
                               scope=(spec["vlan"],)))
        elif not dev["reachable"]:
            out.append(Finding(name, "client.reachable", "critical", "down", "không truy cập được máy khách",
                               scope=(spec["vlan"],)))
        else:
            out += check_client(name, dev, intent)
    return out


def service_nodes(intent: dict) -> set:
    svc = intent.get("services") or {}
    return ({svc["server"]["node"]} if svc.get("server") else set()) | set(intent.get("clients") or {})


def check_snapshot(snapshot: dict, intent: dict, services: bool = True) -> list[Finding]:
    """services=False: chỉ phần lõi (routers, switches, hosts), đúng như lúc thu dữ liệu huấn luyện AI.
    Bộ đặc trưng và điểm sức khỏe trong vector của AI dùng chế độ này, nên thêm DHCP/DNS không làm
    lệch mô hình."""
    devices = {d["node"]: d for d in snapshot["devices"]}
    findings, known = [], set(service_nodes(intent))
    for section, fn in ROLES:
        for node in intent[section]:
            known.add(node)
            device = devices.get(node)
            if device is None:
                findings.append(Finding(node, "device.reachable", "critical", "missing",
                                        "thiết bị có trong intent nhưng không có trong snapshot",
                                        scope=_node_scope(node, intent)))
            elif not device["reachable"]:
                findings.append(Finding(node, "device.reachable", "critical", "down",
                                        "không truy cập được thiết bị",
                                        scope=_node_scope(node, intent)))
            else:
                findings += fn(node, device, intent)
    for node in devices:
        if node not in known:
            findings.append(Finding(node, "device.unknown", "warning", "extra",
                                    "thiết bị không có trong intent"))
    if services:
        findings += check_services(devices, intent)
    return findings


def print_report(findings: list[Finding]) -> None:
    if not findings:
        print("ĐẠT: trạng thái thực tế khớp intent.")
        return
    order = {"critical": 0, "warning": 1}
    findings = sorted(findings, key=lambda f: (order[f.severity], f.node, f.check))
    print(f"{'MỨC':<10}{'NODE':<9}{'KIỂM TRA':<21}{'LOẠI':<9}MÔ TẢ")
    for f in findings:
        print(f"{f.severity.upper():<10}{f.node:<9}{f.check:<21}{f.kind:<9}{f.message}")
    crit = sum(1 for f in findings if f.severity == "critical")
    print(f"\nTổng: {crit} nghiêm trọng, {len(findings) - crit} cảnh báo")


def main():
    ap = argparse.ArgumentParser(prog="netauto.check")
    ap.add_argument("--intent", default=INTENT_PATH)
    ap.add_argument("--snapshot", help="đọc snapshot từ file JSON thay vì thu thập trực tiếp")
    args = ap.parse_args()

    intent = load_intent(args.intent)
    if args.snapshot:
        snapshot = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
    else:
        snapshot = asdict(collect_all())

    findings = check_snapshot(snapshot, intent)
    print_report(findings)
    sys.exit(1 if any(f.severity == "critical" for f in findings) else 0)


if __name__ == "__main__":
    main()

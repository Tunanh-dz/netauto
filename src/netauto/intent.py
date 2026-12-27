"""Đọc file intent (trạng thái mong muốn) và kiểm tra tính hợp lệ."""
import ipaddress
import re
from pathlib import Path

import yaml

INTENT_PATH = "intent/network.yml"


class IntentError(Exception):
    pass

DEFAULT_IGNORE_INTERFACES = ("eth0",)


def ignore_interfaces(intent: dict) -> frozenset:
    """Cổng bị bỏ qua khi so snapshot (mặc định eth0, cổng quản lý của Docker)."""
    mon = (intent or {}).get("monitoring") or {}
    return frozenset(mon.get("ignore_interfaces", DEFAULT_IGNORE_INTERFACES))

def load_intent(path: str = INTENT_PATH) -> dict:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    errors = validate_intent(data)
    if errors:
        raise IntentError("Intent không hợp lệ:\n  - " + "\n  - ".join(errors))
    return data


def validate_intent(data) -> list[str]:
    """Trả về danh sách lỗi (rỗng nếu intent hợp lệ)."""
    if not isinstance(data, dict):
        return ["file intent phải là một mapping (khóa: giá trị)"]
    errors = []
    for key in ("vlans", "routers", "switches", "hosts"):
        if not isinstance(data.get(key), dict) or not data[key]:
            errors.append(f"thiếu hoặc rỗng mục '{key}'")
    if errors:
        return errors
    
    mon = data.get("monitoring")
    if mon is not None:
        ign = mon.get("ignore_interfaces", []) if isinstance(mon, dict) else None
        if not isinstance(ign, list) or not all(isinstance(x, str) for x in ign):
            errors.append("monitoring.ignore_interfaces phải là danh sách tên cổng")

    nets = {}
    for vid, v in data["vlans"].items():
        if not isinstance(vid, int) or not 1 <= vid <= 4094:
            errors.append(f"VLAN id không hợp lệ: {vid!r}")
            continue
        if not isinstance(v, dict):
            errors.append(f"VLAN {vid}: nội dung phải là mapping")
            continue
        for field in ("name", "subnet", "gateway", "router"):
            if field not in v:
                errors.append(f"VLAN {vid} thiếu '{field}'")
        if "router" in v and v["router"] not in data["routers"]:
            errors.append(f"VLAN {vid}: router '{v['router']}' không có trong mục routers")
        if "subnet" in v and "gateway" in v:
            try:
                net = ipaddress.ip_network(str(v["subnet"]))
                nets[vid] = net
                if ipaddress.ip_address(str(v["gateway"])) not in net:
                    errors.append(f"VLAN {vid}: gateway {v['gateway']} không nằm trong {net}")
            except ValueError as exc:
                errors.append(f"VLAN {vid}: subnet hoặc gateway không hợp lệ ({exc})")

    for name, spec in data["routers"].items():
        for field in ("trunk_port", "uplink", "ospf"):
            if not isinstance(spec, dict) or field not in spec:
                errors.append(f"router {name} thiếu '{field}'")

    for name, spec in data["switches"].items():
        try:
            used = list(spec["trunk"]["vlans"]) + list(spec["access"].values())
        except (KeyError, TypeError, AttributeError):
            errors.append(f"switch {name}: cần có trunk.vlans và access")
            continue
        for vid in used:
            if vid not in data["vlans"]:
                errors.append(f"switch {name}: VLAN {vid} chưa được khai báo trong vlans")

    for name, spec in data["hosts"].items():
        vid = spec.get("vlan") if isinstance(spec, dict) else None
        if vid not in data["vlans"]:
            errors.append(f"host {name}: VLAN {vid!r} chưa được khai báo trong vlans")
            continue
        try:
            iface = ipaddress.ip_interface(str(spec.get("ip")))
        except ValueError:
            errors.append(f"host {name}: ip không hợp lệ ({spec.get('ip')!r})")
            continue
        if vid in nets and iface.ip not in nets[vid]:
            errors.append(f"host {name}: ip {iface.ip} không nằm trong subnet {nets[vid]} của VLAN {vid}")
    errors += validate_services(data, nets)
    return errors


# ---------------------------------------------------------------- Ngày 55: DHCP, DNS và máy khách
MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


def _ip(value):
    try:
        return ipaddress.ip_address(str(value))
    except ValueError:
        return None


LEASE_RE = re.compile(r"^([1-9]\d*[smhd]?|infinite)$")


def fixed_addresses(data: dict, vid) -> list[tuple]:
    """[(tên, địa chỉ)] không được cấp cho máy khách: gateway, máy tĩnh, máy chủ, địa chỉ mạng và broadcast."""
    out = [("gateway", _ip(data["vlans"][vid].get("gateway")))]
    for h, spec in data["hosts"].items():
        if isinstance(spec, dict) and spec.get("vlan") == vid:
            try:
                out.append((f"host {h}", ipaddress.ip_interface(str(spec["ip"])).ip))
            except (KeyError, ValueError):
                pass                                          # validate_intent đã báo lỗi địa chỉ này
    server = (data.get("services") or {}).get("server") or {}
    if server.get("vlan") == vid:
        out.append(("máy chủ", _ip(str(server.get("ip", "")).split("/")[0])))
    try:
        net = ipaddress.ip_network(str(data["vlans"][vid]["subnet"]))
        out += [("địa chỉ mạng", net.network_address), ("địa chỉ broadcast", net.broadcast_address)]
    except ValueError:
        pass
    return [(w, a) for w, a in out if a is not None]


def _why_taken(what: str) -> str:
    return ("máy không dùng được địa chỉ này" if what in ("địa chỉ mạng", "địa chỉ broadcast")
            else "hai máy sẽ tranh nhau một địa chỉ")


def validate_services(data: dict, nets: dict) -> list[str]:
    """Mục services (máy chủ DHCP/DNS, dải cấp phát, relay) và clients (máy xin địa chỉ bằng DHCP).
    Cả hai đều tuỳ chọn. Hai mục này tách khỏi hosts: monitor và bộ đặc trưng của AI không đổi."""
    errors = []
    svc, clients = data.get("services"), data.get("clients")
    if svc is None and clients is None:
        return errors
    if clients is not None and svc is None:
        return ["có mục clients nhưng thiếu mục services (ai cấp địa chỉ cho chúng?)"]
    if not isinstance(svc, dict):
        return ["services phải là mapping"]
    server = svc.get("server") or {}
    names = set(data["routers"]) | set(data["switches"]) | set(data["hosts"])
    srv_node, srv_vlan = server.get("node"), server.get("vlan")
    if not srv_node:
        errors.append("services.server thiếu 'node'")
    elif srv_node in names:
        errors.append(f"services.server: tên {srv_node} trùng một thiết bị khác")
    if srv_vlan not in nets:
        errors.append(f"services.server: VLAN {srv_vlan!r} chưa được khai báo trong vlans")
    try:
        srv_ip = ipaddress.ip_interface(str(server.get("ip")))
        if srv_vlan in nets and srv_ip.ip not in nets[srv_vlan]:
            errors.append(f"services.server: ip {srv_ip.ip} không nằm trong subnet của VLAN {srv_vlan}")
    except ValueError:
        errors.append(f"services.server: ip không hợp lệ ({server.get('ip')!r})")
    if not MAC_RE.match(str(server.get("mac", ""))):
        errors.append(f"services.server: mac không hợp lệ ({server.get('mac')!r}); viết thường, trong ngoặc kép")
    if not svc.get("domain"):
        errors.append("services thiếu 'domain'")

    pools = ((svc.get("dhcp") or {}).get("pools")) or {}
    lease = (svc.get("dhcp") or {}).get("lease")
    if pools and not LEASE_RE.match(str(lease)):          # Ngày 67: sai dạng thì dnsmasq không khởi động, mất cả DNS
        errors.append(f"services.dhcp: lease không hợp lệ ({lease!r}); viết dạng 24h, 30m")
    ranges = {}
    for vid, pool in pools.items():
        if vid not in nets:
            errors.append(f"services.dhcp.pools: VLAN {vid!r} chưa được khai báo trong vlans")
            continue
        lo, hi = _ip((pool or {}).get("start")), _ip((pool or {}).get("end"))
        if lo is None or hi is None or lo > hi:
            errors.append(f"services.dhcp.pools VLAN {vid}: start/end không hợp lệ")
            continue
        if lo not in nets[vid] or hi not in nets[vid]:
            errors.append(f"services.dhcp.pools VLAN {vid}: dải {lo}–{hi} không nằm trong {nets[vid]}")
            continue
        ranges[vid] = (lo, hi)
        if "lease" in pool and not LEASE_RE.match(str(pool["lease"])):       # Ngày 70: thời gian thuê riêng của phòng
            errors.append(f"services.dhcp.pools VLAN {vid}: lease không hợp lệ ({pool['lease']!r}); viết dạng 24h, 30m")
        for what, addr in fixed_addresses(data, vid):
            if addr is not None and lo <= addr <= hi:
                errors.append(f"services.dhcp.pools VLAN {vid}: {what} ({addr}) nằm trong dải cấp phát; "
                              + _why_taken(what))

    relay = svc.get("relay") or {}
    relayed = set()
    for router, vids in relay.items():
        if router not in data["routers"]:
            errors.append(f"services.relay: router {router} không có trong mục routers")
            continue
        for vid in vids or []:
            if vid not in data["vlans"]:
                errors.append(f"services.relay {router}: VLAN {vid!r} chưa được khai báo")
            elif data["vlans"][vid]["router"] != router:
                errors.append(f"services.relay {router}: VLAN {vid} do router {data['vlans'][vid]['router']} "
                              "làm gateway, relay phải đặt ở đó")
            elif vid == srv_vlan:
                errors.append(f"services.relay {router}: VLAN {vid} cùng mạng với máy chủ, không cần relay")
            relayed.add(vid)
    for vid in ranges:
        if vid != srv_vlan and vid not in relayed:
            errors.append(f"services.dhcp.pools VLAN {vid}: có dải cấp phát nhưng chưa có relay; "
                          "gói xin địa chỉ sẽ dừng ở router")

    seen_mac, seen_ip = {}, {}
    for name, spec in (clients or {}).items():
        if name in names or name == srv_node:
            errors.append(f"client {name}: tên trùng một thiết bị khác")
        spec = spec if isinstance(spec, dict) else {}
        vid = spec.get("vlan")
        if vid not in nets:
            errors.append(f"client {name}: VLAN {vid!r} chưa được khai báo trong vlans")
            continue
        if vid not in ranges:
            errors.append(f"client {name}: VLAN {vid} chưa có dải cấp phát DHCP")
        mac = str(spec.get("mac", ""))
        if not MAC_RE.match(mac):
            errors.append(f"client {name}: mac không hợp lệ ({spec.get('mac')!r}); viết thường, trong ngoặc kép")
        elif mac in seen_mac:
            errors.append(f"client {name}: mac {mac} trùng với {seen_mac[mac]}")
        seen_mac[mac] = name
        if "ip" in spec:                                 # giữ chỗ
            addr = _ip(spec["ip"])
            if addr is None or addr not in nets[vid]:
                errors.append(f"client {name}: ip giữ chỗ {spec['ip']!r} không nằm trong {nets[vid]}")
            elif vid in ranges and ranges[vid][0] <= addr <= ranges[vid][1]:
                errors.append(f"client {name}: ip giữ chỗ {addr} nằm trong dải cấp phát; đặt ngoài dải")
            elif addr in (taken := {a: w for w, a in fixed_addresses(data, vid)}):     # Ngày 67
                errors.append(f"client {name}: ip giữ chỗ {addr} trùng với {taken[addr]}; "
                              + _why_taken(taken[addr]))
            elif addr in seen_ip:
                errors.append(f"client {name}: ip giữ chỗ {addr} trùng với {seen_ip[addr]}")
            else:
                seen_ip[addr] = name
    return errors

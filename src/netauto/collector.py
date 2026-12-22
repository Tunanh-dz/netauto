"""Thu thập trạng thái từ các thiết bị và gom thành Snapshot."""
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from netauto.intent import load_intent
from netauto.inventory import full_inventory, service_extras
from netauto.models import DeviceState, Snapshot
from netauto.parsers import (parse_interfaces, parse_ip_forward, parse_ospf_facts,
                             parse_ospf_neighbors, parse_routes, parse_vlans)
from netauto.transport import run


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _collect(state: DeviceState, label: str, command: list[str], parser):
    """Chạy một lệnh và phân tích kết quả; lỗi được ghi vào state.errors."""
    r = run(state.node, command)
    if not r.ok:
        state.errors.append(f"{label}: lệnh lỗi ({r.stderr.strip()[:120]})")
        return None
    try:
        return parser(r.stdout)
    except (ValueError, KeyError, TypeError) as exc:
        state.errors.append(f"{label}: không đọc được dữ liệu ({exc})")
        return None


def _first_word(text: str):
    word = text.split()[0] if text.split() else None
    return word


def parse_leases(text: str) -> list[dict]:
    """File thuê địa chỉ của dnsmasq: 'hết_hạn mac ip tên client-id' mỗi dòng."""
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 4:
            out.append({"expires": int(parts[0]), "mac": parts[1], "ip": parts[2], "name": parts[3]})
    return out


def _dig(node: str, name: str, server: str | None = None):
    cmd = ["dig", "+short", "+time=1", "+tries=1"] + ([f"@{server}"] if server else []) + [name]
    r = run(node, cmd)
    lines = [ln for ln in r.stdout.splitlines() if ln and not ln.startswith(";")] if r.ok else []
    return lines[0] if lines else None


def collect_service(node: str, role: str, extra: dict) -> dict:
    """Ngày 57: trạng thái DHCP/DNS. Không ghi vào errors: thiếu tiến trình là một kết quả, không phải lỗi thu thập."""
    if role == "client":
        return {"dns": _dig(node, extra["dns_name"])}            # tra qua resolv.conf mà DHCP cấp
    conf = "/etc/dnsmasq.conf" if role == "server" else "/etc/dnsmasq-relay.conf"
    sha = run(node, ["sha256sum", conf])
    from netauto.services import DNSMASQ_ALIVE      # bỏ qua zombie (Ngày 57b)
    out = {"dnsmasq": run(node, DNSMASQ_ALIVE).ok,
           "config_sha": _first_word(sha.stdout) if sha.ok else None}
    if role == "server":
        out["dns"] = _dig(node, extra["dns_name"], extra["dns_server"])
        leases = run(node, ["cat", "/var/lib/misc/dnsmasq.leases"])
        out["leases"] = parse_leases(leases.stdout) if leases.ok else []
    return out


def collect_device(node: str, role: str, extra: dict | None = None) -> DeviceState:
    state = DeviceState(node=node, role=role, collected_at=_now())

    # Reachable: có chạy được lệnh bên trong thiết bị không?
    if not run(node, ["true"]).ok:
        state.errors.append("không truy cập được thiết bị")
        return state
    state.reachable = True

    interfaces = _collect(state, "interfaces", ["ip", "-j", "addr"], parse_interfaces)
    if interfaces is not None:
        state.interfaces = interfaces

    routes = _collect(state, "routes", ["ip", "-j", "route"], parse_routes)
    if routes is not None:
        state.routes = routes

    if role == "switch":
        vlans = _collect(state, "vlans", ["bridge", "-j", "vlan", "show"], parse_vlans)
        if vlans is not None:
            state.vlans = vlans

    if role == "router":
        nbrs = _collect(state, "ospf", ["vtysh", "-c", "show ip ospf neighbor json"],
                        parse_ospf_neighbors)
        if nbrs is not None:
            state.ospf_neighbors = nbrs

        facts = _collect(state, "ospf-config", ["vtysh", "-c", "show running-config"],
                         parse_ospf_facts)
        if facts is not None:
            state.ospf_facts = facts

        forward = _collect(state, "ip_forward", ["sysctl", "-n", "net.ipv4.ip_forward"],
                           parse_ip_forward)
        if forward is not None:
            state.ip_forward = forward

    if role in ("server", "client") or (extra or {}).get("relay"):
        state.service = collect_service(node, role, extra or {})
    return state


def collect_all(inventory: dict | None = None, workers: int = 8) -> Snapshot:
    """Thu thập mọi thiết bị song song. Mặc định lấy danh sách thiết bị từ intent, kể cả máy chủ
    DHCP/DNS, relay trên router và máy khách (Ngày 57)."""
    extras = {}
    if inventory is None:
        intent = load_intent()
        inventory, extras = full_inventory(intent), service_extras(intent)

    def one(item):
        node, role = item
        return collect_device(node, role, extras[node]) if node in extras else collect_device(node, role)

    snapshot = Snapshot(taken_at=_now())
    if inventory:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(inventory)))) as pool:
            snapshot.devices = list(pool.map(one, inventory.items()))
    return snapshot


def save_snapshot(snapshot: Snapshot, directory: str = "data/snapshots") -> Path:
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    name = datetime.now().strftime("snapshot_%Y%m%d_%H%M%S.json")
    path = folder / name
    path.write_text(json.dumps(asdict(snapshot), indent=2, ensure_ascii=False),
                    encoding="utf-8")
    return path

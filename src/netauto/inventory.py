"""Danh sách thiết bị trong mạng và vai trò của từng thiết bị."""

INVENTORY = {
    "r1": "router",
    "r2": "router",
    "sw1": "switch",
    "sw2": "switch",
    "h-sales": "host",
    "h-guest": "host",
    "h-eng": "host",
    "h-mgmt": "host",
}


def service_inventory(intent: dict) -> dict:
    """Ngày 57: máy chủ DHCP/DNS và máy khách (mục services, clients). Tách khỏi inventory_from_intent
    vì plan/apply chỉ làm việc với routers, switches, hosts."""
    svc = intent.get("services") or {}
    nodes = {svc["server"]["node"]: "server"} if svc.get("server") else {}
    nodes.update({name: "client" for name in intent.get("clients") or {}})
    return nodes


def full_inventory(intent: dict) -> dict:
    return {**inventory_from_intent(intent), **service_inventory(intent)}


def service_extras(intent: dict) -> dict:
    """Thông tin collector cần thêm cho từng máy liên quan DHCP/DNS."""
    svc = intent.get("services")
    if not svc:
        return {}
    import ipaddress
    ip = str(ipaddress.ip_interface(svc["server"]["ip"]).ip)
    name = f"{svc['server']['node']}.{svc['domain']}"
    out = {svc["server"]["node"]: {"dns_server": ip, "dns_name": name}}
    out.update({r: {"relay": True} for r, vids in (svc.get("relay") or {}).items() if vids})
    out.update({c: {"dns_name": name} for c in intent.get("clients") or {}})
    return out


def inventory_from_intent(intent: dict) -> dict:
    """Danh sách thiết bị và vai trò, suy ra từ intent (nguồn duy nhất)."""
    nodes = {}
    for role, section in (("router", "routers"), ("switch", "switches"), ("host", "hosts")):
        for name in intent[section]:
            nodes[name] = role
    return nodes
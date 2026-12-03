"""Ngày 40: mức rủi ro và phạm vi ảnh hưởng của từng mục trong kế hoạch (hàm thuần, chỉ đọc intent).

Dùng để: hiện cột "Rủi ro" trên trang Đồng bộ thiết bị, và để máy chủ đòi gõ tên thiết bị trước khi gỡ
phần thừa có rủi ro cao. Phạm vi ảnh hưởng = các luồng đo (probes trong intent) đi qua phần bị thay đổi.

  high (Cao)        cổng uplink của router, OSPF, chuyển tiếp gói: có thể cắt liên lạc giữa hai nửa mạng
  mid  (Trung bình) gateway của một VLAN, IP/giao diện con thừa trên router, bridge của switch
  low  (Thấp)       VLAN trên cổng switch, máy trạm, gỡ VLAN không có trong intent
"""
import re

LABELS = {"low": "Thấp", "mid": "Trung bình", "high": "Cao"}
ORDER = {"low": 0, "mid": 1, "high": 2}


def confirm_word(node) -> str:
    """Chữ người dùng phải gõ khi rủi ro cao: tên thiết bị, hoặc 'toàn mạng'."""
    return node if node else "toàn mạng"


def _flow(p) -> str:
    return f"{p['src']} → {p['dst']}"


def _vlan_of_host(intent, host):
    return (intent.get("hosts") or {}).get(host, {}).get("vlan")


def _router_of_vlan(intent, vid):
    return (intent.get("vlans") or {}).get(vid, {}).get("router")


def _flows(intent, keep) -> list[str]:
    return [_flow(p) for p in intent.get("probes") or [] if keep(p)]


def _flows_in_vlans(intent, vids) -> list[str]:
    vids = set(vids)
    return _flows(intent, lambda p: _vlan_of_host(intent, p["src"]) in vids or _vlan_of_host(intent, p["dst"]) in vids)


def _flows_between_routers(intent) -> list[str]:
    def crosses(p):
        a = _router_of_vlan(intent, _vlan_of_host(intent, p["src"]))
        b = _router_of_vlan(intent, _vlan_of_host(intent, p["dst"]))
        return a is not None and b is not None and a != b
    return _flows(intent, crosses)


def _vid(target: str):
    """'eth1 vid 50' -> 50; 'eth1.10' hoặc 'eth1.10 192.168.10.7/24' -> 10; còn lại None."""
    m = re.search(r"\bvid (\d+)", target or "") or re.match(r"[\w-]+\.(\d+)\b", target or "")
    return int(m.group(1)) if m else None


def _result(level, why, flows) -> dict:
    return {"level": level, "label": LABELS[level], "why": why, "flows": list(dict.fromkeys(flows))}


def assess(item: dict, intent: dict) -> dict:
    node, kind, target, action = item["node"], item["kind"], item.get("target") or "", item["action"]
    routers = intent.get("routers") or {}
    switches = intent.get("switches") or {}
    vlans = intent.get("vlans") or {}
    vid = _vid(target)
    if kind in ("ospf", "ospf-extra"):
        return _result("high", "Thay đổi OSPF: liên lạc giữa hai router có thể gián đoạn", _flows_between_routers(intent))
    if node in routers:
        if kind == "sysctl":
            mine = [v for v, spec in vlans.items() if spec.get("router") == node]
            return _result("high", "Router chuyển tiếp gói: mọi luồng đi qua router này phụ thuộc vào nó",
                           _flows_in_vlans(intent, mine))
        uplink = routers[node].get("uplink", {}).get("port")
        if uplink and target.split()[0] == uplink:
            return _result("high", f"Cổng uplink {uplink}: liên kết giữa hai router, sai thì hai nửa mạng mất liên lạc",
                           _flows_between_routers(intent))
        if kind in ("addr-extra", "subif-extra"):
            return _result("mid", "Gỡ địa chỉ hoặc giao diện con thừa trên router: nếu đang có máy dùng thì sẽ mất kết nối",
                           _flows_in_vlans(intent, [vid]) if vid else [])
        if vid is not None:
            return _result("mid", f"Cổng ra (gateway) của VLAN {vid}: máy trong VLAN có thể mất liên lạc vài giây",
                           _flows_in_vlans(intent, [vid]))
        return _result("mid", "Thay đổi trên router", [])
    if node in switches:
        if kind in ("bridge", "bridge-up"):
            spec = switches[node]
            vids = list(spec.get("trunk", {}).get("vlans", [])) + list(spec.get("access", {}).values())
            return _result("mid", "Bridge của switch: mọi máy nối vào switch này bị ảnh hưởng", _flows_in_vlans(intent, vids))
        if action == "remove" and vid is not None and vid not in vlans:
            return _result("low", f"VLAN {vid} không có trong intent: không luồng đo nào dùng nó", [])
        if vid is not None:
            return _result("low", f"VLAN {vid} trên cổng switch", _flows_in_vlans(intent, [vid]))
        return _result("low", "Cổng của switch", [])
    if node in (intent.get("hosts") or {}):
        return _result("low", "Chỉ ảnh hưởng máy trạm này", _flows(intent, lambda p: node in (p["src"], p["dst"])))
    return _result("low", "Không thuộc thiết bị nào trong intent", [])


def assess_plan(plan: dict, intent: dict, node=None) -> dict:
    """Rủi ro cho cả kế hoạch: từng mục (None với mục đã đúng), mức cao nhất theo thiết bị và toàn bộ."""
    per_item, per_node, flows, worst = [], {}, [], "low"
    for it in plan.get("items") or []:
        if it["action"] not in ("add", "remove"):
            per_item.append(None)
            continue
        r = assess(it, intent)
        per_item.append(r)
        per_node[it["node"]] = max(r["level"], per_node.get(it["node"], "low"), key=ORDER.get)
        worst = max(worst, r["level"], key=ORDER.get)
        flows.extend(r["flows"])
    return {"items": per_item, "nodes": per_node, "level": worst, "label": LABELS[worst],
            "flows": list(dict.fromkeys(flows)), "confirm_word": confirm_word(node)}

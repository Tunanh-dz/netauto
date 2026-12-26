"""Ngày 67: đổi DHCP/DNS an toàn khi nạp intent mới.

Trước ngày 67, nạp tệp intent chỉ chạy `netauto.apply` (router, switch). Đổi dải cấp phát hay giữ chỗ địa chỉ
thì intent đổi mà máy chủ DHCP vẫn chạy cấu hình cũ. Ba điều đo được với dnsmasq thật khi thiết kế mô-đun này:
  1. Đổi dải xong, máy khách KHÔNG tự đổi địa chỉ: nó giữ địa chỉ cũ tới lần gia hạn (nửa thời gian thuê).
     Giám sát sẽ thấy "sai địa chỉ". Vì vậy phải cho máy khách bị ảnh hưởng xin lại, rồi đọc lại để kiểm chứng.
  2. Địa chỉ giữ chỗ đang bị máy khác thuê thì dnsmasq không cấp: phải chặn TRƯỚC khi nạp.
  3. Cấu hình sai (vd thời gian thuê 'abc') thì dnsmasq không khởi động được: phải quay lại bản cũ.

  preview(old, new)   chỉ đọc: file nào đổi, đang có máy nào bị ảnh hưởng, có gì phải chặn không
  settle(old, new)    cài cấu hình (đường chính thức netauto.services), cho máy khách xin lại, kiểm chứng
Mạng thật: hệ thống không điều khiển được máy của nhân viên; việc "xin lại" tương ứng với rút/cắm lại dây hoặc
chờ hết nửa thời gian thuê. Lab làm được vì máy khách cũng là container.
"""
import difflib
import ipaddress
import time

from netauto import services, transport
from netauto.collector import parse_leases

LEASE_FILE = "/var/lib/misc/dnsmasq.leases"
RENEW_WAIT_S = 8.0
DIFF_MAX = 4000


def _files(intent) -> dict:
    return services.files(intent) if (intent or {}).get("services") else {}


def changed(old, new) -> list[str]:
    """File cấu hình DHCP/DNS mà intent mới đòi khác intent cũ. Rỗng: không cần đụng tới dịch vụ."""
    a, b = _files(old), _files(new)
    return sorted(rel for rel in b if a.get(rel) != b[rel])


def address_ok(intent: dict, name: str, ip) -> bool:
    """Địa chỉ máy khách đang giữ có đúng intent không (cùng luật với check.check_client)."""
    spec = intent["clients"][name]
    if ip is None:
        return False
    if "ip" in spec:
        return str(ip) == str(spec["ip"])
    pool = intent["services"]["dhcp"]["pools"].get(spec["vlan"])
    return bool(pool) and _in_pool(ip, pool)


def _in_pool(ip, pool) -> bool:
    return ipaddress.ip_address(str(pool["start"])) <= ipaddress.ip_address(str(ip)) <= ipaddress.ip_address(str(pool["end"]))


def read_leases(intent: dict, run=transport.run):
    """Danh sách địa chỉ máy chủ đang cho thuê, hoặc None nếu không đọc được."""
    text = services.read_device(intent["services"]["server"]["node"], LEASE_FILE, run)
    return None if text is None else parse_leases(text)


def impact(old: dict, new: dict, leases: list[dict], now: float) -> dict:
    """Hàm thuần. notes: điều người duyệt cần biết. blockers: nạp vào sẽ không chạy đúng nên phải chặn."""
    notes, blockers = [], []
    clients = new.get("clients") or {}
    by_mac = {str(c["mac"]): n for n, c in clients.items()}
    live = [l for l in leases if l["expires"] == 0 or l["expires"] > now]
    held = {l["ip"]: l for l in live}
    old_clients = (old or {}).get("clients") or {}
    for name, spec in sorted(clients.items()):
        if "ip" not in spec or str(spec["ip"]) == str((old_clients.get(name) or {}).get("ip")):
            continue
        l = held.get(str(spec["ip"]))
        if l and l["mac"] != str(spec["mac"]):
            who = by_mac.get(l["mac"]) or (l["name"] if l["name"] != "*" else "một máy không tên")
            blockers.append(f"Địa chỉ {spec['ip']} định giữ cho {name} đang do {who} ({l['mac']}) thuê: máy chủ DHCP sẽ "
                            "không cấp nó cho máy khác. Chọn địa chỉ khác, hoặc chờ máy kia trả lại.")
    old_pools = (((old or {}).get("services") or {}).get("dhcp") or {}).get("pools") or {}
    pools = new["services"]["dhcp"]["pools"]
    nets = {v: ipaddress.ip_network(str(s["subnet"])) for v, s in new["vlans"].items()}
    for l in live:
        ip = ipaddress.ip_address(l["ip"])
        vid = next((v for v, n in nets.items() if ip in n), None)
        name = by_mac.get(l["mac"])
        if name:
            if not address_ok(new, name, l["ip"]):
                goal = clients[name].get("ip") or "một địa chỉ trong dải mới"
                notes.append(f"{name} đang dùng {l['ip']}, sẽ được yêu cầu xin lại để nhận {goal} (mất mạng vài giây).")
        elif vid in pools and pools[vid] != old_pools.get(vid) and not _in_pool(l["ip"], pools[vid]):
            notes.append(f"{l['name'] if l['name'] != '*' else 'Máy không tên'} ({l['mac']}, ngoài intent) đang giữ {l['ip']} "
                         "ngoài dải mới; chỉ đổi khi nó tự xin lại.")
    for vid, pool in sorted(pools.items()):
        if pool == old_pools.get(vid):
            continue
        size = int(ipaddress.ip_address(str(pool["end"]))) - int(ipaddress.ip_address(str(pool["start"]))) + 1
        reserved = {m for m, n in by_mac.items() if "ip" in clients[n]}
        need = sum(1 for l in live if ipaddress.ip_address(l["ip"]) in nets[vid] and l["mac"] not in reserved)
        text = f"Dải mới của VLAN {vid} có {size} địa chỉ, hiện cần cho {need} máy đang thuê."
        if need > size:
            blockers.append(text + " Không đủ cho các máy đang dùng.")
        else:
            notes.append(text)
    return {"notes": notes, "blockers": blockers}


def preview(old: dict, new: dict, run=transport.run, now: float | None = None):
    """Chỉ đọc. None nếu intent mới không làm đổi DHCP/DNS."""
    rels = changed(old, new)
    if not rels:
        return None
    a, b = _files(old), _files(new)
    nodes = sorted({services.owner(r, new) for r in rels})
    diff = "".join("".join(difflib.unified_diff(a.get(r, "").splitlines(True), b[r].splitlines(True),
                                                 f"{r} (đang dùng)", f"{r} (intent mới)", n=0)) for r in rels)
    leases = read_leases(new, run)
    out = {"nodes": nodes, "diff": diff[-DIFF_MAX:], "notes": [], "blockers": []}
    if leases is None:
        out["notes"].append("Không đọc được danh sách địa chỉ đang cho thuê: chưa biết máy nào bị ảnh hưởng.")
    else:
        out.update(impact(old, new, leases, time.time() if now is None else now))
    out["notes"].append(f"DHCP/DNS khởi động lại trên {', '.join(nodes)}: gián đoạn ngắn khi xin địa chỉ và tra tên; "
                        "máy đang có địa chỉ vẫn truy cập bình thường.")
    return out


def client_ip(name: str, run=transport.run):
    try:
        r = run(name, ["ip", "-4", "-o", "addr", "show", "dev", "eth1"])
    except OSError:
        return None
    words = r.stdout.split() if r.ok else []
    return words[words.index("inet") + 1].split("/")[0] if "inet" in words else None


def renew(name: str, intent: dict, run=transport.run, sleep=time.sleep, clock=time.monotonic) -> tuple[bool, str]:
    """Cho một máy khách xin lại địa chỉ rồi ĐỌC LẠI. Dùng đúng lệnh khởi động udhcpc lúc dựng lab."""
    before = client_ip(name, run)
    run(name, services.client_cmds(name, intent["clients"][name], "")[1])
    end = clock() + RENEW_WAIT_S
    while True:
        ip = client_ip(name, run)
        if address_ok(intent, name, ip):
            return True, f"{before or 'chưa có'} → {ip}"
        if clock() >= end:
            return False, f"{before or 'chưa có'} → {ip or 'chưa xin được địa chỉ'}, không đúng intent"
        sleep(0.5)


def settle(new: dict, *, intent_path: str, db_path: str, push=None, run=transport.run, force=(), sleep=time.sleep,
           clock=time.monotonic) -> dict:
    """Đưa DHCP/DNS và máy khách về đúng intent `new` (đã ghi ra intent_path), rồi kiểm chứng.
    Trả {"ok", "steps": [(nhãn, ok, chi tiết)], "renewed": [...]}. Không ném lỗi ra ngoài.
    Máy khách đang tắt hoặc chưa có địa chỉ từ trước thì không tính là lỗi của lần đổi này."""
    from netauto import deptexec
    push = push or deptexec.push_services
    steps, renewed = [], []
    try:
        targets = [n for n in sorted(new.get("clients") or {})
                   if n in force or ((ip := client_ip(n, run)) is not None and not address_ok(new, n, ip))]
        code, out = push(intent_path, db_path)
        steps.append((f"Cập nhật DHCP/DNS (netauto.services --push, mã {code})", code == 0, out))
        if code != 0:
            return {"ok": False, "steps": steps, "renewed": renewed}
        for name in targets:
            renewed.append(name)
            ok, text = renew(name, new, run, sleep, clock)
            steps.append((f"Kiểm chứng {name} xin lại địa chỉ: {text}", ok, ""))
    except Exception as exc:                              # noqa: BLE001 - người gọi phải kịp trả lại intent cũ
        steps.append(("Cập nhật DHCP/DNS", False, f"{type(exc).__name__}: {exc}"))
    return {"ok": all(s[1] for s in steps), "steps": steps, "renewed": renewed}

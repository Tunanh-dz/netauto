"""DHCP + DNS sinh từ intent (Ngày 56).

Ngày 55 viết tay ba file dnsmasq và một đoạn shell trong setup.sh. Từ hôm nay intent là nguồn
duy nhất: mục `services` (máy chủ, tên miền, dải cấp phát, relay) và `clients` (máy xin địa chỉ).
Mọi thứ khác đều SINH ra từ đó, cùng tinh thần render → plan → apply của Tuần 3:

  render   files(intent)    hàm thuần: intent vào, nội dung từng file cấu hình ra
  plan     drift(...)       file nào trong repo đang khác với intent (kèm diff)
  apply    push(...)        ghi file, khởi động lại dnsmasq ĐÚNG những máy có file đổi, ghi nhật ký kiểm toán

Các file cấu hình được bind-mount vào container (lab/topology.clab.yml), nên ghi đè file trên
máy là container thấy ngay. Phải ghi TẠI CHỖ (giữ nguyên inode): bind-mount bám theo inode, ghi ra
file mới rồi đổi tên thì container vẫn thấy file cũ. Sau đó dnsmasq phải khởi động lại vì nó chỉ đọc
file cấu hình chính lúc khởi động.

Chạy:  python3 -m netauto.services              file nào lệch intent, kèm diff (mã thoát 2 nếu lệch)
       python3 -m netauto.services --push       xem trước; thêm --yes để áp dụng (có ghi nhật ký kiểm toán)
       python3 -m netauto.services --up         dựng phần DHCP/DNS của lab (lab/setup.sh gọi)
"""
import argparse
import difflib
import ipaddress
import sys
import time
from pathlib import Path

from netauto import audit, transport
from netauto.intent import INTENT_PATH, IntentError, load_intent

ROOT = Path(__file__).resolve().parents[2]
SERVER_FILE = "lab/configs/srv-dnsmasq.conf"
RELAY_FILE = "lab/configs/{router}-relay.conf"
UDHCPC_FILE = "lab/configs/udhcpc.sh"
IN_CONTAINER = {"server": "/etc/dnsmasq.conf", "relay": "/etc/dnsmasq-relay.conf"}
UDHCPC_PATH = "/usr/local/bin/netauto-udhcpc"
HEADER = ("# SINH TỰ ĐỘNG từ intent/network.yml bởi netauto.services. Đừng sửa tay:\n"
          "# sửa intent rồi chạy  python3 -m netauto.services --push --yes\n")


# ---------------------------------------------------------------- render (hàm thuần)
def server_ip(intent: dict) -> str:
    return str(ipaddress.ip_interface(intent["services"]["server"]["ip"]).ip)


def server_conf(intent: dict) -> str:
    svc = intent["services"]
    domain, lease = svc["domain"], svc["dhcp"]["lease"]
    pools = svc["dhcp"]["pools"]
    out = [HEADER.rstrip("\n"),
           "# dnsmasq trên máy chủ: DHCP + DNS cho " + domain,
           "",
           "# chỉ nghe trên eth1 (VLAN của máy chủ), không đụng cổng quản lý eth0 của Docker",
           "interface=eth1", "bind-interfaces",
           "# lab: chạy bằng root, khỏi lo quyền ghi file log và file thuê địa chỉ",
           "user=root",
           "# lab kín: không hỏi DNS bên ngoài; tên thuộc " + domain + " chỉ tra ở đây",
           "no-resolv", "no-hosts", f"domain={domain}", f"local=/{domain}/",
           "log-dhcp", "log-facility=/var/log/dnsmasq.log", "dhcp-authoritative",
           "dhcp-leasefile=/var/lib/misc/dnsmasq.leases",
           "",
           "# Dải cấp phát, mỗi VLAN một dải. Gói qua relay mang giaddr (vd 192.168.10.1):",
           "# dnsmasq chọn dải cùng mạng với giaddr."]
    for vid in sorted(pools):
        p, net = pools[vid], ipaddress.ip_network(intent["vlans"][vid]["subnet"])
        out.append(f"dhcp-range=set:v{vid},{p['start']},{p['end']},{net.netmask},{lease}")
    for vid in sorted(pools):
        out.append(f"dhcp-option=tag:v{vid},option:router,{intent['vlans'][vid]['gateway']}")
    out += [f"dhcp-option=option:dns-server,{server_ip(intent)}",
            f"dhcp-option=option:domain-name,{domain}", ""]
    reserved = [(c, s) for c, s in sorted((intent.get("clients") or {}).items()) if "ip" in s]
    if reserved:
        out.append("# Giữ chỗ theo MAC")
        out += [f"dhcp-host={s['mac']},{c},{s['ip']}" for c, s in reserved]
        out.append("")
    out.append("# Danh bạ: máy tĩnh, máy chủ, gateway. Máy xin DHCP tự có tên theo hostname nó gửi lên.")
    for h, s in sorted(intent["hosts"].items()):
        out.append(f"host-record={h}.{domain},{ipaddress.ip_interface(s['ip']).ip}")
    out.append(f"host-record={svc['server']['node']}.{domain},{server_ip(intent)}")
    for vid in sorted(intent["vlans"]):
        out.append(f"host-record=gw-vlan{vid}.{domain},{intent['vlans'][vid]['gateway']}")
    return "\n".join(out) + "\n"


def relay_vlans(intent: dict, router: str) -> list[int]:
    return sorted((intent.get("services") or {}).get("relay", {}).get(router) or [])


def relay_conf(intent: dict, router: str) -> str:
    vids = relay_vlans(intent, router)
    port = intent["routers"][router]["trunk_port"]
    out = [HEADER.rstrip("\n"),
           f"# dnsmasq trên {router}: CHỈ relay DHCP (port=0 tắt DNS, không có dhcp-range nên không tự cấp",
           "# địa chỉ). Nghe broadcast trên cổng có địa chỉ đầu tiên, điền giaddr = địa chỉ đó, gửi đích",
           "# danh tới máy chủ.",
           "port=0", "user=root", "log-dhcp", "log-facility=/var/log/dnsmasq-relay.log"]
    if not vids:
        out.append(f"# {router} không có VLAN nào cần relay: dnsmasq không được bật trên router này.")
    out += [f"interface={port}.{v}" for v in vids]
    out += [f"dhcp-relay={intent['vlans'][v]['gateway']},{server_ip(intent)}" for v in vids]
    return "\n".join(out) + "\n"


def files(intent: dict) -> dict[str, str]:
    """Đường dẫn (tính từ gốc repo) → nội dung file mà intent đòi hỏi."""
    out = {SERVER_FILE: server_conf(intent)}
    for r in sorted(intent["routers"]):
        out[RELAY_FILE.format(router=r)] = relay_conf(intent, r)
    return out


def owner(path: str, intent: dict) -> str:
    """Máy dùng file này (để biết khởi động lại dnsmasq ở đâu)."""
    if path == SERVER_FILE:
        return intent["services"]["server"]["node"]
    return Path(path).name.split("-relay.conf")[0]


# ---------------------------------------------------------------- plan
def drift(intent: dict, root: Path = ROOT) -> dict[str, tuple[str, str]]:
    """{đường dẫn: (nội dung hiện tại, nội dung intent đòi)} cho các file đang lệch."""
    out = {}
    for rel, want in files(intent).items():
        p = Path(root) / rel
        have = p.read_text(encoding="utf-8") if p.exists() else ""
        if have != want:
            out[rel] = (have, want)
    return out


def diff_text(rel: str, have: str, want: str) -> str:
    return "".join(difflib.unified_diff(have.splitlines(True), want.splitlines(True),
                                        f"{rel} (hiện tại)", f"{rel} (theo intent)"))


def write_in_place(path: Path, text: str) -> None:
    """Ghi đè TẠI CHỖ để giữ inode (container đang bind-mount file này)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "r+" if path.exists() else "w", encoding="utf-8") as fh:
        fh.seek(0)
        fh.write(text)
        fh.truncate()


# ---------------------------------------------------------------- lệnh chạy trong container
def restart_cmd(kind: str) -> list[str]:
    conf = IN_CONTAINER[kind]
    return ["sh", "-c", f"pkill dnsmasq 2>/dev/null; sleep 0.3; dnsmasq --conf-file={conf} && pgrep dnsmasq"]


STOP_CMD = ["sh", "-c", "pkill dnsmasq 2>/dev/null; true"]


def server_net_cmds(intent: dict) -> list[list[str]]:
    s = intent["services"]["server"]
    gw = intent["vlans"][s["vlan"]]["gateway"]
    return [["ip", "link", "set", "eth1", "down"], ["ip", "link", "set", "eth1", "address", s["mac"]],
            ["ip", "link", "set", "eth1", "up"], ["ip", "addr", "replace", s["ip"], "dev", "eth1"],
            # cần route về các relay ở mạng khác (192.168.10.1...)
            ["ip", "route", "replace", "default", "via", gw], ["mkdir", "-p", "/var/lib/misc"]]


def client_cmds(name: str, spec: dict, script: str) -> list[list[str]]:
    install = f"cat > {UDHCPC_PATH} <<'NETAUTO_EOF'\n{script}NETAUTO_EOF\nchmod +x {UDHCPC_PATH}"
    start = (f"pkill udhcpc 2>/dev/null; ip link set eth1 down; ip link set eth1 address {spec['mac']}; "
             f"ip link set eth1 up; udhcpc -i eth1 -b -t 3 -T 2 -x hostname:{name} -s {UDHCPC_PATH} "
             "-p /tmp/udhcpc.pid >/dev/null 2>&1")
    return [["sh", "-c", install], ["sh", "-c", start]]


def _run_all(node, cmds, run, say) -> bool:
    for cmd in cmds:
        r = run(node, cmd)
        if not r.ok:
            say(f"   LỖI trên {node}: {' '.join(cmd)[:90]} → {(r.stderr or r.stdout).strip()[:200]}")
            return False
    return True


def restart_node(node: str, intent: dict, run, say) -> bool:
    if node == intent["services"]["server"]["node"]:
        return _run_all(node, [restart_cmd("server")], run, say)
    if relay_vlans(intent, node):
        return _run_all(node, [restart_cmd("relay")], run, say)
    return _run_all(node, [STOP_CMD], run, say)


def up(intent: dict, root: Path = ROOT, run=transport.run, say=print) -> int:
    """Dựng phần DHCP/DNS của lab: máy chủ trước, relay sau, máy khách cuối cùng."""
    for rel, (_, want) in drift(intent, root).items():
        write_in_place(Path(root) / rel, want)
        say(f">> cập nhật {rel} theo intent")
    srv = intent["services"]["server"]["node"]
    ok = True
    say(f">> {srv}: địa chỉ, route, dnsmasq (DHCP + DNS)")
    ok &= _run_all(srv, server_net_cmds(intent), run, say) and restart_node(srv, intent, run, say)
    for r in sorted(intent["routers"]):
        if relay_vlans(intent, r):
            say(f">> {r}: relay DHCP cho VLAN {', '.join(map(str, relay_vlans(intent, r)))}")
        ok &= restart_node(r, intent, run, say)
    script = (Path(root) / UDHCPC_FILE).read_text(encoding="utf-8")
    for name, spec in sorted((intent.get("clients") or {}).items()):
        say(f">> {name} xin địa chỉ bằng DHCP (MAC {spec['mac']})")
        ok &= _run_all(name, client_cmds(name, spec, script), run, say)
    return 0 if ok else 4


def push(intent: dict, intent_path: str, yes: bool, root: Path = ROOT, run=transport.run,
         audit_db: str = audit.DB_PATH, say=print) -> int:
    """0 = không có gì đổi hoặc áp dụng xong; 2 = chỉ xem trước; 4 = có máy khởi động lại lỗi;
    5 = không mở được nhật ký kiểm toán (fail-closed, chưa đụng gì)."""
    changes = drift(intent, root)
    if not changes:
        say("Cấu hình DHCP/DNS đã khớp intent. Không có gì thay đổi.")
        return 0
    nodes = sorted({owner(rel, intent) for rel in changes})
    for rel, (have, want) in changes.items():
        say(diff_text(rel, have, want))
    say(f"Sẽ ghi {len(changes)} file và khởi động lại dnsmasq trên: {', '.join(nodes)}")
    if not yes:
        say("Chỉ xem trước. Thêm --yes để áp dụng.")
        return 2
    try:
        conn = audit.connect(audit_db)
    except Exception as exc:                    # noqa: BLE001
        say(f"TỪ CHỐI áp dụng: không mở được nhật ký kiểm toán ({exc}). Chưa thay đổi gì.")
        return 5
    started = time.monotonic()
    for rel, (_, want) in changes.items():
        write_in_place(Path(root) / rel, want)
    results = {n: restart_node(n, intent, run, say) for n in nodes}
    code = 0 if all(results.values()) else 4
    result = "THÀNH CÔNG" if code == 0 else "LỖI"
    entry = audit.new_entry(intent_path, nodes, False, result, code, time.monotonic() - started,
                            {"tool": "netauto.services --push", "files": sorted(changes),
                             "restarted": {n: ("ok" if v else "lỗi") for n, v in results.items()}})
    try:
        say(f"Nhật ký kiểm toán: #{audit.record(conn, entry)} ({result})")
    except Exception as exc:                    # noqa: BLE001
        say(f"CẢNH BÁO: không ghi được nhật ký kiểm toán: {exc}")
    finally:
        conn.close()
    for n, v in results.items():
        say(f"   {n}: {'dnsmasq đang chạy' if v else 'KHÔNG khởi động được dnsmasq'}")
    return code


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="netauto.services", description="DHCP + DNS sinh từ intent.")
    ap.add_argument("--intent", default=INTENT_PATH)
    ap.add_argument("--push", action="store_true", help="ghi file theo intent và khởi động lại dnsmasq")
    ap.add_argument("--yes", action="store_true", help="với --push: áp dụng thật")
    ap.add_argument("--up", action="store_true", help="dựng phần DHCP/DNS của lab (setup.sh gọi)")
    ap.add_argument("--audit-db", default=audit.DB_PATH)
    args = ap.parse_args(argv)
    try:
        intent = load_intent(args.intent)
    except IntentError as exc:
        print(f"TỪ CHỐI: {exc}")
        return 1
    if not intent.get("services"):
        print("Intent không có mục services: lab này không có DHCP/DNS.")
        return 0
    if args.up:
        return up(intent)
    if args.push:
        return push(intent, args.intent, args.yes, audit_db=args.audit_db)
    changes = drift(intent)
    if not changes:
        print("Cấu hình DHCP/DNS khớp intent.")
        return 0
    for rel, (have, want) in changes.items():
        print(diff_text(rel, have, want))
    print(f"{len(changes)} file lệch intent. Áp dụng: python3 -m netauto.services --push --yes")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

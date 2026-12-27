"""DHCP + DNS sinh từ intent (Ngày 56).

Ngày 55 viết tay ba file dnsmasq và một đoạn shell trong setup.sh. Từ hôm nay intent là nguồn
duy nhất: mục `services` (máy chủ, tên miền, dải cấp phát, relay) và `clients` (máy xin địa chỉ).
Mọi thứ khác đều SINH ra từ đó, cùng tinh thần render → plan → apply của Tuần 3:

  render   files(intent)       hàm thuần: intent vào, nội dung từng file cấu hình ra
  plan     device_drift(...)   file trên THIẾT BỊ nào khác intent (đọc thẳng từ container, kèm diff)
           drift(...)          bản lưu trong repo (lab/configs) có khác intent không
  apply    push(...)           cài file vào đúng thiết bị lệch, khởi động lại dnsmasq ở đó, ĐỌC LẠI để
                               kiểm chứng, ghi nhật ký kiểm toán

Ngày 56b (sau sự cố thật): bản đầu bind-mount file từ repo vào container và tin rằng ghi đè file
trên máy là container thấy. Sai: bind-mount một FILE bám theo inode; `git apply` thay file bằng
inode mới nên container vẫn đọc bản cũ, và lần đẩy 12h đầu tiên vẫn cấp địa chỉ 24h mà không ai
báo lỗi. Bài học: không suy ra trạng thái thiết bị từ file trên máy mình. Giờ cấu hình được cài
thẳng vào container rồi đọc lại; plan so intent với chính nội dung trên thiết bị.
dnsmasq chỉ đọc file cấu hình chính lúc khởi động, nên cài xong phải khởi động lại.

Chạy:  python3 -m netauto.services              thiết bị / repo nào lệch intent, kèm diff (mã thoát 2 nếu lệch)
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
        out.append(f"dhcp-range=set:v{vid},{p['start']},{p['end']},{net.netmask},{p.get('lease', lease)}")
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


def device_path(rel: str) -> str:
    return IN_CONTAINER["server" if rel == SERVER_FILE else "relay"]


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


def read_device(node: str, path: str, run=transport.run):
    """Nội dung file trên thiết bị, hoặc None nếu không đọc được (chưa có file, container tắt)."""
    try:
        r = run(node, ["cat", path])
    except OSError:                              # không có docker: coi như không đọc được
        return None
    return r.stdout if r.ok else None


def device_drift(intent: dict, run=transport.run) -> dict[str, tuple]:
    """{đường dẫn repo: (nội dung trên thiết bị hoặc None, nội dung intent đòi)} cho thiết bị đang lệch."""
    out = {}
    for rel, want in files(intent).items():
        have = read_device(owner(rel, intent), device_path(rel), run)
        if have != want:
            out[rel] = (have, want)
    return out


def diff_text(rel: str, have, want: str, where: str = "hiện tại") -> str:
    if have is None:
        return f"{rel}: không đọc được bản {where} (chưa có hoặc thiết bị không chạy)\n"
    return "".join(difflib.unified_diff(have.splitlines(True), want.splitlines(True),
                                        f"{rel} ({where})", f"{rel} (theo intent)"))


def write_in_place(path: Path, text: str) -> None:
    """Ghi đè TẠI CHỖ để giữ inode (container đang bind-mount file này)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "r+" if path.exists() else "w", encoding="utf-8") as fh:
        fh.seek(0)
        fh.write(text)
        fh.truncate()


# ---------------------------------------------------------------- lệnh chạy trong container
def install_cmd(path: str, text: str) -> list[str]:
    """Cài nội dung file vào container (không dựa vào bind-mount)."""
    return ["sh", "-c", f"cat > {path} <<'NETAUTO_EOF'\n{text}NETAUTO_EOF"]


def install(rel: str, intent: dict, run, say) -> bool:
    """Cài một file vào thiết bị của nó rồi ĐỌC LẠI: chỉ coi là xong khi nội dung khớp từng byte."""
    node, path, want = owner(rel, intent), device_path(rel), files(intent)[rel]
    if not _run_all(node, [install_cmd(path, want)], run, say):
        return False
    if read_device(node, path, run) != want:
        say(f"   LỖI trên {node}: đọc lại {path} không khớp nội dung vừa cài")
        return False
    return True


def alive_cmd(name: str) -> list[str]:
    """Ngày 57b: tiến trình `name` có đang SỐNG không. Không dùng `pgrep` trần: container của lab chạy
    `sleep infinity` làm PID 1, không ai "nhặt" tiến trình con đã chết, nên dnsmasq bị giết thành
    zombie (trạng thái Z) mà pgrep vẫn tìm thấy. Ở đây chỉ tính tiến trình không ở trạng thái Z."""
    script = (f"for p in $(pgrep -x {name}); do "
              "s=$(awk '/^State:/{print $2}' /proc/$p/status 2>/dev/null); "
              '[ -n "$s" ] && [ "$s" != Z ] && exit 0; done; exit 1')
    return ["sh", "-c", script]


DNSMASQ_ALIVE = alive_cmd("dnsmasq")


def restart_cmd(kind: str) -> list[str]:
    conf = IN_CONTAINER[kind]
    return ["sh", "-c", f"pkill dnsmasq 2>/dev/null; sleep 0.3; dnsmasq --conf-file={conf} && "
                        f"{DNSMASQ_ALIVE[2]}"]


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
    ok &= (_run_all(srv, server_net_cmds(intent), run, say) and install(SERVER_FILE, intent, run, say)
           and restart_node(srv, intent, run, say))
    for r in sorted(intent["routers"]):
        if relay_vlans(intent, r):
            say(f">> {r}: relay DHCP cho VLAN {', '.join(map(str, relay_vlans(intent, r)))}")
        ok &= install(RELAY_FILE.format(router=r), intent, run, say) and restart_node(r, intent, run, say)
    script = (Path(root) / UDHCPC_FILE).read_text(encoding="utf-8")
    for name, spec in sorted((intent.get("clients") or {}).items()):
        say(f">> {name} xin địa chỉ bằng DHCP (MAC {spec['mac']})")
        ok &= _run_all(name, client_cmds(name, spec, script), run, say)
    return 0 if ok else 4


def dnsmasq_nodes(intent: dict) -> list[str]:
    """Máy phải có dnsmasq chạy: máy chủ, và router có VLAN cần relay."""
    return [intent["services"]["server"]["node"]] + [r for r in sorted(intent["routers"]) if relay_vlans(intent, r)]


def dead_nodes(intent: dict, run=transport.run) -> list[str]:
    """Ngày 57: máy mà dnsmasq KHÔNG chạy (cấu hình có thể vẫn đúng)."""
    out = []
    for n in dnsmasq_nodes(intent):
        try:
            if not run(n, DNSMASQ_ALIVE).ok:
                out.append(n)
        except OSError:
            pass
    return out


def push(intent: dict, intent_path: str, yes: bool, root: Path = ROOT, run=transport.run,
         audit_db: str = audit.DB_PATH, say=print, actor: str | None = None) -> int:
    """0 = không có gì đổi hoặc áp dụng xong; 2 = chỉ xem trước; 4 = có máy cài / khởi động lại lỗi;
    5 = không mở được nhật ký kiểm toán (fail-closed, chưa đụng gì).

    Máy cần đẩy = máy mà file TRÊN THIẾT BỊ lệch intent (đọc thẳng, không suy từ repo), cộng máy
    mà dnsmasq đã chết (Ngày 57: cấu hình đúng nhưng tiến trình chết thì chỉ cần khởi động lại)."""
    on_dev, in_repo = device_drift(intent, run), drift(intent, root)
    dead = [n for n in dead_nodes(intent, run) if n not in {owner(rel, intent) for rel in on_dev}]
    if not on_dev and not in_repo and not dead:
        say("Cấu hình DHCP/DNS trên thiết bị và trong repo đã khớp intent, dnsmasq đang chạy. "
            "Không có gì thay đổi.")
        return 0
    nodes = sorted({owner(rel, intent) for rel in on_dev} | set(dead))
    if dead:
        say(f"dnsmasq không chạy trên: {', '.join(dead)} (cấu hình vẫn đúng, chỉ cần khởi động lại)")
    for rel, (have, want) in on_dev.items():
        say(diff_text(rel, have, want, f"trên {owner(rel, intent)}"))
    for rel in sorted(set(in_repo) - set(on_dev)):
        say(f"{rel}: thiết bị đã đúng, chỉ bản lưu trong repo lệch (sẽ ghi lại, không khởi động lại gì)")
    if nodes:
        say(f"Sẽ cài cấu hình và khởi động lại dnsmasq trên: {', '.join(nodes)}")
    if not yes:
        say("Chỉ xem trước. Thêm --yes để áp dụng.")
        return 2
    if not on_dev and not dead:                  # chỉ sửa bản lưu: mạng không đổi, không cần nhật ký
        for rel, (_, want) in in_repo.items():
            write_in_place(Path(root) / rel, want)
        say(f"Đã ghi lại {len(in_repo)} file trong repo. Thiết bị không đổi.")
        return 0
    try:
        conn = audit.connect(audit_db)
    except Exception as exc:                    # noqa: BLE001
        say(f"TỪ CHỐI áp dụng: không mở được nhật ký kiểm toán ({exc}). Chưa thay đổi gì.")
        return 5
    started = time.monotonic()
    for rel, (_, want) in in_repo.items():
        write_in_place(Path(root) / rel, want)
    results = {}
    for rel in sorted(on_dev):
        n = owner(rel, intent)
        results[n] = install(rel, intent, run, say) and restart_node(n, intent, run, say)
    for n in dead:
        results[n] = restart_node(n, intent, run, say)
    changes = set(on_dev) | set(in_repo)
    code = 0 if all(results.values()) else 4
    result = "THÀNH CÔNG" if code == 0 else "LỖI"
    entry = audit.new_entry(intent_path, nodes, False, result, code, time.monotonic() - started,
                            {"tool": "netauto.services --push", "files": sorted(changes), "dead": dead,
                             "restarted": {n: ("ok" if v else "lỗi") for n, v in results.items()}})
    if actor:                                    # web gọi thẳng hàm này: ghi đúng tài khoản đang thao tác
        entry["actor"] = actor
    try:
        say(f"Nhật ký kiểm toán: #{audit.record(conn, entry)} ({result})")
    except Exception as exc:                    # noqa: BLE001
        say(f"CẢNH BÁO: không ghi được nhật ký kiểm toán: {exc}")
    finally:
        conn.close()
    for n, v in results.items():
        ok_text = "đã khởi động lại dnsmasq" if n in dead else "đã cài, đọc lại khớp, dnsmasq đang chạy"
        say(f"   {n}: {ok_text if v else 'LỖI: xem dòng LỖI ở trên'}")
    return code


def main(argv=None, run=transport.run) -> int:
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
        return up(intent, run=run)
    if args.push:
        return push(intent, args.intent, args.yes, run=run, audit_db=args.audit_db)
    on_dev, in_repo, dead = device_drift(intent, run), drift(intent), dead_nodes(intent, run)
    if dead:
        print(f"dnsmasq không chạy trên: {', '.join(dead)}. Khởi động lại: python3 -m netauto.services --push --yes")
    if not on_dev and not in_repo:
        if dead:
            return 2
        print("Cấu hình DHCP/DNS trên thiết bị và trong repo khớp intent.")
        return 0
    for rel, (have, want) in on_dev.items():
        print(diff_text(rel, have, want, f"trên {owner(rel, intent)}"))
    for rel, (have, want) in in_repo.items():
        print(diff_text(rel, have, want, "trong repo"))
    print(f"Lệch intent: {len(on_dev)} file trên thiết bị, {len(in_repo)} file trong repo. "
          "Áp dụng: python3 -m netauto.services --push --yes")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

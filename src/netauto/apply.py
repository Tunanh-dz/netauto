"""Apply: thực thi kế hoạch (plan) lên thiết bị, kiểm chứng, hoàn tác khi mạng xấu đi.

Chạy: python3 -m netauto.apply [--node r1] [--prune] [--yes] [--no-rollback] [--intent file.yml]
Mặc định chỉ XEM. Phải có --yes thì mới thay đổi thiết bị.
Mã thoát: 0 = xong hoặc không có gì, 1 = có bước lỗi / còn lệch (không hoàn tác),
          2 = (xem trước) còn thay đổi chờ áp dụng, 3 = từ chối vì có mục CHẶN,
          4 = đã hoàn tác (có bước lỗi hoặc luồng xấu đi)
"""
import argparse
import atexit
import json
import shlex
import sys
import time
from dataclasses import asdict, dataclass

from netauto import transport, audit, db, maintenance
from netauto.collector import collect_all
from netauto.intent import INTENT_PATH, load_intent
from netauto.plan import build_plan, print_plan
from netauto.probe import run_probes
from netauto.rollback import flows_up, rollback, wait_for_flows

PRUNE_KINDS = {"vlan-extra", "subif-extra", "addr-extra", "ospf-extra"}   # chỉ gỡ khi có --prune
EXISTS_MARKERS = ("File exists", "already exists")          # "đã có rồi" coi như thành công
ADDR_EXISTS = ("Address already assigned",)                 # iproute2 mới; riêng địa chỉ IP phải đọc lại cổng mới tin
VTYSH_BENIGN = ("% Can't open configuration file",)         # cảnh báo vô hại khi thiếu vtysh.conf
TAG = {"add": "THÊM", "remove": "GỠ", "unknown": "ÁP LẠI"}
STATUS = {"done": "XONG", "exists": "ĐÃ CÓ", "failed": "LỖI"}


@dataclass
class Outcome:
    node: str
    label: str
    status: str          # done | exists | failed
    detail: str = ""
    items: tuple = ()    # các PlanItem thuộc đơn vị này (để hoàn tác)


def select_items(items, prune=False):
    """Chọn các mục sẽ chạy. Bỏ 'ok'; mục thừa chỉ lấy khi có --prune."""
    chosen = []
    for i in items:
        if i.action in ("add", "unknown"):
            chosen.append(i)
        elif i.action == "remove" and (prune or i.kind not in PRUNE_KINDS):
            chosen.append(i)
    return chosen


def group_by_node(items, intent):
    """Gom theo thiết bị, theo thứ tự an toàn: switch, rồi router, rồi host."""
    order = [*intent["switches"], *intent["routers"], *intent["hosts"]]
    groups = {n: [] for n in order}
    for i in items:
        groups.setdefault(i.node, []).append(i)
    return {n: g for n, g in groups.items() if g}


def to_units(items):
    """Chia thành các đơn vị thực thi: lệnh shell chạy riêng, các dòng vtysh liền nhau gộp một gói."""
    units = []
    for i in items:
        if i.channel == "vtysh":
            if units and units[-1][0] == "vtysh":
                units[-1][1].append(i)
            else:
                units.append(("vtysh", [i]))
        else:
            units.append(("shell", [i]))
    return units


def label_of(channel, group):
    if channel == "vtysh":
        lines = sum(len(i.command.split(";")) for i in group)
        return f"vtysh ({lines} dòng)"
    return f"{group[0].kind} {group[0].target}"


def address_present(node, command, run) -> bool:
    """`ip addr add A/P dev X` bị chê "đã có": đọc lại thiết bị. Chỉ True khi đúng địa chỉ A, đúng độ dài P,
    đúng cổng X. Địa chỉ nằm ở cổng khác, khác độ dài mạng, hoặc không đọc được thì vẫn là lỗi."""
    try:
        parts = shlex.split(command)
        ip, _, prefix = parts[3].partition("/")
        dev = parts[parts.index("dev") + 1]
        res = run(node, ["ip", "-j", "addr"], timeout=20)
        if not res.ok:
            return False
        return any(a.get("local") == ip and str(a.get("prefixlen")) == prefix
                   for i in json.loads(res.stdout) if i.get("ifname") == dev for a in i.get("addr_info", []))
    except Exception:                            # noqa: BLE001 - không xác nhận được thì không coi là thành công
        return False


def run_unit(node, channel, group, run=transport.run):
    label = label_of(channel, group)
    if channel == "vtysh":
        argv = ["vtysh", "-c", "configure terminal"]
        for i in group:
            for part in i.command.split(";"):
                argv += ["-c", part.strip()]
    else:
        argv = shlex.split(group[0].command)
    try:
        res = run(node, argv, timeout=20)
    except Exception as exc:                     # không truy cập được thiết bị, v.v.
        return Outcome(node, label, "failed", str(exc))
    text = (res.stderr + res.stdout).strip()
    errors = [l for l in text.splitlines()
              if channel == "vtysh" and l.startswith("%") and not l.startswith(VTYSH_BENIGN)]
    vtysh_error = bool(errors)
    first = (errors[0] if errors else (text.splitlines()[0] if text else ""))[:120]
    if res.ok and not vtysh_error:
        return Outcome(node, label, "done")
    if channel == "shell" and group[0].kind == "addr" and any(m in text for m in EXISTS_MARKERS + ADDR_EXISTS):
        if address_present(node, group[0].command, run):
            return Outcome(node, label, "exists", "đã đọc lại: đúng địa chỉ, đúng cổng")
        return Outcome(node, label, "failed", first + " (đọc lại cổng: không thấy đúng địa chỉ này)")
    if channel == "shell" and any(m in text for m in EXISTS_MARKERS):
        return Outcome(node, label, "exists", first)
    return Outcome(node, label, "failed", first or f"mã thoát {res.returncode}")


def apply_node(node, items, run=transport.run):
    """Chạy lần lượt các đơn vị của một thiết bị, dừng ngay khi có lỗi thật."""
    outcomes = []
    for channel, group in to_units(items):
        out = run_unit(node, channel, group, run)
        out.items = tuple(group)
        outcomes.append(out)
        if out.status == "failed":
            break
    return outcomes


def show_preview(groups):
    for node, items in groups.items():
        print(f"== {node}")
        for channel, group in to_units(items):
            if channel == "vtysh":
                for i in group:
                    name = (i.kind + " " + i.target)[:23]
                    print(f"  {TAG[i.action]:<7} {name:<24} {i.reason or i.command}")
                continue
            i = group[0]
            print(f"  {TAG[i.action]:<7} {label_of(channel, group):<24} {i.command}")

def do_rollback(executed, snapshot):
    before = {d["node"]: d for d in snapshot["devices"]}
    undone, cannot = rollback(executed, before)
    print(f"\n--- HOÀN TÁC ({len(undone)} lệnh, theo thứ tự ngược) ---")
    for u in undone:
        note = f"   # {u.detail}" if u.detail else ""
        print(f"  {'OK' if u.ok else 'LỖI':<4} {u.node:<8} {u.command}{note}")
    if cannot:
        kinds = ", ".join(sorted({i.kind for i in cannot}))
        print(f"  (chưa hoàn tác được {len(cannot)} dòng gửi lại: {kinds}; chưa lưu trạng thái trước)")
    return [{"node": u.node, "command": u.command, "ok": u.ok} for u in undone], cannot


def plan_state(items) -> set:
    """Dấu vân tay của thiết bị so với intent: hai lần lập kế hoạch giống nhau = cấu hình kiểm được giống nhau."""
    return {(i.node, i.kind, i.target, i.action) for i in items if i.action != "unknown"}


def undo_verdict(undo, cannot, before, after, still_bad) -> dict:
    """Hàm thuần: hoàn tác có trọn không. `after` = None khi không thu thập lại được.
    problems: chỗ chắc chắn chưa về như cũ; unverified: loại cấu hình không lưu trạng thái trước nên không biết."""
    problems = [f"luồng còn hỏng: {p.src} → {p.dst}" for p in still_bad]
    problems += [f"lệnh hoàn tác lỗi: {u['node']}: {u['command']}" for u in undo if not u["ok"]]
    if after is None:
        problems.append("không đọc lại được thiết bị để so với trước khi áp dụng")
    else:
        problems += [f"còn khác lúc đầu: {n} {k} {t}"
                     for n, k, t in sorted({x[:3] for x in plan_state(before) ^ plan_state(after)})]
    return {"recovered": not problems, "problems": problems, "unverified": sorted({i.kind for i in cannot})}


def open_maintenance(db_path, nodes, ttl_s):
    """Báo cho monitor biết ta sắp thay đổi mạng. Lỗi ở đây chỉ cảnh báo: cửa sổ bảo trì
    chỉ làm bớt báo động giả, không được cản việc áp dụng. Tự đóng khi thoát (kể cả khi
    gặp lỗi bất ngờ); nếu không kịp đóng thì cửa sổ vẫn tự hết hạn."""
    try:
        conn = db.connect(db_path)
        maintenance.ensure_schema(conn)
        wid = maintenance.open_window(conn, audit.actor(), "netauto.apply --yes",
                                      set(nodes), ttl_s)
        conn.close()
    except Exception as exc:
        print(f"CẢNH BÁO: không mở được cửa sổ bảo trì ({exc}); monitor có thể báo động giả.")
        return None

    def close():
        try:
            c = db.connect(db_path)
            maintenance.close_window(c, wid)
            c.close()
        except Exception:
            pass
    atexit.register(close)
    return wid

def main():
    ap = argparse.ArgumentParser(prog="netauto.apply")
    ap.add_argument("--intent", default=INTENT_PATH)
    ap.add_argument("--node", help="chỉ áp dụng cho một thiết bị")
    ap.add_argument("--prune", action="store_true", help="gỡ cả các mục thừa ngoài intent")
    ap.add_argument("--yes", action="store_true", help="thực sự áp dụng (mặc định chỉ xem)")
    ap.add_argument("--no-rollback", action="store_true",
                    help="giữ nguyên thay đổi dù có lỗi hoặc mạng xấu đi")
    ap.add_argument("--verify-timeout", type=int, default=30,
                    help="số giây chờ mạng hội tụ khi kiểm chứng (mặc định 30)")
    ap.add_argument("--audit-db", default=audit.DB_PATH, help="file SQLite chứa nhật ký kiểm toán")
    ap.add_argument("--db", default=db.DB_PATH, help="file SQLite của monitor (cửa sổ bảo trì)")
    args = ap.parse_args()
    started = time.monotonic()

    intent = load_intent(args.intent)
    known = [*intent["switches"], *intent["routers"], *intent["hosts"]]
    if args.node and args.node not in known:
        sys.exit(f"Không có thiết bị '{args.node}'. Có: {', '.join(known)}")
    nodes = {args.node} if args.node else None

    # Fail-closed: không ghi được nhật ký thì không được thay đổi mạng.
    conn = None
    if args.yes:
        try:
            conn = audit.connect(args.audit_db)
        except Exception as exc:
            print(f"TỪ CHỐI áp dụng: không mở được nhật ký kiểm toán ({exc}). Chưa thay đổi gì.")
            sys.exit(5)

    log = {"steps": [], "undo": [], "regressions": []}

    def finish(code, result):
        """Ghi một bản ghi kiểm toán (chỉ khi có --yes) rồi thoát."""
        if conn is not None:
            entry = audit.new_entry(args.intent, nodes, args.prune, result, code,
                                    time.monotonic() - started, log)
            try:
                print(f"Nhật ký kiểm toán: #{audit.record(conn, entry)} ({result})")
            except Exception as exc:
                print(f"CẢNH BÁO: không ghi được nhật ký kiểm toán: {exc}")
        sys.exit(code)

    snapshot = asdict(collect_all())
    items = build_plan(intent, snapshot, nodes)
    if any(i.action == "blocked" for i in items):
        print_plan(items)
        print("\nTỪ CHỐI áp dụng: kế hoạch có mục CHẶN (lỗi hạ tầng). "
              "Sửa hạ tầng (vd. bash scripts/lab.sh reset) rồi chạy lại.")
        log["reason"] = "kế hoạch có mục CHẶN (lỗi hạ tầng)"
        finish(3, "TỪ CHỐI")

    chosen = select_items(items, args.prune)
    skipped = [i for i in items if i.action == "remove" and i not in chosen]
    groups = group_by_node(chosen, intent)
    pending = [i for i in chosen if i.action in ("add", "remove")]

    if not groups:
        print("Không có gì để làm.")
    else:
        show_preview(groups)
    if skipped:
        print(f"\nBỎ QUA {len(skipped)} mục thừa (thêm --prune để gỡ):")
        for i in skipped:
            print(f"  {i.node}: {i.command}")

    if not args.yes:
        print("\nXEM TRƯỚC: chưa thay đổi gì. Thêm --yes để áp dụng.")
        sys.exit(2 if pending else 0)
    if not groups:
        sys.exit(0)
        # thời gian tối đa: đo trước + áp dụng + 2 lần kiểm chứng + ân hạn
    log["window"] = open_maintenance(args.db, groups, 2 * args.verify_timeout + 60)
    print("\n--- ĐO TRƯỚC KHI ÁP DỤNG ---")
    baseline = run_probes(intent)
    watch = flows_up(baseline)
    log["flows_before"] = f"{len(watch)}/{len(baseline)}"
    print(f"{log['flows_before']} luồng đang thông")

    print("\n--- ĐANG ÁP DỤNG ---")
    executed, failed = [], False
    for node, node_items in groups.items():
        print(f"== {node}")
        for out in apply_node(node, node_items):
            note = f"   # {out.detail}" if out.detail else ""
            print(f"  {STATUS[out.status]:<6} {out.label}{note}")
            log["steps"].append({"node": node, "label": out.label,
                                 "status": STATUS[out.status], "note": out.detail})
            if out.status == "done":
                executed += list(out.items)
            failed = failed or out.status == "failed"
        if failed:
            print("  Dừng: không chạy tiếp các thiết bị còn lại.")
            break

    time.sleep(1)
    bad = []
    if not failed:
        print(f"\n--- KIỂM CHỨNG (chờ tối đa {args.verify_timeout} giây) ---")
        results, bad = wait_for_flows(intent, watch, args.verify_timeout)
        log["regressions"] = [f"{p.src} → {p.dst}" for p in bad]
        log["flows_after"] = f"{len(flows_up(results))}/{len(results)}"
        for p in bad:
            print(f"  XẤU ĐI: {p.src} → {p.dst}")
        if not bad:
            print(f"  {log['flows_after']} luồng thông, không luồng nào xấu đi.")

    if (failed or bad) and not args.no_rollback:
        reason = "có bước bị lỗi" if failed else "có luồng xấu đi sau khi áp dụng"
        print(f"\nHOÀN TÁC vì {reason}.")
        log["reason"] = reason
        log["undo"], cannot = do_rollback(executed, snapshot)
        print(f"\n--- KIỂM CHỨNG LẠI (chờ tối đa {args.verify_timeout} giây) ---")
        results, still_bad = wait_for_flows(intent, watch, args.verify_timeout)
        log["flows_after_rollback"] = f"{len(flows_up(results))}/{len(results)}"
        try:
            again = build_plan(intent, asdict(collect_all()), nodes)
        except Exception as exc:                 # noqa: BLE001 - phải kịp ghi nhật ký là chưa kiểm được
            print(f"  Không thu thập lại được: {exc}")
            again = None
        log.update(undo_verdict(log["undo"], cannot, items, again, still_bad))
        print(f"  {log['flows_after_rollback']} luồng thông.")
        if log["unverified"]:
            print(f"  Không xác nhận được (không lưu trạng thái trước): {', '.join(log['unverified'])}")
        if not log["recovered"]:
            for p in log["problems"]:
                print(f"  CHƯA VỀ NHƯ CŨ: {p}")
            print("HOÀN TÁC CHƯA TRỌN: cần can thiệp tay.")
            finish(4, "HOÀN TÁC CHƯA TRỌN")
        print("ĐÃ KHÔI PHỤC: các luồng và phần cấu hình kiểm được đã về như trước.")
        finish(4, "HOÀN TÁC")

    after = build_plan(intent, asdict(collect_all()), nodes)
    left = [i for i in select_items(after, args.prune) if i.action in ("add", "remove")]
    left += [i for i in after if i.action == "blocked"]
    log["left"] = [f"{i.node} {i.kind} {i.target}" for i in left]
    print()
    if left:
        print(f"CHƯA HỘI TỤ: còn {len(left)} mục:")
        for i in left:
            print(f"  {i.node} {TAG.get(i.action, i.action)} {i.kind} {i.target}")
    else:
        print("HỘI TỤ: plan lại không còn mục nào cần làm.")
    if skipped:
        print(f"(còn {len(skipped)} mục thừa chưa gỡ vì không có --prune)")
    if failed or bad:
        finish(1, "LỖI")
    finish(1 if left else 0, "CHƯA HỘI TỤ" if left else "THÀNH CÔNG")


if __name__ == "__main__":
    main()
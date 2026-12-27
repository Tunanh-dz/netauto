"""Ngày 69: triển khai cả mạng từ intent, kể cả khi thiết bị còn trắng cấu hình.

    bash scripts/lab.sh blank                 dựng lab chỉ có máy và dây, chưa cấu hình gì
    python3 -m netauto.bringup                xem trước: mạng đang thế nào, sẽ làm gì (chỉ đọc)
    python3 -m netauto.bringup --yes          triển khai, kiểm chứng, đo thời gian

Mọi cấu hình đều sinh từ intent/network.yml; lab/configs/*.sh (bản viết tay) không được dùng tới.
  1. Khảo sát       chụp trạng thái thật, đo các luồng ping
  2. Triển khai     netauto.apply (switch -> router -> máy trạm), rồi netauto.services (DHCP/DNS, relay, máy khách)
  3. Kiểm chứng     chờ tới khi MỌI luồng thông và kiểm tra lại không còn sai lệch nào so với intent
Chỉ báo thành công khi bước 3 đạt. Chạy trên mạng đã đúng sẵn thì không đổi gì ở router/switch.
Không làm được từ intent: có thiết bị, cắm dây, cài hệ điều hành và FRR, mở đường quản trị vào thiết bị.
Mã thoát: 0 đạt; 1 triển khai xong nhưng kiểm chứng chưa đạt; 2 xem trước, còn việc phải làm; 3 bị chặn (hạ tầng);
          4 một bước triển khai bị lỗi; 5 không ghi được nhật ký nên không làm.
"""
import argparse
import json
import subprocess
import sys
import time
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from netauto import actions, audit, db, maintenance, services
from netauto.check import check_snapshot
from netauto.collector import collect_all
from netauto.health import flow_state
from netauto.intent import INTENT_PATH, load_intent
from netauto.plan import build_plan
from netauto.probe import run_probes

OUT_DIR = "docs/eval"
WINDOW_S = 900
FLOWS_S = 60                      # chờ OSPF bắt tay trước khi cho máy khách xin địa chỉ qua relay
VERIFY_S = 120
BLANK_REASON = "lab.sh blank"
REASON = "netauto.bringup"


def survey(intent: dict, collect=collect_all, probe=run_probes) -> dict:
    """Chỉ đọc: trạng thái thật của mạng so với intent."""
    snapshot = asdict(collect())
    flows = probe(intent)
    plan = build_plan(intent, snapshot)
    findings = check_snapshot(snapshot, intent)
    return {"flows_up": sum(flow_state(p) == "ok" for p in flows), "flows": len(flows),
            "bad_flows": [f"{p.src} → {p.dst}" for p in flows if flow_state(p) != "ok"],
            "todo": dict(Counter(i.node for i in plan if i.action in ("add", "remove", "unknown"))),
            "blocked": [f"{i.node} {i.target}: {i.reason}" for i in plan if i.action == "blocked"],
            "findings": [f"{f.node}: {f.message}" for f in findings]}


def clean(s: dict) -> bool:
    return s["flows_up"] == s["flows"] and not s["findings"] and not s["todo"] and not s["blocked"]


def describe(s: dict, say) -> None:
    say(f"  Luồng thông: {s['flows_up']}/{s['flows']}   Sai lệch so với intent: {len(s['findings'])}")
    if s["todo"]:
        say(f"  Router, switch, máy trạm cần {sum(s['todo'].values())} mục: "
            + ", ".join(f"{n} {c}" for n, c in s["todo"].items()))


def wait_until_clean(look, timeout: float, sleep=time.sleep, clock=time.monotonic, interval: float = 3.0) -> dict:
    """OSPF cần một lúc để bắt tay: đo lại cho tới khi đạt hoặc hết giờ. Trả lần khảo sát cuối."""
    end = clock() + timeout
    while True:
        s = look()
        if clean(s) or clock() >= end:
            return s
        sleep(interval)


def wait_flows(probe, timeout: float, sleep=time.sleep, clock=time.monotonic, interval: float = 1.0) -> tuple[int, int]:
    """Chờ mọi luồng giữa các máy trạm thông. Trả (số thông, tổng); hết giờ thì thôi, bước kiểm chứng sẽ kết luận."""
    end = clock() + timeout
    while True:
        flows = probe()
        good = sum(flow_state(p) == "ok" for p in flows)
        if good == len(flows) or clock() >= end:
            return good, len(flows)
        sleep(interval)


def _windows(db_path: str):
    conn = db.connect(db_path)
    maintenance.ensure_schema(conn)
    return conn


def open_window(db_path: str) -> int:
    conn = _windows(db_path)
    try:
        return maintenance.open_window(conn, audit.actor(), REASON, maintenance.ALL, WINDOW_S)
    finally:
        conn.close()


def close_windows(db_path: str) -> None:
    """Đóng cửa sổ của mình và của `lab.sh blank`; không đụng cửa sổ người khác mở."""
    conn = _windows(db_path)
    try:
        for w in maintenance.list_windows(conn, 50):
            if not w["closed_at"] and w["reason"] in (REASON, BLANK_REASON):
                maintenance.close_window(conn, w["id"])
    finally:
        conn.close()


def deploy(intent: dict, before: dict, *, db_path: str, say=print, run_apply=None, services_up=None, look=None,
           probe=None, verify_s: float = VERIFY_S, sleep=time.sleep, clock=time.monotonic) -> dict:
    """Bước 2 và 3. Trả {"code", "stage", "times", "after"}; không ném lỗi."""
    run_apply, services_up = run_apply or actions.run_apply, services_up or services.up
    look, probe = look or (lambda: survey(intent)), probe or (lambda: run_probes(intent))
    times, t = {}, clock()

    def lap(name):
        nonlocal t
        times[name], t = round(clock() - t, 1), clock()
    say("\n[2/3] Triển khai router, switch, máy trạm")
    try:
        code, out = run_apply(None, db_path)
    except (OSError, subprocess.SubprocessError) as exc:
        code, out = None, f"{type(exc).__name__}: {exc}"
    lap("router_switch_s")
    done = sum(1 for line in out.splitlines() if line.startswith("  XONG"))
    say(f"  netauto.apply mã {code}, {done} bước xong, {times['router_switch_s']} giây")
    # mã 1: áp xong mà còn lệch, có thể chỉ vì mạng chưa kịp ổn định; để bước kiểm chứng kết luận
    if code not in (0, 1) or "  LỖI" in out:
        say(out[-1500:])
        return {"code": 4, "stage": "router_switch", "times": times, "after": None, "applied": done}
    good, total = wait_flows(probe, FLOWS_S, sleep, clock)
    lap("flows_s")
    say(f"  Luồng giữa các máy trạm: {good}/{total} thông, sau thêm {times['flows_s']} giây chờ định tuyến")
    say("  DHCP/DNS, relay và máy khách")
    try:
        code = services_up(intent, say=lambda s: say("  " + s))
    except OSError as exc:
        say(f"  LỖI: {exc}")
        code = 4
    lap("services_s")
    if code != 0:
        return {"code": 4, "stage": "services", "times": times, "after": None, "applied": done}
    say(f"\n[3/3] Kiểm chứng (tối đa {verify_s:.0f} giây, chờ OSPF bắt tay)")
    after = wait_until_clean(look, verify_s, sleep, clock)
    lap("verify_s")
    describe(after, say)
    return {"code": 0 if clean(after) else 1, "stage": "verify", "times": times, "after": after, "applied": done}


def main(argv=None, **kw) -> int:
    """Lệnh này do người gõ ở terminal: nhật ký phải ghi tên người đó, không phải "netauto-web"."""
    with actions.acting_as(audit.actor()):
        return _main(argv, **kw)


def _main(argv=None, *, say=print, look=None, probe=None, run_apply=None, services_up=None,
         sleep=time.sleep) -> int:
    ap = argparse.ArgumentParser(prog="netauto.bringup", description="Triển khai cả mạng từ intent rồi kiểm chứng")
    ap.add_argument("--yes", action="store_true", help="làm thật (mặc định chỉ xem)")
    ap.add_argument("--db", default=db.DB_PATH)
    ap.add_argument("--out-dir", default=OUT_DIR)
    ap.add_argument("--verify-timeout", type=float, default=VERIFY_S)
    args = ap.parse_args(argv)
    intent = load_intent(INTENT_PATH)
    look = look or (lambda: survey(intent))
    started = time.monotonic()
    say(f"[1/3] Khảo sát mạng ({len(intent['switches'])} switch, {len(intent['routers'])} router, "
        f"{len(intent['hosts'])} máy trạm, {len(intent.get('clients') or {})} máy khách DHCP)")
    before = look()
    describe(before, say)
    if before["blocked"]:
        say("BỊ CHẶN, thiếu thiết bị hoặc cổng (intent không tự tạo ra được):")
        for b in before["blocked"]:
            say("  " + b)
        return 3
    if not args.yes:
        if clean(before):
            say("\nMạng đã đúng như intent, không có gì để làm.")
            return 0
        say("\nXEM TRƯỚC: chưa thay đổi gì. Thêm --yes để triển khai.")
        return 2
    try:
        audit.connect(args.db).close()
        window = open_window(args.db)
    except Exception as exc:                                    # noqa: BLE001 - không ghi được thì không đổi mạng
        say(f"TỪ CHỐI: không mở được CSDL nhật ký ({exc}). Chưa thay đổi gì.")
        return 5
    survey_s = round(time.monotonic() - started, 1)
    res = deploy(intent, before, db_path=args.db, say=say, run_apply=run_apply, services_up=services_up, look=look,
                 probe=probe, verify_s=args.verify_timeout, sleep=sleep)
    total = round(time.monotonic() - started, 1)
    ok = res["code"] == 0
    report = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "ok": ok, "stage": res["stage"],
              "total_s": total, "times": {"survey_s": survey_s, **res["times"]}, "applied_steps": res["applied"],
              "before": before, "after": res["after"], "window": window}
    try:
        actions.record_audit(args.db, "TRIỂN KHAI TỪ INTENT" if ok else "TRIỂN KHAI TỪ INTENT LỖI", maintenance.ALL,
                             {k: report[k] for k in ("ok", "stage", "total_s", "times", "applied_steps")}
                             | {"flows_before": f"{before['flows_up']}/{before['flows']}",
                                "flows_after": f"{res['after']['flows_up']}/{res['after']['flows']}" if res["after"] else None})
        out = Path(args.out_dir) / f"bringup_{datetime.now():%Y%m%d_%H%M%S}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        say(f"\nĐã lưu {out}")
    except Exception as exc:                                    # noqa: BLE001 - mạng đã đổi xong, chỉ báo lại
        say(f"CẢNH BÁO: không lưu được kết quả ({exc})")
    if ok:
        close_windows(args.db)
        say(f"ĐẠT: luồng thông {before['flows_up']}/{before['flows']} → {res['after']['flows_up']}/{res['after']['flows']}, "
            f"không còn sai lệch. Tổng {total} giây.")
        return 0
    if res["after"]:
        for line in (res["after"]["bad_flows"] + res["after"]["findings"])[:15]:
            say("  CÒN SAI: " + line)
    say("CHƯA ĐẠT. Cửa sổ bảo trì vẫn mở để không báo động dồn dập. Làm lại lệnh này, hoặc về lab cũ: "
        "bash scripts/lab.sh reset")
    return res["code"]


if __name__ == "__main__":
    sys.exit(main())

"""Bộ tiêm lỗi: gây lỗi có kiểm soát trên lab, đo monitor phát hiện sau bao lâu.

Cần monitor đang chạy ở terminal khác, dùng CÙNG file DB. Mỗi lần đo:
  1. kiểm tra điều kiện sạch (monitor còn sống, không sự cố mở, không cửa sổ bảo trì)
  2. ghi "đáp án" vào bảng injections, rồi gây lỗi
  3. đợi monitor mở đúng sự cố (quá hạn thì ghi "bỏ sót")
  4. KHÔI PHỤC lỗi, kể cả khi bị ngắt giữa chừng (try/finally)
  5. đợi mạng bình thường lại rồi nghỉ một lúc trước lần sau

Chạy:  python3 -m netauto.injector --fault r1-subif-down --runs 10          (xem trước)
       python3 -m netauto.injector --all --runs 4 --yes                     (chạy thật)
       python3 -m netauto.injector --all --runs 50 --hold 30 --jitter 6 --yes  (thu dữ liệu, Ngày 44)

Chế độ thu dữ liệu (--hold N): giữ lỗi ít nhất N giây kể từ lúc gây lỗi rồi mới khôi phục,
để monitor ghi đủ nhiều vòng cho học máy. Bắt buộc TẮT remediation, nếu không nó sửa lỗi
giữa chừng và mẫu bị cắt ngắn. Dòng injections ghi mode = 'collect'.
"""
import argparse
import random
import sys
import time
from datetime import datetime

from netauto import db, incidents, injections, maintenance, service, timefmt, transport

MAX_SNAPSHOT_AGE_S = 20


class NotClean(Exception):
    """Điều kiện thí nghiệm không sạch: không được gây lỗi."""


class _SecondFailed(Exception):
    """Không gây được lỗi thứ hai của một lỗi kép."""


class RecoveryFailed(Exception):
    """Sau khi khôi phục, mạng không về bình thường: cần người xem lab."""


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def latest_snapshot_row(conn):
    return conn.execute("SELECT id, taken_at FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()


def check_clean(conn, at: str) -> int:
    """Trả về id snapshot mới nhất nếu điều kiện sạch; ngược lại ném NotClean."""
    snap = latest_snapshot_row(conn)
    if snap is None or incidents.duration_s(snap[1], at) > MAX_SNAPSHOT_AGE_S:
        raise NotClean(f"monitor không chạy (snapshot cuối quá {MAX_SNAPSHOT_AGE_S} giây). "
                       "Hãy chạy monitor cùng file DB ở terminal khác.")
    if incidents.open_incidents(conn):
        raise NotClean("đang có sự cố mở. Hãy đưa lab về trạng thái khỏe "
                       "(bash scripts/ensure.sh) và đợi monitor đóng hết sự cố.")
    if maintenance.windows_at(conn, at):
        raise NotClean("đang có cửa sổ bảo trì (hoặc ân hạn): monitor sẽ giữ lỗi, số đo vô nghĩa.")
    return snap[0]

def remediation_running(db_path: str) -> bool:
    """Có tiến trình remediation đang giữ khóa của DB này không (thử xin khóa, được thì là không)."""
    lock = service.InstanceLock(db_path, "remediation")
    try:
        lock.acquire()
    except service.AlreadyRunning:
        return True
    lock.release()
    return False


def closed_at_of(conn, incident_id: int):
    row = conn.execute("SELECT closed_at FROM incidents WHERE id = ?", (incident_id,)).fetchone()
    return row[0] if row else None


def run_once(conn, fault, *, run=transport.run, clock=now, sleep=time.sleep, poll_s=0.5,
             detect_timeout=45.0, recover_timeout=90.0, settle_s=10.0,
             remediate=False, fix_timeout=120.0, remediation_alive=None,
             jitter_s=0.0, rng=random.random, hold_s=0.0) -> dict:
    """Một lần đo. Trả về dòng injections (dict). Ném NotClean / RecoveryFailed.

    remediate=False: đo phát hiện, rồi TỰ khôi phục lỗi (như trước).
    remediate=True : giữ lỗi để remediation tự sửa; chỉ khi quá fix_timeout mà chưa sửa
    xong mới khôi phục bằng tay (và ghi nhận là máy không sửa kịp).
    hold_s > 0     : chế độ thu dữ liệu: giữ lỗi ít nhất hold_s giây kể từ lúc gây lỗi
    (dù phát hiện hay bỏ sót) rồi mới khôi phục; remediation phải đang tắt."""
    if hold_s > 0 and remediate:
        raise ValueError("hold_s và remediate không dùng cùng lúc: thu dữ liệu thì không tự sửa")
    second = fault.second
    if second and remediate:
        raise ValueError("lỗi kép chỉ dùng để thu dữ liệu, không đo tự sửa")
    if second and hold_s < fault.second_after_s + injections.DOUBLE_MIN_BOTH_S:
        raise ValueError(f"lỗi kép cần giữ ít nhất {fault.second_after_s + injections.DOUBLE_MIN_BOTH_S:g} "
                         "giây để cả hai lỗi cùng có trong vài vòng giám sát")
    before = check_clean(conn, clock())
    if remediate and remediation_alive is not None and not remediation_alive():
        raise NotClean("remediation không chạy (chạy: python3 -m netauto.remediation --loop "
                       "hoặc systemctl --user start netauto-remediation).")
    if hold_s > 0 and remediation_alive is not None and remediation_alive():
        raise NotClean("remediation đang chạy: nó sẽ sửa lỗi giữa lúc giữ, mẫu bị cắt ngắn. "
                       "Tắt nó trước (systemctl --user stop netauto-remediation, "
                       "hoặc Ctrl+C ở terminal chạy remediation --loop).")
    if jitter_s > 0:                       # lệch pha so với chu kỳ monitor; không tính vào số đo
        sleep(rng() * jitter_s)
    t0 = clock()
    mode = "remediate" if remediate else ("collect" if hold_s > 0 else "detect")
    inj_id = injections.start_injection(conn, fault, t0, before, mode)
    fixed_by_machine = False
    second_on, note = False, None

    def wait():
        """sleep, và đúng lúc thì gây lỗi thứ hai của lỗi kép (Ngày 49)."""
        nonlocal second_on
        if second and not second_on and incidents.duration_s(t0, clock()) >= fault.second_after_s:
            r2 = run(second.node, list(second.inject))
            if not r2.ok:
                raise _SecondFailed(r2.stderr.strip() or "lỗi không rõ")
            second_on = True
        sleep(poll_s)

    try:
        res = run(fault.node, list(fault.inject))
        if not res.ok:
            injections.mark_status(conn, inj_id, "invalid")
            return injections.list_injections(conn, 1)[0] | {
                "note": f"không gây được lỗi: {res.stderr.strip()}"}
        inj = {"id": inj_id, "node": fault.where_detected, "expect_check": fault.expect_check,
               "injected_at": t0, "before_snapshot": before}
        found, seen_at = None, None
        try:
            while incidents.duration_s(t0, clock()) < detect_timeout:
                found = injections.find_detection(inj, injections.incidents_since(conn, before))
                if found:
                    seen_at = clock()          # lúc cảnh báo thật sự có mặt trong DB
                    break
                wait()
            injections.mark_status(conn, inj_id, "detected" if found else "missed", found, seen_at)
            if remediate and found:
                t_wait = clock()
                while incidents.duration_s(t_wait, clock()) < fix_timeout:
                    closed = closed_at_of(conn, found["id"])
                    if closed:
                        injections.mark_closed(conn, inj_id, closed)
                        fixed_by_machine = True
                        break
                    sleep(poll_s)
            if hold_s > 0:
                # giữ lỗi tới đủ hold_s giây tính từ t0; nếu sự cố khớp bị đóng giữa chừng (ai đó
                # đã sửa) thì ghi closed_at: closed_at trước restored_at = mẫu bẩn, lúc xuất sẽ loại
                closed_seen = False
                while incidents.duration_s(t0, clock()) < hold_s:
                    if found and not closed_seen:
                        closed = closed_at_of(conn, found["id"])
                        if closed:
                            nxt = injections.follow_successor(conn, found["id"])
                            if nxt != found["id"]:     # đổi mức độ, lỗi vẫn còn: theo sự cố mới
                                found = {"id": nxt}
                            else:
                                injections.mark_closed(conn, inj_id, closed)
                                closed_seen = True
                    wait()
        except _SecondFailed as exc:
            injections.mark_status(conn, inj_id, "invalid")
            note = f"không gây được lỗi thứ hai ({second.name}): {exc}"
    finally:
        # luôn khôi phục, kể cả khi Ctrl+C hay lỗi bất ngờ; trừ khi máy đã tự sửa xong
        # (khi đó restored_at để trống: dấu hiệu "không cần người cứu"). Lỗi kép: gỡ lỗi thứ hai trước.
        if not fixed_by_machine:
            errors = []
            if second_on:
                back2 = run(second.node, list(second.restore))
                if not back2.ok:
                    errors.append(f"lệnh khôi phục thất bại trên {second.node}: {back2.stderr.strip()}")
            back = run(fault.node, list(fault.restore))
            injections.mark_restored(conn, inj_id, clock())
            if not back.ok:
                errors.append(f"lệnh khôi phục thất bại trên {fault.node}: {back.stderr.strip()}")
            if errors:
                raise RecoveryFailed("; ".join(errors))

    t1 = clock()
    # sau một lần tự sửa còn cửa sổ bảo trì + 45 giây ân hạn; chưa hết thì lần đo sau bị từ chối
    while incidents.open_incidents(conn) or (remediate and maintenance.windows_at(conn, clock())):
        if incidents.duration_s(t1, clock()) > recover_timeout:
            raise RecoveryFailed(f"sau {recover_timeout:.0f} giây vẫn còn sự cố mở")
        sleep(poll_s)
    sleep(settle_s)
    row = injections.list_injections(conn, 1)[0]
    return row | {"note": note} if note else row


EXIT_OK, EXIT_REFUSED, EXIT_RECOVERY, EXIT_INTERRUPTED = 0, 2, 3, 130


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="netauto.injector")
    ap.add_argument("--fault", action="append",
                    choices=sorted(injections.FAULTS) + sorted(injections.DOUBLES),
                    help="tên lỗi (có thể lặp lại)")
    ap.add_argument("--all", action="store_true", help="dùng mọi lỗi cấu hình (9 lỗi, như trước Ngày 48)")
    ap.add_argument("--perf", action="store_true", help="dùng mọi lỗi hiệu năng (tc netem, Ngày 48)")
    ap.add_argument("--double", action="store_true",
                    help="dùng mọi lỗi kép (Ngày 49; chỉ để thu dữ liệu, cần --hold)")
    ap.add_argument("--runs", type=int, default=10, help="số vòng (mỗi vòng chạy mỗi lỗi một lần)")
    ap.add_argument("--yes", action="store_true", help="thật sự gây lỗi (mặc định chỉ xem trước)")
    ap.add_argument("--detect-timeout", type=float, default=45)
    ap.add_argument("--recover-timeout", type=float, default=90)
    ap.add_argument("--settle", type=float, default=10, help="giây nghỉ giữa hai lần đo")
    ap.add_argument("--remediate", action="store_true",
                    help="giữ lỗi để remediation tự sửa và đo thời gian sửa (cần remediation đang chạy)")
    ap.add_argument("--fix-timeout", type=float, default=120,
                    help="chờ máy tự sửa tối đa chừng này giây rồi mới khôi phục bằng tay")
    ap.add_argument("--jitter", type=float, default=0,
                    help="chờ ngẫu nhiên 0..N giây trước mỗi lần gây lỗi (nên >= chu kỳ monitor)")
    ap.add_argument("--hold", type=float, default=0,
                    help="thu dữ liệu: giữ lỗi ít nhất N giây kể từ lúc gây lỗi (cần TẮT remediation)")
    ap.add_argument("--db", default=db.DB_PATH)
    args = ap.parse_args(argv)
    if args.jitter < 0:
        ap.error("--jitter không được âm")
    if args.hold < 0:
        ap.error("--hold không được âm")
    if args.hold > 0 and args.remediate:
        ap.error("--hold và --remediate không dùng cùng lúc (thu dữ liệu thì không tự sửa)")

    names = ((sorted(injections.CONFIG_FAULTS) if args.all else [])
             + (sorted(injections.PERF_FAULTS) if args.perf else [])
             + (sorted(injections.DOUBLES) if args.double else []) + (args.fault or []))
    names = list(dict.fromkeys(names))
    if not names:
        sys.exit("Chọn lỗi bằng --fault TÊN, --all, --perf hoặc --double. Có: "
                 + ", ".join(sorted(injections.FAULTS) + sorted(injections.DOUBLES)))
    faults = [injections.fault_by_name(n) for n in names]
    if args.remediate and any(f.perf or f.second for f in faults):
        ap.error("lỗi hiệu năng và lỗi kép không đo tự sửa được: bỏ --remediate, hoặc bỏ các lỗi "
                 + ", ".join(f.name for f in faults if f.perf or f.second))
    doubles = [f for f in faults if f.second]
    need = max((f.second_after_s + injections.DOUBLE_MIN_BOTH_S for f in doubles), default=0)
    if doubles and args.hold < need:
        ap.error(f"lỗi kép cần --hold {need:g} trở lên (lỗi thứ hai gây sau "
                 f"{injections.DOUBLE_AFTER_S:g} giây, cả hai cùng có ít nhất "
                 f"{injections.DOUBLE_MIN_BOTH_S:g} giây); nên dùng --hold 40")

    print(f"Kế hoạch: {args.runs} vòng × {len(faults)} lỗi = {args.runs * len(faults)} lần đo")
    for f in faults:
        print(f"  {f.name:<16} {f.desc}")
    if args.hold > 0:
        print(f"Chế độ thu dữ liệu: giữ lỗi {args.hold:g} giây mỗi lần, không tự sửa "
              f"(mỗi lần khoảng {args.hold + args.settle + args.jitter / 2:.0f} giây + thời gian mạng hồi phục)")
    if not args.yes:
        print("\nXEM TRƯỚC: chưa gây lỗi nào. Thêm --yes để chạy (cần monitor đang chạy cùng DB).")
        return EXIT_OK

    if args.remediate and not remediation_running(args.db):
        print("\nDỪNG, chưa gây lỗi: remediation không chạy. Chạy ở terminal khác: "
              "python3 -m netauto.remediation --loop")
        return EXIT_REFUSED
    if args.hold > 0 and remediation_running(args.db):
        print("\nDỪNG, chưa gây lỗi: remediation đang chạy, nó sẽ sửa lỗi giữa lúc giữ. Tắt trước: "
              "systemctl --user stop netauto-remediation (hoặc Ctrl+C ở terminal chạy remediation --loop)")
        return EXIT_REFUSED
    conn = db.connect(args.db)
    incidents.ensure_schema(conn)
    maintenance.ensure_schema(conn)
    injections.ensure_schema(conn)
    ids, total = [], args.runs * len(faults)
    code = EXIT_OK
    try:
        for i in range(args.runs):
            for f in faults:
                n = len(ids) + 1
                r = run_once(conn, f, detect_timeout=args.detect_timeout,
                             recover_timeout=args.recover_timeout, settle_s=args.settle,
                             remediate=args.remediate, fix_timeout=args.fix_timeout,
                             remediation_alive=lambda: remediation_running(args.db),
                             jitter_s=args.jitter, hold_s=args.hold)
                ids.append(r["id"])
                seen = f"{r['observed_seconds']:.1f}" if r["observed_seconds"] is not None else "-"
                took = f"{r['seconds']:.1f}" if r["seconds"] is not None else "-"
                fix = (f", sửa xong sau {r['fix_seconds']:.1f} giây"
                       if r.get("fix_seconds") is not None
                       else (", MÁY KHÔNG SỬA KỊP (đã khôi phục bằng tay)" if args.remediate else ""))
                if args.hold > 0:
                    fix = f", giữ {args.hold:g} giây" + (
                        " (CÓ AI ĐÓ SỬA GIỮA CHỪNG: mẫu bẩn)" if r.get("closed_at") else "")
                print(f"[{n}/{total}] {f.name:<16} {r['status']:<9} thấy lỗi sau {seen} giây, "
                      f"cảnh báo sau {took} giây{fix}"
                      + (f"  ({r['note']})" if r.get("note") else ""))
    except NotClean as exc:
        print(f"\nDỪNG, chưa gây lỗi: {exc}")
        code = EXIT_REFUSED
    except RecoveryFailed as exc:
        print(f"\nDỪNG: {exc}\nHãy chạy `bash scripts/ensure.sh` để đưa lab về trạng thái khỏe.")
        code = EXIT_RECOVERY
    except KeyboardInterrupt:
        print("\nBị ngắt. Lỗi đang gây (nếu có) đã được khôi phục.")
        code = EXIT_INTERRUPTED
    finally:
        rows = [r for r in injections.list_injections(conn, max(500, len(ids) + 5)) if r["id"] in set(ids)]
        if rows:
            print()
            injections.print_table(rows)
            injections.print_summary(injections.summarize(rows))
        conn.close()
    return code

if __name__ == "__main__":
    sys.exit(main())
"""Ngày 41: gây lỗi để đo ngay trên web (chỉ ở chế độ lab).

Web không tự gây lỗi: nó chạy đúng bộ tiêm lỗi `netauto.injector` (đã dùng cho 103 lần đo) trong một tiến trình
con, nên số đo từ web và từ dòng lệnh là cùng một phương pháp. Mỗi lần bấm là một "đợt đo" (bảng lab_jobs):

  single  thử một lỗi, một lần (để demo): mặc định để hệ thống tự sửa
  batch   chọn nhiều lỗi và số vòng; chạy nền, có tiến độ và nút dừng

An toàn:
  - Chỉ tồn tại khi NETAUTO_LAB_MODE=1 (mạng thật không có nút gây lỗi); quyền admin (auth.required_role).
  - Mỗi lúc một đợt; từ chối khi mạng chưa sạch (injector.check_clean) hoặc tự sửa chưa chạy mà lại cần.
  - Dừng = gửi SIGINT cho tiến trình con; injector luôn khôi phục lỗi trong khối finally.
    Dịch vụ web bị dừng thì systemd gửi SIGINT cho cả nhóm tiến trình (KillSignal=SIGINT), nên cũng khôi phục.

Tiến trình con:  python3 -m netauto.labjobs --job ID --db data/netauto.db
"""
import argparse
import contextlib
import io
import os
import signal
import subprocess
import sys
from datetime import datetime

from netauto import db, injections, injector

ENV_FLAG = "NETAUTO_LAB_MODE"
RUNS_MAX = 20                 # số vòng tối đa của một đợt
TOTAL_MAX = 60                # số lần gây lỗi tối đa của một đợt
BATCH_JITTER_S = 6            # lệch pha ngẫu nhiên so với chu kỳ giám sát (~6 giây một vòng)
LOG_TAIL = 4000

SCHEMA = """
CREATE TABLE IF NOT EXISTS lab_jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT    NOT NULL,              -- single | batch
    faults          TEXT    NOT NULL,              -- tên lỗi, cách nhau bằng dấu phẩy
    runs            INTEGER NOT NULL,
    remediate       INTEGER NOT NULL,
    total           INTEGER NOT NULL,
    actor           TEXT    NOT NULL,
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    pid             INTEGER,
    first_injection INTEGER NOT NULL,              -- id lớn nhất của injections trước khi đợt bắt đầu
    status          TEXT    NOT NULL,              -- running | done | stopped | refused | failed | lost
    exit_code       INTEGER,
    stopping        INTEGER NOT NULL DEFAULT 0,
    log             TEXT    NOT NULL DEFAULT ''
);
"""

# Tên dễ hiểu cho từng lỗi (người xem không cần biết eth1.10 là gì)
LABELS = {
    "r1-subif-down": "Phòng Sales mất cổng ra: r1 tắt giao diện VLAN 10",
    "r2-subif-down": "Phòng Engineering mất cổng ra: r2 tắt giao diện VLAN 20",
    "r1-uplink-down": "Đứt liên kết giữa hai khu: r1 tắt cổng eth2",
    "r1-subif-addr-del": "Cổng ra của phòng Sales mất địa chỉ gateway (r1)",
    "r1-uplink-addr-del": "Liên kết giữa hai khu mất địa chỉ (r1 eth2)",
    "sw1-access-vlan-del": "Máy phòng Sales rơi khỏi VLAN 10 (sw1 cổng eth2)",
    "sw1-trunk-vlan-del": "Trunk của sw1 mất VLAN 30 (phòng Guest)",
    "h-sales-eth1-down": "Máy h-sales tắt card mạng",
    "h-sales-gw-del": "Máy h-sales mất đường mặc định",
}

STATUS_TEXT = {"running": "Đang chạy", "done": "Đã xong", "stopped": "Đã dừng, lỗi đã được khôi phục",
               "refused": "Bị từ chối, chưa gây lỗi", "failed": "Lỗi khi khôi phục: cần kiểm tra lab",
               "lost": "Tiến trình đo dừng bất thường"}
EXIT_STATUS = {injector.EXIT_OK: "done", injector.EXIT_REFUSED: "refused",
               injector.EXIT_RECOVERY: "failed", injector.EXIT_INTERRUPTED: "stopped"}
COLS = ("id", "kind", "faults", "runs", "remediate", "total", "actor", "started_at", "finished_at", "pid",
        "first_injection", "status", "exit_code", "stopping", "log")


class Refused(Exception):
    """Không được bắt đầu hoặc dừng lúc này (lý do đọc được cho người dùng)."""


def enabled(env=None) -> bool:
    value = (os.environ if env is None else env).get(ENV_FLAG, "")
    return value.strip().lower() in ("1", "true", "yes", "on")


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def ensure_schema(conn) -> None:
    conn.executescript(SCHEMA)
    injections.ensure_schema(conn)


def fault_options() -> list[dict]:
    """Theo thứ tự của LABELS (lỗi dễ hiểu nhất, hay dùng để demo, đứng đầu); lỗi mới chưa có nhãn xếp cuối."""
    order = list(LABELS) + sorted(n for n in injections.FAULTS if n not in LABELS)
    return [{"name": n, "label": LABELS.get(n, injections.FAULTS[n].desc), "node": injections.FAULTS[n].node,
             "desc": injections.FAULTS[n].desc} for n in order if n in injections.FAULTS]


def validate(spec: dict) -> dict:
    """Chuẩn hóa yêu cầu từ web; sai thì ValueError (thông điệp tiếng Việt)."""
    kind = spec.get("kind")
    if kind not in ("single", "batch"):
        raise ValueError("Chế độ phải là single (thử một lỗi) hoặc batch (đợt đo).")
    faults = list(dict.fromkeys(spec.get("faults") or []))
    unknown = [f for f in faults if f not in injections.FAULTS]
    if unknown:
        raise ValueError("Không có lỗi tên: " + ", ".join(unknown))
    if not faults:
        raise ValueError("Hãy chọn ít nhất một lỗi.")
    remediate = bool(spec.get("remediate"))
    if kind == "single":
        if len(faults) != 1:
            raise ValueError("Thử một lỗi thì chọn đúng một lỗi.")
        runs = 1
    else:
        try:
            runs = int(spec.get("runs") or 0)
        except (TypeError, ValueError):
            raise ValueError("Số vòng phải là số nguyên.") from None
        if not 1 <= runs <= RUNS_MAX:
            raise ValueError(f"Số vòng phải từ 1 đến {RUNS_MAX}.")
        if runs * len(faults) > TOTAL_MAX:
            raise ValueError(f"Một đợt tối đa {TOTAL_MAX} lần gây lỗi; đang chọn {runs * len(faults)}.")
    return {"kind": kind, "faults": faults, "runs": runs, "remediate": remediate}


def argv_for(job: dict, db_path: str) -> list[str]:
    """Tham số cho injector.main: đúng những gì một người sẽ gõ ở dòng lệnh."""
    argv = []
    for f in job["faults"]:
        argv += ["--fault", f]
    argv += ["--runs", str(job["runs"]), "--yes", "--db", db_path]
    if job["remediate"]:
        argv.append("--remediate")
    if job["kind"] == "batch":
        argv += ["--jitter", str(BATCH_JITTER_S)]
    return argv


# ------------------------------------------------------------------ tiến trình con
_children: dict = {}          # pid -> Popen do chính tiến trình web sinh ra (để dọn tiến trình đã xong)


def spawn(job_id: int, db_path: str):
    p = subprocess.Popen([sys.executable, "-m", "netauto.labjobs", "--job", str(job_id), "--db", db_path],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _children[p.pid] = p
    return p.pid


def alive(pid) -> bool:
    if not pid:
        return False
    child = _children.get(pid)
    if child is not None:
        return child.poll() is None
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as f:
            state = f.read().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except (OSError, IndexError):
        return False


def _row(conn, sql, args=()) -> dict | None:
    r = conn.execute(f"SELECT {', '.join(COLS)} FROM lab_jobs {sql}", args).fetchone()
    if r is None:
        return None
    d = dict(zip(COLS, r))
    d["faults"] = [f for f in d["faults"].split(",") if f]
    d["remediate"] = bool(d["remediate"])
    d["stopping"] = bool(d["stopping"])
    return d


def latest(conn) -> dict | None:
    return _row(conn, "ORDER BY id DESC LIMIT 1")


def get(conn, job_id: int) -> dict | None:
    return _row(conn, "WHERE id = ?", (job_id,))


def running_job(conn, is_alive=alive) -> dict | None:
    """Đợt đang chạy; đợt ghi 'running' mà tiến trình đã chết thì đánh dấu 'lost'."""
    job = latest(conn)
    if job is None or job["status"] != "running":
        return None
    if is_alive(job["pid"]):
        return job
    finish(conn, job["id"], "lost", None, "Tiến trình đo dừng bất thường. Nếu mạng chưa khỏe, chạy: bash scripts/ensure.sh")
    return None


def finish(conn, job_id: int, status: str, code, log: str, at=None) -> None:
    conn.execute("UPDATE lab_jobs SET status = ?, exit_code = ?, log = ?, finished_at = ? WHERE id = ?",
                 (status, code, (log or "")[-LOG_TAIL:], at or now(), job_id))
    conn.commit()


def readiness(conn, db_path, remediate=True, at=None, check=injector.check_clean,
              remediation=injector.remediation_running, is_alive=alive) -> tuple[bool, str]:
    """(được bắt đầu không, lý do nếu không)."""
    if running_job(conn, is_alive):
        return False, "Đang có một đợt đo chạy. Hãy chờ xong hoặc bấm Dừng."
    try:
        check(conn, at or now())
    except injector.NotClean as exc:
        return False, str(exc)
    if remediate and not remediation(db_path):
        return False, "Bộ tự sửa không chạy: bật lại bằng systemctl --user start netauto-remediation, hoặc bỏ chọn tự sửa."
    return True, ""


def start(conn, db_path: str, spec: dict, actor: str, at=None, spawn_fn=None, check=injector.check_clean,
          remediation=injector.remediation_running, is_alive=alive) -> dict:
    job = validate(spec)
    ok, why = readiness(conn, db_path, job["remediate"], at, check, remediation, is_alive)
    if not ok:
        raise Refused(why)
    first = conn.execute("SELECT COALESCE(MAX(id), 0) FROM injections").fetchone()[0]
    cur = conn.execute(
        "INSERT INTO lab_jobs (kind, faults, runs, remediate, total, actor, started_at, first_injection, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running')",
        (job["kind"], ",".join(job["faults"]), job["runs"], int(job["remediate"]),
         job["runs"] * len(job["faults"]), actor, at or now(), first))
    conn.commit()
    job_id = cur.lastrowid
    try:
        pid = (spawn_fn or spawn)(job_id, db_path)
    except Exception as exc:
        finish(conn, job_id, "failed", None, f"Không chạy được tiến trình đo: {exc}")
        raise Refused(f"Không chạy được tiến trình đo: {exc}") from None
    conn.execute("UPDATE lab_jobs SET pid = ? WHERE id = ?", (pid, job_id))
    conn.commit()
    return get(conn, job_id)


def stop(conn, kill=os.kill, is_alive=alive) -> dict:
    job = running_job(conn, is_alive)
    if job is None:
        raise Refused("Không có đợt đo nào đang chạy.")
    kill(job["pid"], signal.SIGINT)              # injector bắt Ctrl+C và khôi phục lỗi đang gây
    conn.execute("UPDATE lab_jobs SET stopping = 1 WHERE id = ?", (job["id"],))
    conn.commit()
    return get(conn, job["id"])


def status(conn, db_path: str, at=None, check=injector.check_clean,
           remediation=injector.remediation_running, is_alive=alive) -> dict:
    """Mọi thứ trang web cần: danh sách lỗi, có sẵn sàng không, đợt gần nhất và tiến độ của nó."""
    job = latest(conn)
    if job and job["status"] == "running":
        job = running_job(conn, is_alive) or latest(conn)
    rem = bool(remediation(db_path))
    ready, why = readiness(conn, db_path, False, at, check, remediation, is_alive)
    out = {"enabled": True, "faults": fault_options(), "remediation": rem, "ready": ready, "why": why,
           "limits": {"runs_max": RUNS_MAX, "total_max": TOTAL_MAX}, "job": None}
    if job:
        rows = [r for r in injections.list_injections(conn, TOTAL_MAX + 5) if r["id"] > job["first_injection"]]
        rows.reverse()                                     # cũ nhất trước
        live = job["status"] == "running" and bool(rows)
        current = rows[-1] if live else None               # lần đang chạy (kể cả khi đã thấy lỗi, đang chờ sửa)
        finished = rows[:-1] if live else rows
        job.update({"status_text": STATUS_TEXT.get(job["status"], job["status"]),
                    "labels": [LABELS.get(f, f) for f in job["faults"]],
                    "started": len(rows), "done": len(finished), "items": rows, "current": current,
                    "summary": injections.summarize([r for r in finished if r["status"] in ("detected", "missed")])})
        out["job"] = job
    return out


# ------------------------------------------------------------------ phần chạy trong tiến trình con
def _interrupt(signum, frame):
    raise KeyboardInterrupt


def run_job(conn, job_id: int, db_path: str, inject_main=injector.main) -> str:
    job = get(conn, job_id)
    if job is None:
        return "missing"
    buf = io.StringIO()
    code = None
    try:
        with contextlib.redirect_stdout(buf):
            code = inject_main(argv_for(job, db_path))
        state = EXIT_STATUS.get(code, "failed")
    except KeyboardInterrupt:
        state, code = "stopped", injector.EXIT_INTERRUPTED
    except Exception as exc:                     # lỗi bất ngờ: ghi lại thay vì im lặng
        buf.write(f"\nLỗi: {exc}")
        state = "failed"
    finish(conn, job_id, state, code, buf.getvalue())
    return state


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="netauto.labjobs")
    ap.add_argument("--job", type=int, required=True)
    ap.add_argument("--db", default=db.DB_PATH)
    args = ap.parse_args(argv)
    signal.signal(signal.SIGTERM, _interrupt)    # kill thường cũng đi đường khôi phục như Ctrl+C
    conn = db.connect(args.db)
    try:
        ensure_schema(conn)
        state = run_job(conn, args.job, args.db)
    finally:
        conn.close()
    return 0 if state == "done" else 1


if __name__ == "__main__":
    sys.exit(main())

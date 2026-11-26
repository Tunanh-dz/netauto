"""Thông báo sự cố đến điện thoại người vận hành (Ngày 34).

Chạy thử một lần:   python3 -m netauto.notify            (gom sự kiện mới và gửi)
Gửi tin thử:        python3 -m netauto.notify --test
Xem cấu hình + log: python3 -m netauto.notify --status
Chạy nền:           python3 -m netauto.notify --loop

Kênh gửi là ntfy (https://ntfy.sh): cài app ntfy trên điện thoại, đăng ký một "topic".
Cấu hình bằng biến môi trường (xem scripts/notify.env.example):
  NETAUTO_NTFY_TOPIC    tên topic. BẮT BUỘC; ai biết tên này là đọc được tin, nên đặt dài và khó đoán
  NETAUTO_NTFY_SERVER   mặc định https://ntfy.sh (hoặc máy chủ ntfy tự dựng)
  NETAUTO_NTFY_TOKEN    tùy chọn, chỉ cần với máy chủ có đăng nhập

Thiết kế "hộp thư đi" (outbox) để không mất và không lặp tin:
  1. collect_events (hàm thuần) đọc CSDL, đổi sự cố/lần tự sửa thành các sự kiện có KHÓA ổn định
     (vd. inc-open:12). Cùng một khóa chỉ vào hộp thư MỘT lần, kể cả khi khởi động lại.
  2. enqueue ghi vào bảng notifications. Mất mạng thì tin nằm đó, vòng sau gửi lại (giãn cách tăng dần).
  3. send_pending gửi. Nhiều tin dồn cùng lúc thì gộp thành một tin để điện thoại không bị dội.
Chỉ báo các sự kiện xảy ra SAU lúc bật thông báo lần đầu, không lôi cả lịch sử cũ ra.
Monitor/remediation không biết gì về module này: nó chỉ đọc CSDL, nên gửi chậm hay hỏng
không bao giờ làm chậm việc giám sát hay tự sửa.
"""
import argparse
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import timedelta

from netauto import db, incidents, maintenance, service, timefmt
from netauto import remediation

SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key    TEXT    NOT NULL UNIQUE,   -- khóa ổn định: một sự kiện chỉ vào hộp thư một lần
    kind         TEXT    NOT NULL,
    grp          TEXT    NOT NULL DEFAULT '',
    title        TEXT    NOT NULL,
    body         TEXT    NOT NULL,
    priority     INTEGER NOT NULL,          -- 1..5 theo ntfy
    tags         TEXT    NOT NULL DEFAULT '',
    event_at     TEXT    NOT NULL,          -- lúc sự kiện xảy ra
    created_at   TEXT    NOT NULL,
    status       TEXT    NOT NULL,          -- pending | sent | failed | expired | suppressed
    attempts     INTEGER NOT NULL DEFAULT 0,
    next_try_at  TEXT,
    sent_at      TEXT,
    last_error   TEXT    NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS notify_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

LOOP_INTERVAL_S = 5
COOLDOWN_S = 300          # cùng một lỗi mở lại trong 5 phút: không báo lại (tránh dội khi lỗi chập chờn)
BATCH_MAX = 4             # quá số này tin đến cùng lúc thì gộp thành một
MAX_ATTEMPTS = 8          # gửi hỏng quá số lần này thì bỏ cuộc
EXPIRE_S = 3600           # tin cũ hơn 1 giờ mà chưa gửi được thì bỏ: tin muộn gây hiểu lầm
BACKOFF_S = (30, 60, 120, 300, 600)
SEND_TIMEOUT_S = 10
NOTIFY_SEVERITIES = ("critical", "warning")
FIX_OUTCOMES = ("fixed", "ineffective", "failed", "rolled_back", "refused")

SEVERITY_TEXT = {"critical": "NGHIÊM TRỌNG", "warning": "CẢNH BÁO"}
OUTCOME_TITLE = {
    "fixed": "Đã tự sửa xong",
    "ineffective": "Tự sửa không hiệu quả",
    "failed": "Tự sửa thất bại",
    "rolled_back": "Tự sửa bị hoàn tác",
    "refused": "Tự sửa bị từ chối",
}
OUTCOME_TAGS = {"fixed": "white_check_mark", "ineffective": "x", "failed": "x",
                "rolled_back": "leftwards_arrow_with_hook", "refused": "no_entry"}


@dataclass(frozen=True)
class Event:
    key: str
    kind: str          # incident_open | incident_resolved | fix_result | breaker_open
    grp: str           # nhóm chống dội: cùng nhóm không báo lại trong COOLDOWN_S
    title: str
    body: str
    priority: int
    tags: str
    at: str


class NotifyError(Exception):
    """Gửi không được (mạng, máy chủ từ chối, cấu hình sai)."""


# ---------------------------------------------------------------- cấu hình và gửi
@dataclass(frozen=True)
class Config:
    server: str
    topic: str
    token: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.topic)

    def masked_topic(self) -> str:
        t = self.topic
        return t if len(t) <= 6 else t[:3] + "…" + t[-3:]


def load_config(env=None) -> Config:
    env = os.environ if env is None else env
    return Config(server=(env.get("NETAUTO_NTFY_SERVER") or "https://ntfy.sh").rstrip("/"),
                  topic=(env.get("NETAUTO_NTFY_TOPIC") or "").strip(),
                  token=(env.get("NETAUTO_NTFY_TOKEN") or "").strip())


class NtfySender:
    """Gửi bằng JSON để tiêu đề/nội dung tiếng Việt có dấu không bị hỏng (header HTTP chỉ ASCII)."""

    def __init__(self, cfg: Config, opener=urllib.request.urlopen):
        self.cfg = cfg
        self.opener = opener

    def send(self, title: str, message: str, priority: int = 3, tags: str = "") -> None:
        payload = {"topic": self.cfg.topic, "title": title, "message": message,
                   "priority": int(priority)}
        if tags:
            payload["tags"] = [t for t in tags.split(",") if t]
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if self.cfg.token:
            headers["Authorization"] = f"Bearer {self.cfg.token}"
        req = urllib.request.Request(self.cfg.server, data=json.dumps(payload).encode("utf-8"),
                                     headers=headers, method="POST")
        try:
            with self.opener(req, timeout=SEND_TIMEOUT_S) as resp:
                code = getattr(resp, "status", 200)
                if code >= 300:
                    raise NotifyError(f"máy chủ trả mã {code}")
        except urllib.error.HTTPError as e:
            raise NotifyError(f"máy chủ trả mã {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            raise NotifyError(f"không kết nối được: {getattr(e, 'reason', e)}") from None


# ---------------------------------------------------------------- sự kiện (hàm thuần)
def _clock(iso: str) -> str:
    return timefmt.clock(iso)


def _dur(seconds) -> str:
    s = int(round(seconds))
    return f"{s} giây" if s < 60 else f"{s // 60} phút {s % 60:02d} giây"


def incident_open_event(r: dict) -> Event:
    sev = r["severity"]
    where = f" ({r['subject']})" if r.get("subject") else ""
    return Event(
        key=f"inc-open:{r['id']}", kind="incident_open",
        grp=f"{r['node']}|{r['check_code']}|{r.get('subject', '')}",
        title=f"[{SEVERITY_TEXT.get(sev, sev.upper())}] {r['node']}: sự cố mới",
        body=f"{r['message']}{where}\nSự cố #{r['id']}, lúc {_clock(r['opened_at'])}",
        priority=4 if sev == "critical" else 3,
        tags="rotating_light" if sev == "critical" else "warning", at=r["opened_at"])


def incident_resolved_event(r: dict) -> Event:
    return Event(
        key=f"inc-close:{r['id']}", kind="incident_resolved",
        grp=f"{r['node']}|{r['check_code']}|{r.get('subject', '')}",
        title=f"[ĐÃ HẾT] {r['node']}: sự cố đã được giải quyết",
        body=f"{r['message']}\nSự cố #{r['id']} kéo dài "
             f"{_dur(incidents.duration_s(r['opened_at'], r['closed_at']))}, hết lúc {_clock(r['closed_at'])}",
        priority=3, tags="white_check_mark", at=r["closed_at"])


def fix_result_event(r: dict) -> Event:
    outcome = r["outcome"]
    ok = outcome == "fixed"
    body = (f"Thiết bị {r['node']}, sự cố #{r['incident_id']} ({r['check_code']}).\n"
            f"{remediation.OUTCOME_TEXT.get(outcome, outcome)}")
    if r.get("audit_id"):
        body += f"\nNhật ký kiểm toán #{r['audit_id']}"
    return Event(
        key=f"fix:{r['id']}", kind="fix_result", grp="",
        title=f"[TỰ SỬA] {OUTCOME_TITLE.get(outcome, outcome)}: {r['node']}",
        body=body, priority=3 if ok else 4,
        tags=OUTCOME_TAGS.get(outcome, "gear"), at=r["finished_at"])


def breaker_event(latest_fail: dict, failures: int, window_min: float) -> Event:
    return Event(
        key=f"breaker:{latest_fail['id']}", kind="breaker_open", grp="",
        title="[CẦU CHÌ NGẮT] Tự sửa đã dừng, cần người xem",
        body=f"{failures} lần tự sửa thất bại trong {window_min:.0f} phút nên hệ thống ngừng tự sửa.\n"
             "Xem tab Tự sửa, xử lý nguyên nhân rồi mở lại cầu chì:\n"
             "python3 -m netauto.remediation --reset-breaker",
        priority=5, tags="rotating_light,octagonal_sign", at=latest_fail["finished_at"])


def collect_events(conn, since: str, *, breaker_was_open: bool, now: str,
                   policy=remediation.POLICY):
    """Hàm đọc, không ghi. Trả về (danh sách sự kiện, cầu chì đang ngắt không).

    since: chỉ lấy việc xảy ra sau mốc này. Khóa sự kiện ổn định nên gọi lặp không gây lặp tin."""
    events: list[Event] = []
    cols = ("id", "node", "check_code", "severity", "message", "subject", "opened_at",
            "closed_at", "close_reason", "root_id")
    q = f"SELECT {', '.join(cols)} FROM incidents WHERE root_id IS NULL AND "
    for row in conn.execute(q + "opened_at > ? AND severity IN (?, ?) ORDER BY id",
                            (since, *NOTIFY_SEVERITIES)):
        events.append(incident_open_event(dict(zip(cols, row))))
    for row in conn.execute(q + "closed_at > ? AND close_reason = 'resolved' ORDER BY id", (since,)):
        r = dict(zip(cols, row))
        if r["severity"] in NOTIFY_SEVERITIES:
            events.append(incident_resolved_event(r))

    history = remediation.list_history(conn)
    for r in history:
        if r["finished_at"] and r["finished_at"] > since and r["outcome"] in FIX_OUTCOMES:
            events.append(fix_result_event(r))

    is_open = remediation.breaker_open(history, now, policy)
    if is_open and not breaker_was_open:
        last_reset = max((r["id"] for r in history if r["outcome"] == "reset"), default=0)
        fails = [r for r in history if r["id"] > last_reset and r["outcome"] in remediation.FAILURES]
        if fails:
            events.append(breaker_event(fails[-1], policy.breaker_failures,
                                        policy.breaker_window_s / 60))
    return events, is_open


# ---------------------------------------------------------------- hộp thư đi
def ensure_schema(conn) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def _get(conn, key, default=None):
    row = conn.execute("SELECT value FROM notify_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def _set(conn, key, value) -> None:
    conn.execute("INSERT INTO notify_state (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))


def baseline(conn, now: str) -> str:
    """Mốc bắt đầu báo: lần đầu bật thì lấy lúc này, để không lôi lịch sử cũ ra."""
    since = _get(conn, "since")
    if since is None:
        since = now
        _set(conn, "since", since)
        conn.commit()
    return since


def _recently_notified(conn, grp: str, now: str) -> bool:
    if not grp:
        return False
    row = conn.execute(
        "SELECT created_at FROM notifications WHERE grp = ? AND kind = 'incident_open' "
        "AND status IN ('pending', 'sent') ORDER BY id DESC LIMIT 1", (grp,)).fetchone()
    return bool(row) and incidents.duration_s(row[0], now) < COOLDOWN_S


def _open_was_notified(conn, incident_id: int) -> bool:
    row = conn.execute("SELECT status FROM notifications WHERE event_key = ?",
                       (f"inc-open:{incident_id}",)).fetchone()
    return bool(row) and row[0] in ("pending", "sent")


def enqueue(conn, events, now: str) -> int:
    """Đưa sự kiện mới vào hộp thư. Trả về số tin thật sự sẽ gửi."""
    queued = 0
    for e in events:
        if conn.execute("SELECT 1 FROM notifications WHERE event_key = ?", (e.key,)).fetchone():
            continue
        status = "pending"
        if e.kind == "incident_open" and _recently_notified(conn, e.grp, now):
            status = "suppressed"
        elif e.kind == "incident_resolved" and not _open_was_notified(conn, int(e.key.split(":")[1])):
            status = "suppressed"           # không báo "đã hết" cho sự cố mà ta chưa báo "mới"
        conn.execute(
            "INSERT INTO notifications (event_key, kind, grp, title, body, priority, tags, "
            "event_at, created_at, status, next_try_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (e.key, e.kind, e.grp, e.title, e.body, e.priority, e.tags, e.at, now, status,
             now if status == "pending" else None))
        queued += status == "pending"
    conn.commit()
    return queued


def _due(conn, now: str) -> list[dict]:
    cols = ("id", "kind", "title", "body", "priority", "tags", "event_at", "attempts")
    rows = conn.execute(
        f"SELECT {', '.join(cols)} FROM notifications WHERE status = 'pending' "
        "AND (next_try_at IS NULL OR next_try_at <= ?) ORDER BY id", (now,)).fetchall()
    return [dict(zip(cols, r)) for r in rows]


def _after(now: str, seconds: float) -> str:
    return (timefmt.parse(now).replace(microsecond=0)
            + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _merge(items: list[dict]) -> tuple[str, str, int, str]:
    lines = [f"• {it['title']}\n  {it['body'].splitlines()[0]}" for it in items]
    return (f"{len(items)} sự kiện mới", "\n".join(lines),
            max(it["priority"] for it in items), "bell")


def send_pending(conn, sender, now: str) -> dict:
    """Gửi các tin đến hạn. Trả về {'sent': n, 'failed_now': n, 'expired': n}."""
    stats = {"sent": 0, "failed_now": 0, "expired": 0}
    items = []
    for it in _due(conn, now):
        if incidents.duration_s(it["event_at"], now) > EXPIRE_S:
            conn.execute("UPDATE notifications SET status = 'expired', last_error = ? WHERE id = ?",
                         ("quá cũ nên không gửi", it["id"]))
            stats["expired"] += 1
        else:
            items.append(it)
    if not items:
        conn.commit()
        return stats
    groups = [items] if len(items) > BATCH_MAX else [[it] for it in items]
    for grp in groups:
        title, body, prio, tags = (_merge(grp) if len(grp) > 1
                                   else (grp[0]["title"], grp[0]["body"], grp[0]["priority"], grp[0]["tags"]))
        try:
            sender.send(title, body, prio, tags)
        except NotifyError as e:
            for it in grp:
                n = it["attempts"] + 1
                if n >= MAX_ATTEMPTS:
                    conn.execute("UPDATE notifications SET status = 'failed', attempts = ?, "
                                 "last_error = ? WHERE id = ?", (n, str(e), it["id"]))
                else:
                    conn.execute("UPDATE notifications SET attempts = ?, last_error = ?, "
                                 "next_try_at = ? WHERE id = ?",
                                 (n, str(e), _after(now, BACKOFF_S[min(n - 1, len(BACKOFF_S) - 1)]),
                                  it["id"]))
                stats["failed_now"] += 1
        else:
            for it in grp:
                conn.execute("UPDATE notifications SET status = 'sent', sent_at = ?, attempts = ?, "
                             "last_error = '' WHERE id = ?", (now, it["attempts"] + 1, it["id"]))
                stats["sent"] += 1
    conn.commit()
    return stats


def cycle(conn, sender, now: str) -> dict:
    """Một vòng: gom sự kiện mới, đưa vào hộp thư, gửi."""
    ensure_schema(conn)
    remediation.ensure_schema(conn)
    since = baseline(conn, now)
    saved = _get(conn, "breaker_open")
    if saved is None:       # lần đầu bật: cầu chì đã ngắt từ trước không phải tin mới
        saved = "1" if remediation.breaker_open(remediation.list_history(conn), now) else "0"
    was_open = saved == "1"
    events, is_open = collect_events(conn, since, breaker_was_open=was_open, now=now)
    _set(conn, "breaker_open", "1" if is_open else "0")
    queued = enqueue(conn, events, now)
    return {"queued": queued, **send_pending(conn, sender, now)}


# ---------------------------------------------------------------- dịch vụ nền
def _log(text: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def run_loop(db_path: str, cfg: Config, interval: float = LOOP_INTERVAL_S, count: int = 0, *,
             sender=None, sleep=time.sleep, should_stop=lambda: False, now=maintenance.now) -> int:
    sender = sender or NtfySender(cfg)
    with service.InstanceLock(db_path, "notify"):
        _log(f"Thông báo qua ntfy, topic {cfg.masked_topic()}, chu kỳ {interval:g} giây "
             f"(PID {os.getpid()}).")
        n = 0
        while not should_stop():
            n += 1
            try:
                conn = incidents.connect(db_path)
                try:
                    r = cycle(conn, sender, now())
                finally:
                    conn.close()
                if r["queued"] or r["sent"] or r["failed_now"] or r["expired"]:
                    _log(f"vào hộp thư {r['queued']}, đã gửi {r['sent']}, "
                         f"gửi lỗi {r['failed_now']}, bỏ vì quá cũ {r['expired']}")
            except Exception as e:          # noqa: BLE001 - dịch vụ nền phải sống tiếp
                _log(f"Lỗi ở vòng {n}: {type(e).__name__}: {e}")
            if count and n >= count:
                break
            if not should_stop():
                sleep(interval)
        _log("Thông báo dừng.")
    return 0


def print_status(conn, cfg: Config, limit: int) -> None:
    ensure_schema(conn)
    print(f"Máy chủ ntfy: {cfg.server}")
    print("Topic: " + (cfg.masked_topic() if cfg.enabled else "(CHƯA CẤU HÌNH: đặt NETAUTO_NTFY_TOPIC)"))
    since = _get(conn, "since")
    print("Báo các sự kiện sau: " + (timefmt.full(since) if since else "(chưa chạy lần nào)"))
    rows = conn.execute("SELECT id, event_at, status, attempts, title, last_error FROM notifications "
                        "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    if not rows:
        print("(hộp thư trống)")
        return
    print(f"{'ID':<5}{'LÚC':<10}{'TRẠNG THÁI':<12}{'LẦN':<5}TIN")
    for i, at, status, attempts, title, err in reversed(rows):
        print(f"{i:<5}{_clock(at):<10}{status:<12}{attempts:<5}{title}" + (f"  [{err}]" if err else ""))


def main(argv=None, *, sender=None, sleep=time.sleep, env=None) -> int:
    ap = argparse.ArgumentParser(prog="netauto.notify")
    ap.add_argument("--db", default=db.DB_PATH)
    ap.add_argument("--loop", action="store_true", help="chạy nền liên tục; dừng bằng Ctrl+C")
    ap.add_argument("--interval", type=float, default=LOOP_INTERVAL_S)
    ap.add_argument("--count", type=int, default=0, help="số vòng tối đa (0 = mãi mãi)")
    ap.add_argument("--test", action="store_true", help="gửi một tin thử rồi thoát")
    ap.add_argument("--status", type=int, nargs="?", const=10, metavar="N",
                    help="xem cấu hình và N tin gần nhất (mặc định 10)")
    args = ap.parse_args(argv)
    cfg = load_config(env)
    if args.status is not None:
        conn = incidents.connect(args.db)
        print_status(conn, cfg, args.status)
        conn.close()
        return 0
    if not cfg.enabled:
        print("Chưa cấu hình: đặt biến môi trường NETAUTO_NTFY_TOPIC (xem scripts/notify.env.example).",
              file=sys.stderr)
        return 2
    sender = sender or NtfySender(cfg)
    if args.test:
        try:
            sender.send("[THỬ] NetAuto kết nối được", "Nếu bạn đọc được tin này trên điện thoại "
                        "thì kênh thông báo đã hoạt động.", 3, "white_check_mark")
        except NotifyError as e:
            print(f"GỬI LỖI: {e}", file=sys.stderr)
            return 1
        print(f"Đã gửi tin thử tới topic {cfg.masked_topic()}. Kiểm tra điện thoại.")
        return 0
    if args.loop:
        stop = []
        old = {s: signal.signal(s, lambda *_: stop.append(1)) for s in (signal.SIGINT, signal.SIGTERM)}
        try:
            return run_loop(args.db, cfg, args.interval, args.count, sender=sender, sleep=sleep,
                            should_stop=lambda: bool(stop))
        except service.AlreadyRunning as e:
            print(f"Dịch vụ thông báo khác đang chạy trên DB này (PID {e}).", file=sys.stderr)
            return 2
        finally:
            for s, h in old.items():
                signal.signal(s, h)
    conn = incidents.connect(args.db)
    r = cycle(conn, sender, maintenance.now())
    conn.close()
    print(f"Vào hộp thư {r['queued']}, đã gửi {r['sent']}, gửi lỗi {r['failed_now']}, "
          f"bỏ vì quá cũ {r['expired']}.")
    return 1 if r["failed_now"] else 0


if __name__ == "__main__":
    sys.exit(main())

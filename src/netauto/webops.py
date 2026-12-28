"""28/12: một thay đổi mạng chạy từ web để lại dấu vết trên máy chủ, không chỉ trong trang đang mở.

Bảng `web_ops`: mỗi lần tạo, xóa phòng, nạp intent hoặc đồng bộ thiết bị là một dòng: bắt đầu, kết thúc, kết quả thật
(đúng thứ hàm thực thi trả về). Nhờ đó tải lại trang, mở trang khác hay một người khác đăng nhập đều thấy đúng việc đang
chạy, và web dừng giữa chừng thì được ghi là CHƯA RÕ kết quả, không phải thành công hay chưa chạy.
Bảng này chỉ để hiển thị; bằng chứng chính thức vẫn là nhật ký kiểm toán.
`fingerprint` là mã của một bản xem trước: máy chủ lập lại kế hoạch lúc xác nhận và so mã, khác thì không chạy.
"""
import hashlib
import json
import threading
import time

from netauto import maintenance

SCHEMA = """
CREATE TABLE IF NOT EXISTS web_ops (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,                 -- add | remove | intent | sync
    title       TEXT NOT NULL,
    actor       TEXT NOT NULL,
    boot        TEXT NOT NULL,                 -- lần chạy của máy chủ web; khác lần hiện tại mà chưa kết thúc = bị ngắt
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    state       TEXT NOT NULL DEFAULT 'running',   -- running | ok | partial | failed | unknown
    message     TEXT NOT NULL DEFAULT '',
    result      TEXT NOT NULL DEFAULT ''
);
"""
STALE = "Bản xem trước không còn đúng: mạng hoặc intent đã thay đổi sau lúc bạn xem. Chưa chạy gì. Hãy xem trước lại."
MISSING = "Thiếu mã của bản xem trước. Chưa chạy gì. Hãy tải lại trang rồi xem trước."
CUT = "Máy chủ web dừng khi việc này đang chạy, nên chưa rõ kết quả. Mở Đồng bộ thiết bị và xem trước để đọc lại thiết bị."
COLS = ("id", "kind", "title", "actor", "boot", "started_at", "finished_at", "state", "message")


def ensure_schema(conn) -> None:
    conn.executescript(SCHEMA)


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def dept_fingerprint(plan: dict) -> str:
    """Mọi thứ sẽ được ghi và chạy: trọn tệp intent mới, sơ đồ lab mới và từng lệnh."""
    return fingerprint([plan.get("intent_text"), plan.get("lab_text"), [s["argv"] if isinstance(s, dict) else s for s in plan["steps"]]])


def sync_fingerprint(plan: dict) -> str:
    """Những mục sẽ thay đổi; mục đã đúng không tính, để đọc lại lúc khác vẫn ra cùng mã khi việc phải làm không đổi."""
    return fingerprint(sorted([str(i.get(k) or "") for k in ("node", "action", "kind", "target", "command")]
                              for i in plan.get("items") or [] if i.get("action") != "ok"))


def state_of(result: dict) -> str:
    return "ok" if result.get("ok") else "partial" if result.get("partial") else "failed"


def start(conn, kind: str, title: str, actor: str, boot: str) -> int:
    ensure_schema(conn)
    cur = conn.execute("INSERT INTO web_ops (kind, title, actor, boot, started_at) VALUES (?, ?, ?, ?, ?)",
                       (kind, title, actor, boot, maintenance.now()))
    conn.commit()
    return cur.lastrowid


def finish(conn, op_id: int, state: str, message: str, result=None) -> None:
    conn.execute("UPDATE web_ops SET finished_at = ?, state = ?, message = ?, result = ? WHERE id = ? AND finished_at IS NULL",
                 (maintenance.now(), state, message, json.dumps(result, ensure_ascii=False) if result is not None else "", op_id))
    conn.commit()


def _row(r, boot: str) -> dict:
    d = dict(zip(COLS, r))
    if d["state"] == "running" and d["boot"] != boot:
        d.update(state="unknown", message=CUT)
    d.pop("boot")
    return d


def latest(conn, boot: str) -> dict | None:
    ensure_schema(conn)
    r = conn.execute(f"SELECT {', '.join(COLS)} FROM web_ops ORDER BY id DESC LIMIT 1").fetchone()
    return _row(r, boot) if r else None


def get(conn, op_id: int, boot: str) -> dict | None:
    ensure_schema(conn)
    r = conn.execute(f"SELECT {', '.join(COLS)}, result FROM web_ops WHERE id = ?", (op_id,)).fetchone()
    if r is None:
        return None
    d = _row(r[:-1], boot)
    d["result"] = json.loads(r[-1]) if r[-1] else None
    return d


class Tracker:
    """Theo dõi việc đang chạy của MỘT máy chủ web. Bản trong bộ nhớ là chính, nên khóa thao tác vẫn đúng khi không ghi
    được CSDL; ghi hỏng thì không chặn việc đang làm."""

    def __init__(self, connect, boot: str):
        self.connect, self.boot = connect, boot
        self.now, self.lock = None, threading.Lock()

    def _db(self, fn, *args):
        for left in (2, 1, 0):                      # CSDL đang bận thì thử lại: thiếu dòng kết thúc là mất kết quả
            try:
                conn = self.connect()
                try:
                    return fn(conn, *args)
                finally:
                    conn.close()
            except Exception as exc:                # noqa: BLE001
                if not left:
                    print(f"!! Không ghi được web_ops: {exc}")
                    return None
                time.sleep(0.3)

    def begin(self, kind: str, title: str, actor: str) -> int | None:
        op_id = self._db(start, kind, title, actor, self.boot)
        with self.lock:
            self.now = {"id": op_id, "kind": kind, "title": title, "actor": actor, "started_at": maintenance.now(),
                        "finished_at": None, "state": "running", "message": ""}
        return op_id

    def end(self, state: str, message: str, result=None) -> None:
        with self.lock:
            cur, self.now = self.now, None
        if cur and cur["id"] is not None:
            self._db(finish, cur["id"], state, message, result)

    def view(self, conn) -> dict:
        with self.lock:
            now = dict(self.now) if self.now else None
        last = latest(conn, self.boot)
        if last and last["state"] == "running" and now is None:       # vừa xong nhưng chưa ghi kịp dòng kết thúc
            again = latest(conn, self.boot)
            last = {**again, "state": "unknown", "message": CUT} if again["state"] == "running" else again
        return {"running": now, "last": None if now and last and last["id"] == now["id"] else last}

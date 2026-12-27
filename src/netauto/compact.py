"""Ngày 58b: nén snapshot cũ để ổ đĩa không đầy lại.

Giám sát chụp 5 giây một lần; mỗi snapshot là một chuỗi JSON khoảng 10 KB, nên cơ sở dữ liệu
tăng khoảng 130 MB mỗi ngày (đo thật ngày 22/12/2026). Từ ngày 58b snapshot mới được lưu nén
(db.encode_data). Lệnh này nén nốt các snapshot cũ đang là chuỗi JSON:

  - KHÔNG xóa snapshot nào, không đổi id: sự cố, health, probe, mẫu huấn luyện AI vẫn trỏ đúng.
  - Nén từng đợt nhỏ, mỗi đợt một giao dịch ngắn: monitor vẫn chạy song song được.
  - Mỗi snapshot nén xong được giải nén lại, so từng byte với bản gốc rồi mới ghi đè.
  - Chạy lại bao nhiêu lần cũng được (chỉ đụng tới dòng còn là chuỗi JSON).

Nén xong file vẫn giữ nguyên kích thước (SQLite để chỗ trống bên trong và dùng lại dần).
Muốn trả chỗ cho ổ đĩa thì thêm --vacuum; bước này cần dừng các dịch vụ ghi vào CSDL.

Chạy: python3 -m netauto.compact                 (chỉ xem, không đổi gì)
      python3 -m netauto.compact --yes           (nén)
      python3 -m netauto.compact --yes --vacuum  (nén rồi thu gọn file; dừng dịch vụ trước)
"""
import argparse
import os
import shutil
import sqlite3
import sys
import zlib

from netauto import audit, db, maintenance, service

BATCH = 2000
SAMPLE = 200
LOCKS = ("", "remediation", "notify")           # monitor, remediation, notify: ai cũng ghi vào CSDL
LOCK_NAMES = {"": "netauto-monitor", "remediation": "netauto-remediation", "notify": "netauto-notify"}
EXIT_REFUSED = 2


def connect(path: str) -> sqlite3.Connection:
    return sqlite3.connect(path, timeout=30)


def stats(conn) -> dict:
    out = {"text_rows": 0, "text_bytes": 0, "blob_rows": 0, "blob_bytes": 0}
    for kind, n, size in conn.execute(
            "SELECT typeof(data), count(*), coalesce(sum(length(data)), 0) FROM snapshots GROUP BY typeof(data)"):
        if kind in ("text", "blob"):
            out[f"{kind}_rows"], out[f"{kind}_bytes"] = n, size
    return out


def sample_ratio(conn, n: int = SAMPLE):
    """Tỉ lệ (sau nén / trước nén) trên n snapshot chưa nén mới nhất; None nếu không còn dòng nào."""
    before = after = 0
    for (text,) in conn.execute("SELECT data FROM snapshots WHERE typeof(data) = 'text' "
                                "ORDER BY id DESC LIMIT ?", (n,)):
        raw = text.encode("utf-8")
        before += len(raw)
        after += len(zlib.compress(raw, 6))
    return after / before if before else None


def compress_batch(conn, batch: int = BATCH) -> tuple[int, int, int]:
    """Nén một đợt. Trả (số dòng, byte trước, byte sau); (0, 0, 0) là đã hết."""
    rows = conn.execute("SELECT id, data FROM snapshots WHERE typeof(data) = 'text' ORDER BY id LIMIT ?",
                        (batch,)).fetchall()
    updates, before, after = [], 0, 0
    for sid, text in rows:
        raw = text.encode("utf-8")
        blob = zlib.compress(raw, 6)
        if zlib.decompress(blob) != raw:              # không bao giờ ghi đè khi chưa chắc đọc lại được
            raise ValueError(f"snapshot #{sid}: nén xong giải nén lại không khớp bản gốc")
        updates.append((blob, sid))
        before += len(raw)
        after += len(blob)
    with conn:                                        # một giao dịch ngắn cho mỗi đợt
        conn.executemany("UPDATE snapshots SET data = ? WHERE id = ? AND typeof(data) = 'text'", updates)
    return len(rows), before, after


def compress_all(conn, batch: int = BATCH, say=print) -> dict:
    total = {"rows": 0, "before": 0, "after": 0}
    left = stats(conn)["text_rows"]
    rounds = 0
    while True:
        n, b, a = compress_batch(conn, batch)
        if not n:
            return total
        total["rows"] += n
        total["before"] += b
        total["after"] += a
        rounds += 1
        if rounds % 10 == 0:
            say(f"  đã nén {total['rows']}/{left} snapshot")


def busy_services(db_path: str) -> tuple[list[str], list]:
    """Thử giữ khóa của từng dịch vụ ghi CSDL. Trả (tên dịch vụ đang chạy, các khóa đã giữ được)."""
    held, busy = [], []
    for name in LOCKS:
        lock = service.InstanceLock(db_path, name)
        try:
            lock.acquire()
            held.append(lock)
        except service.AlreadyRunning:
            busy.append(LOCK_NAMES[name])
    return busy, held


def used_bytes(conn) -> int:
    page = conn.execute("PRAGMA page_size").fetchone()[0]
    count = conn.execute("PRAGMA page_count").fetchone()[0]
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return page * (count - free)


def vacuum(db_path: str, conn, disk_free=None, say=print) -> tuple[int, int] | None:
    """Thu gọn file. Từ chối (trả None) nếu có dịch vụ đang ghi hoặc ổ không đủ chỗ tạm."""
    busy, held = busy_services(db_path)
    try:
        if busy:
            say("Không thu gọn: các dịch vụ này đang chạy và ghi vào CSDL: " + ", ".join(busy))
            say("Dừng chúng trước: systemctl --user stop netauto-monitor netauto-remediation "
                "netauto-notify netauto-web")
            return None
        need = 2 * used_bytes(conn) + 50 * 2 ** 20    # bản sao tạm + nhật ký giao dịch + dư một ít
        free = (disk_free or (lambda p: shutil.disk_usage(p).free))(os.path.dirname(os.path.abspath(db_path)))
        if free < need:
            say(f"Không thu gọn: cần khoảng {need / 2**20:.0f} MB trống, ổ chỉ còn {free / 2**20:.0f} MB.")
            return None
        before = os.path.getsize(db_path)
        say("Đang thu gọn file (VACUUM), có thể mất 1-2 phút...")
        conn.execute("VACUUM")
        return before, os.path.getsize(db_path)
    finally:
        for lock in held:
            lock.release()


def _mb(n: int) -> str:
    return f"{n / 2**20:.0f} MB"


def _record(db_path, result, detail):
    from netauto import actions                       # nhập muộn: actions kéo theo nhiều module
    with actions.acting_as(audit.actor()):
        return actions.record_audit(db_path, result, maintenance.ALL, detail)


def main(argv=None, *, record=_record, disk_free=None, say=print) -> int:
    ap = argparse.ArgumentParser(description="Nén snapshot cũ (không xóa dữ liệu)")
    ap.add_argument("--db", default=db.DB_PATH)
    ap.add_argument("--yes", action="store_true", help="nén thật (thiếu cờ này chỉ xem)")
    ap.add_argument("--vacuum", action="store_true", help="sau khi nén, thu gọn file để trả chỗ cho ổ đĩa")
    ap.add_argument("--batch", type=int, default=BATCH)
    args = ap.parse_args(argv)
    if not os.path.exists(args.db):
        say(f"Không có {args.db}")
        return 1
    conn = connect(args.db)
    try:
        s = stats(conn)
        say(f"File {args.db}: {_mb(os.path.getsize(args.db))}")
        say(f"Snapshot chưa nén: {s['text_rows']} ({_mb(s['text_bytes'])}); "
            f"đã nén: {s['blob_rows']} ({_mb(s['blob_bytes'])})")
        if not args.yes:
            ratio = sample_ratio(conn)
            if ratio is not None:
                say(f"Ước tính sau khi nén: khoảng {_mb(int(s['text_bytes'] * ratio))} "
                    f"(tỉ lệ đo trên {SAMPLE} snapshot mới nhất: {ratio:.0%})")
            say("Chưa đổi gì. Chạy lại với --yes để nén" + (" (thêm --vacuum để thu gọn file)." if ratio else "."))
            return 0
        if s["text_rows"]:
            done = compress_all(conn, args.batch, say)
            no = record(args.db, "NÉN SNAPSHOT", {"rows": done["rows"], "bytes_before": done["before"],
                                                   "bytes_after": done["after"]})
            say(f"Đã nén {done['rows']} snapshot: {_mb(done['before'])} -> {_mb(done['after'])}. "
                f"Nhật ký kiểm toán: #{no}")
        else:
            say("Không còn snapshot nào chưa nén.")
        if not args.vacuum:
            return 0
        res = vacuum(args.db, conn, disk_free, say)
        if res is None:
            return EXIT_REFUSED
        before, after = res
        no = record(args.db, "THU GỌN CSDL", {"file_before": before, "file_after": after})
        say(f"Đã thu gọn file: {_mb(before)} -> {_mb(after)}. Nhật ký kiểm toán: #{no}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())

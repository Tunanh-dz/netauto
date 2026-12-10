"""Sổ ghi "đáp án": mỗi lần cố ý gây lỗi để đo hệ thống.

incidents là BÀI LÀM của hệ thống (nó thấy gì, lúc nào); injections là ĐÁP ÁN (ta đã gây
lỗi gì, lúc nào). So hai bên để tính thời gian phát hiện và tỉ lệ bỏ sót.

Xem:  python3 -m netauto.injections [--limit N] [--db FILE]
"""
import argparse
import statistics
from datetime import datetime, timezone
from dataclasses import dataclass

from netauto import db, incidents, timefmt

SCHEMA = """
CREATE TABLE IF NOT EXISTS injections (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fault           TEXT    NOT NULL,       -- tên lỗi trong FAULTS
    node            TEXT    NOT NULL,
    expect_check    TEXT    NOT NULL,       -- mã kiểm tra mà monitor phải báo
    injected_at     TEXT    NOT NULL,       -- sự thật: lỗi bắt đầu lúc này
    before_snapshot INTEGER NOT NULL,       -- id snapshot mới nhất ngay trước khi gây lỗi
    restored_at     TEXT,
    status          TEXT    NOT NULL DEFAULT 'running',   -- running|detected|missed|invalid
    incident_id     INTEGER,                -- sự cố khớp (nếu được phát hiện)
    detected_at     TEXT,                   -- giờ snapshot đầu tiên NHÌN THẤY lỗi (opened_at của sự cố)
    seen_at         TEXT,                   -- lúc sự cố CÓ MẶT trong DB (cảnh báo thật sự tồn tại)
    closed_at       TEXT,                   -- lúc sự cố khớp được ĐÓNG (mạng trở lại bình thường)
    mode            TEXT    NOT NULL DEFAULT 'detect'   -- detect: chỉ đo phát hiện; remediate: chờ máy tự sửa
);
"""

# Cột thêm sau này: CSDL cũ được nâng cấp tại chỗ.
NEW_COLUMNS = {"seen_at": "TEXT", "closed_at": "TEXT",
               "mode": "TEXT NOT NULL DEFAULT 'detect'"}


@dataclass(frozen=True)
class Fault:
    name: str
    node: str
    inject: tuple          # lệnh chạy trong container để GÂY lỗi
    restore: tuple         # lệnh để KHÔI PHỤC
    expect_check: str      # sự cố monitor phải mở: (where_detected, expect_check)
    desc: str
    detect_node: str = ""  # thiết bị nơi sự cố mở, nếu khác nơi gây lỗi (lỗi hiệu năng: nguồn luồng ping)
    perf: bool = False     # lỗi hiệu năng (Ngày 48): chỉ chậm hoặc mất gói một phần, không có cách tự sửa
    second: "Fault | None" = None   # lỗi kép (Ngày 49): lỗi thứ hai, gây sau second_after_s giây
    second_after_s: float = 0.0

    @property
    def where_detected(self) -> str:
        return self.detect_node or self.node


def _netem(name, node, port, effect, detect_node, desc):
    """Lỗi hiệu năng: thêm hàng đợi netem vào chiều ra của một cổng; khôi phục = xóa hàng đợi đó."""
    return Fault(name, node, ("tc", "qdisc", "replace", "dev", port, "root", "netem", *effect),
                 ("tc", "qdisc", "del", "dev", port, "root"), "perf.flow", desc,
                 detect_node=detect_node, perf=True)


FAULTS = {f.name: f for f in [
    Fault("r1-subif-down", "r1", ("ip", "link", "set", "eth1.10", "down"),
          ("ip", "link", "set", "eth1.10", "up"), "router.subinterface",
          "r1 tắt subinterface eth1.10 (gateway VLAN 10)"),
    Fault("r2-subif-down", "r2", ("ip", "link", "set", "eth1.20", "down"),
          ("ip", "link", "set", "eth1.20", "up"), "router.subinterface",
          "r2 tắt subinterface eth1.20 (gateway VLAN 20)"),
    Fault("r1-uplink-down", "r1", ("ip", "link", "set", "eth2", "down"),
          ("ip", "link", "set", "eth2", "up"), "router.uplink",
          "r1 tắt cổng uplink eth2 (liên kết r1-r2)"),
    # Ngày 35: một lỗi cho mỗi loại mới trong danh sách tự sửa (chưa đo trước đó).
    Fault("r1-subif-addr-del", "r1", ("ip", "addr", "del", "192.168.10.1/24", "dev", "eth1.10"),
          ("ip", "addr", "add", "192.168.10.1/24", "dev", "eth1.10"), "router.subinterface",
          "r1 mất địa chỉ gateway 192.168.10.1/24 của VLAN 10"),
    Fault("r1-uplink-addr-del", "r1", ("ip", "addr", "del", "10.0.12.1/30", "dev", "eth2"),
          ("ip", "addr", "add", "10.0.12.1/30", "dev", "eth2"), "router.uplink",
          "r1 mất địa chỉ 10.0.12.1/30 của cổng uplink eth2"),
    Fault("sw1-access-vlan-del", "sw1", ("bridge", "vlan", "del", "dev", "eth2", "vid", "10"),
          ("bridge", "vlan", "add", "dev", "eth2", "vid", "10", "pvid", "untagged"),
          "switch.access", "sw1 mất VLAN 10 trên cổng access eth2 (h-sales)"),
    Fault("sw1-trunk-vlan-del", "sw1", ("bridge", "vlan", "del", "dev", "eth1", "vid", "30"),
          ("bridge", "vlan", "add", "dev", "eth1", "vid", "30"), "switch.trunk",
          "sw1 mất VLAN 30 trên cổng trunk eth1"),
    # tắt cổng làm kernel xóa default route, nên khôi phục phải đặt lại cả đường mặc định
    Fault("h-sales-eth1-down", "h-sales", ("ip", "link", "set", "eth1", "down"),
          ("sh", "-c", "ip link set eth1 up && ip route replace default via 192.168.10.1"),
          "host.interface", "h-sales tắt cổng eth1"),
    Fault("h-sales-gw-del", "h-sales", ("ip", "route", "del", "default"),
          ("ip", "route", "replace", "default", "via", "192.168.10.1"), "host.gateway",
          "h-sales mất đường mặc định (gateway 192.168.10.1)"),
    # Ngày 48: lỗi hiệu năng. Chỉ một chiều bị ảnh hưởng (chiều ra của cổng), nên mỗi lỗi làm
    # một tập luồng khác nhau chậm đi hoặc mất gói: đủ để phân biệt, nhưng luật không gọi được tên.
    _netem("r1-uplink-delay", "r1", "eth2", ("delay", "50ms"), "h-sales",
           "r1 làm chậm 50 ms chiều ra cổng uplink eth2 (liên kết r1-r2)"),
    _netem("r1-uplink-loss", "r1", "eth2", ("loss", "40%"), "h-sales",
           "r1 làm mất 40% gói chiều ra cổng uplink eth2"),
    _netem("sw1-trunk-delay", "sw1", "eth1", ("delay", "50ms"), "h-sales",
           "sw1 làm chậm 50 ms chiều ra cổng trunk eth1 (lên r1)"),
    _netem("h-sales-eth1-loss", "h-sales", "eth1", ("loss", "40%"), "h-sales",
           "h-sales làm mất 40% gói chiều ra cổng eth1"),
]}
CONFIG_FAULTS = [n for n, f in FAULTS.items() if not f.perf]   # --all: 9 lỗi cấu hình như trước
PERF_FAULTS = [n for n, f in FAULTS.items() if f.perf]         # --perf

# Ngày 49: lỗi kép. Lỗi thứ hai gây sau DOUBLE_AFTER_S giây, nên các vòng đầu trông như lỗi đơn
# thứ nhất; thứ tự đó là manh mối cho mô hình đọc chuỗi. Phát hiện = phát hiện lỗi thứ nhất.
DOUBLE_AFTER_S = 10.0
DOUBLE_MIN_BOTH_S = 20.0     # cả hai lỗi cùng có ít nhất chừng này giây (khoảng 3 vòng giám sát)


def _double(a: str, b: str) -> Fault:
    fa, fb = FAULTS[a], FAULTS[b]
    return Fault(f"{a}+{b}", fa.node, fa.inject, fa.restore, fa.expect_check,
                 f"{fa.desc}; {DOUBLE_AFTER_S:g} giây sau: {fb.desc}", detect_node=fa.detect_node,
                 perf=fa.perf or fb.perf, second=fb, second_after_s=DOUBLE_AFTER_S)


DOUBLES = {f.name: f for f in [
    _double("r2-subif-down", "sw1-trunk-vlan-del"),      # hai lỗi cấu hình, hai VLAN khác nhau
    _double("r1-subif-addr-del", "sw1-access-vlan-del"),  # hai lỗi cấu hình cùng VLAN 10
    _double("sw1-trunk-vlan-del", "r1-uplink-delay"),     # cấu hình + hiệu năng
    _double("r1-uplink-loss", "h-sales-eth1-loss"),       # hai lỗi hiệu năng chồng một luồng
]}


def fault_by_name(name: str) -> Fault:
    """Lỗi đơn hoặc lỗi kép theo tên; không có thì KeyError."""
    return FAULTS[name] if name in FAULTS else DOUBLES[name]

# Tên dễ hiểu cho từng lỗi (người xem không cần biết eth1.10 là gì); Ngày 41 khu gây lỗi, Ngày 42 thẻ kết quả.
# Thứ tự ở đây là thứ tự hiển thị trong mỗi nhóm thiết bị.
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
    "r1-uplink-delay": "Liên kết giữa hai khu chậm 50 ms (r1 eth2)",
    "r1-uplink-loss": "Liên kết giữa hai khu mất 40% gói (r1 eth2)",
    "sw1-trunk-delay": "Trunk của sw1 lên r1 chậm 50 ms",
    "h-sales-eth1-loss": "Card mạng h-sales mất 40% gói",
}


def ensure_schema(conn) -> None:
    conn.executescript(SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(injections)")}
    for col, decl in NEW_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE injections ADD COLUMN {col} {decl}")
    conn.commit()


def start_injection(conn, fault: Fault, at: str, before_snapshot: int,
                    mode: str = "detect") -> int:
    cur = conn.execute(
        "INSERT INTO injections (fault, node, expect_check, injected_at, before_snapshot, mode) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (fault.name, fault.node, fault.expect_check, at, before_snapshot, mode))
    conn.commit()
    return cur.lastrowid


def mark_restored(conn, inj_id: int, at: str) -> None:
    conn.execute("UPDATE injections SET restored_at = ? WHERE id = ?", (at, inj_id))
    conn.commit()


def mark_closed(conn, inj_id: int, at: str) -> None:
    conn.execute("UPDATE injections SET closed_at = ? WHERE id = ?", (at, inj_id))
    conn.commit()


def mark_status(conn, inj_id: int, status: str, incident=None, seen_at=None) -> None:
    conn.execute("UPDATE injections SET status = ?, incident_id = ?, detected_at = ?, "
                 "seen_at = ? WHERE id = ?",
                 (status, incident["id"] if incident else None,
                  incident["opened_at"] if incident else None, seen_at, inj_id))
    conn.commit()


def follow_successor(conn, incident_id: int) -> int:
    """Theo successor_id tới sự cố cuối chuỗi (Ngày 50). Monitor đóng một sự cố và mở sự cố mới khi
    mức độ đổi (escalated / deescalated / replaced): đó vẫn là cùng một vấn đề, không phải đã sửa."""
    seen = set()
    while incident_id not in seen:
        seen.add(incident_id)
        row = conn.execute("SELECT successor_id FROM incidents WHERE id = ?", (incident_id,)).fetchone()
        if not row or not row[0]:
            return incident_id
        incident_id = row[0]
    return incident_id


def incidents_since(conn, before_snapshot: int) -> list[dict]:
    """Các sự cố mở ở snapshot sau before_snapshot (ứng viên để find_detection chọn)."""
    cols = ("id", "node", "check_code", "opened_snapshot", "opened_at")
    rows = conn.execute(
        "SELECT id, node, check_code, opened_snapshot, opened_at FROM incidents "
        "WHERE opened_snapshot > ? ORDER BY id", (before_snapshot,)).fetchall()
    return [dict(zip(cols, r)) for r in rows]


def find_detection(inj: dict, rows: list[dict]):
    """Hàm thuần. Sự cố khớp lỗi đã gây: cùng thiết bị, cùng mã kiểm tra, và mở ở một snapshot
    SAU snapshot cuối trước khi gây lỗi. Có nhiều sự cố khớp thì lấy cái mở sớm nhất."""
    hits = [r for r in rows
            if r["node"] == inj["node"] and r["check_code"] == inj["expect_check"]
            and r["opened_snapshot"] > inj["before_snapshot"]]
    return min(hits, key=lambda r: (r["opened_snapshot"], r["id"])) if hits else None


def detection_seconds(inj: dict, incident: dict) -> float:
    """Hàm thuần. Thời gian phát hiện (giây). Giờ snapshot chỉ chính xác đến 1 giây nên
    kết quả có thể lệch dưới 1 giây; không bao giờ trả số âm."""
    return max(0.0, incidents.duration_s(inj["injected_at"], incident["opened_at"]))


def summarize(rows: list[dict]) -> dict:
    """Hàm thuần. rows: các dòng injections đã có kết quả (status khác 'running').
    Lần 'invalid' (điều kiện thí nghiệm không sạch) không tính vào tỉ lệ.
    seconds = từ lúc gây lỗi đến lúc cảnh báo có mặt trong DB (thứ người vận hành trải nghiệm);
    observed_seconds = đến snapshot đầu tiên nhìn thấy lỗi (chưa tính thời gian xử lý của vòng đó)."""
    valid = [r for r in rows if r["status"] in ("detected", "missed")]
    hit = [r for r in valid if r["status"] == "detected"]
    times = [r["seconds"] for r in hit if r.get("seconds") is not None]
    seen = [r["observed_seconds"] for r in hit if r.get("observed_seconds") is not None]
    out = {"runs": len(valid), "detected": len(hit), "missed": len(valid) - len(hit),
           "invalid": sum(1 for r in rows if r["status"] == "invalid")}
    out["rate"] = len(hit) / len(valid) if valid else None
    if times:
        out.update(min=min(times), max=max(times), mean=statistics.mean(times),
                   median=statistics.median(times))
    if seen:
        out.update(obs_mean=statistics.mean(seen), obs_max=max(seen))
    # chỉ lần thử tự sửa mới có thời gian sửa; closed_at của lần thu dữ liệu là dấu mẫu bẩn
    fixes = [r["fix_seconds"] for r in hit
             if r.get("mode", "remediate") == "remediate" and r.get("fix_seconds") is not None]
    out["fixed"] = len(fixes)
    out["unfixed"] = sum(1 for r in hit
                         if r.get("mode") == "remediate" and r.get("fix_seconds") is None)
    if fixes:
        out.update(fix_min=min(fixes), fix_max=max(fixes), fix_mean=statistics.mean(fixes),
                   fix_median=statistics.median(fixes))
    return out


COLS = ("id", "fault", "node", "expect_check", "injected_at", "before_snapshot",
        "restored_at", "status", "incident_id", "detected_at", "seen_at", "closed_at", "mode")


def list_injections(conn, limit: int = 20, exclude_mode: str | None = None) -> list[dict]:
    """exclude_mode: bỏ một chế độ (vd. 'collect': lần thu dữ liệu không phải phép đo)."""
    where = "WHERE mode != ? " if exclude_mode else ""
    params = ((exclude_mode,) if exclude_mode else ()) + (limit,)
    rows = conn.execute(f"SELECT {', '.join(COLS)} FROM injections {where}ORDER BY id DESC LIMIT ?",
                        params).fetchall()
    out = []
    for r in rows:
        d = dict(zip(COLS, r))
        d["observed_seconds"] = (detection_seconds(d, {"opened_at": d["detected_at"]})
                                 if d["detected_at"] else None)
        d["seconds"] = (detection_seconds(d, {"opened_at": d["seen_at"]})
                        if d["seen_at"] else None)
        d["fix_seconds"] = (detection_seconds(d, {"opened_at": d["closed_at"]})
                            if d["closed_at"] else None)
        out.append(d)
    return out


def print_table(rows: list[dict]) -> None:
    print(f"{'ID':<4}{'LỖI':<18}{'GÂY LÚC':<16}{'KẾT QUẢ':<10}{'THẤY LỖI SAU':<14}"
          f"{'CẢNH BÁO SAU':<14}{'SỬA XONG SAU':<15}SỰ CỐ")
    for r in reversed(rows):
        seen = f"{r['observed_seconds']:.1f} giây" if r["observed_seconds"] is not None else "-"
        took = f"{r['seconds']:.1f} giây" if r["seconds"] is not None else "-"
        fix = f"{r['fix_seconds']:.1f} giây" if r["fix_seconds"] is not None else "-"
        inc = f"#{r['incident_id']}" if r["incident_id"] else "-"
        print(f"{r['id']:<4}{r['fault']:<18}{timefmt.stamp(r['injected_at']):<16}"
              f"{r['status']:<10}{seen:<14}{took:<14}{fix:<15}{inc}")


def print_summary(s: dict) -> None:
    if not s["runs"]:
        print("(chưa có lần đo hợp lệ nào)")
        return
    print(f"\nTổng {s['runs']} lần: phát hiện {s['detected']}, bỏ sót {s['missed']} "
          f"(tỉ lệ phát hiện {s['rate']:.0%})" + (f"; {s['invalid']} lần không hợp lệ" if s["invalid"] else ""))
    if "mean" in s:
        print(f"Từ lúc gây lỗi đến khi cảnh báo có mặt: nhỏ nhất {s['min']:.1f}, "
              f"trung vị {s['median']:.1f}, trung bình {s['mean']:.1f}, lớn nhất {s['max']:.1f} giây")
    if "obs_mean" in s:
        print(f"Đến snapshot đầu tiên nhìn thấy lỗi: trung bình {s['obs_mean']:.1f}, "
              f"lớn nhất {s['obs_max']:.1f} giây (độ phân giải ~1 giây)")
    if s.get("fixed") or s.get("unfixed"):
        total = s["fixed"] + s["unfixed"]
        print(f"Tự sửa xong: {s['fixed']}/{total} lần (máy không sửa kịp: {s['unfixed']})")
    if "fix_mean" in s:
        print(f"Từ lúc gây lỗi đến khi sự cố đóng (MTTR): nhỏ nhất {s['fix_min']:.1f}, "
              f"trung vị {s['fix_median']:.1f}, trung bình {s['fix_mean']:.1f}, "
              f"lớn nhất {s['fix_max']:.1f} giây")


STALE_RUNNING_S = 3600     # dòng 'running' treo quá lâu: lần chạy bị ngắt, không ai đóng nó


def purgeable_ids(conn, before_id=None, stale_s=STALE_RUNNING_S, now=None) -> list[int]:
    """Các dòng được phép xóa: đã kết thúc, hoặc 'running' nhưng đã treo quá stale_s giây."""
    now = now or datetime.now(timezone.utc)
    ids = []
    for rid, status, injected_at in conn.execute("SELECT id, status, injected_at FROM injections"):
        if before_id is not None and rid >= before_id:
            continue
        if status != "running" or (now - timefmt.parse(injected_at)).total_seconds() > stale_s:
            ids.append(rid)
    return ids


def count_purgeable(conn, before_id=None, stale_s=STALE_RUNNING_S, now=None) -> int:
    return len(purgeable_ids(conn, before_id, stale_s, now))


def purge(conn, before_id=None, stale_s=STALE_RUNNING_S, now=None) -> int:
    """Xóa dòng đã kết thúc và dòng 'running' bị bỏ rơi; dòng 'running' còn mới được giữ lại."""
    ids = purgeable_ids(conn, before_id, stale_s, now)
    conn.executemany("DELETE FROM injections WHERE id = ?", [(i,) for i in ids])
    conn.commit()
    return len(ids)


def main():
    ap = argparse.ArgumentParser(prog="netauto.injections")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--purge", action="store_true", help="xóa các dòng đo đã kết thúc")
    ap.add_argument("--before-id", type=int, help="với --purge: chỉ xóa id nhỏ hơn số này")
    ap.add_argument("--yes", action="store_true", help="xác nhận xóa thật")
    ap.add_argument("--db", default=db.DB_PATH)
    args = ap.parse_args()
    conn = db.connect(args.db)
    ensure_schema(conn)
    if args.purge:
        if not args.yes:
            n = count_purgeable(conn, args.before_id)
            print(f"XEM TRƯỚC: sẽ xóa {n} dòng. Thêm --yes để xóa thật.")
        else:
            print(f"Đã xóa {purge(conn, args.before_id)} dòng.")
        conn.close()
        return
    rows = list_injections(conn, args.limit)
    if not rows:
        print("(chưa có lần gây lỗi nào)")
    else:
        print_table(rows)
        print_summary(summarize([r for r in rows if r["status"] != "running"]))
    conn.close()


if __name__ == "__main__":
    main()
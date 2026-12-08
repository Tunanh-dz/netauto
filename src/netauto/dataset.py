"""Xuất mẫu huấn luyện cho học máy từ các lần thu dữ liệu (Ngày 45).

Mỗi dòng injections có mode = 'collect' (bộ tiêm lỗi chạy với --hold) là MỘT mẫu:
  nhãn   = tên lỗi đã gây (đáp án do bộ tiêm lỗi ghi),
  dữ liệu = chuỗi các vòng giám sát nằm trong lúc lỗi tồn tại, mỗi vòng một vector số.

Cửa sổ của một mẫu: các snapshot có id LỚN HƠN before_snapshot (snapshot cuối cùng trước khi
gây lỗi) và chụp TRƯỚC restored_at. Dùng id thay cho giờ ở đầu cửa sổ vì snapshot ghi giờ tròn
giây lúc BẮT ĐẦU thu thập: snapshot thấy lỗi có thể mang giờ sớm hơn lúc gây lỗi (Ngày 44, "0.0 giây").

Vector của một vòng (tên cột lấy từ feature_names, thứ tự cố định theo intent):
  <kiểm tra>@<thiết bị>  1.0 = có lỗi nghiêm trọng, 0.5 = chỉ có cảnh báo, 0.0 = bình thường.
                         Tính lại bằng check_snapshot (hàm thuần) nên không cần lưu finding.
  loss@<nguồn>><đích>    tỉ lệ mất gói 0..1 (thiếu kết quả ping thì coi như mất hết: 1.0)
  rtt@<nguồn>><đích>     RTT trung bình, mili giây (0.0 khi không có gói nào về)
  health                 điểm sức khỏe / 100, tính lại từ chính các lỗi và kết quả ping trên

Chạy:  python3 -m netauto.dataset                          (xem trước: đếm mẫu, không ghi file)
       python3 -m netauto.dataset --show 155               (xem từng vòng của một lần gây lỗi)
       python3 -m netauto.dataset --out /data/netauto/datasets/ds.json
"""
import argparse
import json
import statistics
from collections import Counter
from pathlib import Path

from netauto import db, health, incidents, injections, probe, runs, timefmt
from netauto.check import check_snapshot
from netauto.intent import INTENT_PATH, load_intent

VERSION = 1
MIN_STEPS = 3
SEVERITY_VALUE = {"critical": 1.0, "warning": 0.5}
CHECKS_BY_ROLE = (
    ("routers", ("device.reachable", "router.subinterface", "router.uplink", "router.ospf",
                 "router.route")),
    ("switches", ("device.reachable", "switch.trunk", "switch.access")),
    ("hosts", ("device.reachable", "host.interface", "host.gateway")),
)
SKIP_REASONS = ("chưa xong", "không hợp lệ", "bẩn", "quá ít vòng")


def check_names(intent: dict) -> list[str]:
    return [f"{check}@{node}" for section, checks in CHECKS_BY_ROLE
            for node in intent[section] for check in checks]


def feature_names(intent: dict) -> list[str]:
    names = check_names(intent)
    for src, dst, _ in probe.flows_from_intent(intent):
        names += [f"loss@{src}>{dst}", f"rtt@{src}>{dst}"]
    return names + ["health"]


def step_vector(snapshot: dict, probes: list, intent: dict) -> list[float]:
    """Hàm thuần: một snapshot + kết quả ping của vòng đó → vector số theo feature_names."""
    findings = check_snapshot(snapshot, intent)
    level = {}
    for f in findings:
        key = f"{f.check}@{f.node}"
        level[key] = max(level.get(key, 0.0), SEVERITY_VALUE.get(f.severity, 0.0))
    x = [level.get(name, 0.0) for name in check_names(intent)]
    by_flow = {(p.src, p.dst): p for p in probes}
    flows = []
    for src, dst, ip in probe.flows_from_intent(intent):
        p = by_flow.get((src, dst)) or probe.ProbeResult(src, dst, ip, 0, 0)
        flows.append(p)
        x += [round(p.loss_pct / 100.0, 4), float(p.rtt_avg or 0.0) if p.received else 0.0]
    x.append(health.score(findings, flows)["score"] / 100.0)
    return x


def _probes_of(conn, snapshot_id: int) -> list:
    rows = conn.execute("SELECT src, dst, sent, received, rtt_min, rtt_avg, rtt_max FROM probes "
                        "WHERE snapshot_id = ?", (snapshot_id,)).fetchall()
    return [probe.ProbeResult(src, dst, "", sent, recv, rmin, ravg, rmax)
            for src, dst, sent, recv, rmin, ravg, rmax in rows]


def window(conn, inj: dict) -> list[tuple]:
    """(id, taken_at, data) của các snapshot thuộc mẫu, theo thứ tự chụp."""
    out = []
    cur = conn.execute("SELECT id, taken_at, data FROM snapshots WHERE id > ? ORDER BY id",
                       (inj["before_snapshot"],))
    for sid, taken_at, data in cur:
        if incidents.duration_s(taken_at, inj["restored_at"]) <= 0:
            break
        out.append((sid, taken_at, json.loads(data)))
    return out


def skip_reason(inj: dict):
    """Lý do bỏ một lần thu trước khi xem snapshot (None = dùng được)."""
    if inj["status"] == "running" or not inj["restored_at"]:
        return "chưa xong"
    if inj["status"] not in ("detected", "missed"):
        return "không hợp lệ"
    if inj["closed_at"] and incidents.duration_s(inj["closed_at"], inj["restored_at"]) > 0:
        return "bẩn"          # sự cố bị đóng trước khi khôi phục: có ai đó đã sửa giữa chừng
    return None


def collect_runs(conn) -> list[dict]:
    injections.ensure_schema(conn)
    rows = conn.execute(f"SELECT {', '.join(injections.COLS)} FROM injections "
                        "WHERE mode = 'collect' ORDER BY id").fetchall()
    return [dict(zip(injections.COLS, r)) for r in rows]


def make_sample(conn, inj: dict, intent: dict) -> dict:
    steps = [{"snapshot_id": sid,
              "t": round(incidents.duration_s(inj["injected_at"], taken_at), 1),
              "x": step_vector(data, _probes_of(conn, sid), intent)}
             for sid, taken_at, data in window(conn, inj)]
    return {"injection_id": inj["id"], "label": inj["fault"], "node": inj["node"],
            "status": inj["status"], "injected_at": inj["injected_at"],
            "restored_at": inj["restored_at"],
            "detected_s": (round(incidents.duration_s(inj["injected_at"], inj["detected_at"]), 1)
                           if inj["detected_at"] else None),
            "steps": steps}


def build(conn, intent: dict, min_steps: int = MIN_STEPS) -> dict:
    probe.ensure_schema(conn)
    samples, skipped = [], {r: [] for r in SKIP_REASONS}
    for inj in collect_runs(conn):
        reason = skip_reason(inj)
        sample = None if reason else make_sample(conn, inj, intent)
        if sample is not None and len(sample["steps"]) < min_steps:
            reason = "quá ít vòng"
        if reason:
            skipped[reason].append(inj["id"])
        else:
            samples.append(sample)
    return {"version": VERSION, "created_at": runs.now(),
            "min_steps": min_steps, "feature_names": feature_names(intent),
            "samples": samples, "skipped": skipped}


def print_summary(ds: dict) -> None:
    samples = ds["samples"]
    print(f"Mẫu dùng được: {len(samples)} (mỗi vòng {len(ds['feature_names'])} đặc trưng)")
    for label, n in sorted(Counter(s["label"] for s in samples).items()):
        print(f"  {label:<20} {n}")
    if samples:
        lens = [len(s["steps"]) for s in samples]
        print(f"Số vòng mỗi mẫu: nhỏ nhất {min(lens)}, trung vị {statistics.median(lens):g}, "
              f"lớn nhất {max(lens)}")
    for reason, ids in ds["skipped"].items():
        if ids:
            shown = ", ".join(f"#{i}" for i in ids[:8]) + (" …" if len(ids) > 8 else "")
            print(f"Bỏ {len(ids)} lần ({reason}): {shown}")


def show(conn, intent: dict, inj_id: int) -> int:
    """In từng vòng của một lần thu: chỉ những đặc trưng khác lúc mạng khỏe."""
    inj = next((r for r in collect_runs(conn) if r["id"] == inj_id), None)
    if inj is None:
        print(f"Không có lần thu dữ liệu #{inj_id} (chỉ xem được dòng mode = collect).")
        return 1
    print(f"#{inj['id']} {inj['fault']} trên {inj['node']}: gây lúc {timefmt.clock(inj['injected_at'])}, "
          f"kết quả {inj['status']}" + (f", BỎ ({skip_reason(inj)})" if skip_reason(inj) else ""))
    if not inj["restored_at"]:
        return 0
    names = feature_names(intent)
    sample = make_sample(conn, inj, intent)
    for st in sample["steps"]:
        parts = []
        for name, v in zip(names, st["x"]):
            if name.startswith("rtt@") or name == "health":
                continue
            if v:
                parts.append(f"{name}={v:g}")
        hp = st["x"][-1]
        print(f"  t={st['t']:>5.1f}s  snapshot #{st['snapshot_id']}  sức khỏe {hp * 100:.0f}  "
              + (", ".join(parts) if parts else "(không có gì bất thường)"))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="netauto.dataset",
                                 description="Xuất mẫu huấn luyện từ các lần thu dữ liệu (--hold).")
    ap.add_argument("--db", default=db.DB_PATH)
    ap.add_argument("--intent", default=INTENT_PATH)
    ap.add_argument("--out", help="ghi bộ dữ liệu ra file JSON (không có thì chỉ xem trước)")
    ap.add_argument("--min-steps", type=int, default=MIN_STEPS,
                    help=f"bỏ mẫu có ít hơn N vòng (mặc định {MIN_STEPS})")
    ap.add_argument("--show", type=int, metavar="ID", help="in từng vòng của một lần thu")
    args = ap.parse_args(argv)
    intent = load_intent(args.intent)
    conn = db.connect(args.db)
    try:
        if args.show is not None:
            return show(conn, intent, args.show)
        ds = build(conn, intent, args.min_steps)
    finally:
        conn.close()
    print_summary(ds)
    if not args.out:
        print("\nXEM TRƯỚC: chưa ghi file. Thêm --out FILE để ghi bộ dữ liệu.")
        return 0
    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ds, ensure_ascii=False), encoding="utf-8")
    print(f"\nĐã ghi {path} ({path.stat().st_size / 1024:.0f} KB).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

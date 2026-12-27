"""Xuất mẫu huấn luyện cho học máy từ các lần thu dữ liệu (Ngày 45).

Mỗi dòng injections có mode = 'collect' (bộ tiêm lỗi chạy với --hold) là MỘT mẫu:
  nhãn   = tên lỗi đã gây (đáp án do bộ tiêm lỗi ghi),
  dữ liệu = chuỗi các vòng giám sát nằm trong lúc lỗi tồn tại, mỗi vòng một vector số.

Cửa sổ của một mẫu: các snapshot có id LỚN HƠN before_snapshot (snapshot cuối cùng trước khi
gây lỗi) và chụp TRƯỚC restored_at. Dùng id thay cho giờ ở đầu cửa sổ vì snapshot ghi giờ tròn
giây lúc BẮT ĐẦU thu thập: snapshot thấy lỗi có thể mang giờ sớm hơn lúc gây lỗi (Ngày 44, "0.0 giây").

Cuối cửa sổ: bỏ snapshot bắt đầu chụp trong END_GUARD_S giây trước lúc khôi phục, vì nó đọc
được trạng thái ĐANG GỠ lỗi (Ngày 46). Vòng chuyển tiếp ở ĐẦU cửa sổ thì giữ: ngoài đời ta cũng
gặp lỗi lúc mới chớm.

Vector của một vòng (tên cột lấy từ feature_names, thứ tự cố định theo intent):
  <kiểm tra>@<thiết bị>:<kiểu>  1.0 = lỗi nghiêm trọng, 0.5 = cảnh báo, 0.0 = không có.
                         Kiểu = missing/down/wrong/extra (Ngày 46: tách kiểu để "cổng tắt" khác
                         "cổng mất IP"). Tính lại bằng check_snapshot (hàm thuần), không cần lưu finding.
  loss@<nguồn>><đích>    tỉ lệ mất gói 0..1 (thiếu kết quả ping thì coi như mất hết: 1.0)
  rtt@<nguồn>><đích>     RTT trung bình, mili giây (0.0 khi không có gói nào về)
  health                 điểm sức khỏe / 100, tính lại từ chính các lỗi và kết quả ping trên

Nhãn 'normal' (Ngày 46): cắt từ lịch sử monitor những đoạn NORMAL_STEPS vòng liên tiếp lúc mạng
khỏe (không có lần gây lỗi nào gần đó, không có sự cố mở, không bảo trì, không có khoảng trống
giám sát), chỉ trong khoảng từ NORMAL_LOOKBACK_S trước lần thu đầu tiên. Mặc định lấy số mẫu bằng
trung vị số mẫu của các nhãn lỗi để các lớp cân bằng.

Chạy:  python3 -m netauto.dataset                          (xem trước: đếm mẫu, không ghi file)
       python3 -m netauto.dataset --show 155               (xem từng vòng của một lần gây lỗi)
       python3 -m netauto.dataset --out /data/netauto/datasets/ds.json [--normal N]
"""
import argparse
import bisect
import hashlib
import json
import statistics
from collections import Counter
from pathlib import Path

from netauto import db, health, incidents, injections, probe, runs, timefmt
from netauto.check import check_snapshot
from netauto.intent import INTENT_PATH, load_intent

VERSION = 2
MIN_STEPS = 3
END_GUARD_S = 2.0            # snapshot bắt đầu chụp sát lúc khôi phục: không thuộc mẫu
NORMAL_STEPS = 5             # độ dài một mẫu 'normal' (bằng số vòng thường gặp của mẫu lỗi)
NORMAL_MAX_GAP_S = 20.0      # hai vòng liên tiếp cách nhau quá mức này = khoảng trống giám sát
NORMAL_LOOKBACK_S = 86400.0  # chỉ lấy lịch sử từ 1 ngày trước lần thu đầu tiên (intent cũ có thể khác)
INJECTION_MARGIN_S = 120.0   # quanh mỗi lần gây lỗi: mạng đang hỏng hoặc đang hồi phục
SEVERITY_VALUE = {"critical": 1.0, "warning": 0.5}
# (vai trò, ((kiểm tra, (các kiểu lỗi mà check.py có thể sinh ra)), ...)); test đối chiếu với check.py
CHECK_KINDS = (
    ("routers", (("device.reachable", ("missing", "down")),
                 ("router.subinterface", ("missing", "down", "wrong")),
                 ("router.uplink", ("missing", "down", "wrong")),
                 ("router.ospf", ("missing",)),
                 ("router.route", ("missing",)))),
    ("switches", (("device.reachable", ("missing", "down")),
                  ("switch.trunk", ("missing", "extra", "wrong")),
                  ("switch.access", ("missing", "wrong", "extra")))),
    ("hosts", (("device.reachable", ("missing", "down")),
               ("host.interface", ("missing", "down", "wrong")),
               ("host.gateway", ("wrong",)))),
)
SKIP_REASONS = ("chưa xong", "không hợp lệ", "bẩn", "quá ít vòng", "có khoảng trống")


def check_names(intent: dict) -> list[str]:
    return [f"{check}@{node}:{kind}" for section, checks in CHECK_KINDS
            for node in intent[section] for check, kinds in checks for kind in kinds]


def feature_names(intent: dict) -> list[str]:
    names = check_names(intent)
    for src, dst, _ in probe.flows_from_intent(intent):
        names += [f"loss@{src}>{dst}", f"rtt@{src}>{dst}"]
    return names + ["health"]


def step_vector(snapshot: dict, probes: list, intent: dict) -> list[float]:
    """Hàm thuần: một snapshot + kết quả ping của vòng đó → vector số theo feature_names."""
    findings = check_snapshot(snapshot, intent, services=False)   # Ngày 57: AI chỉ nhìn phần lõi
    level = {}
    for f in findings:
        key = f"{f.check}@{f.node}:{f.kind}"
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


def round_complete(snapshot: dict, probes: list, intent: dict) -> bool:
    """Vòng giám sát đã thu ĐỦ chưa: có trạng thái mọi thiết bị trong intent và kết quả ping mọi luồng.
    Monitor lưu snapshot trước, ping sau vài giây; đọc giữa hai lúc đó thì luồng thiếu bị hiểu là mất 100%.
    Thiết bị chết hay ping hỏng vẫn có dòng của nó, nên vẫn là vòng đủ."""
    seen = {d.get("node") for d in snapshot.get("devices", [])}
    if not {*intent["routers"], *intent["switches"], *intent["hosts"]} <= seen:
        return False
    return {(s, d) for s, d, _ in probe.flows_from_intent(intent)} <= {(p.src, p.dst) for p in probes}


# ---------------------------------------------------------------- bộ mẫu đóng băng
# build() tính đặc trưng bằng intent ĐANG DÙNG. Intent đổi sau đợt thu (thêm cổng máy in, máy chủ...) thì mẫu cũ bị chấm
# theo mạng mới và ra số khác. Vì vậy huấn luyện và đánh giá chỉ đọc MỘT tệp đã đóng băng, không tự dựng lại.
FROZEN_NAME = "rca_dataset.json"


class FrozenError(Exception):
    """Chưa có bộ mẫu đóng băng, hoặc tệp đã bị sửa."""


def frozen_path(db_path: str) -> Path:
    return Path(db_path).resolve().parent / FROZEN_NAME


def digest(ds: dict) -> str:
    text = json.dumps([ds["feature_names"], ds["samples"]], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def freeze(source: str, db_path: str, model: dict | None = None) -> dict:
    """Chép bộ mẫu `source` thành bản đóng băng. Từ chối ghi đè, và từ chối khi không khớp mô hình đang chạy."""
    path = frozen_path(db_path)
    if path.exists():
        raise FrozenError(f"đã có {path}; không ghi đè bộ mẫu đã đóng băng")
    ds = json.loads(Path(source).read_text(encoding="utf-8"))
    if not ds.get("samples"):
        raise FrozenError("tệp không có mẫu nào")
    if model is not None:
        per = dict(Counter(s["label"] for s in ds["samples"]))
        for what, have, want in (("danh sách đặc trưng", ds["feature_names"], model["feature_names"]),
                                 ("số mẫu từng nhãn", per, model["per_label"])):
            if have != want:
                raise FrozenError(f"{what} khác với mô hình đang chạy: không phải bộ đã huấn luyện mô hình này")
    ds["frozen"] = {"at": runs.now(), "sha256": digest(ds), "source": Path(source).name}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(ds, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return ds


def load_frozen(db_path: str) -> dict:
    path = frozen_path(db_path)
    try:
        ds = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise FrozenError(f"chưa có bộ mẫu đóng băng ({path}). Tạo một lần: "
                          "python3 -m netauto.dataset --freeze TỆP.json") from None
    except ValueError:
        raise FrozenError(f"{path} hỏng, không đọc được") from None
    if ds.get("frozen", {}).get("sha256") != digest(ds):
        raise FrozenError(f"{path} đã bị sửa sau khi đóng băng (sai mã băm)")
    return ds


def for_model(db_path: str, data: str | None = None) -> dict:
    """Bộ mẫu cho huấn luyện và đánh giá: tệp người gọi chỉ rõ, không thì bản đóng băng. Không bao giờ dựng lại từ CSDL."""
    if data:
        return json.loads(Path(data).read_text(encoding="utf-8"))
    return load_frozen(db_path)


def window(conn, inj: dict) -> list[tuple]:
    """(id, taken_at, data) của các snapshot thuộc mẫu, theo thứ tự chụp."""
    out = []
    cur = conn.execute("SELECT id, taken_at, data FROM snapshots WHERE id > ? ORDER BY id",
                       (inj["before_snapshot"],))
    for sid, taken_at, data in cur:
        if incidents.duration_s(taken_at, inj["restored_at"]) <= END_GUARD_S:
            break
        out.append((sid, taken_at, db.decode_data(data)))
    return out


def _really_closed(conn, inj: dict) -> bool:
    """Sự cố khớp bị đóng trước lúc khôi phục có thật là đã được sửa không? Nếu nó chỉ được thay
    bằng sự cố khác mức độ (successor_id) và sự cố cuối chuỗi còn mở tới lúc khôi phục: không (Ngày 50)."""
    if conn is None or not inj.get("incident_id"):
        return True
    end = injections.follow_successor(conn, inj["incident_id"])
    if end == inj["incident_id"]:
        return True
    row = conn.execute("SELECT closed_at FROM incidents WHERE id = ?", (end,)).fetchone()
    end_closed = row[0] if row else None
    return bool(end_closed) and incidents.duration_s(end_closed, inj["restored_at"]) > 0


def skip_reason(inj: dict, conn=None):
    """Lý do bỏ một lần thu trước khi xem snapshot (None = dùng được)."""
    if inj["status"] == "running" or not inj["restored_at"]:
        return "chưa xong"
    if inj["status"] not in ("detected", "missed"):
        return "không hợp lệ"
    if (inj["closed_at"] and incidents.duration_s(inj["closed_at"], inj["restored_at"]) > 0
            and _really_closed(conn, inj)):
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


def _epoch(iso: str) -> float:
    return timefmt.parse(iso).timestamp()


def _merge(spans: list) -> list:
    out = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _inside(spans: list, starts: list, t: float) -> bool:
    i = bisect.bisect_right(starts, t) - 1
    return i >= 0 and t <= spans[i][1]


def normal_windows(conn, count: int, steps: int = NORMAL_STEPS) -> list[list[tuple]]:
    """Chọn `count` đoạn `steps` vòng liên tiếp lúc mạng khỏe, rải đều theo thời gian.
    Trả về danh sách đoạn, mỗi đoạn là [(id, taken_at), ...]. Không có lần thu nào → []."""
    if count <= 0:
        return []
    runs_ = conn.execute("SELECT injected_at, restored_at, mode FROM injections").fetchall()
    collect_starts = [_epoch(a) for a, _, m in runs_ if m == "collect"]
    if not collect_starts:
        return []
    t_from = min(collect_starts) - NORMAL_LOOKBACK_S
    bad = [(_epoch(a) - INJECTION_MARGIN_S,
            _epoch(r) + INJECTION_MARGIN_S if r else _epoch(a) + 10 * INJECTION_MARGIN_S)
           for a, r, _ in runs_]
    bad += [(_epoch(o), _epoch(c) if c else float("inf"))
            for o, c in conn.execute("SELECT opened_at, closed_at FROM incidents")]
    spans = _merge(bad)
    starts = [a for a, _ in spans]
    # bảng health không có chỉ mục theo snapshot_id: lấy riêng tập snapshot đang bảo trì (nhỏ)
    held = {sid for (sid,) in conn.execute(
        "SELECT snapshot_id FROM health WHERE maintenance_id IS NOT NULL")}
    rows = conn.execute("SELECT id, taken_at FROM snapshots ORDER BY id").fetchall()
    candidates, current, last_t = [], [], None
    for sid, taken_at in rows:
        t = _epoch(taken_at)
        ok = t >= t_from and sid not in held and not _inside(spans, starts, t)
        if not ok or (last_t is not None and t - last_t > NORMAL_MAX_GAP_S):
            current = []
        if ok:
            current.append((sid, taken_at))
            if len(current) == steps:          # đoạn đủ dài: cắt ra, đoạn sau bắt đầu lại từ đầu
                candidates.append(current)
                current = []
        last_t = t
    if len(candidates) <= count:
        return candidates
    if count == 1:
        return [candidates[len(candidates) // 2]]
    picks = sorted({round(i * (len(candidates) - 1) / (count - 1)) for i in range(count)})
    return [candidates[i] for i in picks]


def normal_sample(conn, win: list[tuple], intent: dict) -> dict:
    first = win[0][1]
    steps = []
    for sid, taken_at in win:
        data = db.decode_data(conn.execute("SELECT data FROM snapshots WHERE id = ?", (sid,)).fetchone()[0])
        steps.append({"snapshot_id": sid, "t": round(incidents.duration_s(first, taken_at), 1),
                      "x": step_vector(data, _probes_of(conn, sid), intent)})
    return {"injection_id": None, "label": "normal", "node": None, "status": "normal",
            "injected_at": first, "restored_at": None, "detected_s": None, "steps": steps}


def build(conn, intent: dict, min_steps: int = MIN_STEPS, normal=None) -> dict:
    """normal: số mẫu 'normal' (None = tự chọn bằng trung vị số mẫu các nhãn lỗi; 0 = không lấy)."""
    probe.ensure_schema(conn)
    health.ensure_schema(conn)
    incidents.ensure_schema(conn)
    samples, skipped = [], {r: [] for r in SKIP_REASONS}
    for inj in collect_runs(conn):
        reason = skip_reason(inj, conn)
        sample = None if reason else make_sample(conn, inj, intent)
        if sample is not None and len(sample["steps"]) < min_steps:
            reason = "quá ít vòng"
        elif sample is not None and any(b["t"] - a["t"] > NORMAL_MAX_GAP_S
                                        for a, b in zip(sample["steps"], sample["steps"][1:])):
            reason = "có khoảng trống"      # Ngày 48: máy ngủ hoặc monitor dừng giữa lúc giữ lỗi
        if reason:
            skipped[reason].append(inj["id"])
        else:
            samples.append(sample)
    if normal is None:
        per_label = Counter(s["label"] for s in samples)
        normal = round(statistics.median(per_label.values())) if per_label else 0
    samples += [normal_sample(conn, w, intent) for w in normal_windows(conn, normal)]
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
          f"kết quả {inj['status']}" + (f", BỎ ({skip_reason(inj, conn)})" if skip_reason(inj, conn) else ""))
    if not inj["restored_at"]:
        return 0
    names = feature_names(intent)
    sample = make_sample(conn, inj, intent)
    for st in sample["steps"]:
        parts = []
        for name, v in zip(names, st["x"]):
            if name == "health":
                continue
            if name.startswith("rtt@"):          # độ trễ chỉ in khi vượt ngưỡng "chậm" (Ngày 48)
                if v > health.RTT_DEGRADED_MS:
                    parts.append(f"{name}={v:.0f}ms")
            elif v:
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
    ap.add_argument("--normal", type=int, default=None, metavar="N",
                    help="số mẫu 'normal' cắt từ lịch sử (mặc định: bằng trung vị các nhãn lỗi; 0 = không lấy)")
    ap.add_argument("--freeze", metavar="TỆP", help="đóng băng một bộ mẫu JSON để huấn luyện và đánh giá (một lần)")
    args = ap.parse_args(argv)
    if args.freeze:
        from netauto import rca_live
        try:
            model = rca_live.load(rca_live.model_path(args.db))
        except rca_live.ModelError as exc:
            print(f"(không đối chiếu được với mô hình: {exc})")
            model = None
        try:
            ds = freeze(args.freeze, args.db, model)
        except (FrozenError, OSError, ValueError, KeyError) as exc:
            print(f"KHÔNG đóng băng: {exc}")
            return 1
        print(f"Đã đóng băng {len(ds['samples'])} mẫu, mã {ds['frozen']['sha256'][:12]} → {frozen_path(args.db)}"
              + (" (khớp mô hình đang chạy)" if model else ""))
        return 0
    intent = load_intent(args.intent)
    conn = db.connect(args.db)
    try:
        if args.show is not None:
            return show(conn, intent, args.show)
        ds = build(conn, intent, args.min_steps, args.normal)
    finally:
        conn.close()
    print_summary(ds)
    if not args.out:
        print("\nXEM TRƯỚC: chưa ghi file. Thêm --out FILE để ghi bộ dữ liệu.")
        return 0
    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ds, ensure_ascii=False), encoding="utf-8")
    print("\nLƯU Ý: đặc trưng tính theo intent ĐANG DÙNG. Intent đã đổi từ lúc thu thì bộ này không giống bộ đã huấn luyện.")
    print(f"\nĐã ghi {path} ({path.stat().st_size / 1024:.0f} KB).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

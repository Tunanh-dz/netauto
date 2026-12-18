"""Ý kiến của AI cho sự cố đang diễn ra, và phanh an toàn cho bộ tự sửa (Ngày 52).

Ngày 47–51 chỉ CHẤM ĐIỂM Random Forest trên dữ liệu đã thu. Từ Ngày 52 mô hình nhìn vào mạng thật:

1. HUẤN LUYỆN một lần trên TOÀN BỘ mẫu đã thu (đã đánh giá xong ở Ngày 47–51, giờ dùng hết dữ liệu
   để mô hình biết nhiều nhất), lưu thành file cạnh CSDL:  data/rca_rf.pkl
       python3 -m netauto.rca_live --train
   File lưu kèm danh sách đặc trưng. Intent đổi (thêm thiết bị, thêm luồng ping) thì danh sách khác
   đi, mô hình bị từ chối cho tới khi huấn luyện lại: thà không có ý kiến còn hơn ý kiến sai cột.

2. Ý KIẾN cho một sự cố gốc: đọc tối đa K_MAX vòng giám sát tính từ snapshot sự cố mở, viết mỗi vòng
   thành 69 số (đúng hàm của netauto.dataset), gộp max + trung bình, hỏi Random Forest. Rồi so tên lỗi
   AI đoán với chính sự cố này:
       dong_thuan     AI đoán đúng lỗi gây ra sự cố này
       thay_them      AI đồng ý, và thấy thêm một lỗi khác (lỗi kép): sửa xong vẫn còn việc
       bat_dong       AI cho rằng sự cố này do lỗi khác gây ra
       ngoai_pham_vi  loại sự cố này chưa từng có trong dữ liệu huấn luyện: AI không có quyền phản đối

3. PHANH AN TOÀN (mức 2): bộ tự sửa sắp sửa một sự cố mà AI "bat_dong" với độ tin cậy ≥ MIN_CONFIDENCE
   thì hoãn sửa sự cố đó và chờ người xem. AI chỉ có quyền CHẶN, không có quyền ra lệnh sửa; AI hỏng
   hay chưa có mô hình thì bộ tự sửa chạy đúng như trước (các chốt an toàn cũ không dựa vào AI).

Lưu ý: file mô hình dùng pickle, chỉ nạp file do chính máy này tạo ra (pickle chạy được mã khi nạp).

Chạy:  python3 -m netauto.rca_live --train [--data ds.json]   huấn luyện và lưu mô hình
       python3 -m netauto.rca_live                           ý kiến cho các sự cố gốc đang mở
       python3 -m netauto.rca_live --incident 5414           ý kiến cho một sự cố (cả sự cố đã đóng)
"""
import argparse
import json
import os
import pickle
import sqlite3
import time
from collections import Counter

from netauto import dataset, db, incidents, injections, rca_ml, runs
from netauto.intent import load_intent

MODEL_NAME = "rca_rf.pkl"
FORMAT = 1
MIN_CONFIDENCE = 0.6            # dưới mức này coi như AI chưa chắc: hiện ý kiến nhưng không phanh
STEPS = rca_ml.K_MAX            # Random Forest được huấn luyện trên tiền tố 1..K_MAX vòng

AGREE, MORE, DISAGREE, OUTSIDE = "dong_thuan", "thay_them", "bat_dong", "ngoai_pham_vi"
VERDICT_TEXT = {
    AGREE: "đồng thuận",
    MORE: "đồng thuận, và thấy thêm lỗi khác",
    DISAGREE: "bất đồng",
    OUTSIDE: "ngoài phạm vi AI đã học",
}
VETO_PREFIX = "AI phanh:"
ANY = "*"


class ModelError(Exception):
    """Không dùng được mô hình: chưa có, hỏng, khác định dạng, hoặc intent đã đổi."""


# ---------------------------------------------------------------- tên lỗi ↔ sự cố (hàm thuần)
def fault_patterns(name: str) -> set:
    """Sự cố gốc mà một lỗi đơn gây ra: (kiểm tra, thiết bị, kiểu). Lỗi hiệu năng mở sự cố perf.flow
    trên luồng ping của host nguồn, có thể nhiều host và kiểu down/degraded: chỉ so tên kiểm tra."""
    f = injections.FAULTS[name]
    if f.perf:
        return {("perf.flow", ANY, ANY)}
    return {(f.expect_check, f.node, rca_ml.FAULT_KIND[name])}


def label_patterns(label: str) -> set:
    """normal → rỗng; lỗi kép "A+B" → hợp của hai lỗi; tên lạ → KeyError."""
    if label == rca_ml.NORMAL:
        return set()
    out = set()
    for part in label.split("+"):
        out |= fault_patterns(part)
    return out


def known_patterns(labels) -> set:
    """Mọi sự cố mà dữ liệu huấn luyện có chứa: phạm vi AI được phép phản đối."""
    out = set()
    for label in labels:
        try:
            out |= label_patterns(label)
        except KeyError:
            pass
    return out


def matches(key: tuple, patterns) -> bool:
    return any(all(p == ANY or p == k for p, k in zip(pat, key)) for pat in patterns)


def verdict(key: tuple, label: str, known) -> str:
    if not matches(key, known):
        return OUTSIDE
    if not matches(key, label_patterns(label)):
        return DISAGREE
    return MORE if extra_parts(key, label) else AGREE


def extra_parts(key: tuple, label: str) -> list[str]:
    """Các lỗi trong nhãn của AI KHÔNG giải thích sự cố này (với lỗi kép: lỗi còn lại)."""
    if label == rca_ml.NORMAL:
        return []
    return [p for p in label.split("+") if not matches(key, fault_patterns(p))]


def veto_reason(op) -> str | None:
    """Lý do hoãn sửa, hoặc None (được sửa). Chỉ phanh khi AI CHẮC CHẮN là bất đồng."""
    if not op or op.get("verdict") != DISAGREE or not op.get("sure"):
        return None
    return (f"{VETO_PREFIX} AI cho rằng đây là {op['label']} (tin cậy {op['confidence']:.0%}), "
            "không phải lỗi bộ tự sửa định sửa; chờ người xem")


# ---------------------------------------------------------------- mô hình: huấn luyện, lưu, nạp
def model_path(db_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), MODEL_NAME)


def train(ds: dict, seed: int = rca_ml.SEED) -> dict:
    t0 = time.perf_counter()
    model = rca_ml.train_rf(ds["samples"], seed)
    per = Counter(s["label"] for s in ds["samples"])
    return {"format": FORMAT, "model": model, "feature_names": list(ds["feature_names"]),
            "labels": sorted(per), "per_label": dict(per), "samples": len(ds["samples"]),
            "seed": seed, "dataset_version": ds.get("version"), "trained_at": runs.now(),
            "train_s": round(time.perf_counter() - t0, 1)}


def save(bundle: dict, path: str) -> None:
    """Ghi ra file tạm rồi đổi tên: bộ tự sửa đang chạy không bao giờ đọc phải file ghi dở."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        pickle.dump(bundle, fh)
    os.replace(tmp, path)


_CACHE: dict = {}


def load(path: str) -> dict:
    """Nạp mô hình (nhớ đệm theo thời điểm sửa file: huấn luyện lại thì tự nạp bản mới)."""
    try:
        stamp = os.stat(path).st_mtime_ns
    except FileNotFoundError:
        raise ModelError(f"chưa có mô hình AI ({path}); huấn luyện: "
                         "python3 -m netauto.rca_live --train") from None
    if _CACHE.get("key") == (path, stamp):
        return _CACHE["bundle"]
    try:
        with open(path, "rb") as fh:
            bundle = pickle.load(fh)
    except Exception as exc:                    # noqa: BLE001 - file hỏng không được làm sập ai cả
        raise ModelError(f"không đọc được mô hình {path}: {type(exc).__name__}") from None
    if not isinstance(bundle, dict) or bundle.get("format") != FORMAT:
        raise ModelError(f"mô hình {path} khác định dạng; huấn luyện lại bằng --train")
    _CACHE.update(key=(path, stamp), bundle=bundle)
    return bundle


# ---------------------------------------------------------------- ý kiến
def steps_from(conn, intent: dict, first_snapshot: int, n: int = STEPS) -> list[tuple]:
    """(id snapshot, vector) của tối đa n vòng, bắt đầu từ snapshot sự cố mở."""
    rows = conn.execute("SELECT id, data FROM snapshots WHERE id >= ? ORDER BY id LIMIT ?",
                        (first_snapshot, n)).fetchall()
    return [(sid, dataset.step_vector(json.loads(data), dataset._probes_of(conn, sid), intent))
            for sid, data in rows]


def predict(bundle: dict, xs: list) -> dict:
    names = bundle["feature_names"]
    agg = rca_ml.aggregate({"steps": [{"x": x} for x in xs]})
    model = bundle["model"]
    proba = model.predict_proba([agg])[0]
    ranked = sorted(zip(model.classes_, proba), key=lambda p: -p[1])
    return {"label": str(ranked[0][0]), "confidence": float(ranked[0][1]),
            "top": [[str(l), round(float(p), 3)] for l, p in ranked[:3]],
            "rule_label": rca_ml.rule_predict(agg[:len(names)], names)}


def opinion(conn, intent: dict, incident: dict, bundle: dict) -> dict | None:
    """Ý kiến của AI về MỘT sự cố. None khi chưa có vòng giám sát nào từ lúc sự cố mở."""
    if bundle["feature_names"] != dataset.feature_names(intent):
        raise ModelError("intent đã đổi so với lúc huấn luyện (danh sách đặc trưng khác); "
                         "cần huấn luyện lại: python3 -m netauto.rca_live --train")
    steps = steps_from(conn, intent, incident["opened_snapshot"])
    if not steps:
        return None
    p = predict(bundle, [x for _, x in steps])
    key = (incident["check_code"], incident["node"], incident["kind"])
    v = verdict(key, p["label"], known_patterns(bundle["labels"]))
    return p | {"incident_id": incident["id"], "verdict": v, "verdict_text": VERDICT_TEXT[v],
                "sure": p["confidence"] >= MIN_CONFIDENCE, "extra": extra_parts(key, p["label"]),
                "steps": len(steps), "snapshots": [steps[0][0], steps[-1][0]]}


def opinions_for(conn, rows, db_path: str, intent: dict | None = None):
    """Cho bộ tự sửa: ({id sự cố: ý kiến}, ghi chú hoặc None). KHÔNG bao giờ ném lỗi."""
    try:
        bundle = load(model_path(db_path))
        intent = intent or load_intent()
        out = {}
        for r in rows:
            op = opinion(conn, intent, r, bundle)
            if op:
                out[r["id"]] = op
        return out, None
    except ModelError as exc:
        return {}, str(exc)
    except Exception as exc:                    # noqa: BLE001
        return {}, f"AI lỗi: {type(exc).__name__}: {exc}"


def status_line(db_path: str) -> str:
    """Một dòng cho log của bộ tự sửa lúc khởi động."""
    try:
        b = load(model_path(db_path))
    except ModelError as exc:
        return f"Phanh AI: tắt ({exc}). Bộ tự sửa chạy như cũ."
    return (f"Phanh AI: bật (Random Forest, {b['samples']} mẫu, {len(b['labels'])} nhãn, "
            f"huấn luyện {b['trained_at'][:16]}; phanh khi bất đồng và tin cậy ≥ {MIN_CONFIDENCE:.0%}).")


# ---------------------------------------------------------------- dòng lệnh
def _print_opinion(row: dict, op) -> None:
    head = f"#{row['id']:<6}{row['node']:<9}{row['check_code'] + ':' + row['kind']:<30}"
    if op is None:
        print(head + "(chưa có vòng giám sát nào)")
        return
    sure = "" if op["sure"] else ", chưa chắc"
    print(head + f"AI: {op['label']} ({op['confidence']:.0%}{sure})")
    print(f"{'':<15}→ {op['verdict_text']}" + (f": còn {', '.join(op['extra'])}" if op["extra"] and
                                                 op["verdict"] == MORE else "")
          + f"   | luật: {op['rule_label']}   | {op['steps']} vòng từ snapshot #{op['snapshots'][0]}")
    from netauto.remediation import REMEDIABLE
    why = veto_reason(op) if (row["check_code"], row["kind"]) in REMEDIABLE else None
    if why:                                     # chỉ sự cố bộ tự sửa có thể đụng tới mới bị "phanh"
        print(f"{'':<15}⚠ {why}")


def _rows(conn, sql: str, args=()) -> list[dict]:
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.row_factory = None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="netauto.rca_live",
                                 description="Ý kiến của AI (Random Forest) cho sự cố đang diễn ra.")
    ap.add_argument("--db", default=db.DB_PATH)
    ap.add_argument("--model", help="file mô hình (mặc định: cạnh CSDL)")
    ap.add_argument("--train", action="store_true", help="huấn luyện trên toàn bộ mẫu và lưu mô hình")
    ap.add_argument("--data", help="với --train: file JSON của netauto.dataset --out")
    ap.add_argument("--incident", type=int, help="ý kiến cho một sự cố cụ thể (kể cả đã đóng)")
    args = ap.parse_args(argv)
    path = args.model or model_path(args.db)
    if args.train:
        if args.data:
            with open(args.data, encoding="utf-8") as fh:
                ds = json.load(fh)
        else:
            conn = db.connect(args.db)
            try:
                ds = dataset.build(conn, load_intent())
            finally:
                conn.close()
        if not ds["samples"]:
            print("Chưa có mẫu nào để huấn luyện.")
            return 1
        b = train(ds)
        save(b, path)
        print(f"Đã huấn luyện Random Forest trên {b['samples']} mẫu, {len(b['labels'])} nhãn "
              f"({b['train_s']} giây) → {path} ({os.path.getsize(path) / 1e6:.1f} MB)")
        return 0
    try:
        bundle = load(path)
    except ModelError as exc:
        print(f"Không có ý kiến AI: {exc}")
        return 1
    conn = incidents.connect(args.db)
    try:
        if args.incident is not None:
            rows = _rows(conn, "SELECT * FROM incidents WHERE id = ?", (args.incident,))
            if not rows:
                print(f"Không có sự cố #{args.incident}.")
                return 1
        else:
            rows = _rows(conn, "SELECT * FROM incidents WHERE closed_at IS NULL "
                               "AND (root_id IS NULL OR root_id = id) ORDER BY id")
            if not rows:
                print("Không có sự cố gốc nào đang mở.")
                return 0
        intent = load_intent()
        print(f"Mô hình: {bundle['samples']} mẫu, {len(bundle['labels'])} nhãn, "
              f"huấn luyện {bundle['trained_at'][:16]}")
        for r in rows:
            try:
                op = opinion(conn, intent, r, bundle)
            except ModelError as exc:
                print(f"Không có ý kiến AI: {exc}")
                return 1
            _print_opinion(r, op)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

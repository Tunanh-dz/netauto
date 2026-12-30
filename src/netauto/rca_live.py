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

Ngày 53: ý kiến hiện trên tab Sự cố (web), nhớ đệm ý kiến đã chốt (đủ K_MAX vòng hoặc sự cố đã
đóng: dữ liệu không đổi nữa), và ĐO giá trị của phanh trên đề thi (--evaluate):
  với mỗi mẫu kiểm tra, lấy các kiểm tra lỗi ở tầng thấp nhất sau k vòng (gần đúng các sự cố gốc mà
  bộ tự sửa thấy), giữ những cái thuộc danh sách tự sửa, rồi so quyết định phanh với đáp án:
    sửa đúng      sự cố do chính lỗi thật gây ra, AI để yên
    phanh nhầm    sự cố do chính lỗi thật gây ra, AI lại chặn       (cái giá của phanh)
    phanh đúng    sự cố chỉ là hệ quả, AI chặn                       (cái lợi của phanh)
    lọt           sự cố chỉ là hệ quả, AI để yên
  và "sửa thiếu": sửa hết các sự cố gốc mà lỗi thật vẫn còn một phần (lỗi kép có lỗi hiệu năng...);
  AI có cảnh báo trước không.
  Mô hình đo ở đây chỉ học tập huấn luyện (giống Ngày 47), KHÔNG phải mô hình trong data/rca_rf.pkl.

Chạy:  python3 -m netauto.rca_live --train [--data ds.json]   huấn luyện và lưu mô hình
       python3 -m netauto.rca_live                           ý kiến cho các sự cố gốc đang mở
       python3 -m netauto.rca_live --incident 5414           ý kiến cho một sự cố (cả sự cố đã đóng)
       python3 -m netauto.rca_live --evaluate [--k 3]        đo giá trị của phanh trên đề thi
"""
import argparse
import hashlib
import json
import os
import pickle
import sqlite3
import time
from collections import Counter

from netauto import dataset, db, incidents, injections, rca_ml, rootcause, runs
from netauto.intent import load_intent
from netauto.remediation import REMEDIABLE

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


def label_text(label: str) -> str:
    """Tên lỗi dễ đọc cho người vận hành (mô tả của bộ tiêm lỗi)."""
    if label == rca_ml.NORMAL:
        return "mạng bình thường"
    try:
        return " + ".join(injections.FAULTS[p].desc for p in label.split("+"))
    except KeyError:
        return label


def pct(p: float) -> str:
    """0.995 → "99,5%": một chữ số thập phân như trên web, không làm tròn thành 100%."""
    return f"{100 * p:.1f}%".replace(".", ",")


def veto_reason(op) -> str | None:
    """Lý do hoãn sửa, hoặc None (được sửa). Chỉ phanh khi AI CHẮC CHẮN là bất đồng."""
    if not op or op.get("verdict") != DISAGREE or not op.get("sure"):
        return None
    return (f"{VETO_PREFIX} AI cho rằng đây là {op['label']} (tin cậy {pct(op['confidence'])}), "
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
            raw = fh.read()
        bundle = pickle.loads(raw)
    except Exception as exc:                    # noqa: BLE001 - file hỏng không được làm sập ai cả
        raise ModelError(f"không đọc được mô hình {path}: {type(exc).__name__}") from None
    if not isinstance(bundle, dict) or bundle.get("format") != FORMAT:
        raise ModelError(f"mô hình {path} khác định dạng; huấn luyện lại bằng --train")
    _CACHE.update(key=(path, stamp), bundle=bundle, id=hashlib.sha256(raw).hexdigest()[:12])
    return bundle


def model_info(db_path: str) -> dict:
    """Mã và thời điểm huấn luyện của mô hình đang dùng (ném ModelError nếu không dùng được)."""
    b = load(model_path(db_path))
    return {"id": _CACHE["id"], "trained_at": b["trained_at"], "samples": b["samples"], "labels": len(b["labels"])}


def status(db_path: str, intent: dict | None = None) -> dict:
    """AI có chạy được với mạng HIỆN TẠI không; hỏi được cả khi không có sự cố nào.
    state: ok | missing (chưa có hoặc hỏng file) | mismatch (mạng đã khác lúc huấn luyện)."""
    try:
        bundle, model = load(model_path(db_path)), model_info(db_path)
    except ModelError as exc:
        return {"on": False, "state": "missing", "note": str(exc), "model": None}
    try:
        same = bundle["feature_names"] == dataset.feature_names(intent or load_intent())
    except Exception as exc:                    # noqa: BLE001 - intent đang hỏng thì cũng không có ý kiến AI
        return {"on": False, "state": "mismatch", "note": f"không đọc được intent: {exc}", "model": model}
    if not same:
        return {"on": False, "state": "mismatch", "model": model,
                "note": "mạng hiện tại khác mạng lúc huấn luyện (thêm hoặc bớt thiết bị, luồng đo) nên Random Forest tạm ngừng; "
                        "luật và tự sửa vẫn chạy, trợ lý LLM không liên quan"}
    return {"on": True, "state": "ok", "note": None, "model": model}


# ---------------------------------------------------------------- ý kiến
def steps_from(conn, intent: dict, first_snapshot: int, n: int = STEPS, before=None) -> list[tuple]:
    """(id snapshot, vector) của tối đa n vòng, bắt đầu từ snapshot sự cố mở. before: snapshot sự cố
    đóng (không tính nó và các vòng sau: mạng đã lành, đọc vào sẽ pha loãng ý kiến).
    Chỉ lấy vòng đã thu ĐỦ (dataset.round_complete); vòng thiếu thì bỏ qua, chờ vòng sau."""
    rows = conn.execute("SELECT id, data FROM snapshots WHERE id >= ? AND id < ? ORDER BY id LIMIT ?",
                        (first_snapshot, before if before is not None else 2 ** 62, n * 4))
    out = []
    for sid, data in rows.fetchall():
        snap, probes = db.decode_data(data), dataset._probes_of(conn, sid)
        if dataset.round_complete(snap, probes, intent):
            out.append((sid, dataset.step_vector(snap, probes, intent)))
            if len(out) == n:
                break
    return out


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
                         "Random Forest không tham gia cho tới khi mạng trở lại như cũ hoặc có mô hình huấn luyện lại")
    steps = steps_from(conn, intent, incident["opened_snapshot"], before=incident.get("closed_snapshot"))
    if not steps:
        return None
    p = predict(bundle, [x for _, x in steps])
    key = (incident["check_code"], incident["node"], incident["kind"])
    v = verdict(key, p["label"], known_patterns(bundle["labels"]))
    return p | {"incident_id": incident["id"], "verdict": v, "verdict_text": VERDICT_TEXT[v],
                "sure": p["confidence"] >= MIN_CONFIDENCE, "extra": extra_parts(key, p["label"]),
                "steps": len(steps), "snapshots": [steps[0][0], steps[-1][0]],
                "final": len(steps) >= STEPS or incident.get("closed_snapshot") is not None}


_OPINIONS: dict = {}            # (mô hình, sự cố, snapshot mở) → ý kiến đã chốt
_OPINIONS_MAX = 5000


def opinion_cached(conn, intent: dict, incident: dict, bundle: dict) -> dict | None:
    """Như opinion(), nhưng ý kiến đã chốt (đủ vòng hoặc sự cố đã đóng) thì không tính lại:
    tab Sự cố làm mới mỗi vài giây với hàng chục sự cố đã đóng."""
    key = (_CACHE.get("key"), incident["id"], incident["opened_snapshot"])
    if key in _OPINIONS:
        return _OPINIONS[key]
    op = opinion(conn, intent, incident, bundle)
    if op and op["final"]:
        if len(_OPINIONS) >= _OPINIONS_MAX:
            _OPINIONS.clear()
        _OPINIONS[key] = op
    return op


def brief(op, incident: dict) -> dict | None:
    """Phần ý kiến gửi lên web. held: lý do bộ tự sửa đang hoãn sự cố này (chỉ sự cố gốc còn mở,
    thuộc danh sách tự sửa)."""
    if not op:
        return None
    could_fix = (incident.get("closed_at") is None and incident.get("root_id") in (None, incident["id"])
                 and (incident["check_code"], incident["kind"]) in REMEDIABLE)
    return {"label": op["label"], "label_text": label_text(op["label"]),
            "confidence": round(op["confidence"], 3), "sure": op["sure"], "verdict": op["verdict"],
            "verdict_text": op["verdict_text"], "extra": op["extra"],
            "extra_text": [label_text(x) for x in op["extra"]], "rule_label": op["rule_label"],
            "steps": op["steps"], "held": veto_reason(op) if could_fix else None}


def opinions_for(conn, rows, db_path: str, intent: dict | None = None):
    """Cho bộ tự sửa: ({id sự cố: ý kiến}, ghi chú hoặc None). KHÔNG bao giờ ném lỗi."""
    try:
        bundle = load(model_path(db_path))
        intent = intent or load_intent()
        out = {}
        for r in rows:
            op = opinion_cached(conn, intent, r, bundle)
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
    st = status(db_path)
    if not st["on"]:
        return f"Phanh AI: tắt ({st['note']}). Bộ tự sửa chạy như cũ."
    return (f"Phanh AI: bật (Random Forest, {b['samples']} mẫu, {len(b['labels'])} nhãn, "
            f"huấn luyện {b['trained_at'][:16]}; phanh khi bất đồng và tin cậy ≥ {MIN_CONFIDENCE:.0%}).")


# ---------------------------------------------------------------- đo giá trị của phanh (Ngày 53)
OUTCOMES = ("sua_dung", "phanh_nham", "phanh_dung", "lot")
OUTCOME_TEXT = {
    "sua_dung": "sự cố do chính lỗi thật gây ra, AI để yên (sửa đúng)",
    "phanh_nham": "sự cố do chính lỗi thật gây ra, AI lại chặn (phanh nhầm)",
    "phanh_dung": "sự cố chỉ là hệ quả, AI chặn (phanh đúng)",
    "lot": "sự cố chỉ là hệ quả, AI để yên (lọt)",
}


def fixable_roots(vector_max: list, names: list) -> list[tuple]:
    """Gần đúng các sự cố gốc bộ tự sửa sẽ thấy: kiểm tra đang lỗi ở tầng thấp nhất, thuộc danh sách
    tự sửa. (Thật ra rootcause còn xét VLAN chung; ở đây bỏ qua.)"""
    active = []
    for name, v in zip(names, vector_max):
        if v >= 0.5 and "@" in name and ":" in name:
            check, rest = name.split("@", 1)
            node, kind = rest.split(":", 1)
            active.append((check, node, kind))
    if not active:
        return []
    low = min(rootcause.layer_of(c) for c, _, _ in active)
    return [a for a in active if rootcause.layer_of(a[0]) == low and (a[0], a[2]) in REMEDIABLE]


def brake_eval(ds: dict, seed: int = rca_ml.SEED, k: int = 3) -> dict:
    """Chia như Ngày 47, huấn luyện trên tập huấn luyện, rồi xét từng mẫu kiểm tra sau k vòng."""
    names = ds["feature_names"]
    tr, _val, test = rca_ml.split(ds["samples"], seed)
    if not tr or not test:
        raise ValueError("chưa đủ mẫu để chia (mỗi nhãn cần ít nhất 3 mẫu)")
    bundle = train({"feature_names": names, "samples": tr}, seed)
    known = known_patterns(bundle["labels"])
    counts = Counter({o: 0 for o in OUTCOMES})
    by_label: dict = {}
    cases, missing = [], {"total": 0, "warned": 0, "cases": []}
    for s in test:
        xs = [st["x"] for st in s["steps"][:k]]
        p = predict(bundle, xs)
        agg = rca_ml.aggregate({"steps": [{"x": x} for x in xs]})[:len(names)]
        roots = fixable_roots(agg, names)
        truth = label_patterns(s["label"])
        for key in roots:
            v = verdict(key, p["label"], known)
            held = veto_reason({"label": p["label"], "confidence": p["confidence"], "verdict": v,
                                "sure": p["confidence"] >= MIN_CONFIDENCE}) is not None
            out = {(True, False): "sua_dung", (True, True): "phanh_nham",
                   (False, True): "phanh_dung", (False, False): "lot"}[(matches(key, truth), held)]
            counts[out] += 1
            by_label.setdefault(s["label"], Counter())[out] += 1
            if out != "sua_dung":
                cases.append({"injection_id": s["injection_id"], "label": s["label"],
                              "incident": "{}@{}:{}".format(*key), "ai": p["label"],
                              "confidence": round(p["confidence"], 3), "outcome": out})
        if roots and s["label"] != rca_ml.NORMAL:
            left = [part for part in s["label"].split("+")
                    if not any(matches(r, fault_patterns(part)) for r in roots)]
            if left:
                missing["total"] += 1
                warned = set(left) <= set(p["label"].split("+"))
                missing["warned"] += warned
                missing["cases"].append({"injection_id": s["injection_id"], "label": s["label"],
                                         "left": left, "ai": p["label"], "warned": warned})
    return {"seed": seed, "k": k, "test": len(test), "counts": dict(counts),
            "by_label": {l: dict(c) for l, c in sorted(by_label.items())},
            "cases": cases, "missing_fix": missing}


def print_brake(res: dict) -> None:
    c = res["counts"]
    total = sum(c.values())
    print(f"Phanh an toàn trên đề thi (hạt giống {res['seed']}, {res['test']} mẫu, xét sau "
          f"{res['k']} vòng; mô hình chỉ học tập huấn luyện)")
    print(f"Sự cố gốc bộ tự sửa sẽ xử lý: {total}")
    for o in OUTCOMES:
        print(f"  {c.get(o, 0):>4}  {OUTCOME_TEXT[o]}")
    m = res["missing_fix"]
    print(f"Sửa thiếu (sửa hết sự cố gốc mà lỗi thật vẫn còn một phần): {m['total']} mẫu, "
          f"AI cảnh báo trước {m['warned']}/{m['total']}")
    if res["by_label"]:
        print("\nTheo nhãn thật (sửa đúng / phanh nhầm / phanh đúng / lọt):")
        for label, cnt in res["by_label"].items():
            print(f"  {label:<40}" + " / ".join(str(cnt.get(o, 0)) for o in OUTCOMES))
    if res["cases"]:
        print("\nCác ca không phải 'sửa đúng':")
        for x in res["cases"]:
            who = f"#{x['injection_id']}" if x["injection_id"] else "(normal)"
            print(f"  {who:<8}{x['label']:<38}{x['incident']:<34}AI: {x['ai']} "
                  f"({pct(x['confidence'])}) → {x['outcome']}")
    if m["cases"]:
        print("\nCác ca sửa thiếu:")
        for x in m["cases"]:
            print(f"  #{x['injection_id']:<7}{x['label']:<38}còn: {', '.join(x['left']):<22}"
                  f"AI: {x['ai']} → {'có cảnh báo' if x['warned'] else 'KHÔNG cảnh báo'}")


# ---------------------------------------------------------------- dòng lệnh
def _print_opinion(row: dict, op) -> None:
    head = f"#{row['id']:<6}{row['node']:<9}{row['check_code'] + ':' + row['kind']:<30}"
    if op is None:
        print(head + "(chưa có vòng giám sát nào)")
        return
    sure = "" if op["sure"] else ", chưa chắc"
    print(head + f"AI: {op['label']} ({pct(op['confidence'])}{sure})")
    print(f"{'':<15}→ {op['verdict_text']}" + (f": còn {', '.join(op['extra'])}" if op["extra"] and
                                                 op["verdict"] == MORE else "")
          + f"   | luật: {op['rule_label']}   | {op['steps']} vòng từ snapshot #{op['snapshots'][0]}")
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
    ap.add_argument("--evaluate", action="store_true", help="đo giá trị của phanh trên đề thi")
    ap.add_argument("--k", type=int, default=3, help="với --evaluate: số vòng đầu AI được thấy")
    ap.add_argument("--seed", type=int, default=rca_ml.SEED)
    ap.add_argument("--report", help="với --evaluate: ghi kết quả ra file JSON")
    args = ap.parse_args(argv)
    path = args.model or model_path(args.db)
    if args.train or args.evaluate:
        try:
            ds = dataset.for_model(args.db, args.data)
        except dataset.FrozenError as exc:
            print(f"Không làm: {exc}")
            return 1
    if args.evaluate:
        try:
            res = brake_eval(ds, args.seed, args.k)
        except ValueError as exc:
            print(f"Chưa đo được: {exc}")
            return 1
        print_brake(res)
        if args.report:
            with open(args.report, "w", encoding="utf-8") as fh:
                json.dump(res, fh, ensure_ascii=False, indent=1)
            print(f"\nĐã ghi {args.report}")
        return 0
    if args.train:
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

"""Chẩn đoán nguyên nhân gốc bằng học máy: Random Forest so với luật bốn tầng (Ngày 47).

Đầu vào: bộ mẫu của netauto.dataset (mỗi mẫu = một chuỗi vector 69 số + nhãn lỗi).

1. CHIA dữ liệu 70/15/15 (huấn luyện / kiểm định / kiểm tra), phân tầng theo nhãn, hạt giống
   cố định. Mỗi mẫu là một lần gây lỗi nên chia theo mẫu = chia theo lần gây lỗi: các vòng của
   cùng một lần không bao giờ nằm ở hai phía (tránh rò rỉ dữ liệu).
2. GỘP chuỗi thành một vector cho Random Forest: max và trung bình của từng đặc trưng trên k vòng
   đầu (Random Forest không đọc chuỗi; LSTM ở ngày sau sẽ đọc từng vòng).
3. HUẤN LUYỆN Random Forest trên mọi tiền tố k = 1..K_MAX của mẫu huấn luyện, để nó biết cả
   lúc lỗi mới chớm (cần cho phép đo chẩn đoán sớm).
4. ĐÁNH GIÁ trên tập kiểm tra, cùng các chỉ số cho cả hai cách:
   - độ chính xác, macro-F1 (trung bình F1 của từng nhãn, mỗi nhãn nặng như nhau),
   - ma trận nhầm lẫn,
   - chẩn đoán sớm: độ chính xác khi chỉ thấy k vòng đầu,
   - thời gian suy luận mỗi mẫu.

Luật bốn tầng (đường cơ sở) chạy trên CÙNG vector: lấy các kiểm tra đang lỗi, giữ những cái ở
tầng thấp nhất (rootcause.LAYER), tra bảng (kiểm tra, thiết bị, kiểu lỗi) → tên lỗi. Nhiều gốc
cùng tầng trỏ tới các lỗi khác nhau → "mơ hồ" (đúng như hệ thống: hai sự cố gốc cùng lúc).
Không có kiểm tra nào lỗi: không mất gói → normal, có mất gói → "không rõ".

Chạy:  python3 -m netauto.rca_ml                    (lấy mẫu thẳng từ CSDL)
       python3 -m netauto.rca_ml --data ds.json      (từ file của netauto.dataset --out)
       python3 -m netauto.rca_ml --report kq.json    (ghi kết quả để đưa vào báo cáo)
"""
import argparse
import json
import random
import time
from collections import Counter

from netauto import db, health, injections, rootcause

SEED = 42
SPLIT = (0.70, 0.15, 0.15)
K_MAX = 5
N_TREES = 200
AMBIGUOUS = "mơ hồ"
UNKNOWN = "không rõ"
NORMAL = "normal"

# Kiểu lỗi mà mỗi lỗi gây ra ở kiểm tra mong đợi: luật dùng (kiểm tra, thiết bị, kiểu) để gọi tên lỗi.
FAULT_KIND = {
    "r1-subif-down": "down", "r2-subif-down": "down", "r1-uplink-down": "down",
    "r1-subif-addr-del": "wrong", "r1-uplink-addr-del": "wrong",
    "sw1-access-vlan-del": "missing", "sw1-trunk-vlan-del": "missing",
    "h-sales-eth1-down": "down", "h-sales-gw-del": "wrong",
    # Ngày 48: lỗi hiệu năng chỉ làm luồng chậm hoặc mất gói một phần (perf.flow, kiểu degraded);
    # vector không có cột kiểm tra nào cho chúng, nên luật không bao giờ gọi được tên.
    "r1-uplink-delay": "degraded", "r1-uplink-loss": "degraded",
    "sw1-trunk-delay": "degraded", "h-sales-eth1-loss": "degraded",
}


# ---------------------------------------------------------------- chia và gộp (hàm thuần)
def split(samples: list, seed: int = SEED, ratios=SPLIT) -> tuple[list, list, list]:
    """Chia phân tầng theo nhãn: mỗi nhãn có mặt ở cả ba phần nếu đủ 3 mẫu trở lên."""
    by_label = {}
    for s in samples:
        by_label.setdefault(s["label"], []).append(s)
    rng = random.Random(seed)
    train, val, test = [], [], []
    for label in sorted(by_label):
        group = sorted(by_label[label], key=lambda s: (s["injection_id"] is None,
                                                       s["injection_id"] or 0,
                                                       s["steps"][0]["snapshot_id"]))
        rng.shuffle(group)
        n = len(group)
        n_test = max(1, round(n * ratios[2])) if n >= 3 else 0
        n_val = max(1, round(n * ratios[1])) if n >= 3 else 0
        test += group[:n_test]
        val += group[n_test:n_test + n_val]
        train += group[n_test + n_val:]
    return train, val, test


def aggregate(sample: dict, k: int | None = None, cols: list | None = None) -> list[float]:
    """Gộp k vòng đầu (None = tất cả) thành một vector: [max của từng đặc trưng] + [trung bình].
    cols: chỉ giữ các cột này (thử bỏ đặc trưng)."""
    steps = [st["x"] for st in (sample["steps"][:k] if k else sample["steps"])]
    if cols is not None:
        steps = [[x[i] for i in cols] for x in steps]
    cols = list(zip(*steps))
    return [max(c) for c in cols] + [sum(c) / len(c) for c in cols]


def aggregate_names(names: list[str]) -> list[str]:
    return [f"max:{n}" for n in names] + [f"mean:{n}" for n in names]


# ---------------------------------------------------------------- luật bốn tầng trên vector
def combo_table() -> dict:
    """{tên lỗi thứ nhất, tên lỗi thứ hai} → tên lỗi kép (Ngày 49)."""
    return {frozenset((name.split("+")[0], f.second.name)): name for name, f in injections.DOUBLES.items()}


def rule_table() -> dict:
    """(kiểm tra, thiết bị, kiểu) → tên lỗi, lấy từ danh sách lỗi của bộ tiêm lỗi."""
    return {(f.expect_check, f.node, FAULT_KIND[f.name]): f.name for f in injections.FAULTS.values()}


def rule_predict(vector_max: list[float], names: list[str], table: dict | None = None) -> str:
    table = table or rule_table()
    active = []
    lost = False                # có luồng mất gói hoặc chậm: luật biết có chuyện nhưng chưa gọi được tên
    for name, v in zip(names, vector_max):
        if name.startswith("loss@"):
            lost = lost or v > 0
        elif name.startswith("rtt@"):
            lost = lost or v > health.RTT_DEGRADED_MS
        elif v >= 0.5 and "@" in name and ":" in name:
            check, rest = name.split("@", 1)
            node, kind = rest.split(":", 1)
            active.append((check, node, kind))
    if not active:
        return UNKNOWN if lost else NORMAL
    low = min(rootcause.layer_of(c) for c, _, _ in active)
    labels = {table[a] for a in active if rootcause.layer_of(a[0]) == low and a in table}
    if len(labels) == 1:
        return labels.pop()
    if len(labels) > 1:                    # nhiều gốc cùng tầng: có thể là một lỗi kép đã biết
        return combo_table().get(frozenset(labels), AMBIGUOUS)
    return UNKNOWN


# ---------------------------------------------------------------- chỉ số
def scores(y_true: list, y_pred: list, labels: list) -> dict:
    """Độ chính xác, macro-F1 và F1 từng nhãn (nhãn = các nhãn thật; dự đoán lạ tính là sai)."""
    from sklearn.metrics import confusion_matrix, f1_score
    acc = sum(t == p for t, p in zip(y_true, y_pred)) / len(y_true) if y_true else 0.0
    per = f1_score(y_true, y_pred, labels=labels, average=None, zero_division=0)
    cols = labels + sorted({p for p in y_pred if p not in labels})
    cm = confusion_matrix(y_true, y_pred, labels=cols)[:len(labels)]
    return {"accuracy": acc, "macro_f1": float(sum(per) / len(per)) if len(per) else 0.0,
            "f1": {l: float(v) for l, v in zip(labels, per)},
            "confusion": {"rows": labels, "cols": cols, "matrix": cm.tolist()}}


# ---------------------------------------------------------------- huấn luyện và đánh giá
def train_rf(train: list, seed: int = SEED, k_max: int = K_MAX, cols: list | None = None):
    from sklearn.ensemble import RandomForestClassifier
    X, y = [], []
    for s in train:
        for k in range(1, min(k_max, len(s["steps"])) + 1):
            X.append(aggregate(s, k, cols))
            y.append(s["label"])
    model = RandomForestClassifier(n_estimators=N_TREES, random_state=seed, n_jobs=-1)
    model.fit(X, y)
    return model


def evaluate(ds: dict, seed: int = SEED, drop: tuple = ()) -> dict:
    """drop: tiền tố tên đặc trưng bỏ khỏi Random Forest (luật vẫn thấy đủ), vd. ("rtt@",)."""
    names = ds["feature_names"]
    cols = [i for i, n in enumerate(names) if not n.startswith(tuple(drop))] if drop else None
    kept = [names[i] for i in cols] if cols is not None else names
    train, val, test = split(ds["samples"], seed)
    if not train or not test:
        raise ValueError("chưa đủ mẫu để chia (mỗi nhãn cần ít nhất 3 mẫu)")
    labels = sorted({s["label"] for s in ds["samples"]})
    table = rule_table()
    model = train_rf(train, seed, cols=cols)

    def rf_on(samples, k=None):
        return list(model.predict([aggregate(s, k, cols) for s in samples])) if samples else []

    def rule_on(samples, k=None):
        return [rule_predict(aggregate(s, k)[:len(names)], names, table) for s in samples]

    y = [s["label"] for s in test]
    t0 = time.perf_counter()
    rf_pred = rf_on(test)
    rf_ms = (time.perf_counter() - t0) * 1000 / len(test)
    t0 = time.perf_counter()
    rule_pred = rule_on(test)
    rule_ms = (time.perf_counter() - t0) * 1000 / len(test)
    early = []
    for k in range(1, K_MAX + 1):
        early.append({"k": k,
                      "rf": scores(y, rf_on(test, k), labels)["accuracy"],
                      "rule": scores(y, rule_on(test, k), labels)["accuracy"]})
    imp = sorted(zip(aggregate_names(kept), model.feature_importances_), key=lambda p: -p[1])
    return {"seed": seed, "labels": labels, "dropped": list(drop),
            "sizes": {"train": len(train), "val": len(val), "test": len(test),
                      "per_label": dict(Counter(s["label"] for s in ds["samples"]))},
            "rf": scores(y, rf_pred, labels) | {"ms_per_sample": rf_ms,
                                                "val_accuracy": scores([s["label"] for s in val],
                                                                       rf_on(val), labels)["accuracy"]
                                                if val else None},
            "rule": scores(y, rule_pred, labels) | {"ms_per_sample": rule_ms},
            "early": early,
            "top_features": [(n, float(v)) for n, v in imp[:10]],
            "mistakes": [{"injection_id": s["injection_id"], "label": s["label"],
                          "rf": p, "rule": r} for s, p, r in zip(test, rf_pred, rule_pred)
                         if p != s["label"] or r != s["label"]]}


# ---------------------------------------------------------------- in kết quả
def print_report(res: dict) -> None:
    z = res["sizes"]
    print(f"Chia mẫu (hạt giống {res['seed']}): huấn luyện {z['train']}, kiểm định {z['val']}, "
          f"kiểm tra {z['test']}")
    if res.get("dropped"):
        print("Bỏ nhóm đặc trưng: " + ", ".join(res["dropped"]) + " (chỉ với Random Forest)")
    print(f"\n{'':<22}{'Luật bốn tầng':>15}{'Random Forest':>15}")
    print(f"{'Độ chính xác':<22}{res['rule']['accuracy']:>15.1%}{res['rf']['accuracy']:>15.1%}")
    print(f"{'macro-F1':<22}{res['rule']['macro_f1']:>15.3f}{res['rf']['macro_f1']:>15.3f}")
    print(f"{'Suy luận / mẫu':<22}{res['rule']['ms_per_sample']:>12.2f} ms"
          f"{res['rf']['ms_per_sample']:>12.2f} ms")
    print("\nF1 từng nhãn:")
    for l in res["labels"]:
        print(f"  {l:<22}{res['rule']['f1'][l]:>15.2f}{res['rf']['f1'][l]:>15.2f}")
    print("\nChẩn đoán sớm (độ chính xác khi chỉ thấy k vòng đầu, mỗi vòng ~7 giây):")
    for e in res["early"]:
        print(f"  k = {e['k']}{e['rule']:>27.1%}{e['rf']:>15.1%}")
    print("\nRandom Forest dựa nhiều nhất vào:")
    for n, v in res["top_features"]:
        print(f"  {v:6.3f}  {n}")
    if res["mistakes"]:
        print("\nMẫu kiểm tra bị đoán sai (ít nhất một cách):")
        for m in res["mistakes"]:
            who = f"#{m['injection_id']}" if m["injection_id"] else "(normal)"
            print(f"  {who:<9}{m['label']:<22} luật: {m['rule']:<22} RF: {m['rf']}")
    cm = res["rf"]["confusion"]
    print("\nMa trận nhầm lẫn của Random Forest (hàng = nhãn thật, cột = đoán; số = số mẫu):")
    print("    " + "".join(f"{i:>4}" for i in range(len(cm["cols"]))))
    for i, row in enumerate(cm["matrix"]):
        print(f"{i:>3} " + "".join(f"{v:>4}" for v in row) + f"   {i} = {cm['rows'][i]}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="netauto.rca_ml",
                                 description="So sánh luật bốn tầng với Random Forest trên bộ mẫu.")
    ap.add_argument("--data", help="file JSON của netauto.dataset --out (không có thì lấy từ CSDL)")
    ap.add_argument("--db", default=db.DB_PATH)
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--report", help="ghi kết quả ra file JSON")
    ap.add_argument("--drop", action="append", default=[], metavar="TIỀN_TỐ",
                    help="bỏ các đặc trưng có tên bắt đầu bằng tiền tố này khỏi Random Forest, vd. rtt@")
    args = ap.parse_args(argv)
    if args.data:
        with open(args.data, encoding="utf-8") as fh:
            ds = json.load(fh)
    else:
        from netauto import dataset
        from netauto.intent import load_intent
        conn = db.connect(args.db)
        try:
            ds = dataset.build(conn, load_intent())
        finally:
            conn.close()
    try:
        res = evaluate(ds, args.seed, tuple(args.drop))
    except ValueError as exc:
        print(f"Chưa đánh giá được: {exc}")
        return 1
    print_report(res)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=1)
        print(f"\nĐã ghi {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

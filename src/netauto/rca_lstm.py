"""LSTM đọc chuỗi các vòng giám sát, so với luật bốn tầng và Random Forest (Ngày 51).

Khác Random Forest ở chỗ LSTM đọc LẦN LƯỢT từng vòng (vector 69 số) và giữ một bộ nhớ qua các
vòng, nên thấy được THỨ TỰ: lỗi kép ở vòng 1–2 trông như lỗi đơn A, vòng sau mới thấy lỗi B.
LSTM một chiều chỉ nhìn quá khứ, nên đầu ra ở vòng k chính là chẩn đoán khi mới thấy k vòng.

1. Chia dữ liệu đúng như rca_ml.split (cùng hạt giống → cùng tập huấn luyện/kiểm định/kiểm tra).
2. Chuẩn hóa từng đặc trưng theo trung bình và độ lệch chuẩn của tập huấn luyện (RTT tính bằng
   mili giây, các cột khác 0..1: không chuẩn hóa thì RTT lấn át).
3. Huấn luyện: hàm mất mát tính ở MỌI vòng của mẫu (học đoán từ mọi tiền tố, giống RF học trên
   mọi tiền tố). Dừng sớm khi mất mát trên tập kiểm định không giảm thêm PATIENCE lượt.
4. Đánh giá trên tập kiểm tra bằng đúng các chỉ số của rca_ml, thêm cột LSTM.
5. --seeds N: lặp với N hạt giống (cách chia và khởi tạo khác nhau), báo trung bình ± độ lệch
   chuẩn, để chênh vài mẫu không bị đọc nhầm thành chênh thật.

Chạy (cần PyTorch trong môi trường riêng):
  /data/netauto/venv-ml/bin/python -m netauto.rca_lstm
  /data/netauto/venv-ml/bin/python -m netauto.rca_lstm --seeds 5 --report ~/kq-ngay51.json
"""
import argparse
import json
import math
import statistics
import time

from netauto import db, rca_ml

HIDDEN = 32
EPOCHS_MAX = 300
PATIENCE = 25
LR = 0.005
BATCH = 64
METHODS = (("rule", "Luật bốn tầng"), ("rf", "Random Forest"), ("lstm", "LSTM"))


# ---------------------------------------------------------------- dữ liệu (thuần Python, test được)
def fit_scaler(samples: list, n: int) -> tuple[list, list]:
    """Trung bình và độ lệch chuẩn của từng đặc trưng trên mọi vòng của các mẫu huấn luyện."""
    count, s, ss = 0, [0.0] * n, [0.0] * n
    for smp in samples:
        for st in smp["steps"]:
            count += 1
            for i, v in enumerate(st["x"]):
                s[i] += v
                ss[i] += v * v
    mean = [v / count for v in s] if count else [0.0] * n
    std = []
    for i in range(n):
        var = ss[i] / count - mean[i] ** 2 if count else 0.0
        sd = math.sqrt(max(var, 0.0))
        std.append(sd if sd > 1e-6 else 1.0)       # cột không đổi: giữ nguyên, khỏi chia 0
    return mean, std


def to_arrays(samples: list, labels: list, mean: list, std: list):
    """→ (X đệm số 0 tới độ dài lớn nhất, độ dài thật, chỉ số nhãn)."""
    index = {l: i for i, l in enumerate(labels)}
    width = max(len(s["steps"]) for s in samples)
    n = len(mean)
    X, L, y = [], [], []
    for s in samples:
        rows = [[(v - mean[i]) / std[i] for i, v in enumerate(st["x"])] for st in s["steps"]]
        X.append(rows + [[0.0] * n] * (width - len(rows)))
        L.append(len(rows))
        y.append(index[s["label"]])
    return X, L, y


# ---------------------------------------------------------------- LSTM bằng PyTorch
def _make_net(n_in: int, hidden: int, n_out: int):
    from torch import nn

    class Net(nn.Module):
        def __init__(self):
            super().__init__()
            self.lstm = nn.LSTM(n_in, hidden, batch_first=True)
            self.drop = nn.Dropout(0.2)
            self.head = nn.Linear(hidden, n_out)

        def forward(self, x):                        # x: [mẫu, vòng, đặc trưng]
            out, _ = self.lstm(x)                    # out: [mẫu, vòng, hidden], vòng t chỉ thấy vòng ≤ t
            return self.head(self.drop(out))         # [mẫu, vòng, số nhãn]

    return Net()                                     # trọng số khởi tạo theo hạt giống đặt ở fit()


class TorchLSTM:
    """fit(train, val, labels, seed) rồi predict(samples, k): đoán nhãn khi thấy k vòng đầu."""

    def __init__(self, hidden=HIDDEN, epochs=EPOCHS_MAX, patience=PATIENCE, lr=LR, batch=BATCH):
        self.hidden, self.epochs, self.patience, self.lr, self.batch = hidden, epochs, patience, lr, batch
        self.best_epoch = 0

    def _tensors(self, samples):
        import torch
        X, L, y = to_arrays(samples, self.labels, self.mean, self.std)
        return (torch.tensor(X, dtype=torch.float32), torch.tensor(L, dtype=torch.long),
                torch.tensor(y, dtype=torch.long))

    def _loss(self, X, L, y):
        import torch
        logits = self.model(X)
        T = X.shape[1]
        mask = torch.arange(T)[None, :] < L[:, None]
        target = y[:, None].expand(-1, T)
        return torch.nn.functional.cross_entropy(logits[mask], target[mask])

    def fit(self, train, val, labels, seed):
        import copy

        import torch
        torch.manual_seed(seed)
        self.labels = list(labels)
        self.mean, self.std = fit_scaler(train, len(train[0]["steps"][0]["x"]))
        Xtr, Ltr, ytr = self._tensors(train)
        Xva, Lva, yva = self._tensors(val) if val else (None, None, None)
        self.model = _make_net(Xtr.shape[2], self.hidden, len(self.labels))
        opt = torch.optim.Adam(self.model.parameters(), lr=self.lr)
        gen = torch.Generator().manual_seed(seed)
        best, best_state, bad = float("inf"), None, 0
        for epoch in range(1, self.epochs + 1):
            self.model.train()
            perm = torch.randperm(len(train), generator=gen)
            for i in range(0, len(train), self.batch):
                idx = perm[i:i + self.batch]
                loss = self._loss(Xtr[idx], Ltr[idx], ytr[idx])
                opt.zero_grad()
                loss.backward()
                opt.step()
            self.model.eval()
            with torch.no_grad():
                watch = self._loss(Xva, Lva, yva).item() if val else loss.item()
            if watch < best - 1e-4:
                best, bad, self.best_epoch = watch, 0, epoch
                best_state = copy.deepcopy(self.model.state_dict())
            else:
                bad += 1
                if bad >= self.patience:            # dừng sớm: kiểm định không tốt lên nữa
                    break
        if best_state is not None:
            self.model.load_state_dict(best_state)
        self.model.eval()
        return self

    def predict(self, samples, k=None):
        import torch
        if not samples:
            return []
        X, L, _ = self._tensors(samples)
        with torch.no_grad():
            logits = self.model(X)
        pos = (L if k is None else torch.clamp(L, max=k)) - 1
        best = logits[torch.arange(len(samples)), pos].argmax(-1)
        return [self.labels[i] for i in best.tolist()]


def make_backend():
    return TorchLSTM()


# ---------------------------------------------------------------- so sánh ba cách
def compare(ds: dict, seed: int = rca_ml.SEED, backend=None) -> dict:
    """Kết quả rca_ml (luật, RF) cộng cột LSTM trên CÙNG cách chia."""
    res = rca_ml.evaluate(ds, seed)
    train, val, test = rca_ml.split(ds["samples"], seed)
    labels = res["labels"]
    backend = backend or make_backend()
    t0 = time.perf_counter()
    model = backend.fit(train, val, labels, seed)
    train_s = time.perf_counter() - t0
    y = [s["label"] for s in test]
    t0 = time.perf_counter()
    pred = model.predict(test)
    ms = (time.perf_counter() - t0) * 1000 / len(test)
    res["lstm"] = rca_ml.scores(y, pred, labels) | {
        "ms_per_sample": ms, "train_s": train_s, "best_epoch": getattr(model, "best_epoch", None),
        "val_accuracy": (rca_ml.scores([s["label"] for s in val], model.predict(val), labels)["accuracy"]
                         if val else None)}
    for e in res["early"]:
        e["lstm"] = rca_ml.scores(y, model.predict(test, e["k"]), labels)["accuracy"]
    res["lstm_mistakes"] = [{"injection_id": s["injection_id"], "label": s["label"], "lstm": p}
                            for s, p in zip(test, pred) if p != s["label"]]
    return res


def summarize(runs: list[dict]) -> dict:
    """Trung bình và độ lệch chuẩn qua nhiều hạt giống."""
    def ms(vals):
        return {"mean": statistics.fmean(vals), "sd": statistics.stdev(vals) if len(vals) > 1 else 0.0}
    out = {"seeds": [r["seed"] for r in runs]}
    for key, _ in METHODS:
        out[key] = {"accuracy": ms([r[key]["accuracy"] for r in runs]),
                    "macro_f1": ms([r[key]["macro_f1"] for r in runs])}
    out["early"] = [{"k": e["k"], **{key: ms([r["early"][i][key] for r in runs]) for key, _ in METHODS}}
                    for i, e in enumerate(runs[0]["early"])]
    return out


# ---------------------------------------------------------------- in kết quả
def _pm(m: dict) -> str:
    return f"{m['mean']:.1%} ± {m['sd']:.1%}"


def print_one(res: dict) -> None:
    z = res["sizes"]
    print(f"Hạt giống {res['seed']}: huấn luyện {z['train']}, kiểm định {z['val']}, kiểm tra {z['test']}; "
          f"LSTM dừng ở lượt {res['lstm']['best_epoch']} ({res['lstm']['train_s']:.0f} giây huấn luyện)")
    print(f"{'':<16}" + "".join(f"{name:>16}" for _, name in METHODS))
    print(f"{'Độ chính xác':<16}" + "".join(f"{res[k]['accuracy']:>16.1%}" for k, _ in METHODS))
    print(f"{'macro-F1':<16}" + "".join(f"{res[k]['macro_f1']:>16.3f}" for k, _ in METHODS))
    print(f"{'Suy luận / mẫu':<16}" + "".join(f"{res[k]['ms_per_sample']:>13.2f} ms" for k, _ in METHODS))
    print("Chẩn đoán sớm (k vòng đầu, mỗi vòng ~7 giây):")
    for e in res["early"]:
        print(f"  k = {e['k']:<10}" + "".join(f"{e[k]:>16.1%}" for k, _ in METHODS))
    if res["lstm_mistakes"]:
        print("LSTM đoán sai:")
        for m in res["lstm_mistakes"]:
            who = f"#{m['injection_id']}" if m["injection_id"] else "(normal)"
            print(f"  {who:<9}{m['label']:<40} → {m['lstm']}")


def print_summary(sm: dict) -> None:
    print(f"\nTổng hợp {len(sm['seeds'])} hạt giống {sm['seeds']} (trung bình ± độ lệch chuẩn):")
    print(f"{'':<16}" + "".join(f"{name:>20}" for _, name in METHODS))
    print(f"{'Độ chính xác':<16}" + "".join(f"{_pm(sm[k]['accuracy']):>20}" for k, _ in METHODS))
    print(f"{'macro-F1':<16}" + "".join(f"{sm[k]['macro_f1']['mean']:>12.3f} ± {sm[k]['macro_f1']['sd']:.3f}"
                                         for k, _ in METHODS))
    print("Chẩn đoán sớm:")
    for e in sm["early"]:
        print(f"  k = {e['k']:<10}" + "".join(f"{_pm(e[k]):>20}" for k, _ in METHODS))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="netauto.rca_lstm",
                                 description="So sánh luật bốn tầng, Random Forest và LSTM.")
    ap.add_argument("--data", help="file JSON của netauto.dataset --out (không có thì lấy từ CSDL)")
    ap.add_argument("--db", default=db.DB_PATH)
    ap.add_argument("--seed", type=int, default=rca_ml.SEED, help="hạt giống đầu tiên")
    ap.add_argument("--seeds", type=int, default=1, help="số hạt giống (mặc định 1)")
    ap.add_argument("--report", help="ghi kết quả ra file JSON")
    args = ap.parse_args(argv)
    try:
        backend = make_backend()
        if isinstance(backend, TorchLSTM):
            import torch  # noqa: F401
    except ImportError:
        print("Cần PyTorch. Chạy bằng môi trường riêng:\n"
              "  /data/netauto/venv-ml/bin/python -m netauto.rca_lstm")
        return 1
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
    runs = []
    for seed in range(args.seed, args.seed + max(1, args.seeds)):
        try:
            res = compare(ds, seed, make_backend())
        except ValueError as exc:
            print(f"Chưa đánh giá được: {exc}")
            return 1
        print_one(res)
        print()
        runs.append(res)
    out = {"runs": runs}
    if len(runs) > 1:
        out["summary"] = summarize(runs)
        print_summary(out["summary"])
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=1)
        print(f"\nĐã ghi {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

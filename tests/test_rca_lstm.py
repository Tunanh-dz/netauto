"""Ngày 51: LSTM so với luật bốn tầng và Random Forest. Phần dữ liệu và so sánh chạy không cần
PyTorch (dùng mô hình giả); phần huấn luyện LSTM thật chỉ chạy khi có PyTorch:
  /data/netauto/venv-ml/bin/python -m unittest discover -s tests -p "test_rca_lstm.py"
"""
import contextlib
import io
import json
import os
import tempfile
import unittest

from netauto import rca_lstm, rca_ml

from test_rca_ml import HAVE_SKLEARN, NAMES, make_ds

try:
    import torch  # noqa: F401
    HAVE_TORCH = True
except ImportError:
    HAVE_TORCH = False


class Fake:
    """Mô hình giả: đoán đúng khi thấy từ 2 vòng, vòng đầu thì đoán 'normal'."""

    best_epoch = 7

    def fit(self, train, val, labels, seed):
        self.seed = seed
        return self

    def predict(self, samples, k=None):
        return [s["label"] if (k is None or k >= 2) else "normal" for s in samples]


class TestArrays(unittest.TestCase):
    def test_scaler_centres_each_feature_and_keeps_constant_columns(self):
        s = [{"steps": [{"x": [0.0, 5.0, 2.0]}, {"x": [2.0, 5.0, 4.0]}]}]
        mean, std = rca_lstm.fit_scaler(s, 3)
        self.assertEqual(mean, [1.0, 5.0, 3.0])
        self.assertEqual(std, [1.0, 1.0, 1.0])            # cột giữa không đổi: độ lệch giữ 1

    def test_arrays_are_padded_and_scaled(self):
        a = {"label": "x", "steps": [{"x": [1.0]}, {"x": [3.0]}, {"x": [5.0]}]}
        b = {"label": "y", "steps": [{"x": [3.0]}]}
        X, L, y = rca_lstm.to_arrays([a, b], ["x", "y"], [3.0], [2.0])
        self.assertEqual(L, [3, 1])
        self.assertEqual(y, [0, 1])
        self.assertEqual(X[0], [[-1.0], [0.0], [1.0]])
        self.assertEqual(X[1], [[0.0], [0.0], [0.0]])      # vòng đệm là số 0, mô hình không đọc tới


@unittest.skipUnless(HAVE_SKLEARN, "cần scikit-learn")
class TestCompare(unittest.TestCase):
    def test_lstm_column_sits_next_to_rule_and_forest_on_the_same_split(self):
        ds = make_ds(20)
        res = rca_lstm.compare(ds, 42, Fake())
        ref = rca_ml.evaluate(ds, 42)
        self.assertEqual(res["rf"]["accuracy"], ref["rf"]["accuracy"])
        self.assertEqual(res["lstm"]["accuracy"], 1.0)
        self.assertEqual(res["lstm"]["best_epoch"], 7)
        self.assertEqual([e["k"] for e in res["early"]], [1, 2, 3, 4, 5])
        self.assertLess(res["early"][0]["lstm"], res["early"][1]["lstm"])
        json.dumps(res)

    def test_summary_over_seeds(self):
        ds = make_ds(10)
        runs = [rca_lstm.compare(ds, s, Fake()) for s in (1, 2, 3)]
        sm = rca_lstm.summarize(runs)
        self.assertEqual(sm["seeds"], [1, 2, 3])
        self.assertEqual(sm["lstm"]["accuracy"], {"mean": 1.0, "sd": 0.0})
        self.assertEqual(len(sm["early"]), 5)
        self.assertIn("rule", sm["early"][0])

    def test_cli_with_two_seeds(self):
        orig = rca_lstm.make_backend
        rca_lstm.make_backend = Fake
        try:
            with tempfile.TemporaryDirectory() as d:
                data, out = os.path.join(d, "ds.json"), os.path.join(d, "kq.json")
                with open(data, "w", encoding="utf-8") as fh:
                    json.dump(make_ds(10), fh)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = rca_lstm.main(["--data", data, "--seeds", "2", "--report", out])
                with open(out, encoding="utf-8") as fh:
                    saved = json.load(fh)
        finally:
            rca_lstm.make_backend = orig
        self.assertEqual(code, 0)
        text = buf.getvalue()
        for word in ("LSTM", "Random Forest", "Luật bốn tầng", "Tổng hợp 2 hạt giống", "±"):
            self.assertIn(word, text)
        self.assertEqual(len(saved["runs"]), 2)
        self.assertIn("summary", saved)


@unittest.skipIf(HAVE_TORCH, "máy này có PyTorch")
class TestWithoutTorch(unittest.TestCase):
    def test_a_clear_message_instead_of_a_crash(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = rca_lstm.main(["--data", "khong-can"])
        self.assertEqual(code, 1)
        self.assertIn("venv-ml", buf.getvalue())


@unittest.skipUnless(HAVE_TORCH and HAVE_SKLEARN, "cần PyTorch (chạy bằng /data/netauto/venv-ml/bin/python)")
class TestTorchLSTM(unittest.TestCase):
    def setUp(self):
        self.ds = make_ds(20)
        self.train, self.val, self.test = rca_ml.split(self.ds["samples"], 42)
        self.labels = sorted({s["label"] for s in self.ds["samples"]})

    def fit(self, seed=42):
        return rca_lstm.TorchLSTM(epochs=150).fit(self.train, self.val, self.labels, seed)

    def test_learns_the_synthetic_faults(self):
        m = self.fit()
        pred = m.predict(self.test)
        acc = sum(p == s["label"] for p, s in zip(pred, self.test)) / len(self.test)
        self.assertGreaterEqual(acc, 0.95)
        self.assertGreater(m.best_epoch, 0)

    def test_same_seed_same_model(self):
        self.assertEqual(self.fit(7).predict(self.test), self.fit(7).predict(self.test))

    def test_first_step_alone_is_harder_than_the_whole_window(self):
        m = self.fit()
        full = sum(p == s["label"] for p, s in zip(m.predict(self.test), self.test))
        one = sum(p == s["label"] for p, s in zip(m.predict(self.test, 1), self.test))
        self.assertLess(one, full)                        # vòng chuyển tiếp chỉ có mất gói một phần
        self.assertEqual(len(m.predict(self.test, 99)), len(self.test))

    def test_names_used_by_the_model_match_the_dataset(self):
        self.assertEqual(len(self.train[0]["steps"][0]["x"]), len(NAMES))

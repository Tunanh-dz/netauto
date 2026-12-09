"""Ngày 47: Random Forest so với luật bốn tầng trên bộ mẫu (dữ liệu tổng hợp, không cần lab)."""
import contextlib
import io
import json
import os
import random
import tempfile
import unittest

from netauto import dataset, injections, rca_ml
from netauto.intent import load_intent

try:
    import sklearn  # noqa: F401
    HAVE_SKLEARN = True
except ImportError:
    HAVE_SKLEARN = False

INTENT = load_intent()
NAMES = dataset.feature_names(INTENT)

# Triệu chứng của từng lỗi ở các vòng ổn định, đúng như netauto.dataset --show trên lab thật (Ngày 46)
SALES = {"loss@h-sales>h-eng": 1, "loss@h-sales>h-guest": 1}
SIGNS = {
    "r1-subif-down": {"router.subinterface@r1:down": 1, "router.route@r2:missing": 1, **SALES},
    "r1-subif-addr-del": {"router.subinterface@r1:wrong": 1, "router.route@r2:missing": 1, **SALES},
    "h-sales-eth1-down": {"host.interface@h-sales:down": 1, "host.gateway@h-sales:wrong": 1, **SALES},
    "h-sales-gw-del": {"host.gateway@h-sales:wrong": 1, **SALES},
    "r1-uplink-down": {"router.uplink@r1:down": 1, "router.uplink@r2:down": 1, "router.ospf@r1:missing": 1,
                       "router.ospf@r2:missing": 1, "loss@h-sales>h-eng": 1, "loss@h-guest>h-mgmt": 1},
    "normal": {},
}


def vec(active, health=None):
    x = [float(active.get(n, 0.0)) for n in NAMES]
    for i, n in enumerate(NAMES):
        if n.startswith("rtt@") and not active.get("loss@" + n[4:]):
            x[i] = 0.2
    x[-1] = 1.0 if health is None else health
    return x


def sample(label, i, steps=5, rng=None):
    rng = rng or random.Random(i)
    sign = SIGNS[label]
    first = {k: 0.8 for k in sign if k.startswith("loss@")}          # vòng chuyển tiếp: mới thấy ở ping
    xs = [vec(first)] + [vec(sign, health=0.3 if sign else 1.0) for _ in range(steps - 1)]
    for x in xs:                                                     # chút nhiễu ở RTT như ngoài đời
        for j, n in enumerate(NAMES):
            if n.startswith("rtt@") and x[j]:
                x[j] += rng.uniform(-0.05, 0.05)
    return {"injection_id": None if label == "normal" else 1000 + i, "label": label,
            "steps": [{"snapshot_id": 10 * i + k, "t": 7.0 * k, "x": x} for k, x in enumerate(xs)]}


def make_ds(n=20, labels=None):
    labels = labels or list(SIGNS)
    samples = [sample(l, j * len(labels) + i) for i, l in enumerate(labels) for j in range(n)]
    return {"feature_names": NAMES, "samples": samples}


class TestSplit(unittest.TestCase):
    def test_every_sample_lands_in_exactly_one_part(self):
        ds = make_ds(20)
        tr, va, te = rca_ml.split(ds["samples"])
        ids = [id(s) for s in tr + va + te]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), len(ds["samples"]))

    def test_split_is_stratified_and_close_to_70_15_15(self):
        tr, va, te = rca_ml.split(make_ds(20)["samples"])
        for part, want in ((tr, 14), (va, 3), (te, 3)):
            per = {}
            for s in part:
                per[s["label"]] = per.get(s["label"], 0) + 1
            self.assertEqual(set(per), set(SIGNS))
            self.assertTrue(all(v == want for v in per.values()), per)

    def test_same_seed_same_split_different_seed_different_split(self):
        s = make_ds(20)["samples"]
        a = [x["steps"][0]["snapshot_id"] for x in rca_ml.split(s, seed=1)[2]]
        b = [x["steps"][0]["snapshot_id"] for x in rca_ml.split(list(reversed(s)), seed=1)[2]]
        c = [x["steps"][0]["snapshot_id"] for x in rca_ml.split(s, seed=2)[2]]
        self.assertEqual(a, b)                      # không phụ thuộc thứ tự đưa vào
        self.assertNotEqual(a, c)

    def test_a_tiny_class_still_gets_one_test_sample(self):
        tr, va, te = rca_ml.split(make_ds(3)["samples"])
        self.assertEqual(len(te), len(SIGNS))
        self.assertEqual(len(va), len(SIGNS))


class TestAggregate(unittest.TestCase):
    def test_max_then_mean_over_the_first_k_steps(self):
        s = sample("r1-subif-down", 1)
        full = rca_ml.aggregate(s)
        one = rca_ml.aggregate(s, 1)
        i = NAMES.index("router.subinterface@r1:down")
        self.assertEqual(len(full), 2 * len(NAMES))
        self.assertEqual(one[i], 0.0)               # vòng chuyển tiếp chưa thấy cổng lỗi
        self.assertEqual(full[i], 1.0)
        self.assertAlmostEqual(full[len(NAMES) + i], 4 / 5)
        self.assertEqual(rca_ml.aggregate(s, 99), full)
        self.assertEqual(rca_ml.aggregate_names(NAMES)[i], "max:router.subinterface@r1:down")


class TestRule(unittest.TestCase):
    def predict(self, label, k=None):
        return rca_ml.rule_predict(rca_ml.aggregate(sample(label, 1), k)[:len(NAMES)], NAMES)

    def test_every_fault_has_a_kind(self):
        self.assertEqual(set(rca_ml.FAULT_KIND), set(injections.FAULTS))

    def test_rule_names_single_root_faults(self):
        for label in ("r1-subif-down", "r1-subif-addr-del", "h-sales-gw-del", "r1-uplink-down"):
            self.assertEqual(self.predict(label), label)

    def test_two_roots_in_the_same_tier_are_ambiguous(self):
        """eth1 tắt kéo theo mất default route: host.interface và host.gateway cùng tầng 1."""
        self.assertEqual(self.predict("h-sales-eth1-down"), rca_ml.AMBIGUOUS)

    def test_two_roots_that_form_a_known_pair_name_the_pair(self):
        """Ngày 49: hai gốc cùng tầng ở hai chỗ khác nhau, đúng một cặp lỗi kép đã biết."""
        v = vec({"router.subinterface@r2:down": 1, "switch.trunk@sw1:missing": 1})
        self.assertEqual(rca_ml.rule_predict(v, NAMES), "r2-subif-down+sw1-trunk-vlan-del")

    def test_a_config_fault_hides_a_perf_fault_from_the_rule(self):
        v = vec({"switch.trunk@sw1:missing": 1, "loss@h-guest>h-mgmt": 1})
        v[NAMES.index("rtt@h-sales>h-eng")] = 50.0
        self.assertEqual(rca_ml.rule_predict(v, NAMES), "sw1-trunk-vlan-del")

    def test_healthy_is_normal_and_loss_alone_is_unknown(self):
        self.assertEqual(self.predict("normal"), rca_ml.NORMAL)
        self.assertEqual(self.predict("r1-subif-down", k=1), rca_ml.UNKNOWN)

    def test_a_slow_or_lossy_flow_without_config_fault_is_unknown_not_normal(self):
        """Ngày 48: luật thấy luồng chậm hoặc mất gói một phần nhưng không gọi được tên nguyên nhân."""
        slow = vec({})
        slow[NAMES.index("rtt@h-sales>h-eng")] = 50.0
        lossy = vec({"loss@h-sales>h-eng": 0.2})
        self.assertEqual(rca_ml.rule_predict(slow, NAMES), rca_ml.UNKNOWN)
        self.assertEqual(rca_ml.rule_predict(lossy, NAMES), rca_ml.UNKNOWN)


@unittest.skipUnless(HAVE_SKLEARN, "cần scikit-learn (sudo apt install python3-sklearn)")
class TestEvaluate(unittest.TestCase):
    def test_scores_macro_f1_punishes_a_forgotten_small_class(self):
        y = ["a"] * 9 + ["b"]
        p = ["a"] * 10
        s = rca_ml.scores(y, p, ["a", "b"])
        self.assertAlmostEqual(s["accuracy"], 0.9)
        self.assertLess(s["macro_f1"], 0.5)         # độ chính xác 90% nhưng nhãn b bị bỏ quên hẳn

    def test_confusion_matrix_has_extra_columns_for_rule_answers(self):
        s = rca_ml.scores(["a", "b"], ["a", rca_ml.AMBIGUOUS], ["a", "b"])
        self.assertEqual(s["confusion"]["cols"], ["a", "b", rca_ml.AMBIGUOUS])
        self.assertEqual(s["confusion"]["matrix"], [[1, 0, 0], [0, 0, 1]])

    def test_random_forest_learns_what_the_rule_cannot(self):
        res = rca_ml.evaluate(make_ds(20))
        self.assertEqual(res["rf"]["accuracy"], 1.0)
        self.assertEqual(res["rule"]["f1"]["h-sales-eth1-down"], 0.0)
        self.assertEqual(res["rf"]["f1"]["h-sales-eth1-down"], 1.0)
        self.assertEqual([e["k"] for e in res["early"]], [1, 2, 3, 4, 5])
        self.assertLessEqual(res["early"][0]["rf"], res["early"][-1]["rf"])
        self.assertEqual(len(res["top_features"]), 10)
        json.dumps(res)

    def test_dropping_a_feature_group_removes_it_from_the_forest(self):
        """Thử bỏ đặc trưng (ablation): bỏ hẳn nhóm rtt@ rồi huấn luyện lại."""
        res = rca_ml.evaluate(make_ds(20), drop=("rtt@",))
        self.assertTrue(all("rtt@" not in n for n, _ in res["top_features"]))
        self.assertEqual(res["dropped"], ["rtt@"])
        self.assertEqual(res["rf"]["accuracy"], 1.0)

    def test_too_few_samples_is_a_clear_error(self):
        with self.assertRaises(ValueError):
            rca_ml.evaluate(make_ds(1, labels=["normal", "r1-subif-down"]))


@unittest.skipUnless(HAVE_SKLEARN, "cần scikit-learn (sudo apt install python3-sklearn)")
class TestCli(unittest.TestCase):
    def test_report_from_a_dataset_file(self):
        with tempfile.TemporaryDirectory() as d:
            data, out = os.path.join(d, "ds.json"), os.path.join(d, "kq.json")
            with open(data, "w", encoding="utf-8") as fh:
                json.dump(make_ds(10), fh)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = rca_ml.main(["--data", data, "--report", out, "--drop", "rtt@"])
            with open(out, encoding="utf-8") as fh:
                saved = json.load(fh)
        self.assertEqual(code, 0)
        text = buf.getvalue()
        for word in ("Luật bốn tầng", "Random Forest", "macro-F1", "Chẩn đoán sớm", "Ma trận nhầm lẫn"):
            self.assertIn(word, text)
        self.assertIn("rf", saved)
        self.assertIn("Bỏ nhóm đặc trưng: rtt@", text)

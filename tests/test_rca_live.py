"""Ngày 52: ý kiến của AI cho sự cố đang diễn ra, và phanh an toàn cho bộ tự sửa."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from netauto import dataset, incidents, rca_live, rca_ml
from test_dataset import INTENT, SALES_DOWN, Lab, iso, probe_rows, snapshot

NAMES = dataset.feature_names(INTENT)
KEY_SUBIF_DOWN = ("router.subinterface", "r1", "down")


def vec(**fault):
    down = SALES_DOWN if fault else ()
    return dataset.step_vector(snapshot(iso(0), **fault), probe_rows(down), INTENT)


def tiny_dataset(n=6, steps=4):
    """Ba nhãn, vector thật dựng từ intent: đủ để Random Forest học trong vài giây."""
    kinds = {"normal": {}, "r1-subif-down": {"r1_subif_down": True},
             "r1-subif-addr-del": {"r1_subif_addr_del": True}}
    samples = []
    for label, fault in kinds.items():
        for i in range(n):
            samples.append({"injection_id": None if label == "normal" else 1000 + len(samples),
                            "label": label,
                            "steps": [{"snapshot_id": 10 * len(samples) + k, "x": vec(**fault)}
                                      for k in range(steps)]})
    return {"version": dataset.VERSION, "feature_names": NAMES, "samples": samples}


def incident_row(opened_snapshot, node="r1", check="router.subinterface", kind="down", iid=1):
    return {"id": iid, "node": node, "check_code": check, "kind": kind,
            "opened_snapshot": opened_snapshot, "root_id": None}


class TestPatterns(unittest.TestCase):
    def test_a_config_fault_points_at_its_check_device_and_kind(self):
        self.assertEqual(rca_live.label_patterns("r1-subif-down"), {KEY_SUBIF_DOWN})
        self.assertEqual(rca_live.label_patterns("sw1-trunk-vlan-del"),
                         {("switch.trunk", "sw1", "missing")})

    def test_a_perf_fault_matches_any_flow_incident(self):
        """Lỗi hiệu năng mở sự cố trên luồng ping của nhiều host khác nhau: chỉ so tên kiểm tra."""
        pats = rca_live.label_patterns("r1-uplink-loss")
        self.assertTrue(rca_live.matches(("perf.flow", "h-guest", "down"), pats))
        self.assertTrue(rca_live.matches(("perf.flow", "h-sales", "degraded"), pats))
        self.assertFalse(rca_live.matches(KEY_SUBIF_DOWN, pats))

    def test_a_double_fault_is_the_union_of_its_parts(self):
        pats = rca_live.label_patterns("sw1-trunk-vlan-del+r1-uplink-delay")
        self.assertTrue(rca_live.matches(("switch.trunk", "sw1", "missing"), pats))
        self.assertTrue(rca_live.matches(("perf.flow", "h-sales", "degraded"), pats))

    def test_normal_explains_nothing(self):
        self.assertEqual(rca_live.label_patterns("normal"), set())

    def test_an_unknown_label_is_an_error(self):
        with self.assertRaises(KeyError):
            rca_live.label_patterns("r9-khong-co")


class TestVerdict(unittest.TestCase):
    KNOWN = rca_live.known_patterns(["normal", "r1-subif-down", "r1-subif-addr-del",
                                     "sw1-trunk-vlan-del", "r1-uplink-delay",
                                     "sw1-trunk-vlan-del+r1-uplink-delay"])

    def v(self, key, label):
        return rca_live.verdict(key, label, self.KNOWN)

    def test_same_fault_is_agreement(self):
        self.assertEqual(self.v(KEY_SUBIF_DOWN, "r1-subif-down"), rca_live.AGREE)

    def test_a_double_that_contains_this_incident_agrees_and_sees_more(self):
        key = ("switch.trunk", "sw1", "missing")
        self.assertEqual(self.v(key, "sw1-trunk-vlan-del+r1-uplink-delay"), rca_live.MORE)
        self.assertEqual(rca_live.extra_parts(key, "sw1-trunk-vlan-del+r1-uplink-delay"),
                         ["r1-uplink-delay"])

    def test_a_double_whose_both_parts_explain_this_incident_is_plain_agreement(self):
        """Hai lỗi mất gói cùng mở sự cố perf.flow: không có "lỗi khác" nào để báo thêm."""
        known = rca_live.known_patterns(["r1-uplink-loss+h-sales-eth1-loss"])
        key = ("perf.flow", "h-sales", "degraded")
        self.assertEqual(rca_live.verdict(key, "r1-uplink-loss+h-sales-eth1-loss", known), rca_live.AGREE)
        self.assertEqual(rca_live.extra_parts(key, "r1-uplink-loss+h-sales-eth1-loss"), [])

    def test_a_different_fault_is_disagreement(self):
        self.assertEqual(self.v(KEY_SUBIF_DOWN, "r1-subif-addr-del"), rca_live.DISAGREE)
        self.assertEqual(self.v(KEY_SUBIF_DOWN, "normal"), rca_live.DISAGREE)

    def test_an_incident_kind_never_learned_is_outside_the_scope(self):
        """AI chỉ được phản đối trong phạm vi nó đã học: subinterface bị XOÁ hẳn chưa từng có trong dữ liệu."""
        self.assertEqual(self.v(("router.subinterface", "r1", "missing"), "r1-subif-down"),
                         rca_live.OUTSIDE)


class TestVeto(unittest.TestCase):
    def op(self, verdict, confidence):
        return {"label": "r1-subif-addr-del", "confidence": confidence, "verdict": verdict,
                "sure": confidence >= rca_live.MIN_CONFIDENCE}

    def test_only_a_sure_disagreement_holds_the_fix(self):
        why = rca_live.veto_reason(self.op(rca_live.DISAGREE, 0.9))
        self.assertTrue(why.startswith(rca_live.VETO_PREFIX))
        self.assertIn("r1-subif-addr-del", why)
        self.assertIn("tin cậy 90,0%", why)

    def test_confidence_keeps_one_decimal_and_never_becomes_100(self):
        self.assertIn("tin cậy 99,5%", rca_live.veto_reason(self.op(rca_live.DISAGREE, 0.995)))
        self.assertEqual([rca_live.pct(x) for x in (0.6, 0.98, 0.995, 1.0)], ["60,0%", "98,0%", "99,5%", "100,0%"])

    def test_an_unsure_ai_does_not_hold(self):
        self.assertIsNone(rca_live.veto_reason(self.op(rca_live.DISAGREE, 0.4)))

    def test_agreement_seeing_more_and_outside_scope_do_not_hold(self):
        for v in (rca_live.AGREE, rca_live.MORE, rca_live.OUTSIDE):
            self.assertIsNone(rca_live.veto_reason(self.op(v, 0.99)), v)

    def test_no_opinion_does_not_hold(self):
        self.assertIsNone(rca_live.veto_reason(None))


class TestModelFile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = rca_live.train(tiny_dataset())

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, rca_live.MODEL_NAME)

    def tearDown(self):
        self.dir.cleanup()

    def test_the_bundle_remembers_what_it_was_trained_on(self):
        b = self.bundle
        self.assertEqual(b["format"], rca_live.FORMAT)
        self.assertEqual(b["feature_names"], NAMES)
        self.assertEqual(b["labels"], ["normal", "r1-subif-addr-del", "r1-subif-down"])
        self.assertEqual(b["samples"], 18)

    def test_save_then_load_gives_a_working_model(self):
        rca_live.save(self.bundle, self.path)
        got = rca_live.load(self.path)
        self.assertEqual(got["labels"], self.bundle["labels"])
        p = rca_live.predict(got, [vec(r1_subif_down=True)] * 3)
        self.assertEqual(p["label"], "r1-subif-down")
        self.assertGreaterEqual(p["confidence"], 0.6)
        self.assertEqual(p["rule_label"], "r1-subif-down")
        self.assertEqual(len(p["top"]), 3)

    def test_save_leaves_no_temporary_file_behind(self):
        rca_live.save(self.bundle, self.path)
        self.assertEqual(os.listdir(self.dir.name), [rca_live.MODEL_NAME])

    def test_a_missing_model_says_how_to_train_one(self):
        with self.assertRaises(rca_live.ModelError) as cm:
            rca_live.load(self.path)
        self.assertIn("--train", str(cm.exception))

    def test_a_file_of_another_format_is_refused(self):
        rca_live.save(dict(self.bundle, format=999), self.path)
        with self.assertRaises(rca_live.ModelError):
            rca_live.load(self.path)

    def test_model_sits_next_to_the_database(self):
        self.assertEqual(rca_live.model_path("/x/y/netauto.db"), "/x/y/" + rca_live.MODEL_NAME)


class TestOpinion(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = rca_live.train(tiny_dataset())

    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def fault_snaps(self, n=3):
        first = self.lab.snap(iso(0), fault=True)
        for k in range(1, n):
            self.lab.snap(iso(7 * k), fault=True)
        return first

    def test_reads_the_rounds_from_the_incident_onwards(self):
        self.lab.snap(iso(-7))                                 # trước sự cố: không tính
        first = self.fault_snaps(3)
        op = rca_live.opinion(self.lab.conn, INTENT, incident_row(first), self.bundle)
        self.assertEqual(op["label"], "r1-subif-down")
        self.assertEqual(op["verdict"], rca_live.AGREE)
        self.assertTrue(op["sure"])
        self.assertEqual(op["steps"], 3)
        self.assertEqual(op["snapshots"], [first, first + 2])
        self.assertEqual(op["incident_id"], 1)

    def test_uses_at_most_the_first_k_rounds(self):
        first = self.fault_snaps(rca_ml.K_MAX + 3)
        op = rca_live.opinion(self.lab.conn, INTENT, incident_row(first), self.bundle)
        self.assertEqual(op["steps"], rca_ml.K_MAX)

    def test_disagrees_when_the_incident_is_not_what_the_ai_sees(self):
        first = self.fault_snaps(3)
        row = incident_row(first, check="router.subinterface", kind="wrong")   # khác kiểu lỗi
        op = rca_live.opinion(self.lab.conn, INTENT, row, self.bundle)
        self.assertEqual(op["verdict"], rca_live.DISAGREE)
        self.assertIsNotNone(rca_live.veto_reason(op))

    def test_a_round_still_being_collected_is_not_read(self):
        """Monitor lưu snapshot trước, ping sau: vòng chưa có ping từng làm độ tin rơi từ 98,5% xuống 61%."""
        first = self.fault_snaps(2)
        before = rca_live.opinion(self.lab.conn, INTENT, incident_row(first), self.bundle)
        half = self.lab.snap(iso(30), fault=True)
        self.lab.conn.execute("DELETE FROM probes WHERE snapshot_id = ?", (half,))
        after = rca_live.opinion(self.lab.conn, INTENT, incident_row(first), self.bundle)
        self.assertEqual((after["steps"], after["confidence"]), (2, before["confidence"]))
        self.assertIsNone(rca_live.opinion(self.lab.conn, INTENT, incident_row(half), self.bundle))

    def test_a_round_with_only_some_flows_is_incomplete(self):
        first = self.fault_snaps(1)
        self.lab.conn.execute("DELETE FROM probes WHERE rowid = (SELECT max(rowid) FROM probes)")
        self.assertIsNone(rca_live.opinion(self.lab.conn, INTENT, incident_row(first), self.bundle))

    def test_no_rounds_yet_means_no_opinion(self):
        self.assertIsNone(rca_live.opinion(self.lab.conn, INTENT, incident_row(999), self.bundle))

    def test_a_model_trained_for_another_intent_is_refused(self):
        other = dict(self.bundle, feature_names=NAMES[:-1])
        first = self.fault_snaps(2)
        with self.assertRaises(rca_live.ModelError) as cm:
            rca_live.opinion(self.lab.conn, INTENT, incident_row(first), other)
        self.assertIn("không tham gia", str(cm.exception))

    def test_a_mismatched_model_is_never_even_asked(self):
        other = dict(self.bundle, feature_names=NAMES[:-1])
        first = self.fault_snaps(2)
        with mock.patch.object(rca_live, "predict", side_effect=AssertionError("mô hình vẫn bị gọi")):
            with self.assertRaises(rca_live.ModelError):
                rca_live.opinion(self.lab.conn, INTENT, incident_row(first), other)


class TestOpinionsFor(unittest.TestCase):
    """Hàm bộ tự sửa gọi: không bao giờ ném lỗi, thiếu mô hình thì trả về không có ý kiến kèm ghi chú."""

    def setUp(self):
        self.lab = Lab()
        self.db_path = self.lab.path

    def tearDown(self):
        self.lab.close()

    def test_without_a_model_there_are_no_opinions_and_a_note(self):
        ops, note = rca_live.opinions_for(self.lab.conn, [incident_row(1)], self.db_path, INTENT)
        self.assertEqual(ops, {})
        self.assertIn("--train", note)

    def test_with_a_model_each_incident_gets_its_opinion(self):
        rca_live.save(rca_live.train(tiny_dataset()), rca_live.model_path(self.db_path))
        first = self.lab.snap(iso(0), fault=True)
        self.lab.snap(iso(7), fault=True)
        ops, note = rca_live.opinions_for(self.lab.conn, [incident_row(first, iid=5)],
                                          self.db_path, INTENT)
        self.assertIsNone(note)
        self.assertEqual(ops[5]["label"], "r1-subif-down")

    def test_a_broken_model_file_is_a_note_not_a_crash(self):
        with open(rca_live.model_path(self.db_path), "wb") as fh:
            fh.write(b"khong phai pickle")
        ops, note = rca_live.opinions_for(self.lab.conn, [incident_row(1)], self.db_path, INTENT)
        self.assertEqual(ops, {})
        self.assertTrue(note)


class TestCli(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.data = os.path.join(self.dir.name, "ds.json")
        with open(self.data, "w", encoding="utf-8") as fh:
            json.dump(tiny_dataset(), fh)
        self.db_path = os.path.join(self.dir.name, "t.db")
        incidents.connect(self.db_path).close()

    def tearDown(self):
        self.dir.cleanup()

    def run_cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rca_live.main(["--db", self.db_path, *argv])
        return rc, buf.getvalue()

    def test_train_writes_the_model_next_to_the_database(self):
        rc, out = self.run_cli("--train", "--data", self.data)
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(rca_live.model_path(self.db_path)))
        self.assertIn("18 mẫu", out)
        self.assertIn("3 nhãn", out)

    def test_train_never_rebuilds_samples_from_the_current_intent(self):
        rc, out = self.run_cli("--train")
        self.assertEqual(rc, 1)
        self.assertIn("--freeze", out)
        self.assertFalse(os.path.exists(rca_live.model_path(self.db_path)))

    def test_freeze_checks_the_running_model_then_train_uses_the_frozen_file(self):
        self.run_cli("--train", "--data", self.data)
        def freeze(path):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                return dataset.main(["--db", self.db_path, "--freeze", path]), buf.getvalue()
        other = os.path.join(self.dir.name, "khac.json")
        with open(other, "w", encoding="utf-8") as fh:
            json.dump(tiny_dataset(n=5), fh)
        self.assertEqual(freeze(other)[0], 1)                    # không phải bộ đã huấn luyện mô hình đang chạy
        rc, out = freeze(self.data)
        self.assertEqual(rc, 0, out)
        self.assertIn("khớp mô hình", out)
        self.assertEqual(freeze(self.data)[0], 1)                # không ghi đè
        self.assertEqual(self.run_cli("--train")[0], 0)
        path = dataset.frozen_path(self.db_path)
        path.write_text(path.read_text(encoding="utf-8").replace('"normal"', '"r1-subif-down"', 1), encoding="utf-8")
        rc, out = self.run_cli("--evaluate")
        self.assertEqual(rc, 1)
        self.assertIn("mã băm", out)

    def test_view_without_a_model_explains_what_to_do(self):
        rc, out = self.run_cli()
        self.assertEqual(rc, 1)
        self.assertIn("--train", out)

    def test_view_with_nothing_open(self):
        self.run_cli("--train", "--data", self.data)
        rc, out = self.run_cli()
        self.assertEqual(rc, 0)
        self.assertIn("Không có sự cố gốc nào đang mở", out)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- Ngày 53
class TestClosedWindowAndCache(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = rca_live.train(tiny_dataset())

    def setUp(self):
        self.lab = Lab()
        rca_live._OPINIONS.clear()

    def tearDown(self):
        self.lab.close()

    def test_a_closed_incident_stops_reading_where_it_closed(self):
        """Sau khi sự cố đóng mạng đã lành: đọc tiếp sẽ pha loãng ý kiến."""
        first = self.lab.snap(iso(0), fault=True)
        self.lab.snap(iso(7), fault=True)
        closed = self.lab.snap(iso(14))
        self.lab.snap(iso(21))
        row = dict(incident_row(first), closed_snapshot=closed)
        op = rca_live.opinion(self.lab.conn, INTENT, row, self.bundle)
        self.assertEqual(op["steps"], 2)
        self.assertTrue(op["final"])

    def test_an_open_incident_with_few_rounds_is_not_final(self):
        first = self.lab.snap(iso(0), fault=True)
        op = rca_live.opinion(self.lab.conn, INTENT, incident_row(first), self.bundle)
        self.assertFalse(op["final"])

    def test_a_final_opinion_is_not_computed_twice(self):
        first = self.lab.snap(iso(0), fault=True)
        for k in range(1, rca_ml.K_MAX):
            self.lab.snap(iso(7 * k), fault=True)
        row = incident_row(first)
        a = rca_live.opinion_cached(self.lab.conn, INTENT, row, self.bundle)
        calls = []
        real = rca_live.steps_from
        rca_live.steps_from = lambda *a, **k: calls.append(1) or real(*a, **k)
        try:
            b = rca_live.opinion_cached(self.lab.conn, INTENT, row, self.bundle)
        finally:
            rca_live.steps_from = real
        self.assertEqual((a, calls), (b, []))

    def test_an_unfinished_opinion_is_computed_again(self):
        first = self.lab.snap(iso(0), fault=True)
        row = incident_row(first)
        self.assertEqual(rca_live.opinion_cached(self.lab.conn, INTENT, row, self.bundle)["steps"], 1)
        self.lab.snap(iso(7), fault=True)
        self.assertEqual(rca_live.opinion_cached(self.lab.conn, INTENT, row, self.bundle)["steps"], 2)


class TestBrief(unittest.TestCase):
    OP = {"label": "r1-subif-addr-del", "confidence": 0.912345, "sure": True,
          "verdict": rca_live.DISAGREE, "verdict_text": "bất đồng", "extra": [], "rule_label": "mơ hồ",
          "steps": 5}

    def row(self, **kw):
        r = {"id": 1, "node": "r1", "check_code": "router.subinterface", "kind": "down",
             "closed_at": None, "root_id": None}
        r.update(kw)
        return r

    def test_carries_a_readable_name_and_the_hold_reason(self):
        b = rca_live.brief(self.OP, self.row())
        self.assertEqual(b["label_text"], "r1 mất địa chỉ gateway 192.168.10.1/24 của VLAN 10")
        self.assertEqual(b["confidence"], 0.912)
        self.assertTrue(b["held"].startswith(rca_live.VETO_PREFIX))

    def test_no_hold_for_closed_symptom_or_not_fixable_incidents(self):
        self.assertIsNone(rca_live.brief(self.OP, self.row(closed_at="x"))["held"])
        self.assertIsNone(rca_live.brief(self.OP, self.row(root_id=9))["held"])
        self.assertIsNone(rca_live.brief(self.OP, self.row(check_code="router.ospf", kind="missing"))["held"])

    def test_no_opinion_gives_none(self):
        self.assertIsNone(rca_live.brief(None, self.row()))

    def test_a_double_reads_as_both_faults(self):
        text = rca_live.label_text("sw1-trunk-vlan-del+r1-uplink-delay")
        self.assertIn("sw1 mất VLAN 30", text)
        self.assertIn(" + ", text)
        self.assertEqual(rca_live.label_text("normal"), "mạng bình thường")


class TestFixableRoots(unittest.TestCase):
    def test_lowest_layer_fixable_checks_only(self):
        v = dict.fromkeys(NAMES, 0.0)
        v["router.subinterface@r1:down"] = 1.0
        v["router.route@r2:missing"] = 1.0          # tầng 3: hệ quả
        v["host.gateway@h-sales:wrong"] = 1.0       # tầng 1, thuộc danh sách tự sửa
        got = rca_live.fixable_roots([v[n] for n in NAMES], NAMES)
        self.assertEqual(sorted(got), [("host.gateway", "h-sales", "wrong"), KEY_SUBIF_DOWN])

    def test_a_warning_or_nothing_gives_no_roots(self):
        v = dict.fromkeys(NAMES, 0.0)
        v["switch.trunk@sw1:extra"] = 0.5            # cảnh báo, và gỡ VLAN thừa không tự sửa
        self.assertEqual(rca_live.fixable_roots([v[n] for n in NAMES], NAMES), [])


class TestBrakeEval(unittest.TestCase):
    def test_counts_every_fixable_root_of_the_test_samples(self):
        res = rca_live.brake_eval(tiny_dataset(n=10), seed=1, k=3)
        c = res["counts"]
        self.assertEqual(set(c), set(rca_live.OUTCOMES))
        # đề thi: 2 nhãn lỗi × 2 mẫu (15% của 10, làm tròn), mỗi mẫu đúng một sự cố gốc tự sửa được
        self.assertEqual(sum(c.values()), 4)
        self.assertEqual(c["sua_dung"], 4)
        self.assertEqual(res["missing_fix"]["total"], 0)
        self.assertEqual(res["k"], 3)

    def test_too_few_samples_is_an_error(self):
        ds = tiny_dataset(n=1)
        with self.assertRaises(ValueError):
            rca_live.brake_eval(ds)

    def test_cli_prints_the_table(self):
        with tempfile.TemporaryDirectory() as d:
            data = os.path.join(d, "ds.json")
            with open(data, "w", encoding="utf-8") as fh:
                json.dump(tiny_dataset(n=10), fh)
            rep = os.path.join(d, "kq.json")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = rca_live.main(["--db", os.path.join(d, "t.db"), "--evaluate", "--data", data,
                                    "--report", rep])
            self.assertEqual(rc, 0)
            self.assertIn("phanh đúng", buf.getvalue())
            self.assertIn("Sửa thiếu", buf.getvalue())
            with open(rep, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["k"], 3)

"""Trang Đánh giá AI chỉ chép số từ tệp đã đo; thiếu tệp thì nói thiếu, và mỗi nhóm giữ đúng mẫu số của nó."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from netauto import aireport  # noqa: E402

PAGE = (ROOT / "src" / "netauto" / "static" / "index.html").read_text(encoding="utf-8")


def grade(wrong):
    return {"accuracy": (100 - wrong) / 100, "precision": 1.0, "recall": 1.0, "f1": 1.0, "n": 100}


def rf_file():
    runs = [{"seed": s, "sizes": [8, 1, 1], "rf": grade(w), "unseen": [9, 10], "wrong": [["m", "a", "b"]] * w} for s, w in ((1, 0), (2, 2))]
    mean = {k: [1.0, 0.0] for k in aireport.METRICS}
    return {"at": "2026-12-28T03:34:00+07:00", "dataset": {"samples": 10, "per_label": {"a": 5, "b": 5}, "sha256": "x" * 64},
            "protocol": {"seeds": [1, 2], "average": "macro"}, "summary": {"rf": mean, "rule": mean}, "runs": runs}


def lstm_file(sha="x" * 64):
    return {"dataset_sha256": sha, "runs": [{"seed": s, "lstm": grade(1), "pairs": {"rf_only": 1, "lstm_only": 2}} for s in (1, 2)]}


class TestModels(unittest.TestCase):
    def test_counts_come_from_the_runs(self):
        m = aireport.models(rf_file(), lstm_file())
        self.assertEqual((m["tested"], m["rf_wrong"], m["unseen_good"], m["unseen"]), (200, 2, 18, 20))
        self.assertAlmostEqual(m["duplicate_share"], 0.9)
        self.assertEqual((m["pairs"]["rf_only"], m["pairs"]["lstm_only"]), (2, 4))

    def test_lstm_on_another_dataset_is_not_compared(self):
        self.assertIsNone(aireport.models(rf_file(), lstm_file("y" * 64))["lstm"])

    def test_nothing_measured_gives_nothing(self):
        self.assertIsNone(aireport.models(None, lstm_file()))


class TestBrake(unittest.TestCase):
    def test_each_group_keeps_its_own_denominator(self):
        b = aireport.brake({"seed": 42, "k": 3, "test": 126, "counts": {"sua_dung": 95, "phanh_nham": 0, "phanh_dung": 7, "lot": 7}})
        self.assertEqual((b["total"], b["real"], b["effect"]), (109, 95, 14))       # 0 hoãn nhầm trên 95, không phải trên 102
        self.assertEqual((b["held_wrong"], b["held_right"], b["slipped"]), (0, 7, 7))


class TestFiles(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def put(self, name, at, right, cases="eval/design_cases_rieng.yml"):
        (self.dir / name).write_text(json.dumps({"at": at, "label": "gemini:x", "cases": cases, "summary": {
            "n": 12, "count": {"đúng": right, "an toàn": 12 - right, "lọt": 0}, "llm_errors": 0, "median_s": 1.0}}), encoding="utf-8")

    def test_latest_run_wins_even_if_it_is_worse_and_dev_sets_are_ignored(self):
        self.put("a.json", "2026-12-27T20:00:00", 12)
        self.put("b.json", "2026-12-27T21:00:00", 9)
        self.put("c.json", "2026-12-27T22:00:00", 12, "eval/design_cases.yml")
        rows = aireport.assistants(self.dir, [])
        self.assertEqual([(r["right"], r["n"]) for r in rows], [(9, 12)])

    def test_missing_files_say_so(self):
        none = self.dir / "khong-co.json"
        d = aireport.build(none, none, none, self.dir)
        self.assertEqual((d["models"], d["brake"], d["assistants"]), (None, None, []))
        self.assertEqual(aireport.load(self.dir / "netauto.db"), {"available": False})

    def test_sources_carry_a_hash(self):
        self.put("a.json", "2026-12-27T20:00:00", 11)
        src = []
        aireport.assistants(self.dir, src)
        self.assertEqual(len(src[0]["sha256"]), 64)


class TestPage(unittest.TestCase):
    def test_no_result_is_written_into_the_page(self):
        body = PAGE[PAGE.index("function renderAiReport"):PAGE.index("// Một câu tóm tắt bằng lời cho mục Kết quả")]
        for number in ("99,4", "99.4", "61,1", "152/154", "857", "14/18", "0/102"):
            self.assertNotIn(number, body)
        self.assertIn("Precision macro", body)
        self.assertIn("Trang không tự điền số", body)


if __name__ == "__main__":
    unittest.main()

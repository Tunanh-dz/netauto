"""Ngày 41: khu "Gây lỗi để đo" trên tab Đo lường (kiểm tra không cần trình duyệt)."""
import re
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")
        start = cls.html.index('id="tab-measure"')
        cls.tab = cls.html[start:cls.html.index('id="tab-audit"')]

    def fn(self, name):
        m = re.search(r"function " + name + r"\(.*?\n\}", self.html, re.S)
        self.assertIsNotNone(m, name)
        return m.group(0)


class TestMarkup(Base):
    def test_section_lives_in_the_measure_tab_and_starts_hidden(self):
        tag = self.tab[self.tab.rindex("<", 0, self.tab.index('id="ms-lab"')):]
        tag = tag[:tag.index(">")]
        self.assertIn("hidden", tag)
        lab = self.tab.index('data-msview="lab"')                                       # Ngày 42: mục con riêng
        self.assertLess(lab, self.tab.index('id="ms-lab"'))
        self.assertLess(self.tab.index('id="ms-lab"'), self.tab.index('data-msview="history"'))
        self.assertIn("Gây lỗi để đo", self.tab)
        self.assertIn("Chế độ lab", self.tab)

    def test_two_modes(self):
        self.assertIn('data-mode="single"', self.tab)
        self.assertIn('data-mode="batch"', self.tab)
        self.assertIn("Thử một lỗi", self.tab)
        self.assertIn("Chạy đợt đo", self.tab)

    def test_form_controls_have_labels(self):
        for control in ("lab-fault", "lab-runs", "lab-remediate"):
            self.assertIn('id="' + control + '"', self.tab)
        self.assertIn('for="lab-fault"', self.tab)
        self.assertIn('for="lab-runs"', self.tab)
        self.assertIn('min="1"', self.tab)
        self.assertIn('id="lab-faults"', self.tab)

    def test_confirm_step_progress_and_stop(self):
        for element_id in ("btn-lab-start", "lab-confirm", "btn-lab-go", "btn-lab-stop", "lab-bar", "lab-steps", "lab-log"):
            self.assertIn('id="' + element_id + '"', self.tab)
        self.assertIn('role="progressbar"', self.tab)
        self.assertIn('aria-live="polite"', self.tab)


class TestBehaviour(Base):
    def test_hidden_unless_admin_and_server_says_lab_mode(self):
        body = self.fn("refreshLab")
        self.assertIn('"/api/lab"', body)
        self.assertIn("ME.role", body)
        self.assertIn("404", body)
        self.assertIn("refreshLab(", self.fn("refreshMeasure"))

    def test_start_and_stop_go_to_the_server_with_confirmation(self):
        go = self.fn("labGo")
        self.assertIn('"/api/lab/start"', go)
        self.assertIn("confirm: true", go)
        self.assertIn('"/api/lab/stop"', self.fn("labStop"))

    def test_milestones_are_written_out(self):
        body = self.fn("labSteps")
        for words in ("Đã gây lỗi", "Phát hiện sau", "Tự sửa xong sau", "Đã khôi phục"):
            self.assertIn(words, body)

    def test_polls_faster_while_a_job_runs(self):
        self.assertIn("setTimeout(", self.fn("renderLab"))

    def test_audit_explains_the_new_entries(self):
        self.assertIn('"ĐO LƯỜNG BẮT ĐẦU"', self.html)
        self.assertIn('"ĐO LƯỜNG DỪNG"', self.html)

    def test_no_raw_html(self):
        self.assertNotIn("innerHTML", self.html)


if __name__ == "__main__":
    unittest.main()

"""Ngày 42: tab Đo lường chia thành các mục con, mỗi lúc chỉ hiện một mục (giống tab Thao tác, Kiểm toán).

  Kết quả           các con số tổng và một câu tóm tắt
  Theo loại lỗi     thẻ lỗi, gom theo thiết bị: Router, Switch, Máy trạm
  Gây lỗi để đo     chỉ hiện khi có chế độ lab (Ngày 41)
  Lịch sử các lần đo bảng chi tiết có lọc theo loại lỗi
"""
import re
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")
        cls.tab = cls.html[cls.html.index('id="tab-measure"'):cls.html.index('id="tab-audit"')]

    def fn(self, name):
        m = re.search(r"function " + name + r"\(.*?\n\}", self.html, re.S)
        self.assertIsNotNone(m, name)
        return m.group(0)

    def pane(self, view):
        start = self.tab.index('data-msview="' + view + '"')
        nxt = [self.tab.find('data-msview="', start + 1)]
        end = min([i for i in nxt if i > 0] or [len(self.tab)])
        return self.tab[start:end]


class TestSubnav(Base):
    def test_four_sections_in_a_tablist(self):
        nav = self.tab[self.tab.index('id="ms-subnav"'):]
        nav = nav[:nav.index("</div>")]
        self.assertIn('role="tablist"', self.tab[self.tab.rindex("<", 0, self.tab.index('id="ms-subnav"')):self.tab.index('id="ms-subnav"') + 80])
        for view, text in (("result", "Kết quả"), ("faults", "Theo loại lỗi"), ("lab", "Gây lỗi để đo"),
                           ("history", "Lịch sử các lần đo")):
            self.assertIn('data-view="' + view + '"', nav)
            self.assertIn(text, nav)

    def test_the_lab_section_button_starts_hidden(self):
        start = self.tab.index('data-view="lab"')
        tag = self.tab[self.tab.rindex("<", 0, start):self.tab.index(">", start)]
        self.assertIn("hidden", tag)

    def test_each_part_sits_in_its_own_section(self):
        self.assertIn('id="ms-kpis"', self.pane("result"))
        self.assertIn('id="ms-scope"', self.pane("result"))
        self.assertIn('id="ms-faults"', self.pane("faults"))
        self.assertIn('id="ms-lab"', self.pane("lab"))
        self.assertIn('id="ms-table"', self.pane("history"))

    def test_choosing_a_section_shows_only_that_one_and_survives_reload(self):
        body = self.fn("msChooseView")
        self.assertIn("aria-selected", body)
        self.assertIn("data-msview", body)
        self.assertIn("replaceState", body)                # #measure/faults giữ được khi tải lại trang
        self.assertIn('"measure"', self.fn("applyHashView"))

    def test_jumping_to_the_runs_of_one_fault_opens_the_history_section(self):
        self.assertIn('msChooseView("history")', self.fn("showFaultRuns"))


class TestReadable(Base):
    def test_result_section_opens_with_one_plain_sentence(self):
        body = self.fn("msHeadline")
        self.assertIn("lần gây lỗi thật", body)
        self.assertIn("msHeadline(", self.fn("renderMeasure"))
        self.assertIn('id="ms-headline"', self.pane("result"))

    def test_cards_are_grouped_by_device(self):
        self.assertIn("GROUP_VN", self.html)
        for word in ("Router", "Switch", "Máy trạm"):
            self.assertIn('"' + word, self.html[self.html.index("var GROUP_VN"):][:200])
        self.assertIn("p.group", self.fn("renderMeasure"))

    def test_card_title_is_the_plain_label_and_technical_name_is_small(self):
        card = self.fn("faultCard")
        self.assertIn("p.label", card)
        self.assertIn("p.description", card)

    def test_card_explains_detect_only_runs_and_few_samples(self):
        card = self.fn("faultCard")
        self.assertIn("p.detect_only", card)
        self.assertIn("chỉ đo phát hiện", card)
        self.assertIn("p.few", card)
        self.assertIn("Ít mẫu", card)


class TestLabClock(Base):
    def test_a_live_clock_counts_seconds_since_the_fault(self):
        self.assertIn('id="lab-clock"', self.tab)
        body = self.fn("labTick")
        self.assertIn("Date.now()", body)
        self.assertIn("injected_at", body)
        self.assertIn("setInterval(", self.html[self.html.index("function renderLab"):])

    def test_one_run_is_reported_without_the_word_median(self):
        body = self.fn("labResultText")
        self.assertIn('job.kind === "single"', body)
        self.assertIn("Phát hiện sau", body)


if __name__ == "__main__":
    unittest.main()

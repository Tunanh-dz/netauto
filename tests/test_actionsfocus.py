"""Ngày 43: tab Thao tác gọn lại để tập trung vào việc đang làm.

- Trên cùng chỉ còn MỘT dòng trạng thái: số thiết bị khớp intent và các trạng thái vận hành (giám sát, tự sửa,
  bảo trì, intent, thay đổi gần nhất).
- Danh sách thiết bị chỉ hiện thiết bị LỆCH; khi mọi thiết bị khớp thì ẩn, bấm "Xem từng thiết bị" mới mở.
- Thẻ "Cần làm" chỉ xuất hiện khi thật sự có việc (sự cố, bảo trì, cầu chì); không có việc thì không chiếm chỗ.
- Mục con mở sẵn: mục dùng lần trước; khi vào tab mà có việc cần duyệt thì tự mở Đồng bộ thiết bị.
"""
import re
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")
        start = cls.html.index('id="tab-actions"')
        cls.tab = cls.html[start:cls.html.index("</main>", start)]
        cls.top = cls.tab[:cls.tab.index('id="act-subnav"')]

    def fn(self, name):
        m = re.search(r"function " + name + r"\(.*?\n\}", self.html, re.S)
        self.assertIsNotNone(m, name)
        return m.group(0)

    def tag(self, element_id):
        i = self.tab.index('id="' + element_id + '"')
        return self.tab[self.tab.rindex("<", 0, i):self.tab.index(">", i)]


class TestOneStatusLine(Base):
    def test_the_three_big_blocks_became_one_line(self):
        self.assertIn('id="act-status"', self.top)
        self.assertNotIn('class="hubrow"', self.top)
        self.assertNotIn("<h2>Trạng thái vận hành</h2>", self.top)
        for element_id in ("act-fleet-sum", "act-facts"):
            self.assertIn('id="' + element_id + '"', self.top[self.top.index('id="act-status"'):])

    def test_facts_still_cover_the_same_things(self):
        body = self.fn("renderFacts")
        for word in ("Giám sát", "Cầu chì tự sửa", "Bảo trì", "Intent đang dùng", "Thay đổi gần nhất"):
            self.assertIn(word, body)
        self.assertIn("!w.closed_at", body)                           # cửa sổ đã đóng, đang ân hạn thì không ghi là đang mở

class TestOnlyDevicesThatNeedAttention(Base):
    def test_device_list_starts_hidden_behind_a_toggle(self):
        self.assertIn("hidden", self.tag("act-fleet"))
        btn = self.tag("btn-act-devices")
        self.assertIn('aria-controls="act-fleet"', btn)
        self.assertIn('aria-expanded="false"', btn)

    def test_matching_devices_are_left_out_unless_asked(self):
        body = self.fn("renderFleet")
        self.assertIn("hub.showAll", body)
        self.assertRegex(body, r'tone === "ok" && !hub\.showAll')
        self.assertIn("box.hidden", body)
        self.assertIn("Chi tiết", body)
        self.assertIn("aria-expanded", body)


class TestTodoOnlyWhenNeeded(Base):
    def test_todo_card_starts_hidden(self):
        self.assertIn("hidden", self.tag("act-todo"))
        self.assertIn('id="act-sugg"', self.tab[self.tab.index('id="act-todo"'):])

    def test_nothing_to_do_means_no_card(self):
        body = self.fn("renderSuggestions")
        self.assertIn('s.tone !== "ok"', body)
        self.assertIn('$("act-todo").hidden', body)


class TestOpensWhereTheWorkIs(Base):
    def test_entering_the_tab_with_something_to_approve_opens_sync(self):
        body = self.fn("refreshActionsHub")
        self.assertIn("hub.entered", body)
        self.assertIn('actChoose("plan")', body)
        self.assertIn('"approve"', self.fn("needsSync"))
        self.assertIn("hub.entered = false", self.fn("showTab"))


if __name__ == "__main__":
    unittest.main()

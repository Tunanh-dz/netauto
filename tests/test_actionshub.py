"""Ngày 39 (giao diện mới, bước 2): tab Thao tác thành Trung tâm điều khiển.

Trên cùng: thiết bị theo loại (khớp hay lệch), việc nên làm (hệ thống tự đề xuất), trạng thái vận hành.
Dưới: ba việc - Thay đổi mạng (thêm phòng ban, nạp tệp intent), Đồng bộ thiết bị (kế hoạch dạng bảng), Bảo trì.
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

    def fn(self, name):
        m = re.search(r"function " + name + r"\(.*?\n\}", self.html, re.S)
        self.assertIsNotNone(m, name)
        return m.group(0)


class TestHubTop(Base):
    def test_page_has_a_title_and_a_one_line_purpose(self):
        self.assertRegex(self.html, r'actions: \["Thay đổi mạng", "[^"]{20,}"\]')

    def test_devices_by_role_suggestions_and_facts(self):
        for element_id in ("act-fleet", "act-sugg", "act-facts"):
            self.assertIn(f'id="{element_id}"', self.tab)

    def test_fleet_groups_devices_by_role_with_words(self):
        body = self.fn("renderFleet")
        for word in ("Router", "Switch", "Máy trạm", "Khớp"):
            self.assertIn(word, body)

    def test_fleet_says_where_its_state_comes_from(self):
        body = self.fn("renderFleet")
        self.assertIn("Theo giám sát", body)           # mặc định: từ sự cố đang mở
        self.assertIn("Theo lần xem trước", body)      # sau khi xem trước toàn mạng: từ kế hoạch

    def test_suggestions_cover_every_label(self):
        body = self.fn("buildSuggestions")
        for label in ("approve", "auto", "human", "symptom"):
            self.assertIn(f'"{label}"', body)
        self.assertIn("maintenance", body)

    def test_hub_refreshes_without_touching_the_forms(self):
        self.assertIn("actions: refreshActionsHub", self.html)
        body = self.fn("refreshActionsHub")
        for form_id in ("dp-name", "in-text", "mt-reason"):
            self.assertNotIn(form_id, body)


class TestThreeJobs(Base):
    def subnav(self):
        return self.tab.split('id="act-subnav"')[1].split("</div>")[0]

    def test_three_jobs_named_for_what_people_want_to_do(self):
        nav = self.subnav()
        self.assertEqual(re.findall(r'data-sub="(\w+)"', nav), ["dept", "dept", "dept", "plan", "maint"])
        for name in ("Thêm, xóa phòng ban", "Sửa mạng đang vận hành", "Thiết kế mạng mới", "Đồng bộ thiết bị", "Bảo trì"):
            self.assertIn(name, nav)

    def test_change_network_offers_two_ways(self):
        for mode in ("add", "intent", "design"):
            self.assertRegex(self.tab, rf'<div class="modepane" data-mode="{mode}"')
            self.assertRegex(self.subnav(), rf'data-sub="dept" data-mode="{mode}"')
        add = re.search(r'<div class="modepane" data-mode="add".*?<!-- /mode -->', self.tab, re.S).group(0)
        self.assertIn('id="dp-name"', add)
        intent = re.search(r'<div class="modepane" data-mode="intent".*?<!-- /mode -->', self.tab, re.S).group(0)
        self.assertIn('id="in-text"', intent)

    def test_an_old_saved_choice_of_the_intent_tab_still_lands_somewhere_sensible(self):
        self.assertIn('"intent"', self.fn("initActionNav"))


class TestSyncTable(Base):
    def pane(self):
        return re.search(r'<div class="subpane" data-sub="plan"[^>]*>(.*?)<!-- /subpane -->', self.tab, re.S).group(1)

    def test_preview_asks_for_structured_data(self):
        self.assertIn("structured: true", self.fn("runPlan"))

    def test_result_is_a_verdict_and_a_table_not_raw_text(self):
        pane = self.pane()
        for element_id in ("act-verdict", "act-plan", "act-applybar"):
            self.assertIn(f'id="{element_id}"', pane)
        self.assertRegex(pane, r'<details[^>]*>\s*<summary>[^<]*</summary>\s*<pre class="out" id="act-out"')

    def test_items_are_described_in_words(self):
        kinds = re.search(r"var KIND_TEXT = \{(.*?)\};", self.html, re.S).group(1)
        for kind in ("addr", "vlan-trunk", "vlan-access", "vlan-extra", "subif", "ospf", "default-route", "device"):
            self.assertRegex(kinds, rf'"{kind}":')

    def test_apply_is_offered_only_when_something_can_be_added(self):
        body = self.fn("renderPlan")
        self.assertIn("summary.add", body)
        self.assertIn('"act-applybar"', body)

    def test_changing_the_device_drops_the_old_preview(self):
        self.assertIn('$("act-node").addEventListener("change", planReset)', self.html)

    def test_matching_devices_fold_into_one_row(self):
        self.assertIn("thiết bị khác khớp intent", self.fn("renderPlan"))

    def test_device_list_shows_which_devices_have_incidents(self):
        self.assertIn("sự cố", self.fn("fillPlanNodes"))


if __name__ == "__main__":
    unittest.main()

"""Ngày 66: tab Cấu hình (xem, tìm, đối chiếu với intent) và tab DHCP/DNS. Chỉ xem; không tự nghĩ ra kết luận hay ngưỡng."""
import re
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")

    def fn(self, name):
        return re.search(r"function " + name + r"\(.*?\n\}", self.html, re.S).group(0)


class TestConfigInspector(Base):
    def test_the_verdict_comes_from_the_plan_not_from_comparing_text(self):
        self.assertIn('postJSON("/api/plan"', self.fn("cfCompare"))
        self.assertIn("p.items", self.fn("cfRenderDiff"))

    def test_every_plan_action_has_a_word(self):
        states = re.search(r"var CF_STATE = \{(.*?)\};", self.html).group(1)
        for action in ("ok", "add", "remove", "blocked", "unknown"):
            self.assertRegex(states, r"\b" + action + r": \[")

    def test_viewer_sees_unknown_and_no_button(self):
        self.assertIn('ME.role === "viewer"', self.fn("cfSync"))
        self.assertIn('ME.role !== "viewer"', self.fn("cfRenderDiff"))

    def test_blocks_can_be_copied_enlarged_and_searched(self):
        body = self.fn("cfSection")
        for text in ("copyButton", "cfFull", "cfPaint"):
            self.assertIn(text, body)
        self.assertIn('id="cf-q"', self.html)

    def test_colouring_never_changes_the_text(self):
        body = self.fn("cfLine")
        self.assertIn("text.slice(i, j)", body)
        self.assertNotIn("replace(", body)

    def test_devices_are_picked_from_a_searchable_list(self):
        """Ngày 66b: hàng nút không chịu nổi khi có nhiều thiết bị."""
        self.assertIn('aria-haspopup="listbox"', self.html)
        self.assertIn("n.group", self.fn("cfPickHits"))
        for key in ("ArrowDown", "Enter", "Escape"):
            self.assertIn(key, self.fn("initConfigPicker"))
        self.assertNotIn('"cfdev"', self.html)

    def test_the_line_diff_is_only_for_frr(self):
        self.assertIn("running-config", self.fn("cfFrrDiff"))
        self.assertIn("frrBlocks", self.fn("cfFrrDiff"))

    def test_refresh_does_not_disturb_the_reader(self):
        self.assertIn("getSelection", self.fn("refreshConfig"))
        self.assertIn("scrollTop", self.fn("cfPatch"))


class TestDhcpPage(Base):
    def test_alerts_come_from_open_incidents(self):
        self.assertIn("/api/events?state=open", self.fn("refreshDhcp"))
        self.assertIn("!x.closed_at", self.fn("dhcpAlerts"))

    def test_no_made_up_threshold_for_pools(self):
        self.assertNotRegex(self.fn("renderDhcpTables"), r"pct\s*[<>]")

    def test_dns_wording_does_not_claim_more_than_was_checked(self):
        self.assertIn("Có trả lời", self.fn("renderDhcp"))
        self.assertIn("chưa phải kết quả tra từng tên", self.html)

    def test_unknown_before_the_first_scan(self):
        self.assertIn("Chưa rõ", self.fn("renderDhcp"))

    def test_free_addresses_and_search(self):
        self.assertIn("p.size - p.used", self.fn("renderDhcpTables"))
        self.assertIn('id="dh-q"', self.html)


if __name__ == "__main__":
    unittest.main()

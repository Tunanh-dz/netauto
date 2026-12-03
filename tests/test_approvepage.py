"""Ngày 40: trên trang - cột rủi ro, phạm vi ảnh hưởng, hộp xác nhận theo mức rủi ro, nút Duyệt và gỡ."""
import re
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")

    def fn(self, name):
        m = re.search(r"function " + name + r"\(.*?\n\}", self.html, re.S)
        self.assertIsNotNone(m, name)
        return m.group(0)


class TestRiskInTable(Base):
    def test_table_has_a_risk_column_with_words(self):
        body = self.fn("renderPlan")
        self.assertIn('"Rủi ro"', body)
        self.assertIn("riskBadge(", self.fn("itemRow"))
        self.assertIn("label", self.fn("riskBadge"))       # chữ Thấp/Trung bình/Cao, không chỉ màu

    def test_each_item_names_the_flows_it_touches(self):
        body = self.fn("itemRow")
        self.assertIn("Ảnh hưởng", body)
        self.assertIn("Không luồng đo nào", body)


class TestApproveFlow(Base):
    def test_removal_is_approved_per_device(self):
        body = self.fn("renderPlan")
        self.assertIn("Duyệt và áp dụng", body)
        self.assertIn("goPlan(", body)                     # cả mạng: dẫn sang từng thiết bị để duyệt

    def test_dialog_is_a_real_modal(self):
        start = self.html.index('id="risk-dialog"')
        tag = self.html[self.html.rindex("<", 0, start):self.html.index(">", start)]
        self.assertIn('role="dialog"', tag)
        self.assertIn('aria-modal="true"', tag)
        self.assertIn("aria-labelledby=", tag)

    def test_high_risk_needs_the_device_name_typed(self):
        self.assertIn('id="risk-confirm-input"', self.html)
        body = self.fn("openRiskDialog")
        self.assertIn('"high"', body)
        self.assertIn("confirm_word", body)

    def test_confirmation_is_sent_to_the_server_not_only_checked_here(self):
        body = self.fn("confirmApply")
        self.assertIn("confirm_text", body)
        self.assertIn("prune", body)
        self.assertIn("confirm: true", body)

    def test_escape_closes_the_dialog_and_focus_goes_back(self):
        body = self.fn("closeRiskDialog")
        self.assertIn(".focus()", body)
        self.assertIn('"Escape"', self.html)

    def test_how_to_fix_panel_offers_approval_on_the_web(self):
        body = self.fn("renderAdvice")
        self.assertIn("Duyệt và gỡ trên web", body)
        self.assertIn("goPlan(", body)

    def test_temporary_command_hint_is_gone_from_the_table(self):
        self.assertNotIn("Tạm thời: python3 -m netauto.apply", self.html)


if __name__ == "__main__":
    unittest.main()

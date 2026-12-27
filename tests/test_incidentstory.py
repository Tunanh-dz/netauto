"""Ngày 64: một sự cố kể theo 4 bước, trang Sự cố dễ tìm và dễ quét.

Nguyên tắc: chỉ dùng dữ liệu đã ghi. Bước nào không đo riêng thì nói là không đo, không báo đạt khi chưa kiểm chứng."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "src" / "netauto" / "static" / "index.html"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")

    def fn(self, name):
        return re.search(r"function " + name + r"\(.*?\n\}", self.html, re.S).group(0)


class TestFourSteps(Base):
    def test_the_four_steps_in_order(self):
        body = self.fn("storySteps")
        at = [body.index('"' + name + '"') for name in ("Phát hiện", "Phân tích nguyên nhân", "Khắc phục", "Kiểm chứng")]
        self.assertEqual(at, sorted(at))

    def test_a_run_without_result_is_never_shown_as_passed(self):
        body = self.fn("storySteps")
        running = body[body.index("!e.fix.finished_at"):body.index('e.fix.outcome === "fixed"')]
        self.assertIn("Đang kiểm chứng", running)
        self.assertNotIn('"Đạt"', running)

    def test_passed_needs_every_flow_to_be_up(self):
        self.assertIn('full ? "Đạt" : "Đúng cấu hình, luồng chưa thông hết"', self.fn("storySteps"))

    def test_time_between_steps_is_measured_or_said_not_measured(self):
        self.assertIn("e.fix.started_at", self.fn("storySteps"))
        self.assertIn('x.gap || "không đo"', self.fn("storyPanel"))

    def test_rolled_back_run_does_not_look_like_a_repair(self):
        self.assertIn("sau khi hoàn tác", self.fn("storyPanel"))

    def test_cause_tree_and_terminal(self):
        self.assertIn("hitNodes(e)", self.fn("causeTree"))
        self.assertIn('chip("root"', self.fn("causeTree"))
        body = self.fn("terminal")
        self.assertIn("copyButton", body)
        self.assertIn("Xem đầu ra", body)

    def test_links_to_its_audit_entry_and_can_be_printed(self):
        body = self.fn("storyPanel")
        self.assertIn('"#audit/" + aid', body)
        self.assertIn("printStory", body)
        self.assertIn("auState.focus = id", self.fn("applyHashView"))

    def test_the_apply_output_still_has_the_shape_the_page_reads(self):
        source = "".join((ROOT / "src" / "netauto" / name).read_text(encoding="utf-8") for name in ("apply.py", "plan.py", "remediation.py"))
        for marker in ("ĐO TRƯỚC KHI ÁP DỤNG", "KIỂM CHỨNG", "không luồng nào xấu đi", "TỪ CHỐI áp dụng"):
            self.assertIn(marker, source)


class TestFindingIncidents(Base):
    def test_search_understands_id_and_exact_vlan(self):
        body = self.fn("searchHit")
        self.assertIn("e.impact.vlans.indexOf(Number(vlan[1]))", body)
        self.assertIn("e.symptoms", body)

    def test_typing_survives_the_automatic_refresh(self):
        self.assertIn("data-built", self.fn("buildHistoryFilters"))

    def test_time_ranges_and_the_server_limit_are_honest(self):
        for text in ("24h", "7 ngày", "30 ngày"):
            self.assertIn('"' + text + '"', self.fn("buildHistoryFilters"))
        self.assertIn("EVENTS_MAX = 300", self.html)
        self.assertIn("Máy chủ chỉ trả", self.fn("renderHistoryRows"))

    def test_page_sizes(self):
        self.assertIn("[10, 25, 50]", self.fn("pager"))

    def test_csv_exports_all_matches_and_blocks_formulas(self):
        self.assertIn("downloadCsv(hits)", self.fn("renderHistoryRows"))
        self.assertIn("/^[=+\\-@]/", self.fn("csvCell"))


class TestCards(Base):
    def test_no_arrow_without_something_to_compare(self):
        self.assertIn("chưa so được", self.fn("trendBadge"))
        self.assertIn("covered", self.fn("renderHistoryKpis"))

    def test_each_card_explains_itself(self):
        self.assertIn('infoTip("Giải thích: " + label, help)', self.fn("renderHistoryKpis"))

    def test_breakdown_of_how_incidents_ended(self):
        for text in ("Tự sửa", "Không ghi nhận thao tác", "Can thiệp tay", "Chưa rõ"):
            self.assertIn(text, self.fn("renderHistoryKpis"))


class TestListAtAGlance(Base):
    def test_only_the_two_severities_that_exist(self):
        body = self.fn("sevPill")
        self.assertIn("Nghiêm trọng", body)
        self.assertIn("Cảnh báo", body)

    def test_resolved_only_when_closed_and_the_run_has_finished(self):
        body = self.fn("statusOf")
        self.assertLess(body.index("!e.fix.finished_at"), body.index('return "resolved"'))
        self.assertIn('e.open ? "fixing" : "checking"', body)

    def test_columns_can_be_sorted_and_say_so(self):
        body = self.fn("sortHeads")
        self.assertIn("aria-sort", body)
        self.assertIn("data-sort", body)

    def test_loading_error_and_empty_are_all_said(self):
        self.assertIn("Không tải được danh sách sự cố", self.fn("refreshIncidents"))
        self.assertIn("Thử lại", self.fn("storyPanel"))
        self.assertIn("Đang tải chi tiết", self.fn("storyPanel"))
        self.assertIn("Không có sự cố nào khớp", self.fn("renderHistoryRows"))


class TestSystemAndAiAreApart(Base):
    def test_ai_is_labelled_as_reference_only(self):
        self.assertIn("Ý kiến AI, chỉ để tham khảo", self.fn("storyPanel"))
        self.assertIn("Kết luận của hệ thống", self.fn("storySteps"))

    def test_command_result_and_service_recovery_are_separate_rows(self):
        body = self.fn("storySteps")
        for text in ("Kết quả chạy lệnh", "Dịch vụ", "Chưa hồi phục hết", "DHCP/DNS", "Thực tế so với intent"):
            self.assertIn(text, body)


if __name__ == "__main__":
    unittest.main()

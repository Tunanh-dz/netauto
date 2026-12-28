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
        at = [body.index('name: "' + name + '"') for name in ("Phát hiện", "Phân tích", "Khắc phục", "Kiểm chứng")]
        self.assertEqual(at, sorted(at))

    def test_a_run_without_result_is_never_shown_as_passed(self):
        body = self.fn("storySteps")
        running = body[body.index("!e.fix.finished_at"):body.index('e.fix.outcome === "fixed"')]
        self.assertIn("Đang kiểm chứng", running)
        self.assertNotIn('"Đạt"', running)

    def test_passed_needs_every_flow_to_be_up(self):
        self.assertIn(': full ? "Đạt"', self.fn("storySteps"))
        self.assertIn(': "Đúng cấu hình, luồng chưa thông hết"', self.fn("storySteps"))
        self.assertNotIn('ver.tone = "ok"', self.fn("storySteps"))              # không có phép đo sau khi sửa thì không tô xanh

    def test_time_between_steps_is_measured_or_said_not_measured(self):
        self.assertIn("e.fix.started_at", self.fn("storySteps"))
        self.assertIn("if (x.gap)", self.fn("storyPanel"))                      # không đo được thì không ghi số nào

    def test_rolled_back_run_does_not_look_like_a_repair(self):
        self.assertIn("sau khi hoàn tác", self.fn("storySteps"))
        self.assertIn('/HOÀN TÁC CHƯA TRỌN/.test(rec.detail || "") ? "partial" : "undone"', self.fn("statusOf"))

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
        self.assertRegex(self.fn("trendBadge"), r"diff === null\) \{[^}]*none\.hidden = true")
        self.assertIn("covered", self.fn("renderHistoryKpis"))

    def test_each_card_explains_itself(self):
        self.assertIn('infoTip("Giải thích: " + label, help)', self.fn("renderHistoryKpis"))

    def test_breakdown_of_how_incidents_ended(self):
        for text in ("tự sửa", "thủ công", "không rõ nhờ đâu"):
            self.assertIn(text, self.fn("renderHistoryKpis"))

class TestListAtAGlance(Base):
    def test_only_the_two_severities_that_exist(self):
        body = self.fn("sevPill")
        self.assertIn("Nghiêm trọng", body)
        self.assertIn("Cảnh báo", body)

    def test_resolved_only_when_closed_and_the_run_has_finished(self):
        body = self.fn("statusOf")
        self.assertLess(body.index("!f.finished_at"), body.index('"fixed"'))
        self.assertIn('f.outcome === "fixed") return e.open ? "open" : rec ? fixedKind(rec.detail) : "fixedcfg"', body)
        self.assertLess(body.index('"fixed"'), body.index('return "held"'))

    def test_columns_can_be_sorted_and_say_so(self):
        body = self.fn("renderHistoryRows")
        for text in ("Mới nhất", "Kéo dài nhất", "Nghiêm trọng trước", "Tên thiết bị"):
            self.assertIn(text, body)
        self.assertIn('"aria-label", "Xếp theo"', body)

    def test_loading_error_and_empty_are_all_said(self):
        self.assertIn("Không tải được danh sách sự cố", self.fn("refreshIncidents"))
        self.assertIn("Thử lại", self.fn("storyPanel"))
        self.assertIn("Đang tải chi tiết", self.fn("storyPanel"))
        self.assertIn("Không có sự cố nào khớp", self.fn("renderHistoryRows"))


class TestSystemAndAiAreApart(Base):
    def test_ai_is_labelled_as_reference_only(self):
        # 28/12, lỗi 62: Random Forest có quyền hoãn nên không ghi "chỉ để tham khảo"; mỗi bên một ô, đúng vai trò
        body = self.fn("whoDecides")
        for text in ("Luật bốn tầng", "Random Forest", "Chính sách tự khắc phục", "Lưu lúc", "Không tính lại cho sự cố đã đóng."):
            self.assertIn(text, body)
        self.assertIn("Bộ thực thi", self.fn("storyPanel"))
        self.assertNotIn("chỉ để tham khảo\"", self.html)

    def test_a_flow_only_incident_never_claims_a_root_device(self):
        # lỗi 63: sự cố chỉ thấy ở luồng đo thì chưa biết thiết bị gốc
        body = self.fn("storySteps")
        self.assertIn('onlyFlow = e.category === "flow"', body)
        self.assertIn('onlyFlow ? "Chưa xác định thiết bị gốc"', body)
        self.assertNotIn("Đã tìm ra gốc", self.html)

    def test_a_link_to_an_old_incident_never_opens_another_one(self):
        self.assertIn("return openOldIncident(id)", self.fn("refreshIncidents"))
        body = self.fn("openOldIncident")
        self.assertIn('"/api/incidents/" + id + "/advice"', body)
        self.assertIn("Sự cố này cũ hơn", body)

    def test_a_flow_seen_slow_then_lost_counts_once(self):
        # #5723: hai luồng, mỗi luồng ghi hai lần, từng bị đếm thành bốn
        body = self.fn("hurtFlows")
        self.assertIn('f.src + ">" + f.dst', body)
        self.assertIn("o.lost = o.lost || f.lost", body)

    def test_confidence_is_rounded_in_one_place(self):
        # lỗi 61: 99.5% chỗ này, 100% chỗ kia
        self.assertNotIn("Math.round(a.confidence * 100)", self.html)
        for name in ("aiSentence", "whoDecides", "timeCard"):
            self.assertIn("pct1(", self.fn(name))

    def test_command_result_and_service_recovery_are_separate_rows(self):
        body = self.fn("storySteps")
        for text in ("Kết quả chạy lệnh", "Dịch vụ", "Chưa hồi phục hết", "DHCP/DNS", "Thực tế so với intent"):
            self.assertIn(text, body)


if __name__ == "__main__":
    unittest.main()

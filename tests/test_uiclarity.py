"""Ngày 63b: làm rõ chữ trên Tổng quan và Lịch sử sự cố. Số phải khớp backend; thiếu dữ liệu thì nói là chưa xác định."""
import re
import unittest
from pathlib import Path

from netauto import health

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")

    def fn(self, name):
        return re.search(r"function " + name + r"\(.*?\n\}", self.html, re.S).group(0)


class TestScoreTooltip(Base):
    def rule(self):
        text = re.search(r"var SCORE_RULE = \{(.*?)\};", self.html).group(1)
        return {k: int(v) for k, v in re.findall(r"(\w+): (\d+)", text)}

    def test_the_weights_are_exactly_the_backend_ones(self):
        w = self.rule()
        self.assertEqual((w["critical"], w["warning"], w["flows_down"], w["flows_degraded"], w["slow_ms"]),
                         (health.W_CRITICAL, health.W_WARNING, health.W_FLOW_DOWN, health.W_FLOW_DEGRADED, health.RTT_DEGRADED_MS))

    def test_the_grade_limits_are_exactly_the_backend_ones(self):
        w = self.rule()
        self.assertEqual([health.grade_of(x) for x in (w["good"], w["good"] - 1, w["watch"], w["watch"] - 1)],
                         ["TỐT", "CHÚ Ý", "CHÚ Ý", "NGUY HIỂM"])

    def test_it_opens_by_mouse_touch_and_keyboard(self):
        self.assertIn('id="score-help"', self.html)
        body = self.fn("initScoreTip")
        for event in ("mouseenter", "click", "Escape"):
            self.assertIn(event, body)


class TestFixState(Base):
    def test_the_four_states_asked_for(self):
        body = self.html[self.html.index("var STATUS = {"):self.html.index("function statusOf")]
        for text in ("Đang khắc phục", "Đã tự sửa và kiểm chứng", "Khắc phục thất bại", "Không thực hiện sửa"):
            self.assertIn('"' + text + '"', body)

    def test_success_comes_after_the_running_and_checking_steps(self):
        body = self.fn("statusOf")
        self.assertLess(body.index("!f.finished_at"), body.index('"fixed"'))
        flow = self.fn("flowResult")                                  # thay đổi mạng: chỉ "Đạt" khi máy chủ trả ok
        self.assertIn('if (d.ok) return setFlow(mode, 5, "ok", proof || "Đạt"', flow)
        self.assertIn("d.partial", flow)

class TestHowAnIncidentEnded(Base):
    def test_three_ways_and_an_honest_unknown(self):
        names = re.search(r"var HOW_NAME = \{(.*?)\};", self.html).group(1)
        for text in ("Tự động khắc phục", "Xử lý thủ công", "không ghi nhận thao tác khắc phục", "Chưa rõ nhờ đâu"):
            self.assertIn(text, names)

    def test_self_recovery_needs_the_absence_of_any_overlapping_work(self):
        body = self.fn("closedBy")
        self.assertLess(body.index("e.other_fixes"), body.index('return "self"'))
        self.assertIn('return "unknown"', body[body.index("e.other_fixes"):body.index('return "self"')])

    def test_manual_needs_evidence_from_the_audit_log_or_a_measurement(self):
        self.assertIn("/api/audit", self.fn("loadHands"))
        self.assertIn("/api/injections", self.fn("loadHands"))
        self.assertIn("hands.audit.some", self.fn("closedBy"))

    def test_without_the_log_it_does_not_guess(self):
        body = self.fn("closedBy")
        self.assertLess(body.index("!hands.audit"), body.index('return "self"'))

    def test_the_page_says_what_self_recovery_really_means(self):
        self.assertIn("không ghi nhận thao tác khắc phục", self.fn("buildHistoryFilters"))


class TestMapFits(Base):
    def test_one_height_for_the_box_and_the_drawing(self):
        h = re.search(r"NET_H = (\d+)", self.html).group(1)
        self.assertIn("#net { position: relative; height: %spx;" % h, self.html)
        self.assertLessEqual(int(h), 470)

    def test_detail_is_scrolled_into_view_on_narrow_screens(self):
        self.assertIn("scrollIntoView", self.fn("pickNet"))


if __name__ == "__main__":
    unittest.main()

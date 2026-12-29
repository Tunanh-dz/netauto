"""Giao diện chính thức 29/12: font trong máy, một thang chữ, biểu đồ không che chỗ thiếu số đo, số chốt tách khỏi số mới."""
import base64
import re
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "src" / "netauto" / "static"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")
        cls.login = (STATIC / "login.html").read_text(encoding="utf-8")
        cls.css = re.sub(r"base64,[A-Za-z0-9+/=]+", "", cls.html.split("<style>", 1)[1].split("</style>", 1)[0])

    def fn(self, name):
        m = re.search(r"^function " + name + r"\(.*?^}", self.html, re.S | re.M)
        self.assertIsNotNone(m, name)
        return m.group(0)


class TestFonts(Base):
    def test_fonts_are_embedded_and_match_the_files_with_their_license(self):
        for page in (self.html, self.login):
            blobs = re.findall(r"base64,([A-Za-z0-9+/=]+)\) format\('woff2'\)", page)
            files = {(STATIC / "fonts" / f).read_bytes() for f in ("Inter-NetAuto.woff2", "RobotoMono-latin.woff2", "RobotoMono-vietnamese.woff2")}
            self.assertTrue(blobs)
            for b in blobs:
                self.assertIn(base64.b64decode(b), files)
            self.assertNotIn("Hanken", page)
            self.assertNotRegex(page, r"https?://[^\"' )]*(woff|fonts)")
        for f in ("OFL-Inter.txt", "OFL-RobotoMono.txt"):
            self.assertIn("SIL Open Font License", (STATIC / "fonts" / f).read_text(encoding="utf-8"))

    def test_one_type_scale_and_two_families(self):
        sizes = set(re.findall(r"font-size: *([0-9.]+)px", self.css))
        self.assertLessEqual(sizes, {"11.5", "12", "13", "14", "15", "18", "22", "26", "34"})
        self.assertNotRegex(self.css, r"font-weight: *(650|700|750|800)")
        self.assertNotIn("system-ui, sans-serif;\n  svg", self.css)


class TestHonestData(Base):
    def test_no_prototype_data_in_the_product(self):
        for page in (self.html, self.login):
            for word in ("window.MAU", "parent.MAU", "binhthuong.json", "coloi.json", "Bản mẫu", "bản mẫu để xem", "Zzphong"):
                self.assertNotIn(word, page)

    def test_missing_measurements_are_drawn_as_missing(self):
        self.assertIn("gapsOf(pts, from, to, far)", self.fn("lineChart"))
        self.assertIn("gapBand", self.fn("drawTimeline"))
        self.assertIn("EVENTS_MAX", self.fn("hourBars"))          # máy chủ chỉ trả 300 sự cố: giờ không phủ không được vẽ là 0

    def test_a_lost_flow_is_not_shown_with_its_old_rtt(self):
        body = self.fn("drawFlows")
        self.assertIn('"Gần nhất"', body)
        self.assertIn('=== null ? "mất"', body)
        self.assertNotIn('"Hiện tại"', body)

    def test_ports_are_unknown_when_monitoring_stopped(self):
        self.assertIn("staleInfo()", self.fn("cfHero"))

    def test_a_cut_axis_still_says_the_real_value(self):
        body = self.fn("swarm")
        self.assertIn("Nằm ngoài thang đang vẽ", body)
        self.assertIn("over.push(v)", body)

    def test_two_denominators_of_the_self_fix_page(self):
        body = self.fn("renderFixes")
        self.assertIn('"Có chạy lệnh sửa: " + tried.length', body)
        self.assertIn('ok + "/" + tried.length', body)
        self.assertIn('"Không chạy lệnh: " + (all.length - tried.length)', body)

    def test_help_button_does_not_cover_the_words_next_to_it(self):
        self.assertRegex(self.css, r"\.fxhead \.muted \{ display: inline-flex;")
        self.assertIn('" đạt trọn"', self.fn("renderFixes"))

    def test_new_runs_are_told_apart_from_the_sealed_ones(self):
        self.assertIn('var MS_SEAL = "2026-12-28T04:11:21+07:00"', self.html)
        self.assertIn("sealText(d)", self.fn("renderMeasure"))
        self.assertIn("afterSeal(r)", self.fn("renderMeasureTable"))

    def test_monitoring_does_not_claim_config_was_compared(self):
        self.assertIn('fresh ? " thiết bị khớp intent" : " thiết bị không có sự cố"', self.fn("renderFleet"))
        self.assertNotIn("khớp intent", self.fn("renderOverviewKpis"))


    def test_affected_devices_are_not_called_broken(self):
        self.assertIn('n.root ? "Có lỗi, "', self.fn("renderFleet"))
        self.assertIn("nodeState(n, net.data)", self.fn("renderOverviewKpis"))
        self.assertIsNone(re.search(r"nodeState\(n\)", self.html))         # thiếu đối số thứ hai thì trang vỡ đúng lúc có sự cố

    def test_a_weak_opinion_says_it_was_not_used(self):
        self.assertIn("v.confidence < .6", self.fn("whoDecides"))

    def test_an_empty_log_is_not_called_valid(self):
        self.assertIn('d.summary.total ? "Chuỗi băm hợp lệ" : "Chưa có bản ghi nào để kiểm"', self.fn("renderAudit"))


class TestRoles(Base):
    def test_four_roles_in_the_analysis_step(self):
        body = self.fn("whoDecides")
        for t in ("Luật bốn tầng", "Random Forest", "Chính sách tự khắc phục", "Bộ thực thi"):
            self.assertIn(t, body)

    def test_the_stored_result_text_is_not_changed(self):
        self.assertIn("opt.value = o[0]", self.fn("renderAudit"))        # bộ lọc vẫn so theo chữ gốc trong bản ghi


if __name__ == "__main__":
    unittest.main()

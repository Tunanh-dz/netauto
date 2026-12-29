"""Ngày 63: Tổng quan mới. Bấm được vào thiết bị và đường nối; không báo thành công khi chưa kiểm chứng xong."""
import re
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")

    def fn(self, name):
        return re.search(r"function " + name + r"\(.*?\n\}", self.html, re.S).group(0)


class TestPickingThings(Base):
    def test_devices_and_links_are_real_buttons(self):
        body = self.fn("drawNet")
        self.assertEqual(body.count('b.type = "button"'), 2)
        self.assertEqual(body.count("aria-label"), 2)
        self.assertEqual(body.count("pickNet(key)"), 2)

    def test_detail_shows_what_was_measured(self):
        body = self.fn("netRows")
        for text in ("Địa chỉ IP", "Interface", "VLAN liên quan", "VLAN đi qua", "VLAN đang đứt", "Cập nhật gần nhất"):
            self.assertIn(text, body)

    def test_missing_numbers_are_said_not_invented(self):
        self.assertGreaterEqual(self.fn("netRows").count("Chưa có số liệu"), 4)

    def test_escape_closes_the_detail(self):
        self.assertIn('"Escape"', self.fn("initNet"))

    def test_the_picture_is_kept_when_nothing_changed(self):
        self.assertIn("if (sig === net.sig) return;", self.fn("drawNet"))


class TestNoSuccessBeforeVerification(Base):
    def test_success_needs_a_finish_time_and_the_outcome_fixed(self):
        body = self.fn("fixPhase")
        self.assertLess(body.index("if (!r.finished_at)"), body.index('"done"'))
        self.assertIn('r.outcome === "fixed"', body)

    def test_a_run_without_result_is_fixing_or_checking(self):
        self.assertIn('s.headline.open ? "fix" : "check"', self.fn("fixPhase"))

    def test_the_banner_does_not_say_normal_while_checking(self):
        self.assertIn("đang kiểm chứng", self.fn("renderHero"))

    def test_the_map_loads_only_on_the_overview(self):
        self.assertIn('name === "overview" ? refreshNet()', self.fn("refresh"))


class TestLook(Base):
    def test_dark_is_the_default_and_the_choice_is_kept(self):
        body = self.fn("initTheme")
        self.assertIn('getItem("netauto-theme") || "light"', body)

    def test_text_on_accent_uses_a_token(self):
        self.assertNotRegex(self.html, r"background: var\(--(accent|bad)\);[^}]*color: #fff")

    def test_viewer_does_not_get_the_add_department_button(self):
        self.assertNotIn("Thêm phòng ban", self.fn("renderHero"))     # 28/12: khi có sự cố, dải đầu trang chỉ dẫn tới sự cố

    def test_login_page_follows_the_same_choice(self):
        login = (STATIC / "login.html").read_text(encoding="utf-8")
        self.assertIn("netauto-theme", login)
        self.assertNotIn("innerHTML", login)


if __name__ == "__main__":
    unittest.main()

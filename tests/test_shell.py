"""Ngày 38 (giao diện mới, bước 1): khung trang kiểu doanh nghiệp.

Thanh bên trái chia nhóm theo công việc (Giám sát, Vận hành, Đánh giá, Quản trị), thanh trên cùng có
đường dẫn trang + trạng thái + tài khoản. Màu lấy từ bộ token (sáng và tối), không viết cứng trong thành phần.
"""
import re
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"

GROUPS = [("Quản lý cấu hình", ["actions", "config"]),
          ("Giám sát mạng", ["charts", "dhcp"]),
          ("Quản lý sự cố", ["incidents", "fixes"]),
          ("Thực nghiệm và đánh giá", ["measure"]),
          ("Quản trị", ["audit", "users"])]


class TestSidebar(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")
        start = cls.html.index('<aside class="side"')
        cls.side = cls.html[start:cls.html.index("</aside>", start)]

    def fn(self, name):
        return re.search(r"function " + name + r"\(.*?\n\}", self.html, re.S).group(0)

    def test_brand_lives_in_the_sidebar(self):
        self.assertIn("NetAuto", self.side)
        self.assertNotIn("NetAuto Summary", self.html)

    def test_navigation_is_inside_the_sidebar(self):
        self.assertIn('<nav id="nav"', self.side)

    def test_groups_in_order_with_their_tabs(self):
        positions = [self.side.index(f"<h3>{name}</h3>") for name, _ in GROUPS]
        self.assertEqual(positions, sorted(positions))
        bounds = positions + [len(self.side)]
        for i, (name, tabs) in enumerate(GROUPS):
            chunk = self.side[bounds[i]:bounds[i + 1]]
            for tab in tabs:
                self.assertIn(f'data-tab="{tab}"', chunk, (name, tab))

    def test_every_tab_has_exactly_one_entry(self):
        tabs = re.search(r"var TABS = \{(.*?)\};", self.html, re.S).group(1)
        for tab in re.findall(r"(\w+): \w+", tabs):
            self.assertEqual(self.side.count(f'data-tab="{tab}"'), 1, tab)

    def test_admin_group_is_hidden_until_the_role_is_known(self):
        self.assertRegex(self.side, r'<a[^>]*id="nav-admin"[^>]*hidden')
        self.assertIn('$("nav-admin").hidden = ME.role !== "admin"', self.fn("applyRole"))

    def test_incident_counter_stays_on_the_incidents_entry(self):
        entry = re.search(r'<a href="#incidents" data-tab="incidents">.*?</a>', self.side, re.S).group(0)
        self.assertIn('id="nav-badge"', entry)

    def test_entries_have_icons_that_screen_readers_skip(self):
        for a in re.findall(r"<a href=\"#\w+\" data-tab=\"\w+\">.*?</a>", self.side, re.S):
            self.assertIn('aria-hidden="true"', a)


class TestTopbar(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")
        cls.header = cls.html[cls.html.index("<header>"):cls.html.index("</header>")]

    def fn(self, name):
        return re.search(r"function " + name + r"\(.*?\n\}", self.html, re.S).group(0)

    def test_breadcrumb_follows_the_open_tab(self):
        self.assertIn('id="page-title"', self.header)
        body = self.fn("showTab")
        self.assertIn('"page-title"', body)
        self.assertIn("PAGE", body)

    def test_every_tab_has_a_group_and_a_title(self):
        titles = re.search(r"var PAGE = \{(.*?)\n\};", self.html, re.S).group(1)
        for name, tabs in GROUPS:
            for tab in tabs:
                self.assertRegex(titles, rf'{tab}: \["[^"]+", "[^"]*"\]')

    def test_page_title_names_the_open_tab(self):
        self.assertIn("BASE_TITLE", self.fn("showTab"))


class TestTokens(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")

    def block(self, selector):
        return re.search(re.escape(selector) + r" \{(.*?)\}", self.html, re.S).group(1)

    def test_deep_blue_accent_in_light_and_dark(self):
        self.assertIn("--accent: #1d5fbf", self.block(":root"))
        self.assertIn("--accent:", self.block(':root[data-theme="dark"]'))

    def test_sidebar_colours_are_tokens_in_both_themes(self):
        for sel in (":root", ':root[data-theme="dark"]'):
            for token in ("--side:", "--side-ink:", "--side-muted:", "--side-hover:"):
                self.assertIn(token, self.block(sel), (sel, token))

    def test_card_titles_are_sentence_case(self):
        rule = re.search(r"\n  \.card h2 \{[^}]*\}", self.html).group(0)
        self.assertNotIn("uppercase", rule)

    def test_table_headers_are_sentence_case(self):
        rule = re.search(r"\n  th \{[^}]*\}", self.html).group(0)
        self.assertNotIn("uppercase", rule)

    def test_sidebar_collapses_on_narrow_screens(self):
        self.assertRegex(self.html, r"@media \(max-width: 900px\) \{[^@]*\.side")

    def test_keyboard_focus_is_visible_in_the_sidebar(self):
        self.assertRegex(self.html, r"\.side nav a:focus-visible \{[^}]*outline")


if __name__ == "__main__":
    unittest.main()

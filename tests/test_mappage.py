"""29A, viết lại ở Ngày 63: sơ đồ mạng nằm trong Tổng quan. Kiểm những gì kiểm được mà không cần trình duyệt."""
import re
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"


class TestMap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")

    def fn(self, name):
        return re.search(r"function " + name + r"\(.*?\n\}", self.html, re.S).group(0)

    def test_the_map_is_on_the_overview_and_uses_its_api(self):
        overview = self.html[self.html.index('id="tab-overview"'):self.html.index('id="tab-charts"')]
        self.assertIn('id="net"', overview)
        self.assertIn('"/api/topology"', self.fn("refreshNet"))

    def test_draws_svg_without_innerhtml(self):
        self.assertIn("createElementNS", self.html)
        self.assertNotIn("innerHTML", self.html)

    def test_shows_when_links_are_unknown(self):
        self.assertIn("Không đọc được lab/topology.clab.yml", self.fn("refreshNet"))

    def test_icons_for_every_role(self):
        icons = self.html[self.html.index("var NET_ICON"):self.html.index("var NET_Y")]
        for role in ("router", "switch", "host", "server", "client"):
            self.assertIn(role + ":", icons)

    def test_legend_names_all_four_states(self):
        legend = self.html[self.html.index('id="net-legend"'):self.html.index('id="net-scroll"')]
        for text in ("Bình thường", "Bị ảnh hưởng", "Mất kết nối", "Đang khắc phục"):
            self.assertIn(text, legend)

    def test_state_is_never_colour_alone(self):
        self.assertIn('"nstate", NET_TEXT[st]', self.fn("drawNet"))
        for state in ("warn", "bad"):
            self.assertRegex(self.html, r"\.nline\." + state + r" \{[^}]*stroke-dasharray")

    def test_healthy_links_animate_and_respect_reduced_motion(self):
        self.assertIn("flowanim", self.fn("drawNet"))
        self.assertRegex(self.html, r"prefers-reduced-motion: reduce\) \{ \.flowanim \{ animation: none")


if __name__ == "__main__":
    unittest.main()

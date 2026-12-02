"""Ngày 36: trên giao diện, sự cố mới phải thấy được ở MỌI tab, và mỗi sự cố có nút "Cách khắc phục".
Kiểm tra những gì kiểm tra được mà không cần trình duyệt (giống các test trang khác)."""
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"


class TestAlertOnEveryTab(unittest.TestCase):
    def setUp(self):
        self.html = PAGE.read_text(encoding="utf-8")

    def test_header_has_an_alert_pill_linking_to_incidents(self):
        start = self.html.index('id="alert"')
        tag = self.html[self.html.rindex("<", 0, start):self.html.index(">", start)]
        self.assertIn('href="#incidents"', tag)

    def test_nav_has_a_counter_on_the_incidents_tab(self):
        self.assertIn('id="nav-badge"', self.html)

    def test_toast_is_announced_to_screen_readers(self):
        start = self.html.index('id="toast"')
        tag = self.html[self.html.rindex("<", 0, start):self.html.index(">", start)]
        self.assertIn('role="alert"', tag)

    def test_alert_is_updated_by_the_refresh_that_runs_on_every_tab(self):
        start = self.html.index("function refreshOverview")
        self.assertIn("renderAlert(", self.html[start:start + 1500])
        start = self.html.index("function refresh()")
        self.assertIn("refreshOverview()", self.html[start:start + 400])

    def test_new_incident_uses_latest_open_and_title_shows_the_count(self):
        start = self.html.index("function renderAlert")
        body = self.html[start:start + 2500]
        self.assertIn("latest_open", body)
        self.assertIn("document.title", body)
        self.assertIn("showToast(", body)


class TestFixAdvicePanel(unittest.TestCase):
    def setUp(self):
        self.html = PAGE.read_text(encoding="utf-8")

    def test_each_event_card_has_a_button_to_show_how_to_fix(self):
        start = self.html.index("function eventCard")
        body = self.html[start:start + 4000]
        self.assertIn("Cách khắc phục", body)
        self.assertIn("aria-expanded", body)

    def test_panel_reads_the_advice_api(self):
        self.assertIn("/advice", self.html)
        start = self.html.index("function loadAdvice")
        self.assertIn("/api/incidents/", self.html[start:start + 600])

    def test_four_labels_are_shown_with_words_not_only_colour(self):
        for name in ("Tự sửa", "Cần duyệt", "Cần người", "Triệu chứng"):
            self.assertIn(name, self.html)
        for css in ("lb-auto", "lb-approve", "lb-human", "lb-symptom"):
            self.assertIn(css, self.html)

    def test_commands_can_be_copied(self):
        start = self.html.index("function renderAdvice")
        self.assertIn("copyButton(", self.html[start:start + 3000])
        start = self.html.index("function copyButton")
        body = self.html[start:start + 1000]
        self.assertIn("clipboard", body)
        self.assertIn("Chép", body)

    def test_panel_never_runs_anything_itself(self):
        start = self.html.index("function renderAdvice")
        body = self.html[start:start + 3000]
        self.assertNotIn("/api/apply", body)
        self.assertNotIn("postJSON", body)


if __name__ == "__main__":
    unittest.main()

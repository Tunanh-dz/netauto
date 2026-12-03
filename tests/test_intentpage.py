"""Ngày 37: mục "Nạp intent" trong tab Thao tác (kiểm tra không cần trình duyệt)."""
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"


class TestIntentPane(unittest.TestCase):
    def setUp(self):
        self.html = PAGE.read_text(encoding="utf-8")

    def test_has_its_own_place_in_change_network(self):
        # Ngày 39: "Nạp intent" là một trong hai cách của việc "Thay đổi mạng" (cạnh Thêm phòng ban)
        self.assertIn('data-mode="intent"', self.html)
        self.assertIn("Nạp tệp intent", self.html)

    def test_file_picker_and_editor(self):
        self.assertIn('id="in-file"', self.html)
        self.assertIn('type="file"', self.html)
        self.assertIn('id="in-text"', self.html)
        self.assertIn("FileReader", self.html)

    def test_preview_before_load_and_confirm_step(self):
        for element_id in ("btn-in-preview", "btn-in-load", "in-confirm", "in-prune", "in-note", "in-result"):
            self.assertIn(element_id, self.html)
        start = self.html.index("function initIntent")
        body = self.html[start:start + 6000]
        self.assertIn("/api/intent/preview", body)
        self.assertIn("/api/intent/load", body)
        self.assertIn("confirm: true", body)

    def test_editing_after_preview_hides_the_load_button(self):
        start = self.html.index("function initIntent")
        body = self.html[start:start + 6000]
        self.assertIn('"input"', body)
        self.assertIn("inReset", body)

    def test_versions_list_can_be_loaded_back_into_the_editor(self):
        self.assertIn('id="in-versions"', self.html)
        self.assertIn("/api/intent/versions/", self.html)


if __name__ == "__main__":
    unittest.main()

"""Ngày 37: mục "Nạp intent" trong tab Thao tác (kiểm tra không cần trình duyệt)."""
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"


class TestIntentPane(unittest.TestCase):
    def setUp(self):
        self.html = PAGE.read_text(encoding="utf-8")

    def test_has_its_own_place_in_change_network(self):
        self.assertIn('data-mode="intent"', self.html)
        self.assertIn("Sửa mạng đang vận hành", self.html)

    def test_only_one_version_is_marked_in_use(self):
        # lỗi 64: hai phiên bản cùng nội dung thì chỉ bản mới nhất là "Đang dùng"; thêm hoặc xóa phòng xong phải đọc lại
        self.assertIn("if (live === null && v.sha === d.sha) live = v.id", self.html)
        self.assertRegex(self.html, r"function impactDone\(mode, d, okText\)[\s\S]{0,700}refreshIntentVersions\(\)")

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

    # Ngày 67c: nguyên tệp intent dài 320px từng chen giữa kết quả AI và phần xem trước
    def pane(self):
        start = self.html.index('id="ii-box"')
        return self.html[start:self.html.index("<!-- /mode -->", start)]

    def test_the_whole_file_is_folded_away_by_default(self):
        pane = self.pane()
        folded = pane[pane.index('<details class="inedit" id="in-edit"'):pane.index("</details>")]
        for element_id in ("in-file", "btn-in-current", "in-text", "btn-in-preview"):
            self.assertIn(f'id="{element_id}"', folded)
        for element_id in ("in-result", "in-confirm", "in-note", "in-prune"):
            self.assertNotIn(f'id="{element_id}"', folded)

    def test_both_ways_of_input_come_first_then_all_the_results(self):
        order = [self.pane().index(f'id="{x}"') for x in ("ii-text", "in-edit", "ii-result", "in-result", "in-confirm")]
        self.assertEqual(order, sorted(order))

    def test_note_and_prune_sit_next_to_the_load_button(self):
        bar = self.pane()[self.pane().index('id="in-confirm"'):]
        for element_id in ("in-note", "in-prune", "btn-in-load"):
            self.assertIn(f'id="{element_id}"', bar)
        self.assertIn('$("in-prune").addEventListener("change", inConfirmText)', self.html)

    def test_asking_the_ai_is_not_shown_as_the_latest_change(self):
        facts = self.html[self.html.index("function renderFacts"):self.html.index("function fillPlanNodes")]
        self.assertIn('indexOf("TRỢ LÝ AI") !== 0', facts)

    def test_a_reload_starts_from_the_live_intent_not_an_old_draft(self):
        for element_id in ("in-text", "in-note", "in-prune"):
            tag = self.html[self.html.index(f'id="{element_id}"'):]
            self.assertIn('autocomplete="off"', tag[:tag.index(">")], element_id)
        start = self.html.index("function initIntent()")
        self.assertIn('$("in-text").value = "";', self.html[start:self.html.index("initIntentAi();", start)])

    def test_when_gemini_fails_llama_is_one_click_away(self):
        # nhãn trả về là "gemini:gemini-3.5-flash-lite": so bằng === "gemini" thì gợi ý không bao giờ hiện
        self.assertNotIn('r.backend === "gemini"', self.html)
        self.assertIn("Thử lại bằng Llama trong máy", self.html)

    def test_asking_again_starts_over_instead_of_stacking(self):
        js = self.html[self.html.index("function initIntentAi"):self.html.index("function initIntent()")]
        self.assertLess(js.index("if (iiBefore !== null) iiUndo()"), js.index('sent = $("in-text").value'))


if __name__ == "__main__":
    unittest.main()

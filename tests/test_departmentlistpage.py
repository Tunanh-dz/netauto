"""32F: danh sách phòng ban và nút xóa trong tab Thao tác."""
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"


class TestDepartmentList(unittest.TestCase):
    def setUp(self):
        self.html = PAGE.read_text(encoding="utf-8")
        start = self.html.index("function refreshDepartments")
        self.js = self.html[start:start + 6000]

    def test_elements(self):
        for element_id in ("dp-list", "dr-result", "btn-dr-confirm"):
            self.assertIn('id="%s"' % element_id, self.html)

    def test_removal_preview_is_never_below_the_fold(self):
        # sinh viên thấy 28/12: bấm Xóa ở bảng mà phần xem trước nằm khuất bên dưới
        at = [self.html.index(x) for x in ('id="chg-flow"', 'id="dr-list"', 'id="dr-result"', 'id="btn-dr-confirm"', 'id="btn-dr-cancel"')]
        self.assertEqual(at, sorted(at))
        show = self.html[self.html.index("function drShow("):self.html.index("function refreshDepartments")]
        self.assertIn('reveal($("chg-flow"))', show)
        self.assertIn('$("dr-list").hidden = true', show)    # gói 1: phần xem trước thay chỗ danh sách, không nằm dưới nó
        self.assertIn("function drClose() { drReset(); drPanelDone = false; clear(", self.html)

    def test_removal_impact_uses_the_fields_the_server_sends(self):
        body = self.html[self.html.index("function impactOfDept("):self.html.index("function impactOfIntent(")]
        self.assertIn("names: spec.hosts || []", body)      # máy chủ trả "hosts", không có "host": từng hiện "undefined, VLAN 45"

    def test_uses_endpoints(self):
        self.assertIn("/api/departments", self.html)
        self.assertIn("/api/department/remove/preview", self.html)
        self.assertRegex(self.html, r'plan_sha: drPlanned\.plan_sha, confirm: true\}[\s\S]{0,900}runChange\("remove", "/api/department/remove", body\)')

    def test_protected_rows_have_no_delete_button(self):
        self.assertIn("deletable", self.js)

    def test_confirm_hidden_until_preview_and_list_refreshes_after_changes(self):
        i = self.html.index('id="btn-dr-confirm"')
        self.assertIn("hidden", self.html[i:i + 120])
        self.assertIn("refreshDepartments()", self.html[self.html.index("function initDepartment"):])

    def test_folded_until_needed_with_the_count_in_sight(self):
        # gói 1: danh sách phòng chỉ hiện ở mục Xóa phòng
        start = self.html.index('<div class="modepane" data-mode="remove"')
        box = self.html[start:self.html.index("<!-- /mode -->", start)]
        self.assertNotIn('id="dp-name"', box)
        for element_id in ("dp-count", "dp-list"):
            self.assertIn('id="%s"' % element_id, box)
        self.assertIn('$("dp-count").textContent', self.js)

    def test_no_innerhtml(self):
        self.assertNotIn("innerHTML", self.js)


if __name__ == "__main__":
    unittest.main()

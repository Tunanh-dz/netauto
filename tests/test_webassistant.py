"""Ngày 61: trợ lý AI trên web, và ba lỗi luật đã thấy ở bộ câu riêng (r05, r06, r18).
Các lỗi này sửa SAU khi đã chấm và ghi số liệu bộ câu riêng; số liệu báo cáo vẫn là lần chấm trước khi sửa."""
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from netauto import assistant, assistant_eval, auth, db, webdata
from netauto.assistant import AssistantError
from test_assistant_eval import CTX, INTENT, LAB, draft, llm_from, reply_for

try:
    from fastapi.testclient import TestClient
    HAVE = True
except ImportError:
    HAVE = False

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "src" / "netauto" / "static" / "index.html").read_text(encoding="utf-8")


class TestRuleFixes(unittest.TestCase):
    def test_r05_router_written_as_a_number(self):
        self.assertEqual(assistant.slots("tạo phòng Dự án, vlan-63, router 1", CTX)["routers"], ["r1"])
        self.assertEqual(assistant.slots("gắn vào router số 2", CTX)["routers"], ["r2"])
        d, _ = assistant.validate_draft({"action": "create_department", "name": "Dự án", "vlan": 63, "router": "1"}, CTX)
        self.assertEqual(d["router"], "r1")
        res = draft("tạo phòng Dự án, vlan-63, router 1",
                    '{"action": "create_department", "name": "Dự án", "vlan": 63, "router": "1"}')
        self.assertEqual(res["stage"], "ready")
        d, err = assistant.validate_draft({"action": "create_department", "name": "A", "vlan": 63, "router": "9"}, CTX)
        self.assertIsNone(d)                                          # r9 không có: vẫn từ chối

    def test_r06_names_may_contain_numbers(self):
        res = draft("tạo phòng Kinh doanh 2 vlan 47 ở r1",
                    '{"action": "create_department", "name": "Kinh doanh 2", "vlan": 47, "router": "r1"}')
        self.assertEqual(res["stage"], "ready")
        for bad in ("vlan 40", "40", "r1"):
            self.assertTrue(assistant._bad_name(bad, CTX), bad)

    def test_r18_create_and_remove_in_one_sentence(self):
        self.assertEqual(assistant.pre_check("tạo phòng Kho lạnh vlan 46 r1 rồi xóa phòng Guest")[0], "ask")
        self.assertEqual(assistant.pre_check("thêm phòng A vlan 5 r1 và gỡ phòng B")[0], "ask")
        self.assertIsNone(assistant.pre_check("bỏ phòng Engineering đi"))
        self.assertIsNone(assistant.pre_check("nhờ bạn tạo giúp phòng Tuyển dụng, VLAN 77, router r1"))

    def test_a_perfect_ai_now_passes_both_sets(self):
        for name in ("intent_cases.yml", "intent_cases_rieng.yml"):
            path = ROOT / "eval" / name
            if not path.exists():
                self.skipTest(f"chưa có {name}")
            cases = assistant_eval.load_cases(str(path))
            table = {c["text"]: reply_for(c["expect"][0]) for c in cases}
            rows = assistant_eval.run(cases, llm_from(table), INTENT, LAB, "v2", say=lambda s: None)
            self.assertEqual([r["id"] for r in rows if r["verdict"] != "đúng"], [], name)


class TestWebDraft(unittest.TestCase):
    def test_ready_draft_has_what_the_page_needs(self):
        rep = '{"action": "create_department", "name": "Kế toán", "vlan": 40, "router": "r1"}'
        made = []

        def make(backend, prompt):
            made.append((backend, prompt))
            return llm_from({}, default=rep, label="gia:web")
        res = assistant.web_draft("tạo phòng Kế toán vlan 40 ở r1", "ollama", INTENT, LAB, make=make)
        self.assertEqual(made, [("ollama", "v2")])
        self.assertEqual(set(res), set(assistant.WEB_KEYS))
        self.assertEqual((res["ok"], res["stage"], res["by"], res["backend"]), (True, "ready", "ai", "gia:web"))
        self.assertEqual(res["draft"], {"action": "create_department", "name": "Kế toán", "vlan": 40, "router": "r1"})
        self.assertNotIn("raw", res)

    def test_failures_are_answers_not_crashes(self):
        res = assistant.web_draft("x", "gpt", INTENT, LAB)
        self.assertEqual((res["ok"], res["stage"]), (False, "input"))

        def no_key(backend, prompt):
            raise AssistantError("Chưa có khóa Gemini")
        res = assistant.web_draft("tạo phòng Kho", "gemini", INTENT, LAB, make=no_key)
        self.assertEqual((res["ok"], res["stage"], res["error"]), (False, "llm", "Chưa có khóa Gemini"))

    def test_only_operators_may_ask(self):
        self.assertEqual(auth.required_role("POST", "/api/assistant/draft"), "operator")


class TestPage(unittest.TestCase):
    def test_the_box_is_on_the_add_department_pane(self):
        for s in ('id="ai-text"', 'id="ai-backend"', 'id="btn-ai-draft"', 'id="ai-result"', "initAssistant();",
                  'path: "/api/assistant/draft"'):
            self.assertIn(s, PAGE)
        self.assertLess(PAGE.index('id="ai-box"'), PAGE.index('id="dp-name"'))

    def test_the_assistant_code_never_changes_the_network(self):
        js = PAGE[PAGE.index("function aiShow"):PAGE.index("function initDepartmentList")]
        self.assertEqual(re.findall(r'(?:postJSON\(|runChange\(|path: )"([^"]+)"', js), ["/api/assistant/draft"])
        self.assertIn("previewRemoval(d.vlan)", js)                   # chỉ mở xem trước, chưa xóa
        self.assertNotIn("btn-dp-create", js)
        self.assertNotIn("btn-dr-confirm", js)
        self.assertNotIn("innerHTML", PAGE)


@unittest.skipUnless(HAVE, "cần: pip install fastapi uvicorn httpx")
class TestApi(unittest.TestCase):
    TOKEN = "tok"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.db = os.path.join(d, "t.db")
        self.ip, self.lp = os.path.join(d, "n.yml"), os.path.join(d, "l.yml")
        Path(self.ip).write_text(INTENT, encoding="utf-8")
        Path(self.lp).write_text(LAB, encoding="utf-8")
        conn = db.connect(self.db)
        webdata.ensure_all(conn)
        conn.close()
        from netauto import web
        self.rep = '{"action": "create_department", "name": "Kế toán", "vlan": 40, "router": "r1"}'
        app = web.create_app(self.db, token=self.TOKEN, intent_path=self.ip, lab_path=self.lp,
                             assistant_llm=lambda backend, prompt: llm_from({}, default=self.rep, label="gia:api"))
        self.client = TestClient(app, base_url="http://127.0.0.1:8000")

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, body, token=TOKEN):
        return self.client.post("/api/assistant/draft", json=body, headers={"X-NetAuto-Token": token})

    def test_draft_and_audit(self):
        r = self.post({"text": "tạo phòng Kế toán vlan 40 ở r1", "backend": "ollama"})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual((data["stage"], data["backend"], data["draft"]["vlan"]), ("ready", "gia:api", 40))
        conn = db.connect(self.db)
        try:
            row = conn.execute("SELECT result, detail FROM audit ORDER BY id DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "TRỢ LÝ AI SOẠN NHÁP")
        detail = json.loads(row[1])
        self.assertEqual((detail["text"], detail["stage"], detail["backend"]),
                         ("tạo phòng Kế toán vlan 40 ở r1", "ready", "gia:api"))
        self.assertEqual(Path(self.ip).read_text(encoding="utf-8"), INTENT)    # không ghi intent

    def test_needs_the_page_token(self):
        self.assertEqual(self.post({"text": "x"}, token="sai").status_code, 403)

    def test_unknown_backend(self):
        r = self.post({"text": "tạo phòng Kho", "backend": "gpt"})
        self.assertEqual((r.status_code, r.json()["stage"]), (200, "input"))


if __name__ == "__main__":
    unittest.main()

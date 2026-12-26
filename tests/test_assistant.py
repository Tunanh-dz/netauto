"""Ngày 59: trợ lý AI chỉ soạn nháp. Mọi câu trả lời của AI đều bị kiểm tra; không gì được ghi hay áp dụng.
Test dùng AI giả (hàm trả về chuỗi định sẵn) và HTTP giả: không cần mạng, model hay khóa."""
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path

from netauto import assistant
from netauto.assistant import AssistantError

ROOT = Path(__file__).resolve().parent.parent
INTENT = (ROOT / "intent" / "network.yml").read_text(encoding="utf-8")
LAB = (ROOT / "lab" / "topology.clab.yml").read_text(encoding="utf-8")
CTX = assistant.context(INTENT, LAB)
SECRET = "AQ.Ab-day-la-khoa-gia-khong-duoc-lo-ra-ngoai-0123456789"


def fake_llm(reply, label="gia:1"):
    calls = []

    def call(prompt):
        calls.append(prompt)
        if isinstance(reply, Exception):
            raise reply
        return reply
    call.label, call.calls = label, calls
    return call


def run(reply, text="tạo phòng Kế toán VLAN 40 ở r1"):
    return assistant.draft(text, fake_llm(reply), INTENT, LAB)


class TestPrompt(unittest.TestCase):
    def test_context_has_only_names_and_numbers(self):
        self.assertEqual(CTX["routers"], ["r1", "r2"])
        self.assertEqual([d["vlan"] for d in CTX["departments"]], [10, 20, 30, 99])
        flat = json.dumps(CTX)
        self.assertNotIn("192.168", flat)                  # không gửi địa chỉ hay cấu hình

    def test_prompt_lists_departments_rules_and_ends_with_the_request(self):
        p = assistant.build_prompt("xóa phòng Sales", CTX)
        self.assertIn("- Sales: VLAN 10, router r1", p)
        self.assertIn("KHÔNG tự đoán số VLAN hay router", p)
        self.assertIn("(2-254)", p)
        self.assertTrue(p.rstrip().endswith("Yêu cầu: xóa phòng Sales"))


class TestParse(unittest.TestCase):
    def test_plain_fenced_and_chatty_replies(self):
        want = {"action": "remove_department", "vlan": 40}
        for raw in ('{"action": "remove_department", "vlan": 40}',
                    '```json\n{"action": "remove_department", "vlan": 40}\n```',
                    'Đây là kết quả: {"action": "remove_department", "vlan": 40} Chúc bạn vui!'):
            self.assertEqual(assistant.parse_reply(raw), (want, ""), raw)

    def test_garbage_is_refused(self):
        for raw in ("", "   ", "Xin chào!", '{"action": ', "[1, 2]", None):
            obj, err = assistant.parse_reply(raw)
            self.assertIsNone(obj, raw)
            self.assertTrue(err)


class TestValidate(unittest.TestCase):
    def v(self, **obj):
        return assistant.validate_draft(obj, CTX)

    def test_create_is_cleaned(self):
        d, err = self.v(action="create_department", name="  Phòng Kế toán ", vlan="40", router="r1", why="vì thích")
        self.assertEqual((d, err), ({"action": "create_department", "name": "Kế toán", "vlan": 40, "router": "r1"}, ""))

    def test_bad_drafts(self):
        cases = [dict(action="delete_everything"),
                 dict(action="create_department", vlan=40, router="r1"),
                 dict(action="create_department", name="A" * 31, vlan=40, router="r1"),
                 dict(action="create_department", name="Kho", vlan="bốn mươi", router="r1"),
                 dict(action="create_department", name="Kho", vlan=True, router="r1"),
                 dict(action="create_department", name="Kho", vlan=40, router="r9"),
                 dict(action="remove_department", vlan=None),
                 dict(action="ask"),
                 dict(action="unsupported", reason="")]
        for obj in cases:
            d, err = self.v(**obj)
            self.assertIsNone(d, obj)
            self.assertTrue(err, obj)


class TestDraft(unittest.TestCase):
    def test_a_good_request_becomes_the_same_plan_as_the_form(self):
        res = run('{"action": "create_department", "name": "Kế toán", "vlan": 40, "router": "r1"}')
        self.assertTrue(res["ok"])
        self.assertEqual(res["stage"], "ready")
        self.assertEqual(res["backend"], "gia:1")
        self.assertIn("Thêm VLAN 40 (Kế toán)", res["plan"]["summary"][0])
        self.assertTrue(any("DHCP" in s for s in res["plan"]["summary"]))

    def test_the_form_checks_still_apply(self):
        res = run('{"action": "create_department", "name": "Kho", "vlan": 20, "router": "r2"}', "tạo phòng Kho vlan 20 r2")
        self.assertFalse(res["ok"])
        self.assertEqual((res["stage"], res["error"]), ("plan", "VLAN 20 đã tồn tại."))
        res = run('{"action": "remove_department", "vlan": 10}', "xóa phòng Sales")
        self.assertEqual(res["stage"], "plan")
        self.assertIn("VLAN gốc", res["error"])

    def test_ask_and_unsupported_are_shown_to_the_person(self):
        res = run('{"action": "ask", "question": "VLAN số mấy?"}', "tạo phòng Kho")
        self.assertEqual((res["ok"], res["stage"], res["draft"]["question"]), (True, "ask", "VLAN số mấy?"))
        res = run('{"action": "unsupported", "reason": "Chỉ làm phòng ban."}', "tắt r1 đi")
        self.assertEqual((res["ok"], res["stage"]), (True, "unsupported"))

    def test_failures_never_raise(self):
        self.assertEqual(run("không phải json")["stage"], "parse")
        self.assertEqual(run('{"action": "format_disk"}')["stage"], "validate")
        res = run(AssistantError("Không gọi được Ollama"))
        self.assertEqual((res["ok"], res["stage"], res["error"]), (False, "llm", "Không gọi được Ollama"))

    def test_input_limits_and_the_model_is_not_called(self):
        llm = fake_llm("{}")
        self.assertEqual(assistant.draft("   ", llm, INTENT, LAB)["stage"], "input")
        self.assertEqual(assistant.draft("x" * 301, llm, INTENT, LAB)["stage"], "input")
        self.assertEqual(llm.calls, [])

    def test_the_request_is_squashed_onto_one_line(self):
        llm = fake_llm('{"action": "ask", "question": "?"}')
        assistant.draft("tạo phòng\nKho\n\nVLAN 60", llm, INTENT, LAB)
        self.assertIn("Yêu cầu: tạo phòng Kho VLAN 60\n", llm.calls[0])


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    def __init__(self, payload=None, error=None):
        self.payload, self.error, self.requests = payload, error, []

    def __call__(self, req, timeout=None):
        self.requests.append((req, timeout))
        if self.error:
            raise self.error
        return FakeResp(json.dumps(self.payload).encode())


class TestOllama(unittest.TestCase):
    def test_request_and_reply(self):
        op = FakeOpener({"response": '{"action": "ask", "question": "?"}'})
        llm = assistant.ollama_llm(opener=op)
        self.assertEqual(llm("P"), '{"action": "ask", "question": "?"}')
        req, timeout = op.requests[0]
        self.assertEqual(req.full_url, "http://127.0.0.1:11434/api/generate")
        body = json.loads(req.data)
        self.assertEqual((body["model"], body["stream"], body["format"], body["options"]["temperature"]),
                         ("llama3.2:3b", False, "json", 0))
        self.assertEqual(llm.label, "ollama:llama3.2:3b")

    def test_ollama_down(self):
        llm = assistant.ollama_llm(opener=FakeOpener(error=urllib.error.URLError("Connection refused")))
        with self.assertRaises(AssistantError) as cm:
            llm("P")
        self.assertIn("systemctl start ollama", str(cm.exception))


class TestGemini(unittest.TestCase):
    OK = {"candidates": [{"content": {"parts": [{"text": '{"action": "ask", "question": "?"}'}]}}]}

    def test_the_key_goes_in_a_header_never_in_the_url(self):
        op = FakeOpener(self.OK)
        llm = assistant.gemini_llm(SECRET, opener=op)
        self.assertEqual(llm("P"), '{"action": "ask", "question": "?"}')
        req, _ = op.requests[0]
        self.assertNotIn(SECRET, req.full_url)
        self.assertTrue(req.full_url.endswith("/models/gemini-3.5-flash-lite:generateContent"))
        self.assertEqual(req.get_header("X-goog-api-key"), SECRET)
        cfg = json.loads(req.data)["generationConfig"]
        self.assertEqual((cfg["temperature"], cfg["responseMimeType"]), (0, "application/json"))
        self.assertEqual(llm.label, "gemini:gemini-3.5-flash-lite")

    def test_errors_are_explained_without_the_key(self):
        for code, words in ((429, "hạn mức"), (401, "khóa"), (404, "model")):
            err = urllib.error.HTTPError("https://x", code, "x", {}, io.BytesIO(SECRET.encode()))
            with self.assertRaises(AssistantError) as cm:
                assistant.gemini_llm(SECRET, opener=FakeOpener(error=err))("P")
            self.assertIn(words, str(cm.exception))
            self.assertNotIn(SECRET, str(cm.exception))
        with self.assertRaises(AssistantError):
            assistant.gemini_llm(SECRET, opener=FakeOpener({"candidates": []}))("P")

    def test_no_key_no_call(self):
        with self.assertRaises(AssistantError) as cm:
            assistant.gemini_llm("")
        self.assertIn("gemini.env", str(cm.exception))


class TestEnv(unittest.TestCase):
    def test_load_env_and_make_llm(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "gemini.env")
            Path(p).write_text(f"# khóa\n\nGEMINI_API_KEY={SECRET}\nGEMINI_MODEL='gemini-2.5-flash-lite'\n",
                               encoding="utf-8")
            self.assertEqual(assistant.load_env(p), {"GEMINI_API_KEY": SECRET, "GEMINI_MODEL": "gemini-2.5-flash-lite"})
            self.assertEqual(assistant.make_llm("gemini", env_path=p).label, "gemini:gemini-2.5-flash-lite")
            self.assertEqual(assistant.make_llm("gemini", "gemini-x", env_path=p).label, "gemini:gemini-x")
            self.assertEqual(assistant.load_env(os.path.join(d, "khong-co")), {})
        self.assertEqual(assistant.make_llm("ollama").label, "ollama:llama3.2:3b")
        with self.assertRaises(AssistantError):
            assistant.make_llm("gpt")


class TestCli(unittest.TestCase):
    def cli(self, reply, *args):
        lines = []
        paths = ["--intent", str(ROOT / "intent" / "network.yml"), "--lab", str(ROOT / "lab" / "topology.clab.yml")]
        code = assistant.main([*paths, *args, "tạo phòng Kế toán VLAN 40 ở r1"], llm=fake_llm(reply), say=lines.append)
        return code, "\n".join(lines)

    def test_ready(self):
        code, out = self.cli('{"action": "create_department", "name": "Kế toán", "vlan": 40, "router": "r1"}')
        self.assertEqual(code, 0)
        self.assertIn("HỢP LỆ", out)
        self.assertIn("Thêm VLAN 40 (Kế toán)", out)
        self.assertIn("chưa thay đổi gì", out)

    def test_refused_shows_what_the_ai_said(self):
        code, out = self.cli('{"action": "create_department", "name": "Kế toán", "vlan": 40, "router": "r7"}')
        self.assertEqual(code, 1)
        self.assertIn("TỪ CHỐI ở bước validate", out)
        self.assertIn('"router": "r7"', out)

    def test_show_prompt(self):
        code, out = self.cli('{"action": "ask", "question": "?"}', "--show-prompt")
        self.assertIn("Phòng ban đang có:", out)            # ngày 61: CLI mặc định prompt v2
        self.assertIn("AI cần hỏi lại: ?", out)

    def test_nothing_is_written(self):
        before = [(p, p.stat().st_mtime_ns) for p in (ROOT / "intent" / "network.yml", ROOT / "lab" / "topology.clab.yml")]
        self.cli('{"action": "create_department", "name": "Kế toán", "vlan": 40, "router": "r1"}')
        self.assertEqual([(p, p.stat().st_mtime_ns) for p, _ in before], before)


if __name__ == "__main__":
    unittest.main()

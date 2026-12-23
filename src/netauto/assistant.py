"""Ngày 59: trợ lý AI dịch yêu cầu tiếng Việt thành BẢN NHÁP thao tác (xem thiết kế: trợ lý chỉ đề xuất).

    "Tạo phòng Kế toán VLAN 40 ở r1"  ->  AI  ->  {"action": "create_department", "name": "Kế toán",
                                                     "vlan": 40, "router": "r1"}
                                          ->  kiểm tra  ->  department.plan_department (đúng hàm form web dùng)

Nguyên tắc:
  - AI chỉ trả về một đối tượng JSON nhỏ. Nó không viết intent, không chạy lệnh, không chạm thiết bị.
  - Không tin câu trả lời của AI: phải đúng JSON, đúng loại thao tác, đúng kiểu dữ liệu, router có thật;
    sau đó còn qua toàn bộ kiểm tra của plan_department / plan_removal như khi người gõ vào form.
  - Thiếu thông tin thì AI phải hỏi lại (action "ask"), không được đoán số VLAN hay router.
  - Module này không bao giờ áp dụng. Áp dụng vẫn là việc của người, qua bước xem trước và xác nhận.

Hai "bộ não" cùng một giao diện llm(prompt) -> str:
  - ollama_llm: Llama 3.2 3B chạy trong máy (không cần mạng, dữ liệu không rời máy).
  - gemini_llm: Gemini trên máy chủ Google (cần khóa trong ~/.config/netauto/gemini.env).
Chỉ gửi đi câu yêu cầu và danh sách tên VLAN/router của lab; không gửi cấu hình, mật khẩu hay khóa nào khác.

Chạy: python3 -m netauto.assistant "tạo phòng Kế toán VLAN 40 ở r1"
      python3 -m netauto.assistant --backend gemini "xóa phòng Kế toán"
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

from netauto import department
from netauto.intent import INTENT_PATH

LAB_PATH = "lab/topology.clab.yml"
ENV_PATH = os.path.expanduser("~/.config/netauto/gemini.env")
OLLAMA_URL = "http://127.0.0.1:11434"
OLLAMA_MODEL = "llama3.2:3b"
GEMINI_MODEL = "gemini-2.5-flash"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MAX_TEXT = 300                                # câu yêu cầu dài hơn thì từ chối, không cắt ngầm
ACTIONS = ("create_department", "remove_department", "ask", "unsupported")


class AssistantError(Exception):
    """Lỗi khi gọi mô hình (mất mạng, hết hạn mức, khóa sai...). Thông điệp không bao giờ chứa khóa."""


# ---------------------------------------------------------------- ngữ cảnh và prompt
def context(intent_text: str, lab_text: str) -> dict:
    """Những gì AI được biết: các phòng ban hiện có và tên router. Không có địa chỉ, cấu hình hay bí mật."""
    intent = yaml.safe_load(intent_text)
    deps = [{"vlan": d["vlan"], "name": d["name"], "router": d["router"]}
            for d in department.list_departments(intent_text, lab_text)]
    return {"departments": deps, "routers": sorted(intent["routers"]),
            "vlan_min": department.VLAN_MIN, "vlan_max": department.VLAN_MAX}


PROMPT = """Bạn là trợ lý của hệ thống quản trị mạng. Nhiệm vụ: đọc MỘT yêu cầu tiếng Việt và trả về
DUY NHẤT một đối tượng JSON theo một trong bốn mẫu sau, không viết gì khác:

{{"action": "create_department", "name": "<tên phòng ban>", "vlan": <số>, "router": "<tên router>"}}
{{"action": "remove_department", "vlan": <số VLAN của phòng ban cần xóa>}}
{{"action": "ask", "question": "<câu hỏi lại bằng tiếng Việt>"}}
{{"action": "unsupported", "reason": "<lý do ngắn bằng tiếng Việt>"}}

Quy tắc:
1. Tạo phòng ban cần đủ: tên, số VLAN ({vlan_min}-{vlan_max}), router (một trong: {routers}).
   Thiếu thứ nào thì dùng "ask" để hỏi đúng thứ còn thiếu. KHÔNG tự đoán số VLAN hay router.
2. Xóa phòng ban: tìm số VLAN theo tên trong danh sách bên dưới. Không thấy phòng đó thì dùng "ask".
3. Yêu cầu không phải tạo hoặc xóa phòng ban thì dùng "unsupported".
4. Tên phòng ban giữ nguyên tiếng Việt có dấu như người dùng viết, bỏ chữ "phòng" ở đầu.

Phòng ban hiện có:
{departments}

Ví dụ:
Yêu cầu: thêm phòng Nhân sự vlan 50 trên r2
{{"action": "create_department", "name": "Nhân sự", "vlan": 50, "router": "r2"}}
Yêu cầu: tạo phòng Marketing
{{"action": "ask", "question": "Phòng Marketing dùng VLAN số mấy và gắn vào router nào ({routers})?"}}
Yêu cầu: đổi mật khẩu router r1
{{"action": "unsupported", "reason": "Trợ lý chỉ soạn nháp việc thêm hoặc xóa phòng ban."}}

Yêu cầu: {text}
"""


def build_prompt(text: str, ctx: dict) -> str:
    deps = "\n".join(f"- {d['name']}: VLAN {d['vlan']}, router {d['router']}" for d in ctx["departments"])
    return PROMPT.format(text=text, departments=deps or "- (chưa có)", routers=", ".join(ctx["routers"]),
                         vlan_min=ctx["vlan_min"], vlan_max=ctx["vlan_max"])


# ---------------------------------------------------------------- đọc và kiểm tra câu trả lời
def parse_reply(raw) -> tuple[dict | None, str]:
    """Lấy đối tượng JSON từ câu trả lời. Chịu được ```json ... ``` và chữ thừa quanh nó; không đoán gì thêm."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "Mô hình trả về rỗng."
    text = re.sub(r"```(?:json)?", "", raw).strip()
    start = text.find("{")
    if start < 0:
        return None, "Câu trả lời không có đối tượng JSON."
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as exc:
        return None, f"JSON hỏng: {exc.msg}"
    if not isinstance(obj, dict):
        return None, "JSON không phải một đối tượng."
    return obj, ""


def _as_int(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def _text(v, limit: int):
    return v.strip() if isinstance(v, str) and v.strip() and len(v.strip()) <= limit else None


def validate_draft(obj: dict, ctx: dict) -> tuple[dict | None, str]:
    """Bản nháp sạch (chỉ các khóa đã biết, đúng kiểu) hoặc lý do từ chối."""
    action = obj.get("action")
    if action not in ACTIONS:
        return None, f"Loại thao tác không hợp lệ: {action!r}."
    if action == "create_department":
        name = obj.get("name")
        if isinstance(name, str):
            name = re.sub(r"^\s*phòng\s+(ban\s+)?", "", name, flags=re.I)   # "Phòng Kế toán" -> "Kế toán"
        name, vlan, router = _text(name, 30), _as_int(obj.get("vlan")), obj.get("router")
        if name is None:
            return None, "Thiếu tên phòng ban (hoặc dài quá 30 ký tự)."
        if vlan is None:
            return None, "Số VLAN không phải số nguyên."
        if router not in ctx["routers"]:
            return None, f"Router {router!r} không có trong mạng ({', '.join(ctx['routers'])})."
        return {"action": action, "name": name, "vlan": vlan, "router": router}, ""
    if action == "remove_department":
        vlan = _as_int(obj.get("vlan"))
        if vlan is None:
            return None, "Số VLAN không phải số nguyên."
        return {"action": action, "vlan": vlan}, ""
    key = "question" if action == "ask" else "reason"
    value = _text(obj.get(key), 300)
    if value is None:
        return None, f"Thiếu nội dung '{key}'."
    return {"action": action, key: value}, ""


# ---------------------------------------------------------------- từ câu yêu cầu tới bản nháp
def draft(text: str, llm, intent_text: str, lab_text: str) -> dict:
    """Không bao giờ ném lỗi, không bao giờ ghi tệp. stage: input | llm | parse | validate | plan | ready
    | ask | unsupported. ok=True nghĩa là có thứ đưa được cho người xem (bản nháp hợp lệ hoặc câu hỏi lại)."""
    text = " ".join(str(text or "").split())
    out = {"ok": False, "text": text, "backend": getattr(llm, "label", "?"), "elapsed_s": None,
           "raw": None, "draft": None, "plan": None, "error": ""}
    if not text:
        return dict(out, stage="input", error="Chưa nhập yêu cầu.")
    if len(text) > MAX_TEXT:
        return dict(out, stage="input", error=f"Yêu cầu dài quá {MAX_TEXT} ký tự.")
    ctx = context(intent_text, lab_text)
    t0 = time.monotonic()
    try:
        raw = llm(build_prompt(text, ctx))
    except AssistantError as exc:
        return dict(out, stage="llm", error=str(exc), elapsed_s=round(time.monotonic() - t0, 2))
    out.update(raw=raw if isinstance(raw, str) else repr(raw), elapsed_s=round(time.monotonic() - t0, 2))
    obj, err = parse_reply(raw)
    if obj is None:
        return dict(out, stage="parse", error=err)
    d, err = validate_draft(obj, ctx)
    if d is None:
        return dict(out, stage="validate", error=err)
    out["draft"] = d
    if d["action"] in ("ask", "unsupported"):
        return dict(out, ok=True, stage=d["action"])
    if d["action"] == "create_department":
        plan = department.plan_department(intent_text, lab_text, d["name"], d["vlan"], d["router"])
    else:
        plan = department.plan_removal(intent_text, lab_text, d["vlan"])
    out["plan"] = {"ok": plan["ok"], "errors": plan["errors"], "summary": plan.get("summary") or []}
    if not plan["ok"]:
        return dict(out, stage="plan", error="; ".join(plan["errors"]))
    return dict(out, ok=True, stage="ready")


# ---------------------------------------------------------------- hai bộ não
def _post(opener, url: str, body: dict, headers: dict, timeout: float) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json", **headers}, method="POST")
    with opener(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ollama_llm(model: str = OLLAMA_MODEL, url: str = OLLAMA_URL, timeout: float = 180,
               opener=urllib.request.urlopen):
    def call(prompt: str) -> str:
        body = {"model": model, "prompt": prompt, "stream": False, "format": "json",
                "options": {"temperature": 0}}
        try:
            return _post(opener, url + "/api/generate", body, {}, timeout)["response"]
        except urllib.error.HTTPError as exc:
            raise AssistantError(f"Ollama trả lỗi HTTP {exc.code} (đã tải model {model} chưa? ollama list)") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AssistantError(f"Không gọi được Ollama ở {url} ({exc}). Thử: sudo systemctl start ollama") from None
        except (KeyError, ValueError):
            raise AssistantError("Ollama trả về dữ liệu lạ.") from None
    call.label = f"ollama:{model}"
    return call


GEMINI_HTTP = {400: "yêu cầu bị từ chối (tên model sai?)", 401: "khóa không hợp lệ", 403: "khóa không có quyền",
               404: "không có model này", 429: "hết hạn mức miễn phí, đợi một lúc rồi thử lại",
               500: "máy chủ Google lỗi", 503: "máy chủ Google đang quá tải"}


def gemini_llm(key: str, model: str = GEMINI_MODEL, timeout: float = 60, opener=urllib.request.urlopen):
    if not key:
        raise AssistantError(f"Chưa có khóa Gemini (GEMINI_API_KEY trong {ENV_PATH}).")
    url = GEMINI_URL.format(model=model)          # khóa đi trong header, không nằm trong URL hay nhật ký

    def call(prompt: str) -> str:
        cfg = {"temperature": 0, "responseMimeType": "application/json"}
        if model.startswith("gemini-2.5-flash"):
            cfg["thinkingConfig"] = {"thinkingBudget": 0}   # việc nhỏ, không cần "suy nghĩ": nhanh và rẻ hạn mức
        body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": cfg}
        try:
            data = _post(opener, url, body, {"x-goog-api-key": key}, timeout)
        except urllib.error.HTTPError as exc:
            raise AssistantError(f"Gemini trả lỗi HTTP {exc.code}: {GEMINI_HTTP.get(exc.code, 'lỗi khác')}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AssistantError(f"Không gọi được Gemini (mất mạng?): {type(exc).__name__}") from None
        try:
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError):
            raise AssistantError("Gemini không trả nội dung (có thể bị bộ lọc an toàn chặn).") from None
    call.label = f"gemini:{model}"
    return call


def load_env(path: str = ENV_PATH) -> dict:
    """Đọc tệp KEY=VALUE. Không có tệp thì trả {}."""
    out = {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return out
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def make_llm(backend: str, model: str | None = None, env_path: str = ENV_PATH):
    if backend == "ollama":
        return ollama_llm(model or OLLAMA_MODEL)
    if backend == "gemini":
        env = load_env(env_path)
        key = env.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
        return gemini_llm(key, model or env.get("GEMINI_MODEL") or GEMINI_MODEL)
    raise AssistantError(f"Không biết bộ não '{backend}' (chọn ollama hoặc gemini).")


# ---------------------------------------------------------------- dòng lệnh
def show(res: dict, say=print) -> None:
    say(f"Bộ não: {res['backend']}   thời gian: {res['elapsed_s']} s")
    if res["draft"]:
        say("Bản nháp AI đề xuất: " + json.dumps(res["draft"], ensure_ascii=False))
    stage = res["stage"]
    if stage == "ready":
        say("Kiểm tra: HỢP LỆ. Nếu thực hiện, hệ thống sẽ:")
        for line in res["plan"]["summary"]:
            say("  - " + line)
    elif stage == "ask":
        say("AI cần hỏi lại: " + res["draft"]["question"])
    elif stage == "unsupported":
        say("AI không soạn được: " + res["draft"]["reason"])
    else:
        say(f"TỪ CHỐI ở bước {stage}: {res['error']}")
        if res["raw"] and stage in ("parse", "validate"):
            say("Câu trả lời gốc của AI: " + res["raw"][:300])
    say("Đây chỉ là bản nháp: chưa thay đổi gì. Muốn thực hiện: tab Thao tác -> Thêm/Xóa phòng ban, "
        "xem trước rồi xác nhận.")


def main(argv=None, *, llm=None, say=print) -> int:
    ap = argparse.ArgumentParser(description="Trợ lý AI: dịch yêu cầu tiếng Việt thành bản nháp thao tác")
    ap.add_argument("text", help="câu yêu cầu, đặt trong dấu ngoặc kép")
    ap.add_argument("--backend", choices=("ollama", "gemini"), default="ollama")
    ap.add_argument("--model", help=f"mặc định: {OLLAMA_MODEL} hoặc {GEMINI_MODEL}")
    ap.add_argument("--intent", default=INTENT_PATH)
    ap.add_argument("--lab", default=LAB_PATH)
    ap.add_argument("--show-prompt", action="store_true", help="in prompt gửi cho AI (để học và kiểm tra)")
    args = ap.parse_args(argv)
    intent_text = Path(args.intent).read_text(encoding="utf-8")
    lab_text = Path(args.lab).read_text(encoding="utf-8")
    if args.show_prompt:
        say(build_prompt(" ".join(args.text.split()), context(intent_text, lab_text)))
        say("-" * 60)
    try:
        llm = llm or make_llm(args.backend, args.model)
    except AssistantError as exc:
        say(f"Lỗi: {exc}")
        return 1
    res = draft(args.text, llm, intent_text, lab_text)
    show(res, say)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

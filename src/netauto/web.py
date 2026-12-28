"""API HTTP (FastAPI) và trang web cho hệ thống.

Chạy: python3 -m netauto.web [--host 127.0.0.1] [--port 8000]
Tài liệu API tự sinh: http://127.0.0.1:8000/docs

- Đường GET chỉ đọc (27A, 28A).
- Đường POST (28B) có thể thay đổi mạng, nên có ba lớp bảo vệ:
  1. Mã xác thực ngẫu nhiên sinh mỗi lần khởi động, chỉ nằm trong trang do chính máy chủ này phục vụ
     (trang web ở nguồn khác không đọc được nên không giả mạo được yêu cầu).
  2. Chỉ nhận khi tiêu đề Host là chính máy này (chống DNS rebinding). Thiết bị khác chỉ vào được qua cổng
     HTTPS của netauto.lan (Ngày 68, mặc định tắt), nơi Host đã được kiểm tra; quyền theo tài khoản.
  3. Áp dụng thật phải gửi confirm=true, không chạy chồng, không chạy khi bộ tự sửa đang chạy.
"""
import argparse
import hmac
import json
import secrets
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from netauto import actions, aireport, assistant, auth, configview, db, department, deptexec, intentai, intentload, labjobs, lan, maintenance, netdesign, risk, webauth, webdata, webops
from netauto import intent as intent_mod
from netauto.intent import INTENT_PATH

INDEX = Path(__file__).resolve().parent / "static" / "index.html"
LOGIN = Path(__file__).resolve().parent / "static" / "login.html"
TOKEN_PLACEHOLDER = "__NETAUTO_TOKEN__"
LOCAL_HOSTNAMES = ("127.0.0.1", "localhost", "::1")
OUTPUT_TAIL = 8000          # chỉ trả phần cuối của đầu ra dài
CONFIG_CACHE_S = 3


class PlanBody(BaseModel):
    node: str | None = None
    structured: bool = False          # Ngày 39: true = trả kế hoạch dạng dữ liệu (plan --json)


class ApplyBody(BaseModel):
    node: str | None = None
    confirm: bool = False
    prune: bool = False               # Ngày 40: duyệt gỡ phần thừa (chỉ cho một thiết bị)
    confirm_text: str = ""            # Ngày 40: rủi ro cao thì phải là đúng tên thiết bị
    plan_sha: str = ""                # 28/12: mã của bản xem trước; có gửi thì kế hoạch lập lại phải giống hệt


class OpenBody(BaseModel):
    nodes: str = "*"
    reason: str = ""
    ttl_s: int = maintenance.DEFAULT_TTL_S


class DepartmentBody(BaseModel):
    name: str = ""
    vlan: int | None = None
    router: str = ""
    confirm: bool = False
    plan_sha: str = ""                # 28/12: mã của bản xem trước, bắt buộc khi xác nhận


class AssistantBody(BaseModel):
    text: str = ""
    backend: str = "ollama"


class IntentAiBody(BaseModel):
    text: str = ""                    # yêu cầu bằng lời
    base: str = ""                    # nội dung đang có trong ô soạn intent
    backend: str = "ollama"


class DesignBody(BaseModel):
    text: str = ""
    backend: str = "gemini"


class RemoveBody(BaseModel):
    vlan: int | None = None
    confirm: bool = False
    plan_sha: str = ""


class IntentBody(BaseModel):
    text: str = ""
    confirm: bool = False
    prune: bool = False
    note: str = ""
    base_sha: str = ""                # Ngày 67: intent lúc xem trước; đổi rồi thì không cho nạp đè


class LoginBody(BaseModel):
    username: str = ""
    password: str = ""


class UserBody(BaseModel):
    username: str = ""
    password: str = ""
    role: str = ""


class RoleBody(BaseModel):
    role: str = ""


class RenameBody(BaseModel):
    new_name: str = ""


class PasswordBody(BaseModel):
    password: str = ""


class CloseBody(BaseModel):
    id: int | None = None


class LabStartBody(BaseModel):
    kind: str = ""                    # single | batch (Ngày 41)
    faults: list[str] = []
    runs: int = 1
    remediate: bool = True
    confirm: bool = False


def parse_plan_json(text: str):
    """Dòng JSON cuối cùng trong đầu ra của plan --json; None nếu không có (lỗi, cảnh báo lạ): trang sẽ hiện chữ."""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                return None
    return None


def create_app(db_path: str = db.DB_PATH, *, token: str | None = None, runner=actions,
               dept=deptexec, intent_path: str = INTENT_PATH, lab_path: str = deptexec.LAB_PATH,
               auth_enabled: bool = False, view=configview, lab_mode: bool | None = None, lab=labjobs,
               assistant_llm=None, design_dir: str = netdesign.FOLDER) -> FastAPI:
    """auth_enabled=True: mọi yêu cầu (trừ trang đăng nhập) cần phiên đăng nhập và đủ vai trò (33B).
    lab_mode=True: có thêm các đường /api/lab để gây lỗi có chủ đích (Ngày 41). None = theo NETAUTO_LAB_MODE."""
    lab_mode = labjobs.enabled() if lab_mode is None else lab_mode
    def authz(request: Request):
        request.state.user = None
        if not auth_enabled:
            return
        conn = auth.connect(db_path)
        try:
            res = webauth.authorize(conn, request.cookies.get(webauth.COOKIE), request.method,
                                    request.url.path, maintenance.now())
        finally:
            conn.close()
        request.state.user = res["user"]
        if not res["ok"]:
            raise HTTPException(res["status"], res["detail"])

    app = FastAPI(title="netauto", description="API của hệ thống Network Automation",
                  dependencies=[Depends(authz)])
    token = token or secrets.token_urlsafe(16)
    apply_gate = threading.Lock()                 # tối đa một lần áp dụng từ web cùng lúc
    tracker = webops.Tracker(lambda: db.connect(db_path), secrets.token_hex(8))      # 28/12: việc đang chạy, ai cũng thấy

    def busy_text() -> str:
        now = tracker.now
        return (f"{now['title']} đang chạy ({now['actor'].removeprefix('web:')} bắt đầu lúc {now['started_at'][11:19]}). "
                "Chờ xong rồi làm tiếp." if now else "Đang có một thao tác thay đổi mạng khác chạy.")

    def tracked(kind: str, title: str, fn, outcome):
        """Chạy fn và ghi lại kết quả THẬT. outcome(kết quả) -> (trạng thái, câu tóm tắt)."""
        op_id = tracker.begin(kind, title, actions.current_actor.get())
        try:
            res = fn()
        except HTTPException as exc:                 # quá thời gian: có thể còn dở dang, không nói là chưa chạy
            tracker.end("unknown" if exc.status_code == 504 else "failed", str(exc.detail))
            raise
        except BaseException as exc:
            tracker.end("unknown", f"Lỗi ngoài dự kiến khi đang chạy: {exc}")
            raise
        state, text = outcome(res)
        tracker.end(state, text, res)
        return {**res, "op_id": op_id}

    def dept_outcome(res: dict):
        return webops.state_of(res), res.get("message") or ""

    def query(fn, *args, **kwargs):
        # mỗi yêu cầu mở kết nối riêng: SQLite không cho dùng chung kết nối giữa các luồng
        conn = db.connect(db_path)
        try:
            webdata.ensure_all(conn)
            return fn(conn, *args, **kwargs)
        finally:
            conn.close()

    login_limiter = lan.LoginLimiter()

    def check_host(request: Request):
        if request.scope.get("netauto_lan"):          # đã qua lan.Gate: Host đúng là IP đang kết nối tới
            return
        hostname = urlsplit("//" + request.headers.get("host", "")).hostname
        if hostname not in LOCAL_HOSTNAMES:
            raise HTTPException(403, "Thao tác ghi chỉ được phép từ chính máy chạy hệ thống.")

    def guard(request: Request):
        check_host(request)
        sent = request.headers.get("x-netauto-token", "")
        if not hmac.compare_digest(sent.encode(), token.encode()):
            raise HTTPException(403, "Thiếu hoặc sai mã xác thực. Hãy tải lại trang.")

    def acting(request: Request):
        """Ghi nhớ người đang thao tác (cho nhật ký kiểm toán và cửa sổ bảo trì) trong ngữ cảnh của yêu cầu này."""
        user = getattr(request.state, "user", None)
        if user:
            actions.current_actor.set(f"web:{user['username']}")
        return user

    def noted(request: Request, result: str, detail: dict):
        acting(request)
        try:
            actions.record_audit(db_path, result, maintenance.ALL, detail)
        except Exception:
            pass

    def checked_node(node):
        try:
            return actions.check_node(node, webdata.node_names())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    def shown(kind: str, code: int, text: str) -> dict:
        return {"exit_code": code, "meaning": actions.meaning(kind, code, text),
                "output": text[-OUTPUT_TAIL:]}

    # ------------------------------------------------------------ trang và đọc dữ liệu
    @app.get("/login", include_in_schema=False)
    def login_page():
        return HTMLResponse(LOGIN.read_text(encoding="utf-8"))

    @app.get("/", include_in_schema=False)
    def index(request: Request):
        if auth_enabled and request.state.user is None:
            return HTMLResponse(LOGIN.read_text(encoding="utf-8"))
        html = INDEX.read_text(encoding="utf-8").replace(TOKEN_PLACEHOLDER, token)
        return HTMLResponse(html)

    @app.get("/api/status")
    def status():
        return {**query(webdata.overview, db_path=db_path, intent_path=intent_path), "operation": query(tracker.view)}

    @app.get("/api/operations/{op_id}")
    def operation(op_id: int):
        """28/12: kết quả đầy đủ của một thay đổi chạy từ web, để trang mở lại vẫn xem được."""
        got = query(webops.get, op_id, tracker.boot)
        if got is None:
            raise HTTPException(404, "không có thao tác này")
        return got

    @app.get("/api/nodes")
    def nodes():
        return {"nodes": webdata.node_names()}

    @app.get("/api/topology")
    def topology():
        return query(webdata.topology)

    @app.get("/api/history")
    def history(range: str | None = None):
        return query(webdata.history, range)

    @app.get("/api/moment")
    def moment(at: str | None = None):
        try:
            return query(webdata.moment, at)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/incidents")
    def incident_list(limit: int | None = None, only_open: bool = False):
        return query(webdata.incident_list, limit, only_open)

    @app.get("/api/events")
    def incident_events(limit: int | None = None, only_open: bool = False, state: str | None = None):
        try:
            return query(webdata.incident_events, limit, only_open, state=state,
                         intent_path=intent_path, db_path=db_path)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/incidents/{incident_id}/advice")
    def incident_advice(incident_id: int):
        """Ngày 36: cách khắc phục một sự cố (chỉ đọc, không chạy lệnh nào)."""
        got = query(webdata.incident_advice, incident_id, intent_path=intent_path, db_path=db_path)
        if got is None:
            raise HTTPException(status_code=404, detail="không có sự cố này")
        return got

    @app.get("/api/health")
    def health_history(limit: int | None = None):
        return query(webdata.health_history, limit)

    @app.get("/api/remediations")
    def remediation_list(limit: int | None = None):
        return query(webdata.remediation_list, limit)

    @app.get("/api/injections")
    def injection_list(limit: int | None = None):
        return query(webdata.injection_list, limit)

    @app.get("/api/ai-evaluation")
    def ai_evaluation():
        return aireport.load(db_path)

    @app.get("/api/maintenance")
    def maintenance_list(limit: int | None = None):
        return query(webdata.maintenance_list, limit)

    @app.get("/api/audit")
    def audit_list(limit: int | None = None, category: str | None = None):
        try:
            return query(webdata.audit_list, limit, category)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/audit/{entry_id}")
    def audit_detail(entry_id: int):
        entry = query(webdata.audit_detail, entry_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="không có bản ghi kiểm toán này")
        return entry

    # ------------------------------------------------------------ thao tác ghi (28B)
    @app.post("/api/plan", dependencies=[Depends(guard)])
    def plan(body: PlanBody, request: Request):
        acting(request)
        node = checked_node(body.node)
        try:
            code, text = runner.run_plan_json(node) if body.structured else runner.run_plan(node, db_path)
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "Lập kế hoạch quá lâu nên đã bị dừng.") from None
        result = shown("plan", code, text)
        if body.structured:
            result["plan"] = parse_plan_json(text)
            result["plan_sha"] = webops.sync_fingerprint(result["plan"]) if result["plan"] else ""
            result["risk"] = (risk.assess_plan(result["plan"], intent_mod.load_intent(intent_path), node)
                              if result["plan"] else None)
        return result

    def check_plan(node, sent: str) -> None:
        """28/12: thiết bị hoặc intent có thể đã đổi từ lúc xem trước. Lập lại kế hoạch, khác một mục là không chạy."""
        try:
            _, text = runner.run_plan_json(node)
        except subprocess.TimeoutExpired:
            raise HTTPException(409, "Lập lại kế hoạch để đối chiếu quá lâu nên đã dừng; chưa áp dụng gì.") from None
        plan = parse_plan_json(text)
        if plan is None:
            raise HTTPException(502, "Không lập lại được kế hoạch để đối chiếu; chưa áp dụng gì.")
        if webops.sync_fingerprint(plan) != sent:
            raise HTTPException(409, webops.STALE)

    def check_prune(node, typed: str) -> None:
        """Ngày 40: gỡ phần thừa chỉ cho một thiết bị; máy chủ tự lập kế hoạch và tính rủi ro, rủi ro cao thì
        phải gõ đúng tên thiết bị. Không tin vào mức rủi ro mà trang gửi lên."""
        if not node:
            raise HTTPException(400, "Gỡ phần thừa phải chọn một thiết bị cụ thể.")
        try:
            _, text = runner.run_plan_json(node)
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "Lập kế hoạch để đánh giá rủi ro quá lâu nên đã dừng; chưa gỡ gì.") from None
        plan = parse_plan_json(text)
        if plan is None:
            raise HTTPException(502, "Không lập được kế hoạch để đánh giá rủi ro; chưa gỡ gì.")
        assessed = risk.assess_plan(plan, intent_mod.load_intent(intent_path), node)
        if assessed["level"] == "high" and (typed or "").strip() != assessed["confirm_word"]:
            raise HTTPException(400, f"Thay đổi rủi ro cao: gõ đúng tên thiết bị ({assessed['confirm_word']}) để xác nhận.")

    @app.post("/api/apply", dependencies=[Depends(guard)])
    def apply(body: ApplyBody, request: Request):
        acting(request)
        if not body.confirm:
            raise HTTPException(400, "Áp dụng thật phải gửi confirm=true.")
        node = checked_node(body.node)
        if not apply_gate.acquire(blocking=False):
            raise HTTPException(409, busy_text())
        try:
            try:
                query(actions.check_apply_allowed, maintenance.now())
            except actions.Busy as exc:
                raise HTTPException(409, str(exc)) from None
            if body.prune:
                check_prune(node, body.confirm_text)
            if body.plan_sha:
                check_plan(node, body.plan_sha)

            def run():
                try:
                    code, text = (runner.run_apply(node, db_path, prune=True) if body.prune
                                  else runner.run_apply(node, db_path))
                except subprocess.TimeoutExpired:
                    raise HTTPException(504, "apply chạy quá lâu nên đã bị dừng (có thể còn dở dang). "
                                             "Xem tab Kiểm toán.") from None
                return shown("apply", code, text)
            return tracked("sync", "Đồng bộ " + (node or "toàn mạng"), run,
                           lambda r: ("ok" if r["exit_code"] == 0 else "failed", f"Mã thoát {r['exit_code']}: {r['meaning']}"))
        finally:
            apply_gate.release()

    @app.post("/api/maintenance/open", dependencies=[Depends(guard)])
    def maintenance_open(body: OpenBody, request: Request):
        acting(request)
        if apply_gate.locked():
            raise HTTPException(409, busy_text())
        try:
            wid = query(actions.open_maintenance, body.nodes, body.reason, body.ttl_s,
                        webdata.node_names(), db_path)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"window": wid}

    @app.post("/api/maintenance/close", dependencies=[Depends(guard)])
    def maintenance_close(body: CloseBody, request: Request):
        acting(request)
        if apply_gate.locked():                      # đóng mọi cửa sổ sẽ đóng cả cửa sổ của việc đang chạy
            raise HTTPException(409, busy_text())
        return {"closed": query(actions.close_maintenance, body.id, db_path)}

    # ------------------------------------------------------------ thêm phòng ban (32B)
    def dept_plan(body: DepartmentBody) -> dict:
        try:
            with open(intent_path, encoding="utf-8") as f1, open(lab_path, encoding="utf-8") as f2:
                intent_text, lab_text = f1.read(), f2.read()
        except OSError as exc:
            raise HTTPException(500, f"Không đọc được intent hoặc topology: {exc}") from None
        if body.vlan is None:
            raise HTTPException(400, "Thiếu số VLAN.")
        return department.plan_department(intent_text, lab_text, body.name, body.vlan, body.router)

    @app.post("/api/department/preview", dependencies=[Depends(guard)])
    def department_preview(body: DepartmentBody):
        plan = dept_plan(body)
        if not plan["ok"]:
            return {"ok": False, "errors": plan["errors"]}
        return {"ok": True, "errors": [], "spec": plan["spec"], "summary": plan["summary"], "plan_sha": webops.dept_fingerprint(plan),
                "commands": [" ".join(s["argv"][:6]) + " ..." if len(s["argv"]) > 6 else " ".join(s["argv"])
                             for s in plan["steps"]]}

    @app.post("/api/department", dependencies=[Depends(guard)])
    def department_create(body: DepartmentBody, request: Request):
        acting(request)
        if not body.confirm:
            raise HTTPException(400, "Tạo phòng ban thật phải gửi confirm=true.")
        if not apply_gate.acquire(blocking=False):
            raise HTTPException(409, busy_text())
        try:
            plan = dept_plan(body)                     # lập lại kế hoạch: không tin bản xem trước cũ
            if not plan["ok"]:
                raise HTTPException(400, "; ".join(plan["errors"]))
            if body.plan_sha != webops.dept_fingerprint(plan):       # 28/12: chỉ chạy đúng thứ người dùng đã xem trước
                raise HTTPException(409, webops.STALE if body.plan_sha else webops.MISSING)
            try:
                query(actions.check_apply_allowed, maintenance.now())
            except actions.Busy as exc:
                raise HTTPException(409, str(exc)) from None
            conn = db.connect(db_path)
            try:
                maintenance.ensure_schema(conn)
                return tracked("add", f"Thêm phòng {plan['spec']['name']} (VLAN {plan['spec']['vlan']})",
                               lambda: dept.create_department(plan, conn=conn, db_path=db_path, intent_path=intent_path,
                                                              lab_path=lab_path, run_apply=runner.run_apply), dept_outcome)
            finally:
                conn.close()
        finally:
            apply_gate.release()

    # ------------------------------------------------------------ xóa phòng ban (32F)
    def read_texts():
        try:
            with open(intent_path, encoding="utf-8") as f1, open(lab_path, encoding="utf-8") as f2:
                return f1.read(), f2.read()
        except OSError as exc:
            raise HTTPException(500, f"Không đọc được intent hoặc topology: {exc}") from None

    # ------------------------------------------------------------ Ngày 37: nạp intent
    @app.get("/api/intent")
    def intent_current():
        try:
            text = Path(intent_path).read_text(encoding="utf-8")
        except OSError as exc:
            raise HTTPException(500, f"Không đọc được tệp intent: {exc}") from None
        return {"path": intent_path, "text": text, "sha": intentload.sha(text),
                "versions": query(intentload.list_versions)}

    @app.get("/api/intent/versions/{version_id}")
    def intent_version(version_id: int):
        got = query(intentload.get_version, version_id)
        if got is None:
            raise HTTPException(404, "không có phiên bản này")
        return got

    @app.post("/api/intent/preview", dependencies=[Depends(guard)])
    def intent_preview(body: IntentBody, request: Request):
        acting(request)
        return intentload.preview(body.text, intent_path=intent_path, lab_path=lab_path,
                                  run_plan=runner.run_plan_intent)

    @app.post("/api/intent/load", dependencies=[Depends(guard)])
    def intent_load(body: IntentBody, request: Request):
        acting(request)
        if not body.confirm:
            raise HTTPException(400, "Nạp intent phải gửi confirm=true.")
        if not body.base_sha:
            raise HTTPException(409, webops.MISSING)
        if not apply_gate.acquire(blocking=False):
            raise HTTPException(409, busy_text())
        try:
            try:
                query(actions.check_apply_allowed, maintenance.now())
            except actions.Busy as exc:
                raise HTTPException(409, str(exc)) from None
            conn = db.connect(db_path)
            try:
                webdata.ensure_all(conn)
                note = " ".join(body.note.split())[:80]
                return tracked("intent", "Nạp intent" + (f" ({note})" if note else ""),
                               lambda: intentload.load(body.text, conn=conn, db_path=db_path, intent_path=intent_path,
                                                       lab_path=lab_path, prune=body.prune, note=body.note,
                                                       run_apply=runner.run_apply, base_sha=body.base_sha), dept_outcome)
            finally:
                conn.close()
        finally:
            apply_gate.release()

    @app.get("/api/dhcp")
    def dhcp_view():
        return query(webdata.dhcp_view, intent_path=intent_path)

    @app.get("/api/departments")
    def departments():
        return {"items": department.list_departments(*read_texts())}

    @app.post("/api/assistant/draft", dependencies=[Depends(guard)])
    def assistant_draft(body: AssistantBody, request: Request):
        """Ngày 61: trợ lý AI soạn nháp. Không áp dụng gì; web chỉ điền sẵn form để người xem trước và xác nhận."""
        res = assistant.web_draft(body.text, body.backend, *read_texts(), make=assistant_llm)
        noted(request, "TRỢ LÝ AI SOẠN NHÁP", {"text": " ".join(body.text.split())[:300], "backend": res["backend"],
                                                "stage": res["stage"], "by": res["by"], "draft": res["draft"],
                                                "elapsed_s": res["elapsed_s"]})
        return res

    @app.post("/api/assistant/intent", dependencies=[Depends(guard)])
    def assistant_intent(body: IntentAiBody, request: Request):
        """Ngày 67: lời tiếng Việt -> phần thay đổi của tệp intent. Trả nội dung mới cho ô soạn; không ghi tệp."""
        base = body.base if body.base.strip() else read_texts()[0]
        res = intentai.web_edit(body.text, body.backend, base, make=assistant_llm)
        noted(request, "TRỢ LÝ AI SOẠN INTENT", {
            "text": " ".join(body.text.split())[:intentai.MAX_TEXT], "backend": res["backend"], "ok": res["ok"],
            "stage": res["stage"], "items": [{"status": i["status"], "title": i["title"]} for i in res["items"]],
            "elapsed_s": res["elapsed_s"]})
        return res

    @app.post("/api/assistant/design", dependencies=[Depends(guard)])
    def assistant_design(body: DesignBody, request: Request):
        """Ngày 70: mô tả công ty -> bản thiết kế cả mạng, lưu vào data/designs. Dựng lab cần quyền trên máy chủ
        (containerlab), nên không làm từ web; sơ đồ lab cũng không nhận từ trình duyệt."""
        res = netdesign.web_design(body.text, body.backend, make=assistant_llm, folder=design_dir)
        noted(request, "TRỢ LÝ AI THIẾT KẾ MẠNG", {
            "text": " ".join(body.text.split())[:netdesign.MAX_TEXT], "backend": res["backend"], "ok": res["ok"],
            "stage": res["stage"], "code": res["code"], "rooms": [r["name"] for r in res["rooms"]], "elapsed_s": res["elapsed_s"]})
        return res

    @app.post("/api/department/remove/preview", dependencies=[Depends(guard)])
    def department_remove_preview(body: RemoveBody):
        plan = department.plan_removal(*read_texts(), body.vlan)
        if not plan["ok"]:
            return {"ok": False, "errors": plan["errors"]}
        return {"ok": True, "errors": [], "spec": plan["spec"], "summary": plan["summary"], "plan_sha": webops.dept_fingerprint(plan),
                "commands": [" ".join(c) for c in plan["steps"]]}

    @app.post("/api/department/remove", dependencies=[Depends(guard)])
    def department_remove(body: RemoveBody, request: Request):
        acting(request)
        if not body.confirm:
            raise HTTPException(400, "Xóa phòng ban thật phải gửi confirm=true.")
        if not apply_gate.acquire(blocking=False):
            raise HTTPException(409, busy_text())
        try:
            plan = department.plan_removal(*read_texts(), body.vlan)   # lập lại, không tin bản xem trước cũ
            if not plan["ok"]:
                raise HTTPException(400, "; ".join(plan["errors"]))
            if body.plan_sha != webops.dept_fingerprint(plan):       # 28/12: chỉ chạy đúng thứ người dùng đã xem trước
                raise HTTPException(409, webops.STALE if body.plan_sha else webops.MISSING)
            try:
                query(actions.check_apply_allowed, maintenance.now())
            except actions.Busy as exc:
                raise HTTPException(409, str(exc)) from None
            conn = db.connect(db_path)
            try:
                maintenance.ensure_schema(conn)
                return tracked("remove", f"Xóa phòng {plan['spec']['name']} (VLAN {plan['spec']['vlan']})",
                               lambda: dept.remove_department(plan, conn=conn, db_path=db_path, intent_path=intent_path,
                                                              lab_path=lab_path, run_apply=runner.run_apply), dept_outcome)
            finally:
                conn.close()
        finally:
            apply_gate.release()

    # ------------------------------------------------------------ xem cấu hình thiết bị (33D, chỉ đọc)
    config_cache: dict = {}
    config_lock = threading.Lock()

    @app.get("/api/config/{node}")
    def config_of(node: str):
        try:
            intent = intent_mod.load_intent(intent_path)
        except Exception as exc:
            raise HTTPException(500, f"Không đọc được intent: {exc}") from None
        if configview.role_of(node, intent) is None:
            raise HTTPException(404, f"Không có thiết bị '{node}'.")
        with config_lock:                              # tránh dồn dập lệnh vào thiết bị: dùng lại kết quả trong 3 giây
            hit = config_cache.get(node)
            if hit and time.monotonic() - hit[0] < CONFIG_CACHE_S:
                return hit[1]
            result = view.build_view(node, intent)
            config_cache[node] = (time.monotonic(), result)
            return result

    # ------------------------------------------------------------ gây lỗi để đo (Ngày 41, chỉ ở chế độ lab)
    if lab_mode:
        def lab_conn():
            conn = db.connect(db_path)
            webdata.ensure_all(conn)
            lab.ensure_schema(conn)
            return conn

        @app.get("/api/lab")
        def lab_status():
            conn = lab_conn()
            try:
                return lab.status(conn, db_path)
            finally:
                conn.close()

        @app.post("/api/lab/start", dependencies=[Depends(guard)])
        def lab_start(body: LabStartBody, request: Request):
            if not body.confirm:
                raise HTTPException(400, "Gây lỗi thật phải gửi confirm=true.")
            if apply_gate.locked():
                raise HTTPException(409, busy_text())
            acting(request)
            conn = lab_conn()
            try:
                job = lab.start(conn, db_path, {"kind": body.kind, "faults": body.faults, "runs": body.runs,
                                                "remediate": body.remediate}, actions.current_actor.get())
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            except lab.Refused as exc:
                raise HTTPException(409, str(exc)) from None
            finally:
                conn.close()
            noted(request, "ĐO LƯỜNG BẮT ĐẦU", {"job": job["id"], "kind": "thử một lỗi" if job["kind"] == "single" else "đợt đo",
                                                "faults": job["faults"], "runs": job["runs"],
                                                "remediate": "có" if job["remediate"] else "không"})
            return {"ok": True, "job": job}

        @app.post("/api/lab/stop", dependencies=[Depends(guard)])
        def lab_stop(request: Request):
            conn = lab_conn()
            try:
                job = lab.stop(conn)
            except lab.Refused as exc:
                raise HTTPException(409, str(exc)) from None
            finally:
                conn.close()
            noted(request, "ĐO LƯỜNG DỪNG", {"job": job["id"]})
            return {"ok": True, "job": job}

    # ------------------------------------------------------------ đăng nhập và tài khoản (33B)
    @app.get("/api/login-info")
    def login_info():
        conn = auth.connect(db_path)
        try:
            return {"auth": auth_enabled, "has_users": auth.count_users(conn) > 0}
        finally:
            conn.close()

    @app.post("/api/login", dependencies=[Depends(check_host)])
    def login(body: LoginBody, request: Request, response: Response):
        if not auth_enabled:
            raise HTTPException(400, "Đăng nhập đang tắt (máy chủ chạy với --no-auth).")
        remote = request.client.host if request.scope.get("netauto_lan") and request.client else ""
        if remote and login_limiter.blocked(remote):
            raise HTTPException(429, f"Thiết bị này đã đăng nhập sai {lan.LOGIN_FAILS} lần. Thử lại sau "
                                     f"{lan.LOGIN_WINDOW_S // 60} phút.")
        conn = auth.connect(db_path)
        try:
            res = webauth.login_attempt(conn, db_path, body.username, body.password, maintenance.now(), remote)
        finally:
            conn.close()
        if remote:
            (login_limiter.passed if res["status"] == 200 else login_limiter.failed)(remote)
        if res["status"] != 200:
            raise HTTPException(res["status"], res["detail"])
        response.set_cookie(webauth.COOKIE, res["token"], max_age=auth.SESSION_HOURS * 3600,
                            httponly=True, samesite="strict", path="/",
                            secure=request.url.scheme == "https")
        return {"user": res["user"]}

    @app.post("/api/logout", dependencies=[Depends(guard)])
    def logout(request: Request, response: Response):
        conn = auth.connect(db_path)
        try:
            auth.end_session(conn, request.cookies.get(webauth.COOKIE))
        finally:
            conn.close()
        response.delete_cookie(webauth.COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/me")
    def me(request: Request):
        user = getattr(request.state, "user", None)
        if not auth_enabled:
            return {"auth": False, "user": None, "role": "admin", "role_name": auth.ROLE_NAME["admin"]}
        return {"auth": True, "user": user, "role": user["role"], "role_name": auth.ROLE_NAME[user["role"]]}

    def with_users(fn, request: Request, result: str, detail: dict):
        conn = auth.connect(db_path)
        try:
            fn(conn)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        finally:
            conn.close()
        noted(request, result, detail)
        return {"ok": True}

    @app.get("/api/users")
    def users_list():
        conn = auth.connect(db_path)
        try:
            return {"items": auth.list_users(conn)}
        finally:
            conn.close()

    @app.post("/api/users", dependencies=[Depends(guard)])
    def users_create(body: UserBody, request: Request):
        return with_users(lambda c: auth.create_user(c, body.username, body.password, body.role, maintenance.now()),
                          request, "TÀI KHOẢN TẠO", {"user": body.username.strip().lower(), "role": body.role})

    @app.post("/api/users/{name}/role", dependencies=[Depends(guard)])
    def users_role(name: str, body: RoleBody, request: Request):
        return with_users(lambda c: auth.set_role(c, name, body.role), request, "TÀI KHOẢN ĐỔI QUYỀN",
                          {"user": name, "role": body.role})

    @app.post("/api/users/{name}/rename", dependencies=[Depends(guard)])
    def users_rename(name: str, body: RenameBody, request: Request):
        return with_users(lambda c: auth.rename_user(c, name, body.new_name), request, "TÀI KHOẢN ĐỔI TÊN",
                          {"user": name, "new_name": body.new_name.strip().lower()})

    @app.post("/api/users/{name}/disable", dependencies=[Depends(guard)])
    def users_disable(name: str, request: Request):
        return with_users(lambda c: auth.set_disabled(c, name, True), request, "TÀI KHOẢN KHÓA", {"user": name})

    @app.post("/api/users/{name}/enable", dependencies=[Depends(guard)])
    def users_enable(name: str, request: Request):
        return with_users(lambda c: auth.set_disabled(c, name, False), request, "TÀI KHOẢN MỞ KHÓA", {"user": name})

    @app.post("/api/users/{name}/password", dependencies=[Depends(guard)])
    def users_password(name: str, body: PasswordBody, request: Request):
        return with_users(lambda c: auth.set_password(c, name, body.password), request, "TÀI KHOẢN ĐỔI MẬT KHẨU",
                          {"user": name})

    return app


def main(argv=None) -> None:
    import os
    import uvicorn
    ap = argparse.ArgumentParser(prog="netauto.web")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--db", default=db.DB_PATH)
    ap.add_argument("--no-auth", action="store_true",
                    help="TẮT đăng nhập (chỉ để thử trên máy riêng; ai mở được trang đều thao tác được)")
    args = ap.parse_args(argv)
    os.environ.setdefault("NETAUTO_ACTOR", actions.ACTOR)
    if labjobs.enabled():
        print("!! Chế độ lab đang BẬT (NETAUTO_LAB_MODE=1): quản trị viên có nút gây lỗi để đo trên tab Đo lường.")
    if args.no_auth:
        print("!! Đăng nhập đang TẮT (--no-auth): mọi người mở được trang đều có toàn quyền.")
    else:
        conn = auth.connect(args.db)
        try:
            if auth.count_users(conn) == 0:
                print("!! Chưa có tài khoản nào, chưa ai đăng nhập được. Tạo tài khoản quản trị bằng:\n"
                      "   python3 -m netauto.users add <tên> --role admin")
        finally:
            conn.close()
    app, side = create_app(args.db, auth_enabled=not args.no_auth), None
    if lan.enabled():
        if args.no_auth:
            print("!! Không mở cho thiết bị khác khi đăng nhập đang tắt (--no-auth).")
        else:
            side = lan.start(app)
    try:
        uvicorn.run(app, host=args.host, port=args.port)
    finally:
        lan.stop(side)


if __name__ == "__main__":
    main()

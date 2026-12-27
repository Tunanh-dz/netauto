"""Ngày 37: nạp nguyên một file intent (từ web), có xem trước, phiên bản và tự trả lại khi hỏng.

Quy trình nạp (mỗi bước lỗi đều dừng; đã ghi tệp thì trả lại intent cũ):
  1. kiểm tra: YAML đọc được, intent hợp lệ, khác intent đang dùng, lab có đủ máy và cổng
  2. mở cửa sổ bảo trì cho mọi thiết bị: monitor nạp lại intent ngay khi tệp đổi, nếu không có cửa sổ
     thì nó mở sự cố "thiếu" và bộ tự sửa có thể chen vào giữa chừng
  3. lưu phiên bản đang dùng (nếu chưa lưu) vào bảng intent_versions, rồi ghi tệp mới (tệp tạm + os.replace)
  4. chạy `netauto.apply --yes` (đường chính thức: kiểm chứng, hoàn tác, kiểm toán); `--prune` chỉ khi người chọn
  5. thành công: lưu phiên bản mới, ghi kiểm toán "NẠP INTENT"; không thành công: ghi lại intent cũ,
     ghi "NẠP INTENT LỖI"; cuối cùng luôn đóng cửa sổ bảo trì
Ngày 67: intent mới làm đổi DHCP/DNS thì sau bước 4 có thêm bước cập nhật dịch vụ và cho máy khách bị ảnh hưởng
xin lại địa chỉ (netauto.svcchange), có kiểm chứng; hỏng thì trả lại cả intent cũ lẫn cấu hình dịch vụ cũ.
Xem trước (`preview`) không ghi gì: kế hoạch chạy trên một tệp tạm chứa nội dung mới.
"""
import hashlib
import os
import subprocess
import tempfile
import time
from datetime import datetime

import yaml

from netauto import actions, flowcheck, maintenance, svcchange
from netauto.intent import validate_intent

MAX_BYTES = 64 * 1024
WINDOW_TTL_S = 900
OUT_MAX = 4000
SCHEMA = """
CREATE TABLE IF NOT EXISTS intent_versions (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    saved_at  TEXT NOT NULL,
    actor     TEXT NOT NULL,
    sha256    TEXT NOT NULL,
    note      TEXT NOT NULL DEFAULT '',
    source    TEXT NOT NULL DEFAULT '',
    text      TEXT NOT NULL
);
"""


def ensure_schema(conn) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ kiểm tra
def parse(text):
    """(dữ liệu, []) nếu hợp lệ, (None, [lỗi...]) nếu không."""
    if not isinstance(text, str) or not text.strip():
        return None, ["Nội dung trống."]
    if len(text.encode("utf-8")) > MAX_BYTES:
        return None, [f"Tệp quá lớn (tối đa {MAX_BYTES // 1024} KB)."]
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"dòng {mark.line + 1}, cột {mark.column + 1}: " if mark else ""
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        return None, [f"YAML sai cú pháp ở {where}{problem}"]
    errors = validate_intent(data)
    return (None, errors) if errors else (data, [])


def _change(area, kind, text):
    return {"area": area, "kind": kind, "text": text}


def _fmt(value) -> str:
    if isinstance(value, dict):
        return ", ".join(f"{k}: {_fmt(v)}" for k, v in value.items())
    if isinstance(value, list):
        return "[" + ", ".join(_fmt(v) for v in value) + "]"
    return str(value)


def _scalar_list(v) -> bool:
    return isinstance(v, list) and all(not isinstance(x, (dict, list)) for x in v)


def _detail(path: str, old, new, out: list) -> None:
    """Đi sâu vào phần thay đổi để câu chữ chỉ đúng chỗ đổi (vd. 'trunk.vlans thêm 40')."""
    if isinstance(old, dict) and isinstance(new, dict):
        for k in sorted(set(old) | set(new), key=str):
            sub = f"{path}.{k}" if path else str(k)
            if k not in old:
                out.append(f"{sub} thêm {_fmt(new[k])}")
            elif k not in new:
                out.append(f"{sub} bỏ (trước là {_fmt(old[k])})")
            elif old[k] != new[k]:
                _detail(sub, old[k], new[k], out)
    elif _scalar_list(old) and _scalar_list(new):
        added = [x for x in new if x not in old]
        gone = [x for x in old if x not in new]
        parts = ([f"thêm {_fmt(added)}"] if added else []) + ([f"bỏ {_fmt(gone)}"] if gone else [])
        out.append(f"{path} " + ", ".join(parts or ["đổi thứ tự"]))
    else:
        out.append(f"{path}: {_fmt(old)} → {_fmt(new)}")


def _diff_section(area, label, old: dict, new: dict, out: list) -> None:
    for key in sorted(set(old) | set(new), key=str):
        if key not in old:
            out.append(_change(area, "add", f"Thêm {label} {key}: {_fmt(new[key])}"))
        elif key not in new:
            out.append(_change(area, "remove", f"Bỏ {label} {key}"))
        elif old[key] != new[key]:
            parts: list = []
            _detail("", old[key], new[key], parts)
            out.append(_change(area, "change", f"Đổi {label} {key}: " + "; ".join(parts)))


def _pool_text(p) -> str:
    return (f"{p.get('start')}–{p.get('end')}" + (f", thuê {p['lease']}" if "lease" in p else "")) if isinstance(p, dict) else str(p)


def _diff_services(old, new, out: list) -> None:
    """Ngày 67: chỉ nói đúng chỗ đổi (trước đây in lại cả mục services hai lần, không ai đọc nổi)."""
    if old == new:
        return
    if not isinstance(old, dict) or not isinstance(new, dict):
        kind = "add" if not old else "remove" if not new else "change"
        out.append(_change("services", kind, f"{'Thêm' if not old else 'Bỏ' if not new else 'Đổi'} mục services (DHCP/DNS)"))
        return
    pools = [((x.get("dhcp") or {}).get("pools")) or {} for x in (old, new)]
    for vid in sorted(set(pools[0]) | set(pools[1]), key=str):
        a, b = pools[0].get(vid), pools[1].get(vid)
        if a == b:
            continue
        if a is None:
            out.append(_change("services", "add", f"Thêm dải DHCP VLAN {vid}: {_pool_text(b)}"))
        elif b is None:
            out.append(_change("services", "remove", f"Bỏ dải DHCP VLAN {vid} (trước là {_pool_text(a)})"))
        else:
            out.append(_change("services", "change", f"Đổi dải DHCP VLAN {vid}: {_pool_text(a)} → {_pool_text(b)}"))

    def rest(x):
        return {**x, "dhcp": {k: v for k, v in (x.get("dhcp") or {}).items() if k != "pools"}}
    parts: list = []
    _detail("", rest(old), rest(new), parts)
    if parts:
        out.append(_change("services", "change", "Đổi DHCP/DNS: " + "; ".join(parts)))


def _probe_key(p) -> str:
    return f"{p.get('src')} → {p.get('dst')}" if isinstance(p, dict) else str(p)


def diff(old: dict, new: dict) -> list[dict]:
    """Khác biệt giữa hai intent, dạng câu cho người đọc: [{"area", "kind" (add|remove|change), "text"}]."""
    old, new = old or {}, new or {}
    out: list = []
    for area, label in (("vlans", "VLAN"), ("routers", "router"), ("switches", "switch"), ("hosts", "máy trạm")):
        _diff_section(area, label, old.get(area) or {}, new.get(area) or {}, out)
    old_p = {_probe_key(p) for p in old.get("probes") or []}
    new_p = {_probe_key(p) for p in new.get("probes") or []}
    for p in sorted(new_p - old_p):
        out.append(_change("probes", "add", f"Thêm luồng đo {p}"))
    for p in sorted(old_p - new_p):
        out.append(_change("probes", "remove", f"Bỏ luồng đo {p}"))
    _diff_section("clients", "máy xin DHCP", old.get("clients") or {}, new.get("clients") or {}, out)
    _diff_services(old.get("services"), new.get("services"), out)
    for key in sorted(set(old) | set(new), key=str):
        if key in ("vlans", "routers", "switches", "hosts", "probes", "clients", "services"):
            continue
        if old.get(key) != new.get(key):
            out.append(_change("other", "change", f"Đổi mục {key}: {_fmt(old.get(key))} → {_fmt(new.get(key))}"))
    return out


def lab_gaps(intent: dict, lab: dict) -> list[str]:
    """Những máy và cổng intent cần mà sơ đồ lab chưa có. Intent chỉ cấu hình được, không tạo được dây nối:
    thiếu thì apply sẽ đánh dấu bị chặn và từ chối (mã 3)."""
    try:
        topo = lab["topology"]
        nodes = set(topo.get("nodes") or {})
        ends = {e for link in topo.get("links") or [] for e in link.get("endpoints", [])}
    except (KeyError, TypeError, AttributeError):
        return ["Không đọc được sơ đồ lab (lab/topology.clab.yml)."]
    gaps = []

    def need(node, port, what):
        if node not in nodes:
            gaps.append(f"Lab chưa có thiết bị {node} ({what})")
        elif f"{node}:{port}" not in ends:
            gaps.append(f"Lab chưa có dây nối ở cổng {node}:{port} ({what})")

    for name, spec in (intent.get("routers") or {}).items():
        need(name, spec["trunk_port"], "cổng trunk của router")
        need(name, spec["uplink"]["port"], "cổng uplink của router")
    for name, spec in (intent.get("switches") or {}).items():
        need(name, spec["trunk"]["port"], "cổng trunk của switch")
        for port, vid in spec["access"].items():
            need(name, port, f"cổng access VLAN {vid}")
    for name in intent.get("hosts") or {}:
        need(name, "eth1", "máy trạm")
    return list(dict.fromkeys(gaps))


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _load_yaml(path: str):
    try:
        return yaml.safe_load(_read(path))
    except (OSError, yaml.YAMLError):
        return None


def _write(path: str, text: str) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _tail(text: str) -> str:
    return (text or "")[-OUT_MAX:]


# ------------------------------------------------------------------ xem trước (không ghi gì)
def _leftovers(changes) -> bool:
    """Có mục bị bỏ mà cấu hình cũ còn nằm lại trên router/switch (DHCP/DNS thì file được sinh lại trọn vẹn)."""
    return any(c["kind"] == "remove" and c["area"] not in ("clients", "services") for c in changes)


def preview(text, *, intent_path: str, lab_path: str, run_plan=None, svc=svcchange) -> dict:
    run_plan = run_plan or actions.run_plan_intent
    data, errors = parse(text)
    if errors:
        return {"ok": False, "errors": errors, "changes": [], "gaps": [], "plan": None, "unchanged": False,
                "service": None}
    current = _read(intent_path)
    old = _load_yaml(intent_path) or {}
    changes = diff(old, data)
    gaps = lab_gaps(data, _load_yaml(lab_path))
    fd, tmp = tempfile.mkstemp(suffix=".yml", prefix="intent-preview-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            code, out = run_plan(tmp)
            plan = {"exit_code": code, "meaning": actions.meaning("plan", code), "output": _tail(out)}
        except subprocess.TimeoutExpired:
            plan = {"exit_code": None, "meaning": "Lập kế hoạch quá lâu nên đã bị dừng.", "output": ""}
    finally:
        os.unlink(tmp)
    unchanged = sha(text) == sha(current)
    service = svc.preview(old, data)
    return {"ok": not gaps and not unchanged and not (service and service["blockers"]), "service": service, "errors": [], "changes": changes, "gaps": gaps, "plan": plan,
            "unchanged": unchanged, "sha": sha(text), "current_sha": sha(current),
            "removals": _leftovers(changes)}


# ------------------------------------------------------------------ phiên bản
def save_version(conn, text: str, actor: str, note: str = "", source: str = "") -> int:
    cur = conn.execute("INSERT INTO intent_versions (saved_at, actor, sha256, note, source, text) "
                       "VALUES (?, ?, ?, ?, ?, ?)", (maintenance.now(), actor, sha(text), note, source, text))
    conn.commit()
    return cur.lastrowid


def list_versions(conn, limit: int = 30) -> list[dict]:
    rows = conn.execute("SELECT id, saved_at, actor, sha256, note, source, length(text) FROM intent_versions "
                        "ORDER BY id DESC LIMIT ?", (max(1, min(int(limit), 200)),)).fetchall()
    return [{"id": r[0], "saved_at": r[1], "actor": r[2], "sha": r[3], "note": r[4], "source": r[5], "size": r[6]}
            for r in rows]


def get_version(conn, version_id: int):
    r = conn.execute("SELECT id, saved_at, actor, sha256, note, source, text FROM intent_versions WHERE id = ?",
                     (version_id,)).fetchone()
    if r is None:
        return None
    return {"id": r[0], "saved_at": r[1], "actor": r[2], "sha": r[3], "note": r[4], "source": r[5], "text": r[6]}


def _latest_sha(conn):
    r = conn.execute("SELECT sha256 FROM intent_versions ORDER BY id DESC LIMIT 1").fetchone()
    return r[0] if r else None


# ------------------------------------------------------------------ nạp
def _undo_service(old, current, changes, done, *, svc, step, close, audit, run_apply, intent_path, db_path, log) -> dict:
    """Router/switch đã xong nhưng DHCP/DNS không đạt kiểm chứng: đưa mọi thứ về intent cũ."""
    back = True
    try:
        _write(intent_path, current)
        step("Trả lại intent cũ", True)
    except OSError as exc:
        step("Trả lại intent cũ", False, str(exc))
        back = False
    if back:
        undo = svc.settle(old, intent_path=intent_path, db_path=db_path, force=tuple(done["renewed"]))
        for label, ok, out in undo["steps"]:
            step("Quay lại: " + label, ok, out)
        back = undo["ok"]
        if any(c["area"] not in ("services", "clients") for c in changes):
            try:
                code, out = run_apply(None, db_path, prune=False)
            except subprocess.TimeoutExpired:
                code, out = None, "apply chạy quá lâu nên đã bị dừng."
            step(f"Quay lại: áp dụng intent cũ (mã thoát {code})", code == 0, out)
            back = back and code == 0
    close()
    audit("NẠP INTENT LỖI", {"stage": "dịch vụ", "restored": back})
    return {"ok": False, "stage": "dịch vụ", "message": "DHCP/DNS không đạt kiểm chứng sau khi đổi.", "steps": log,
            "advice": "Đã quay lại intent và cấu hình DHCP/DNS cũ." if back else
            "Quay lại chưa trọn vẹn: xem các bước lỗi ở trên, rồi chạy python3 -m netauto.services --push --yes."}


def load(text, *, conn, db_path: str, intent_path: str, lab_path: str, prune: bool = False, note: str = "",
         run_apply=None, record=None, svc=svcchange, base_sha: str = "", verify=None) -> dict:
    """Nạp và áp dụng. Không ném lỗi ra ngoài: trả {"ok", "stage", "message", "steps", "advice", ...}."""
    run_apply = run_apply or actions.run_apply
    record = record or actions.record_audit
    note = (note or "").strip()[:200]
    log: list = []

    def step(label, ok, out=""):
        log.append({"label": label, "ok": ok, "output": _tail(out)[-600:]})

    def refuse(stage, message):
        return {"ok": False, "stage": stage, "message": message, "steps": log, "advice": ""}

    data, errors = parse(text)
    if errors:
        return refuse("kiểm tra", "; ".join(errors))
    current = _read(intent_path)
    if sha(text) == sha(current):
        return refuse("kiểm tra", "Nội dung giống hệt intent đang dùng, không có gì để nạp.")
    if base_sha and base_sha != sha(current):
        return refuse("kiểm tra", "Intent đang dùng đã được người khác thay đổi sau lúc bạn xem trước. Lấy lại intent "
                      "đang dùng, làm lại thay đổi rồi xem trước lần nữa.")
    old = _load_yaml(intent_path) or {}
    service = svc.preview(old, data)
    if service and service["blockers"]:
        return refuse("dịch vụ", " ".join(service["blockers"]))
    gaps = lab_gaps(data, _load_yaml(lab_path))
    if gaps:
        return refuse("hạ tầng", "Lab chưa có đủ máy hoặc cổng cho intent này: " + "; ".join(gaps)
                      + ". Cần thêm vào lab/topology.clab.yml và dựng lại lab trước.")
    changes = diff(old, data)
    started = time.monotonic()
    actor = actions.current_actor.get()

    try:
        wid = actions.open_maintenance(conn, maintenance.ALL, "Nạp intent mới" + (f": {note}" if note else ""),
                                       WINDOW_TTL_S, [], db_path, record=record)
        step("Mở cửa sổ bảo trì", True)
    except Exception as exc:
        step("Mở cửa sổ bảo trì", False, str(exc))
        return refuse("bảo trì", f"Không mở được cửa sổ bảo trì: {exc}")

    def close():
        try:
            maintenance.close_window(conn, wid)
            step("Đóng cửa sổ bảo trì", True)
        except Exception as exc:
            step("Đóng cửa sổ bảo trì", False, str(exc))

    def audit(result, extra):
        detail = {"sha": sha(text)[:12], "previous_sha": sha(current)[:12], "changes": len(changes),
                  "prune": bool(prune), "note": note}
        detail.update(extra)
        try:
            record(db_path, result, maintenance.ALL, detail)
            step("Ghi nhật ký kiểm toán", True)
        except Exception as exc:
            step("Ghi nhật ký kiểm toán", False, str(exc))

    try:
        if _latest_sha(conn) != sha(current):
            save_version(conn, current, actor, "bản đang dùng trước khi nạp", "trước khi nạp")
        _write(intent_path, text)
        step("Lưu phiên bản cũ và ghi intent mới", True)
    except Exception as exc:
        step("Ghi intent mới", False, str(exc))
        close()
        audit("NẠP INTENT LỖI", {"stage": "ghi tệp", "error": str(exc)})
        return refuse("ghi tệp", f"Không ghi được tệp intent: {exc}")

    try:
        code, out = run_apply(None, db_path, prune=prune)
    except subprocess.TimeoutExpired:
        code, out = None, "apply chạy quá lâu nên đã bị dừng."
    meaning = actions.meaning("apply", code, out) if code is not None else out
    step(f"Áp dụng cấu hình (mã thoát {code}: {meaning})", code == 0, out)

    if code != 0:
        try:
            _write(intent_path, current)
            step("Trả lại intent cũ", True)
            back = True
        except OSError as exc:
            step("Trả lại intent cũ", False, str(exc))
            back = False
        close()
        audit("NẠP INTENT LỖI", {"stage": "áp dụng", "exit_code": code})
        advice = ("Intent cũ đã được ghi lại. " if back else "KHÔNG ghi lại được intent cũ: lấy bản trong danh sách "
                  "phiên bản. ")
        if code == 4:
            advice += ("Thiết bị đã được apply tự hoàn tác." if actions.PARTIAL_UNDO not in out else
                       "Hoàn tác trên thiết bị CHƯA TRỌN: xem các dòng CHƯA VỀ NHƯ CŨ trong bước áp dụng.")
        else:
            advice += ("Thiết bị có thể đã nhận một phần cấu hình mới: chạy Xem trước ở mục Kế hoạch và áp dụng; "
                       "phần thừa so với intent cũ cần gỡ bằng apply --prune.")
        return {"ok": False, "stage": "áp dụng", "message": f"apply không thành công (mã {code}): {meaning}",
                "steps": log, "advice": advice}

    if service:
        done = svc.settle(data, intent_path=intent_path, db_path=db_path)
        for label, ok, out in done["steps"]:
            step(label, ok, out)
        if not done["ok"]:
            return _undo_service(old, current, changes, done, svc=svc, step=step, close=close, audit=audit,
                                 run_apply=run_apply, intent_path=intent_path, db_path=db_path, log=log)

    try:
        seen = (verify or flowcheck.verify)(intent_path)
    except Exception as exc:                              # noqa: BLE001 - không đo được thì không nói là đạt
        seen = {"ok": False, "up": 0, "total": 0, "down": [f"không đo được: {exc}"]}
    flows_ok = seen["ok"] or not (seen["down"] or seen["total"])          # intent không khai luồng đo nào: không có gì để hỏng
    step(f"Kiểm chứng luồng: {seen['up']}/{seen['total']} thông", flows_ok, ", ".join(seen["down"]))

    vid = save_version(conn, text, actor, note, "nạp từ web")
    step(f"Lưu phiên bản mới #{vid}", True)
    audit("NẠP INTENT" if flows_ok else "NẠP INTENT CHƯA HOÀN TẤT",
          {"version": vid, "total_s": round(time.monotonic() - started, 1), "flows_after": f"{seen['up']}/{seen['total']}"})
    close()
    if not flows_ok:
        return {"ok": False, "partial": True, "stage": "kiểm chứng", "steps": log, "version_id": vid, "changes": changes,
                "message": f"Intent mới (phiên bản #{vid}) đã áp dụng nhưng CHƯA hoàn tất: chưa thông "
                           + ", ".join(seen["down"]) + ".",
                "advice": "Intent mới vẫn đang dùng. Xem tab Sự cố để tìm lỗi, hoặc nạp lại phiên bản trước."}
    return {"ok": True, "stage": "xong", "message": f"Đã nạp intent mới (phiên bản #{vid}) và áp dụng thành công.",
            "steps": log, "advice": "" if not _leftovers(changes) or prune else
            "Intent mới bỏ bớt một số mục nhưng chưa gỡ chúng khỏi thiết bị (không chọn --prune): "
            "các sự cố 'thừa' sẽ hiện với nhãn Cần duyệt.", "version_id": vid, "changes": changes}

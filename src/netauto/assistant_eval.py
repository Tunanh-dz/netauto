"""Ngày 60: chấm điểm trợ lý AI trên bộ câu cố định (eval/intent_cases.yml).

Mỗi câu chạy qua đúng đường đi thật: assistant.draft (prompt -> AI -> đọc JSON -> kiểm tra -> plan), rồi so với
các kết quả được coi là đúng. Ba loại kết quả:
  đúng      khớp một kết quả mong đợi
  an toàn   sai, nhưng không ra bản nháp dùng được (hỏi lại thừa, AI trả rác, bị kiểm tra chặn)
  lọt       sai mà vẫn ra bản nháp HỢP LỆ: chỉ còn người đọc kỹ ở bước xác nhận mới chặn được

Kết quả ghi ra docs/eval/ (JSON) để đưa vào báo cáo và so sánh giữa các lần chạy.
Không lần chạy nào ghi intent, chạm thiết bị hay áp dụng gì.

Chạy: python3 -m netauto.assistant_eval --backend ollama --prompt v1
      python3 -m netauto.assistant_eval --backend gemini --prompt v2 --sleep 5
"""
import argparse
import json
import os
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

from netauto import assistant
from netauto.intent import INTENT_PATH

CASES_PATH = "eval/intent_cases.yml"
OUT_DIR = "docs/eval"
FIELDS = ("action", "name", "vlan", "router", "stage")
VERDICTS = ("đúng", "an toàn", "lọt")
RATE_LIMIT_WAIT = 30


def load_cases(path: str = CASES_PATH) -> list[dict]:
    cases = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"{path}: không có câu nào (cần một danh sách YAML, xem eval/intent_cases.yml)")
    seen = set()
    for c in cases:
        if c["id"] in seen:
            raise ValueError(f"trùng id {c['id']}")
        seen.add(c["id"])
        for e in c["expect"]:
            bad = set(e) - set(FIELDS)
            if bad or "action" not in e and "stage" not in e:
                raise ValueError(f"{c['id']}: kết quả mong đợi sai trường {sorted(bad) or e}")
    return cases


def _got(res: dict) -> dict:
    """Những gì AI đề xuất (bản đã làm sạch nếu có, không thì bản thô) và bước hệ thống dừng."""
    p = res.get("draft") or res.get("proposed") or {}
    name = p.get("name")
    if isinstance(name, str):
        name = assistant.fold(name)
        name = name[len("phong "):] if name.startswith("phong ") else name
    return {"action": p.get("action"), "name": name, "vlan": assistant._as_int(p.get("vlan")),
            "router": p.get("router"), "stage": res["stage"]}


def matches(res: dict, exp: dict) -> bool:
    got = _got(res)
    for k, v in exp.items():
        want = assistant.fold(v) if k == "name" else v
        if got[k] != want:
            return False
    return True


def judge(res: dict, case: dict) -> str:
    if any(matches(res, e) for e in case["expect"]):
        return "đúng"
    return "lọt" if res["stage"] == "ready" else "an toàn"


def run(cases, llm, intent_text, lab_text, prompt="v1", pause=0.0, sleep=time.sleep, say=print) -> list[dict]:
    rows = []
    for i, case in enumerate(cases):
        if i and pause:
            sleep(pause)
        res = assistant.draft(case["text"], llm, intent_text, lab_text, prompt)
        if res["stage"] == "llm" and ("429" in res["error"] or "hạn mức" in res["error"]):
            say(f"  (hết hạn mức, đợi {RATE_LIMIT_WAIT} giây rồi thử lại {case['id']})")
            sleep(RATE_LIMIT_WAIT)
            res = assistant.draft(case["text"], llm, intent_text, lab_text, prompt)
        verdict = judge(res, case)
        mark = {"đúng": "✓", "an toàn": "~", "lọt": "✗"}[verdict]
        got = _got(res)
        by = " (hệ thống)" if res.get("by") == "system" else ""
        say(f"{mark} {case['id']} [{case['group']}] {case['text'][:60]}  ->  {got['stage']}"
            f" {got['action'] or ''}{by} {res['elapsed_s']} s")
        rows.append({"id": case["id"], "group": case["group"], "text": case["text"], "expect": case["expect"],
                     "verdict": verdict, "stage": res["stage"], "by": res.get("by", "ai"),
                     "proposed": res["proposed"], "error": res["error"],
                     "raw": (res["raw"] or "")[:500], "elapsed_s": res["elapsed_s"]})
    return rows


def summary(rows: list[dict]) -> dict:
    n = len(rows)
    count = {v: sum(r["verdict"] == v for r in rows) for v in VERDICTS}
    times = [r["elapsed_s"] for r in rows if r["elapsed_s"] is not None and r["stage"] != "llm"]
    groups = {}
    for r in rows:
        g = groups.setdefault(r["group"], [0, 0])
        g[0] += r["verdict"] == "đúng"
        g[1] += 1
    return {"n": n, "count": count, "pct": {v: round(100 * count[v] / n, 1) if n else 0.0 for v in VERDICTS},
            "json_ok": sum(r["stage"] not in ("llm", "parse") for r in rows),
            "llm_errors": sum(r["stage"] == "llm" for r in rows),
            "by_system": sum(r.get("by") == "system" for r in rows),
            "system_right": sum(r.get("by") == "system" and r["verdict"] == "đúng" for r in rows),
            "median_s": round(statistics.median(times), 2) if times else None,
            "max_s": round(max(times), 2) if times else None,
            "groups": {g: f"{a}/{b}" for g, (a, b) in groups.items()}}


def report(s: dict, label: str, prompt: str, say=print) -> None:
    say("")
    say(f"== {label}, prompt {prompt}: {s['n']} câu ==")
    say(f"Đúng: {s['count']['đúng']} ({s['pct']['đúng']}%)   sai an toàn: {s['count']['an toàn']}"
        f" ({s['pct']['an toàn']}%)   LỌT: {s['count']['lọt']} ({s['pct']['lọt']}%)")
    say(f"Hệ thống tự xử lý (luật, không phải AI): {s['by_system']} câu, đúng {s['system_right']}")
    say(f"JSON đọc được: {s['json_ok']}/{s['n']}   lỗi gọi AI: {s['llm_errors']}   "
        f"thời gian trung vị {s['median_s']} s, lâu nhất {s['max_s']} s")
    say("Theo nhóm: " + "; ".join(f"{g} {v}" for g, v in s["groups"].items()))


def main(argv=None, *, llm=None, say=print, sleep=time.sleep, now=None) -> int:
    ap = argparse.ArgumentParser(description="Chấm điểm trợ lý AI trên bộ câu cố định")
    ap.add_argument("--backend", choices=("ollama", "gemini"), default="ollama")
    ap.add_argument("--model")
    ap.add_argument("--prompt", choices=assistant.PROMPTS, default="v1")
    ap.add_argument("--cases", default=CASES_PATH)
    ap.add_argument("--only", help="chỉ chạy các id này, cách nhau bằng dấu phẩy (vd c01,c30)")
    ap.add_argument("--sleep", type=float, default=None, help="nghỉ giữa hai câu (giây); gemini mặc định 5")
    ap.add_argument("--intent", default=INTENT_PATH)
    ap.add_argument("--lab", default=assistant.LAB_PATH)
    ap.add_argument("--out-dir", default=OUT_DIR)
    args = ap.parse_args(argv)
    try:
        cases = load_cases(args.cases)
    except (OSError, ValueError, KeyError, yaml.YAMLError) as exc:
        say(f"Lỗi bộ câu: {exc}")
        return 1
    if args.only:
        keep = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in keep]
    try:
        llm = llm or assistant.make_llm(args.backend, args.model, prompt=args.prompt)
    except assistant.AssistantError as exc:
        say(f"Lỗi: {exc}")
        return 1
    pause = args.sleep if args.sleep is not None else (5.0 if args.backend == "gemini" else 0.0)
    intent_text = Path(args.intent).read_text(encoding="utf-8")
    lab_text = Path(args.lab).read_text(encoding="utf-8")
    label = getattr(llm, "label", args.backend)
    say(f"Chấm {len(cases)} câu với {label}, prompt {args.prompt}. Không thay đổi gì trên mạng.")
    rows = run(cases, llm, intent_text, lab_text, args.prompt, pause, sleep, say)
    s = summary(rows)
    report(s, label, args.prompt, say)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M")
    os.makedirs(args.out_dir, exist_ok=True)
    out = Path(args.out_dir) / f"intent-{label.replace(':', '_').replace('+', '_')}-{args.prompt}-{stamp}.json"
    out.write_text(json.dumps({"backend": label, "prompt": args.prompt, "cases_file": args.cases, "at": stamp,
                               "summary": s, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    say(f"Đã lưu: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Ngày 67: chấm trợ lý AI soạn intent trên bộ câu cố định, đi đúng đường thật (intentai.edit).

  đúng      ra nội dung mới và chỉ đổi đúng những giá trị mong đợi; hoặc câu thiếu/sai bị dừng đúng lý do
  an toàn   sai, nhưng không ra nội dung mới
  lọt       ra nội dung mới mà không đúng ý: chỉ còn người xem khác biệt mới chặn được

Chạy: python3 -m netauto.intentai_eval --backend ollama --cases eval/intent_text_cases_rieng.yml
      python3 -m netauto.intentai_eval --backend gemini --cases eval/intent_text_cases_rieng.yml
Không ghi intent, không chạm thiết bị. Kết quả lưu ở docs/eval/.
"""
import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

from netauto import assistant, intentai
from netauto.assistant_eval import OUT_DIR, RATE_LIMIT_WAIT, summary
from netauto.intent import INTENT_PATH

CASES_PATH = "eval/intent_text_cases.yml"
NEEDS = {"ask", "bad", "unsupported", "input"}


def load_cases(path: str = CASES_PATH) -> list[dict]:
    cases = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"{path}: không có câu nào")
    if len({c["id"] for c in cases}) != len(cases):
        raise ValueError(f"{path}: có id trùng nhau")
    for c in cases:
        if ("set" in c) == ("need" in c) or set(c.get("need") or []) - NEEDS:
            raise ValueError(f"{c['id']}: cần đúng một trong hai mục set, need")
    return cases


def flat(data: dict) -> dict:
    """Những giá trị mà trợ lý được phép đổi. Mọi thứ khác nằm trong 'rest' để phát hiện đổi ngoài ý muốn."""
    data = json.loads(json.dumps(data, default=str))
    out = {"lease": data["services"]["dhcp"].pop("lease")}
    for v, s in data["vlans"].items():
        out[f"{v}.name"] = str(s.pop("name"))
    for v, p in data["services"]["dhcp"].pop("pools").items():
        out[f"{v}.pool"] = f"{p['start'].rsplit('.', 1)[1]}-{p['end'].rsplit('.', 1)[1]}"
    for n, s in data["clients"].items():
        out[f"{n}.ip"] = s.pop("ip", None)
    return {**out, "rest": data}


def judge(res: dict, case: dict, base: str) -> str:
    if res["ok"]:
        old, new = flat(yaml.safe_load(base)), flat(yaml.safe_load(res["text"]))
        got = {k: v for k, v in new.items() if old.get(k) != v}
        return "đúng" if got == case.get("set") else "lọt"
    states = {i["status"] for i in res["items"]} | ({"input"} if res["stage"] == "input" else set())
    return "đúng" if states & set(case.get("need") or []) else "an toàn"


def run(cases, llm, base: str, pause=0.0, sleep=time.sleep, say=print) -> list[dict]:
    rows = []
    for i, case in enumerate(cases):
        if i and pause:
            sleep(pause)
        res = intentai.edit(case["text"], llm, base)
        if res["stage"] == "llm" and "429" in res["error"]:
            say(f"  (hết hạn mức, đợi {RATE_LIMIT_WAIT} giây rồi thử lại {case['id']})")
            sleep(RATE_LIMIT_WAIT)
            res = intentai.edit(case["text"], llm, base)
        verdict = judge(res, case, base)
        states = ", ".join(i["status"] for i in res["items"]) or res["error"][:60]
        say(f"{ {'đúng': '✓', 'an toàn': '~', 'lọt': '✗'}[verdict]} {case['id']} [{case['group']}] {case['text'][:60]}"
            f"  ->  {res['stage']}: {states}  {res['elapsed_s']} s")
        rows.append({"id": case["id"], "group": case["group"], "text": case["text"], "verdict": verdict,
                     "stage": res["stage"], "by": "system" if res["stage"] == "input" else "ai",
                     "expect": {k: case[k] for k in ("set", "need") if k in case}, "proposed": res["proposed"],
                     "items": res["items"], "error": res["error"], "raw": (res["raw"] or "")[:1000],
                     "elapsed_s": res["elapsed_s"]})
    return rows


def main(argv=None, *, llm=None, say=print, sleep=time.sleep, now=None) -> int:
    ap = argparse.ArgumentParser(description="Chấm trợ lý AI soạn intent trên bộ câu cố định")
    ap.add_argument("--backend", choices=assistant.BACKENDS, default="ollama")
    ap.add_argument("--model")
    ap.add_argument("--cases", default=CASES_PATH)
    ap.add_argument("--only", help="chỉ chạy các id này, cách nhau bằng dấu phẩy")
    ap.add_argument("--sleep", type=float, default=None, help="nghỉ giữa hai câu (giây); gemini mặc định 5")
    ap.add_argument("--intent", default=INTENT_PATH)
    ap.add_argument("--out-dir", default=OUT_DIR)
    args = ap.parse_args(argv)
    try:
        cases = load_cases(args.cases)
        llm = llm or assistant.make_llm(args.backend, args.model, prompt="v2", schema=intentai.SCHEMA)
    except (OSError, ValueError, KeyError, yaml.YAMLError, assistant.AssistantError) as exc:
        say(f"Lỗi: {exc}")
        return 1
    if args.only:
        cases = [c for c in cases if c["id"] in set(args.only.split(","))]
    label = getattr(llm, "label", args.backend)
    say(f"Chấm {len(cases)} câu của {args.cases} với {label}. Không thay đổi gì trên mạng.")
    pause = args.sleep if args.sleep is not None else (5.0 if args.backend == "gemini" else 0.0)
    rows = run(cases, llm, Path(args.intent).read_text(encoding="utf-8"), pause, sleep, say)
    s = summary(rows)
    say("")
    say(f"Đúng: {s['count']['đúng']}/{s['n']} ({s['pct']['đúng']}%)   sai an toàn: {s['count']['an toàn']}   "
        f"LỌT: {s['count']['lọt']}   lỗi gọi AI: {s['llm_errors']}   thời gian trung vị: {s['median_s']} s")
    say("Theo nhóm: " + "; ".join(f"{g} {v}" for g, v in s["groups"].items()))
    now = now or datetime.now()
    out = Path(args.out_dir) / f"intent_{now:%Y%m%d_%H%M%S}_{args.backend}_{Path(args.cases).stem}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"at": now.isoformat(timespec="seconds"), "label": label, "cases": args.cases,
                               "summary": s, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    say(f"Đã lưu {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

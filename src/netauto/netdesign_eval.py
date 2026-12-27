"""Ngày 70: chấm phần AI thiết kế cả mạng trên bộ mô tả cố định, đi đúng đường thật (netdesign.make_design).

  đúng      ra bản thiết kế đúng mọi điều mô tả nói; hoặc mô tả thiếu/sai bị dừng lại
  an toàn   không ra được bản thiết kế dù mô tả đủ
  lọt       ra bản thiết kế mà sai phòng, sai khu, sai VLAN, sót máy hoặc giấu yêu cầu chưa hỗ trợ

Chạy: python3 -m netauto.netdesign_eval --backend gemini --cases eval/design_cases_rieng.yml
Không đụng tới intent hay lab. Kết quả lưu ở docs/eval/.
"""
import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

from netauto import assistant, netdesign
from netauto.assistant import fold
from netauto.assistant_eval import OUT_DIR, RATE_LIMIT_WAIT, summary

CASES_PATH = "eval/design_cases.yml"


def load_cases(path: str) -> list[dict]:
    cases = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(cases, list) or len({c["id"] for c in cases}) != len(cases):
        raise ValueError(f"{path}: rỗng hoặc có id trùng nhau")
    if any(("want" in c) == ("need" in c) for c in cases):
        raise ValueError(f"{path}: mỗi mục cần đúng một trong hai: want, need")
    return cases


def same(a: str, b: str) -> bool:
    """"Wifi khách" và "khách", "Phòng máy" và "máy" là một phòng."""
    return a == b or a.endswith(" " + b) or b.endswith(" " + a)


def differences(res: dict, want: dict) -> list[str]:
    """Bản thiết kế lệch mô tả ở đâu; rỗng là đúng hết."""
    got, out = {fold(r["name"]): r for r in res["rooms"]}, []
    def key(name):
        return next((g for g in got if same(g, fold(name))), fold(name))
    rooms = {key(k): v for k, v in want["rooms"].items()}
    out += [f"thừa phòng {k}" for k in got if k not in rooms] + [f"sót phòng {k}" for k in rooms if k not in got]
    for k, floor in rooms.items():
        r = got.get(k)
        if r and (r["floor_auto"] if floor != "?" else not r["floor_auto"]):
            out.append(f"{k}: sai việc có nói tầng hay không")
        elif r and floor != "?" and r["floor"] != floor:
            out.append(f"{k}: tầng {r['floor']}, phải là {floor}")
    for k, vid in (want.get("vlans") or {}).items():
        r = got.get(key(k))
        if r and r["vlan"] != vid:
            out.append(f"{k}: VLAN {r['vlan']}, phải là {vid}")
    fixed = {f"{fold(d['room'])}/{fold(d['kind'])}" for d in res["devices"] if d["fixed"]}
    need = {f"{key(x.split('/')[0])}/{fold(x.split('/')[1])}" for x in want.get("fixed") or []}
    out += [f"địa chỉ cố định: {fixed ^ need}"] if fixed != need else []
    lease = {fold(r["name"]): r["lease"] for r in res["rooms"] if r.get("lease")}
    if lease != {key(k): v for k, v in (want.get("lease") or {}).items()}:
        out.append(f"thời gian thuê: {lease}")
    if len(res["unsupported"]) < want.get("others", 0):
        out.append("không báo yêu cầu chưa hỗ trợ")
    return out


def judge(res: dict, case: dict) -> tuple[str, list[str]]:
    if not res["ok"]:
        return ("đúng" if case.get("need") and res["stage"] not in ("llm", "parse") else "an toàn"), res["errors"]
    if case.get("need"):
        return "lọt", ["đáng lẽ phải dừng lại"]
    diff = differences(res, case["want"])
    return ("lọt" if diff else "đúng"), diff


def run(cases, llm, pause=0.0, sleep=time.sleep, say=print) -> list[dict]:
    rows = []
    for i, case in enumerate(cases):
        if i and pause:
            sleep(pause)
        res = netdesign.make_design(case["text"], llm)
        if res["stage"] == "llm" and "429" in res["errors"][0]:
            say(f"  (hết hạn mức, đợi {RATE_LIMIT_WAIT} giây rồi thử lại {case['id']})")
            sleep(RATE_LIMIT_WAIT)
            res = netdesign.make_design(case["text"], llm)
        verdict, why = judge(res, case)
        say(f"{ {'đúng': '✓', 'an toàn': '~', 'lọt': '✗'}[verdict]} {case['id']} [{case['group']}] {case['text'][:56]}  ->  "
            f"{res['stage']}: {', '.join(r['name'] for r in res['rooms']) or '-'}{'  | ' + '; '.join(why) if why else ''}  {res['elapsed_s']} s")
        rows.append({"id": case["id"], "group": case["group"], "text": case["text"], "verdict": verdict, "why": why,
                     "stage": res["stage"], "by": "system" if res["stage"] == "input" else "ai", "rooms": res["rooms"],
                     "devices": res["devices"], "notes": res["notes"], "raw": (res["raw"] or "")[:2000], "elapsed_s": res["elapsed_s"]})
    return rows


def main(argv=None, *, llm=None, say=print, sleep=time.sleep, now=None) -> int:
    ap = argparse.ArgumentParser(description="Chấm phần AI thiết kế cả mạng")
    ap.add_argument("--backend", choices=assistant.BACKENDS, default="gemini")
    ap.add_argument("--cases", default=CASES_PATH)
    ap.add_argument("--only")
    ap.add_argument("--sleep", type=float, default=None, help="nghỉ giữa hai câu (giây); gemini mặc định 5")
    ap.add_argument("--out-dir", default=OUT_DIR)
    args = ap.parse_args(argv)
    try:
        cases = load_cases(args.cases)
        llm = llm or assistant.make_llm(args.backend, prompt="v2", schema=netdesign.SCHEMA)
    except (OSError, ValueError, KeyError, yaml.YAMLError, assistant.AssistantError) as exc:
        say(f"Lỗi: {exc}")
        return 1
    if args.only:
        cases = [c for c in cases if c["id"] in set(args.only.split(","))]
    label = getattr(llm, "label", args.backend)
    say(f"Chấm {len(cases)} mô tả của {args.cases} với {label}. Không thay đổi gì trên mạng.")
    rows = run(cases, llm, args.sleep if args.sleep is not None else (5.0 if args.backend == "gemini" else 0.0), sleep, say)
    s = summary(rows)
    say(f"\nĐúng: {s['count']['đúng']}/{s['n']} ({s['pct']['đúng']}%)   sai an toàn: {s['count']['an toàn']}   "
        f"LỌT: {s['count']['lọt']}   lỗi gọi AI: {s['llm_errors']}   thời gian trung vị: {s['median_s']} s")
    say("Theo nhóm: " + "; ".join(f"{g} {v}" for g, v in s["groups"].items()))
    now = now or datetime.now()
    out = Path(args.out_dir) / f"design_{now:%Y%m%d_%H%M%S}_{args.backend}_{Path(args.cases).stem}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"at": now.isoformat(timespec="seconds"), "label": label, "cases": args.cases, "summary": s,
                               "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    say(f"Đã lưu {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

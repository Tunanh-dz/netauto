"""Gom kết quả ĐÃ ĐO của các mô hình AI thành một tệp để trang Đo lường và Đánh giá AI đọc.

Module này không chạy mô hình, không chấm lại, không sửa tệp gốc: chỉ chép số từ các tệp kết quả đã lưu, kèm mã băm
SHA-256 của từng tệp để đối chiếu. Thiếu tệp nào thì mục đó là None và trang ghi "chưa có kết quả", không tự điền số.

    python3 -m netauto.aireport --luu        gom và ghi data/danh-gia-ai.json (cạnh cơ sở dữ liệu)
    python3 -m netauto.aireport              chỉ in ra, không ghi gì
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics as st
import sys
from datetime import datetime
from pathlib import Path

from netauto import db

FILE = "danh-gia-ai.json"
CHECKS = "kiem-tra-ai.json"            # các cách chia lại và hai lần kiểm tra độc lập, gom sẵn từ gói bằng chứng; chỉ đọc
EVAL_DIR = "docs/eval"
RESULTS = Path.home() / "anh-bao-cao"
METRICS = ("accuracy", "precision", "recall", "f1")
# bộ câu riêng (không dùng khi chỉnh câu nhắc) -> việc trợ lý được giao
TASKS = {"eval/intent_cases_rieng.yml": ("Thêm, xóa phòng ban", 1), "eval/intent_text_cases_rieng.yml": ("Sửa intent bằng lời", 2),
         "eval/design_cases_rieng.yml": ("Thiết kế mạng, bộ 1", 3), "eval/design_cases_rieng2.yml": ("Thiết kế mạng, bộ 2", 4)}


def _read(path: Path, sources: list):
    try:
        raw = Path(path).read_bytes()
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    sources.append({"file": Path(path).name, "sha256": hashlib.sha256(raw).hexdigest()})
    return data


def _pair(values) -> list:
    return [st.fmean(values), st.stdev(values) if len(values) > 1 else 0.0]


def models(rf: dict | None, lstm: dict | None) -> dict | None:
    """Ba cách chẩn đoán trên cùng bộ mẫu. LSTM chỉ được đưa vào khi chung mã băm bộ mẫu với Random Forest."""
    if not rf:
        return None
    runs = rf["runs"]
    tested = sum(r["rf"]["n"] for r in runs)
    good, unseen = (sum(r["unseen"][i] for r in runs) for i in (0, 1))
    out = {"at": rf["at"], "samples": rf["dataset"]["samples"], "labels": len(rf["dataset"]["per_label"]), "dataset_sha256": rf["dataset"]["sha256"],
           "seeds": rf["protocol"]["seeds"], "sizes": runs[0]["sizes"], "average": rf["protocol"]["average"],
           "rule": rf["summary"]["rule"], "rf": rf["summary"]["rf"], "lstm": None, "pairs": None,
           "tested": tested, "rf_wrong": sum(len(r["wrong"]) for r in runs),
           "duplicate_share": 1 - unseen / tested, "unseen_good": good, "unseen": unseen,
           "running_model": rf.get("running_model_sha256")}
    if lstm and lstm.get("dataset_sha256") == out["dataset_sha256"] and [r["seed"] for r in lstm["runs"]] == [r["seed"] for r in runs]:
        out["lstm"] = {m: _pair([r["lstm"][m] for r in lstm["runs"]]) for m in METRICS}
        diff = _pair([b["lstm"]["accuracy"] - a["rf"]["accuracy"] for a, b in zip(runs, lstm["runs"])])
        out["pairs"] = {"rf_only": sum(r["pairs"]["rf_only"] for r in lstm["runs"]), "lstm_only": sum(r["pairs"]["lstm_only"] for r in lstm["runs"]),
                        "diff": diff}
    return out


def brake(res: dict | None) -> dict | None:
    """Bốn nhóm của phép đo quyền hoãn (rca_live.brake_eval), giữ nguyên mẫu số của từng nhóm:
    lỗi thật = sửa đúng + hoãn nhầm; hệ quả = hoãn đúng + bỏ lọt."""
    c = (res or {}).get("counts")
    if not c:
        return None
    ok, wrong, right, slip = (int(c.get(k, 0)) for k in ("sua_dung", "phanh_nham", "phanh_dung", "lot"))
    return {"seed": res["seed"], "k": res["k"], "test": res["test"], "total": ok + wrong + right + slip,
            "real": ok + wrong, "fixed": ok, "held_wrong": wrong, "effect": right + slip, "held_right": right, "slipped": slip}


def assistants(folder: Path, sources: list) -> list[dict]:
    """Lần chấm mới nhất của mỗi mô hình trên mỗi bộ câu riêng."""
    best: dict = {}
    for path in sorted(Path(folder).glob("*.json")):
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        cases = d.get("cases") or d.get("cases_file") if isinstance(d, dict) else None
        s = d.get("summary") if isinstance(d, dict) else None
        if cases not in TASKS or not s:
            continue
        name = d.get("label") or d.get("backend") or ""
        brand = "Gemini" if name.startswith("gemini") else "Llama"
        at = "".join(ch for ch in str(d["at"]) if ch.isdigit()).ljust(14, "0")
        if (cases, brand) not in best or at > best[cases, brand][0]:
            best[cases, brand] = (at, path, name, s)
    out = []
    for (cases, brand), (at, path, name, s) in best.items():
        _read(path, sources)
        out.append({"task": TASKS[cases][0], "order": TASKS[cases][1], "cases": cases, "brand": brand, "model": name, "n": s["n"],
                    "right": s["count"]["đúng"], "safe": s["count"]["an toàn"], "slipped": s["count"]["lọt"], "call_errors": s["llm_errors"],
                    "median_s": s["median_s"], "at": f"{at[:4]}-{at[4:6]}-{at[6:8]}T{at[8:10]}:{at[10:12]}:{at[12:14]}"})
    return sorted(out, key=lambda x: (x["order"], x["brand"]))


def build(rf: Path, lstm: Path, held: Path, folder: Path, now: str | None = None) -> dict:
    sources: list = []
    return {"built_at": now or datetime.now().astimezone().isoformat(timespec="seconds"),
            "models": models(_read(rf, sources), _read(lstm, sources)), "brake": brake(_read(held, sources)),
            "assistants": assistants(folder, sources), "sources": sources}


def path_for(db_path) -> Path:
    return Path(db_path).parent / FILE


def checks(db_path, data: dict) -> dict | None:
    """Kết quả chia lại và kiểm tra độc lập. Chỉ nhận khi chung bộ mẫu và chung mô hình đang chạy với kết quả gốc."""
    extra, m = _read(path_for(db_path).with_name(CHECKS), []), data.get("models") or {}
    if not isinstance(extra, dict) or extra.get("dataset_sha256") != m.get("dataset_sha256") or extra.get("running_model") != m.get("running_model"):
        return None
    return extra


def load(db_path) -> dict:
    """Dạng gửi lên web. Chưa gom hoặc tệp hỏng thì available = False, không ném lỗi ra ngoài."""
    data = _read(path_for(db_path), [])
    if not isinstance(data, dict):
        return {"available": False}
    return {"available": True, **data, "checks": checks(db_path, data)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Gom kết quả đánh giá AI đã đo cho trang web")
    ap.add_argument("--luu", action="store_true", help="ghi data/danh-gia-ai.json")
    ap.add_argument("--rf", default=RESULTS / "danh-gia-rf-857.json")
    ap.add_argument("--lstm", default=RESULTS / "so-sanh-rf-lstm-857.json")
    ap.add_argument("--hoan", default=RESULTS / "quyen-hoan-rf-857.json", help="kết quả rca_live --evaluate --report")
    ap.add_argument("--eval-dir", default=EVAL_DIR)
    ap.add_argument("--db", default=db.DB_PATH)
    args = ap.parse_args(argv)
    d = build(args.rf, args.lstm, args.hoan, args.eval_dir)
    m, b = d["models"], d["brake"]
    for key, name in (("rule", "Luật bốn tầng"), ("rf", "Random Forest"), ("lstm", "LSTM")):
        x = m and m[key]
        print(f"{name:<15}" + ("CHƯA CÓ" if not x else f"accuracy {x['accuracy'][0]:.1%} ± {x['accuracy'][1] * 100:.1f}, F1 macro {x['f1'][0]:.3f}"))
    print("Quyền hoãn     " + ("CHƯA CÓ" if not b else f"{b['total']} sự cố: lỗi thật {b['real']} (hoãn nhầm {b['held_wrong']}), hệ quả {b['effect']} (hoãn đúng {b['held_right']}, bỏ lọt {b['slipped']})"))
    for a in d["assistants"]:
        print(f"{a['brand']:<8}{a['task']:<24}{a['right']}/{a['n']}")
    print(f"Đọc từ {len(d['sources'])} tệp kết quả.")
    if args.luu:
        out = path_for(args.db)
        out.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"Đã ghi {out}")
    return 0 if m and b and m["lstm"] and len(d["assistants"]) == 8 else 1


if __name__ == "__main__":
    sys.exit(main())

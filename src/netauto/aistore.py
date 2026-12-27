"""Bằng chứng AI: Random Forest đã nói gì, LÚC ĐÓ, và bộ tự sửa đã quyết thế nào.

Trước đây ý kiến AI chỉ nằm trong bộ nhớ. Xem lại một sự cố cũ là tính lại bằng mô hình và intent của HÔM NAY,
nên cùng một sự cố có lúc 99%, có lúc 83%. Từ nay:
  - bộ tự sửa ghi một dòng khi AI có ý kiến ĐẦU TIÊN về sự cố (stage = "first"),
    và một dòng mỗi khi ra QUYẾT ĐỊNH: cho sửa hoặc AI hoãn (stage = "decision"), trước khi chạy lệnh;
  - chỉ ghi thêm: CSDL chặn sửa và xóa bằng trigger;
  - sự cố đã đóng chỉ được đọc từ đây. Sự cố cũ hơn bảng này thì nói "chưa lưu", không tính bù.
Mỗi dòng kèm mã mô hình, mã intent và khoảng vòng giám sát đã đọc, để kiểm tra lại được."""
import json

SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_opinions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id    INTEGER NOT NULL,
    stage          TEXT NOT NULL,      -- first | decision
    at             TEXT NOT NULL,
    label          TEXT,               -- NULL: lúc đó AI không có ý kiến (xem note)
    label_text     TEXT,
    confidence     REAL,
    sure           INTEGER,
    verdict        TEXT,
    extra          TEXT,               -- JSON: lỗi khác mà AI thấy thêm
    rule_label     TEXT,               -- kết luận của luật bốn tầng trên cùng dữ liệu
    steps          INTEGER,
    first_snapshot INTEGER,
    last_snapshot  INTEGER,
    decision       TEXT,               -- fix | hold (chỉ ở stage = decision)
    reason         TEXT,               -- lý do của chính sách tự sửa
    model_id       TEXT,               -- 12 ký tự đầu SHA-256 của file mô hình
    model_trained  TEXT,
    intent_sha     TEXT,
    note           TEXT
);
CREATE INDEX IF NOT EXISTS ai_opinions_incident ON ai_opinions(incident_id);
CREATE TRIGGER IF NOT EXISTS ai_opinions_no_update BEFORE UPDATE ON ai_opinions
BEGIN SELECT RAISE(ABORT, 'ai_opinions chỉ được ghi thêm'); END;
CREATE TRIGGER IF NOT EXISTS ai_opinions_no_delete BEFORE DELETE ON ai_opinions
BEGIN SELECT RAISE(ABORT, 'ai_opinions chỉ được ghi thêm'); END;
"""
COLS = ("incident_id", "stage", "at", "label", "label_text", "confidence", "sure", "verdict", "extra", "rule_label",
        "steps", "first_snapshot", "last_snapshot", "decision", "reason", "model_id", "model_trained", "intent_sha", "note")
FIRST, DECISION = "first", "decision"
FIX, HOLD = "fix", "hold"


def ensure_schema(conn) -> None:
    conn.executescript(SCHEMA)


def add(conn, incident_id: int, stage: str, at: str, op: dict | None, *, decision=None, reason=None, model=None,
        intent_sha=None, note=None) -> int:
    from netauto import rca_live
    op, model = op or {}, model or {}
    snaps = op.get("snapshots") or [None, None]
    row = {"incident_id": incident_id, "stage": stage, "at": at, "label": op.get("label"),
           "label_text": rca_live.label_text(op["label"]) if op.get("label") else None,
           "confidence": op.get("confidence"), "sure": int(op["sure"]) if "sure" in op else None,
           "verdict": op.get("verdict"), "extra": json.dumps(op.get("extra") or [], ensure_ascii=False),
           "rule_label": op.get("rule_label"), "steps": op.get("steps"), "first_snapshot": snaps[0],
           "last_snapshot": snaps[1], "decision": decision, "reason": reason, "model_id": model.get("id"),
           "model_trained": model.get("trained_at"), "intent_sha": intent_sha, "note": note}
    cur = conn.execute(f"INSERT INTO ai_opinions ({', '.join(COLS)}) VALUES ({', '.join('?' * len(COLS))})",
                       [row[c] for c in COLS])
    conn.commit()
    return cur.lastrowid


def rows_for(conn, ids) -> dict:
    """{id sự cố: [dòng, theo thứ tự ghi]}."""
    ids, out = list(ids), {}
    if not ids:
        return out
    cur = conn.execute(f"SELECT id, {', '.join(COLS)} FROM ai_opinions WHERE incident_id IN "
                       f"({', '.join('?' * len(ids))}) ORDER BY id", ids)
    for r in cur.fetchall():
        d = dict(zip(("id", *COLS), tuple(r)))
        out.setdefault(d["incident_id"], []).append(d)
    return out


def entry(row: dict) -> dict:
    """Một dòng đã lưu, dạng gửi lên web. Cùng tên trường với rca_live.brief để trang dùng chung cách hiển thị."""
    from netauto import rca_live
    extra = json.loads(row["extra"] or "[]")
    return {"stage": row["stage"], "at": row["at"], "decision": row["decision"], "reason": row["reason"], "note": row["note"],
            "label": row["label"], "label_text": row["label_text"],
            "confidence": None if row["confidence"] is None else round(row["confidence"], 3), "sure": bool(row["sure"]),
            "verdict": row["verdict"], "verdict_text": rca_live.VERDICT_TEXT.get(row["verdict"], row["verdict"]),
            "extra": extra, "extra_text": [rca_live.label_text(x) for x in extra], "rule_label": row["rule_label"],
            "steps": row["steps"], "snapshots": [row["first_snapshot"], row["last_snapshot"]],
            "model_id": row["model_id"], "model_trained": row["model_trained"], "intent_sha": row["intent_sha"],
            "held": None, "saved": True}


def shown(rows) -> dict | None:
    """Ý kiến đại diện của một sự cố đã đóng: lúc quyết định, không có thì lúc đầu; dòng không có ý kiến thì bỏ qua."""
    for stage in (DECISION, FIRST):
        for r in reversed(rows or []):
            if r["stage"] == stage and r["label"]:
                return entry(r)
    return None

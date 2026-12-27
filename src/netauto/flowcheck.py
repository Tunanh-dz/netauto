"""Kiểm chứng luồng SAU một thay đổi: chỉ được nói "xong" khi đã ping thấy.

`apply` chỉ canh những luồng ĐANG THÔNG có bị xấu đi không, nên một luồng vừa được khai báo mà chưa
bao giờ thông thì apply vẫn báo thành công. Hàm ở đây bù đúng chỗ đó cho hai thao tác tạo ra luồng mới:
thêm phòng ban và nạp intent. Chỉ ping, không đổi gì trên thiết bị."""
import time

from netauto.health import flow_state
from netauto.intent import load_intent
from netauto.probe import flows_from_intent, run_probe

WAIT_S = 30.0          # OSPF bắt tay và học tuyến cần vài giây
POLL_S = 2.0


def verify(intent_path: str, host: str | None = None, *, timeout_s: float = WAIT_S, probe=run_probe,
           sleep=time.sleep, clock=time.monotonic) -> dict:
    """Ping các luồng trong intent (hoặc chỉ các luồng có `host`) tới khi mọi luồng thông hoặc hết giờ.
    Trả {"ok", "up", "total", "down": ["a → b"], "waited_s"}. Không có luồng nào để đo thì KHÔNG phải ok."""
    flows = [f for f in flows_from_intent(load_intent(intent_path)) if host is None or host in f[:2]]
    start = clock()
    left, up = list(flows), 0
    while True:
        left = [f for f in left if flow_state(probe(*f)) == "down"]     # luồng đã thông thì không đo lại
        up = len(flows) - len(left)
        if not left or clock() - start >= timeout_s:
            break
        sleep(POLL_S)
    return {"ok": bool(flows) and not left, "up": up, "total": len(flows),
            "down": [f"{s} → {d}" for s, d, _ in left], "waited_s": round(clock() - start, 1)}

"""Ngày 36: "Cách khắc phục" cho từng sự cố (hàm thuần: không đụng DB, không chạy lệnh).

Mỗi cặp (mã kiểm tra, kiểu lỗi) có đúng một nhãn xử lý:
  - auto    (Tự sửa):     thuộc danh sách trắng của bộ tự sửa; người không cần làm gì.
  - approve (Cần duyệt):  hệ thống biết sửa, nhưng việc sửa là XÓA cấu hình (apply --prune), nên người quyết.
  - symptom (Triệu chứng): hệ quả của một lỗi khác; sửa gốc thì tự đóng.
  - human   (Cần người):  không sửa được bằng lệnh cấu hình (hạ tầng, thiết bị, OSPF, thiếu khả năng của apply).

Nhãn Tự sửa lấy thẳng từ remediation.REMEDIABLE để không có hai nguồn sự thật. Các bước chỉ là GỢI Ý
kèm lệnh để người chép: trang web không tự chạy lệnh nào từ đây.
"""
from netauto import remediation
from netauto.transport import container_name

LABELS = {"auto": "Tự sửa", "approve": "Cần duyệt", "human": "Cần người", "symptom": "Triệu chứng"}
APPROVE = frozenset({("switch.trunk", "extra"), ("switch.access", "extra")})
SYMPTOM_CODES = frozenset({"router.route", "perf.flow"})
LAB_FILE = "lab/topology.clab.yml"
MIN_AGE_S = remediation.POLICY.min_age_s

SUMMARY = {
    "auto": "Hệ thống tự sửa loại lỗi này: bộ tự sửa chạy lại lệnh áp dụng cho đúng thiết bị.",
    "approve": "Hệ thống biết cách sửa, nhưng việc sửa là gỡ bỏ cấu hình. Máy không biết phần thừa là do "
               "nhầm hay do ai đó cố ý thêm, nên người phải duyệt.",
    "symptom": "Đây là hệ quả của một lỗi khác (lỗi gốc). Sửa lỗi gốc thì sự cố này tự đóng.",
    "human": "Lỗi này không sửa được bằng lệnh cấu hình tự động; cần người kiểm tra.",
}


def classify(code, kind) -> str:
    if (code, kind) in remediation.REMEDIABLE:
        return "auto"
    if (code, kind) in APPROVE:
        return "approve"
    if code in SYMPTOM_CODES:
        return "symptom"
    return "human"


def _step(text, cmd=None) -> dict:
    return {"text": text, "cmd": cmd}


def _vlans(scope) -> list:
    return [int(x) for x in str(scope or "").split(",") if x.strip().isdigit()]


def _human_steps(node, code, kind, scope, intent) -> list:
    box = container_name(node)
    if (code, kind) in (("router.uplink", "missing"), ("host.interface", "missing")):
        return [_step("Cổng mạng vật lý không còn (thường do máy chủ khởi động lại làm mất dây nối ảo). "
                      "Dựng lại lab:", f"sudo containerlab redeploy -t {LAB_FILE}"),
                _step("Rồi đưa cấu hình về đúng ý định (xem trước, rồi áp dụng):", "python3 -m netauto.apply"),
                _step("Nếu xem trước đúng như mong đợi:", "python3 -m netauto.apply --yes")]
    if code == "device.reachable":
        return [_step("Kiểm tra container của thiết bị còn chạy không:",
                      f"docker ps -a --filter name={box}"),
                _step("Nếu đã dừng, khởi động lại:", f"docker start {box}"),
                _step("Rồi xem trước và áp dụng lại cấu hình cho thiết bị:", f"python3 -m netauto.apply --node {node}")]
    if code == "router.ospf":
        return [_step("Xem bảng láng giềng OSPF ở router này (làm tương tự ở router đầu kia):",
                      f'docker exec {box} vtysh -c "show ip ospf neighbor"'),
                _step("Cả hai router cùng báo nên chưa biết lỗi ở đầu nào. Xem trước cấu hình lệch của router này:",
                      f"python3 -m netauto.plan --node {node}"),
                _step("Nếu xem trước có mục cần thêm (cổng uplink, cấu hình OSPF), áp dụng:",
                      f"python3 -m netauto.apply --node {node} --yes")]
    if (code, kind) == ("switch.trunk", "wrong"):
        port = intent.get("switches", {}).get(node, {}).get("trunk", {}).get("port", "eth1")
        steps = [_step("Lệnh áp dụng chưa sửa được cờ PVID/untagged trên trunk. Sửa tay: gỡ VLAN rồi thêm lại "
                       "dạng có thẻ (không kèm pvid, untagged).")]
        for vid in _vlans(scope) or [0]:
            steps.append(_step(f"VLAN {vid}:" if vid else "Thay <vid> bằng số VLAN trong thông báo:",
                               f"docker exec {box} sh -c \"bridge vlan del dev {port} vid {vid or '<vid>'} && "
                               f"bridge vlan add dev {port} vid {vid or '<vid>'}\""))
        return steps
    if code.startswith("service."):
        steps = [_step("Xem cấu hình DHCP/DNS trên thiết bị có lệch intent không (chỉ đọc):",
                       "python3 -m netauto.services"),
                 _step("Xem nhật ký dnsmasq của thiết bị:",
                       f"docker exec {box} tail -20 /var/log/dnsmasq" + ("-relay" if code == "service.relay" else "")
                       + ".log")]
        if code in ("service.reachable", "service.address"):
            steps.insert(0, _step("Kiểm tra container máy chủ còn chạy không:", f"docker ps -a --filter name={box}"))
        return steps + [_step("Cài lại cấu hình theo intent và khởi động lại dnsmasq (có nhật ký kiểm toán):",
                              "python3 -m netauto.services --push --yes")]
    if code.startswith("client."):
        return [_step("Nếu đang có sự cố của máy chủ DHCP/DNS hoặc relay, xử lý nó trước: máy khách chỉ là hệ quả."),
                _step("Xem nhật ký xin địa chỉ của máy khách:", f"docker exec {box} cat /tmp/dhcp.log"),
                _step("Cho máy khách xin lại địa chỉ ngay:",
                      f"docker exec {box} sh -c 'kill -USR1 $(cat /tmp/udhcpc.pid)'"),
                _step("Nếu chương trình xin địa chỉ đã chết, dựng lại phần DHCP/DNS của lab:",
                      "python3 -m netauto.services --up")]
    if code == "device.unknown":
        return [_step("Có thiết bị không được khai báo trong ý định. Nếu là thiết bị mới hợp lệ: khai báo vào "
                      "intent/network.yml. Nếu không: gỡ nó khỏi lab."),
                _step("Xem thiết bị đó đang chạy:", f"docker ps --filter name={box}")]
    return [_step("Chưa có hướng dẫn riêng cho loại lỗi này. Xem trước để biết thiết bị lệch ý định ở đâu "
                  "(lệnh này chỉ đọc):", f"python3 -m netauto.plan --node {node}")]


def advice(incident: dict, intent: dict, decision: dict | None = None) -> dict:
    """incident: dict có node, check_code, kind, scope. decision: quyết định hiện tại của bộ tự sửa
    cho sự cố này ({"action": "fix"|"skip", "why"}) hoặc None nếu không có (đã đóng, là triệu chứng)."""
    node, code, kind = incident["node"], incident["check_code"], incident["kind"]
    label = classify(code, kind)
    if label == "auto":
        steps = [_step(f"Không cần làm gì: khi sự cố đã mở đủ {MIN_AGE_S:.0f} giây, bộ tự sửa chạy lại lệnh "
                       f"áp dụng cho {node}, rồi kiểm chứng."),
                 _step("Nếu sự cố vẫn mở (bộ tự sửa hết lượt thử, cầu chì ngắt, hoặc đang bảo trì), sửa tay. "
                       "Xem trước (chỉ đọc):", f"python3 -m netauto.apply --node {node}"),
                 _step("Nếu xem trước đúng như mong đợi, áp dụng:", f"python3 -m netauto.apply --node {node} --yes")]
    elif label == "approve":
        steps = [_step("Kiểm tra phần thừa có phải do ai đó cố ý thêm không (tab Kiểm toán). Nếu cố ý và cần giữ: "
                       "khai báo nó vào intent/network.yml thay vì gỡ."),
                 _step("Nếu cần gỡ, xem trước. Danh sách chỉ được có việc gỡ phần thừa:",
                       f"python3 -m netauto.apply --node {node} --prune"),
                 _step("Duyệt và gỡ:", f"python3 -m netauto.apply --node {node} --prune --yes")]
    elif label == "symptom":
        steps = [_step("Tìm sự cố gốc cùng VLAN trong danh sách đang diễn ra và xử lý nó trước."),
                 _step("Nếu không có sự cố gốc nào mà lỗi vẫn còn, có thể nguyên nhân nằm ở phần giám sát chưa "
                       "theo dõi (ví dụ router tắt chuyển tiếp gói, cấu hình OSPF bị sửa). Xem trước để tìm:",
                       f"python3 -m netauto.plan --node {node}")]
    else:
        steps = _human_steps(node, code, kind, incident.get("scope"), intent)
    return {"label": label, "label_text": LABELS[label], "summary": SUMMARY[label],
            "why": remediation.NOT_REMEDIABLE.get((code, kind)), "decision": decision, "steps": steps}

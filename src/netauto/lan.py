"""Ngày 68: xem web từ thiết bị khác trong mạng nội bộ, qua HTTPS. Mặc định TẮT.

    python3 -m netauto.lan enable       tạo chứng chỉ, bật (cần khởi động lại netauto-web)
    python3 -m netauto.lan status       địa chỉ để mở, dấu vân tay chứng chỉ, ngày hết hạn
    python3 -m netauto.lan disable      tắt

Trên máy chạy hệ thống vẫn là http://127.0.0.1:8000 như cũ. Bật lên thì CÙNG tiến trình đó mở thêm cổng HTTPS 8443
(cùng tiến trình để khóa "một lần áp dụng cùng lúc" và phép đo đang chạy vẫn là một). Cổng 8443 hỏng (thiếu chứng
chỉ, cổng bận) thì trang ở 127.0.0.1 vẫn chạy.

Quyền theo TÀI KHOẢN (viewer / operator / admin), không theo thiết bị. Mọi yêu cầu vào cổng này phải qua `Gate`:
  - máy gọi tới phải có địa chỉ nội bộ, không nhận từ Internet;
  - tiêu đề Host phải đúng là địa chỉ IP mà nó đang kết nối tới (chống DNS rebinding: trang lạ dùng tên miền);
  - không mở trang tài liệu API (/docs), vì trang đó không đòi đăng nhập.
Đăng nhập sai nhiều lần từ một máy thì máy đó bị chặn TRƯỚC khi tài khoản bị khóa: nếu không, người lạ trong mạng
chỉ cần gõ sai 5 lần là khóa được tài khoản quản trị.
Chứng chỉ tự ký: trình duyệt sẽ cảnh báo ở lần đầu; đối chiếu dấu vân tay in ra ở đây rồi mới bấm tiếp tục.
"""
import argparse
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

PORT = 8443
DAYS = 397
LOGIN_FAILS = 4                     # ít hơn auth.MAX_FAILS (5)
LOGIN_WINDOW_S = 600
SKIP_IFACES = ("lo", "docker", "br-", "veth", "virbr", "clab")
CLOSED_PATHS = ("/docs", "/redoc", "/openapi.json")
HEADERS = ((b"x-frame-options", b"DENY"), (b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"no-referrer"),
           (b"cache-control", b"no-store"))


def folder() -> Path:
    return Path(os.environ.get("NETAUTO_LAN_DIR") or os.path.expanduser("~/.config/netauto/lan"))


def cert_path() -> Path:
    return folder() / "cert.pem"


def key_path() -> Path:
    return folder() / "key.pem"


def enabled() -> bool:
    return (folder() / "on").exists()


# ---------------------------------------------------------------- cửa vào (ASGI)
def _private(ip) -> bool:
    try:
        return ipaddress.ip_address(str(ip)).is_private
    except ValueError:
        return False


def refusal(scope) -> tuple[int, str] | None:
    """(mã, lý do) nếu không cho vào; None nếu được."""
    client, server = scope.get("client") or ("",), scope.get("server") or ("",)
    if not _private(client[0]):
        return 403, "Chỉ nhận kết nối từ mạng nội bộ."
    host = next((v for k, v in scope.get("headers") or [] if k.lower() == b"host"), b"").decode("latin-1")
    try:
        name = urlsplit("//" + host).hostname
    except ValueError:
        name = None
    if not name or name != server[0]:
        return 403, "Hãy mở bằng địa chỉ IP của máy chạy hệ thống."
    if scope.get("path", "").rstrip("/") in CLOSED_PATHS or scope.get("path", "").startswith("/docs/"):
        return 404, "Không có trang này."
    return None


class Gate:
    """Bọc quanh ứng dụng, chỉ dùng cho cổng HTTPS. Yêu cầu qua được thì mang dấu `netauto_lan` (đặt trong scope của máy
    chủ, trình duyệt không giả được bằng tiêu đề)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        no = refusal(scope)
        if no:
            body = json.dumps({"detail": no[1]}, ensure_ascii=False).encode()
            await send({"type": "http.response.start", "status": no[0], "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), *HEADERS]})
            await send({"type": "http.response.body", "body": body})
            return

        async def send_safe(message):
            if message["type"] == "http.response.start":
                names = {k.lower() for k, _ in message.get("headers", [])}
                message = {**message, "headers": [*message.get("headers", []), *(h for h in HEADERS if h[0] not in names)]}
            await send(message)
        await self.app({**scope, "netauto_lan": True}, receive, send_safe)


class LoginLimiter:
    """Đếm lần đăng nhập sai theo địa chỉ máy gọi. Chỉ nằm trong bộ nhớ: khởi động lại là hết."""

    def __init__(self, fails: int = LOGIN_FAILS, window: float = LOGIN_WINDOW_S, clock=time.monotonic):
        self.fails, self.window, self.clock = fails, window, clock
        self.seen: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def blocked(self, ip: str) -> bool:
        with self.lock:
            now = self.clock()
            self.seen = {k: kept for k, v in self.seen.items() if (kept := [t for t in v if now - t < self.window])}
            return len(self.seen.get(ip, [])) >= self.fails

    def failed(self, ip: str) -> None:
        with self.lock:
            self.seen.setdefault(ip, []).append(self.clock())

    def passed(self, ip: str) -> None:
        with self.lock:
            self.seen.pop(ip, None)


# ---------------------------------------------------------------- chạy cổng HTTPS cạnh cổng cũ
def start(app, port: int = PORT, say=print):
    """Mở cổng HTTPS trong một luồng riêng. Trả đối tượng cho stop(), hoặc None nếu không mở được. Không ném lỗi."""
    if not (cert_path().is_file() and key_path().is_file()):
        say("!! Xem từ thiết bị khác đang bật nhưng thiếu chứng chỉ. Chạy: python3 -m netauto.lan enable")
        return None
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(Gate(app), host="0.0.0.0", port=port, ssl_certfile=str(cert_path()),
                                           ssl_keyfile=str(key_path()), proxy_headers=False, server_header=False,
                                           lifespan="off", ws="none"))

    def run():
        try:
            server.run()
        except (SystemExit, OSError, ValueError) as exc:          # cổng bận, chứng chỉ hỏng: trang 127.0.0.1 vẫn sống
            say(f"!! Không mở được cổng HTTPS {port}: {type(exc).__name__} {exc}. Trang 127.0.0.1 vẫn chạy.")
    thread = threading.Thread(target=run, name="netauto-lan", daemon=True)
    thread.start()
    say(f"Xem từ thiết bị khác: đang BẬT, HTTPS cổng {port} (python3 -m netauto.lan status để xem địa chỉ).")
    return server, thread


def stop(handle, timeout: float = 310) -> None:
    """Chờ yêu cầu đang chạy qua cổng HTTPS (một lần áp dụng tối đa 300 giây) xong rồi mới thoát."""
    if handle:
        handle[0].should_exit = True
        handle[1].join(timeout)


# ---------------------------------------------------------------- chứng chỉ
def addresses(run=subprocess.run) -> list[tuple[str, str]]:
    """[(cổng mạng, IPv4)] của máy này, bỏ các cổng ảo của Docker và lab."""
    try:
        out = run(["ip", "-j", "-4", "addr", "show", "up"], capture_output=True, text=True, timeout=5).stdout
        data = json.loads(out or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return [(i["ifname"], a["local"]) for i in data for a in i.get("addr_info", [])
            if not i["ifname"].startswith(SKIP_IFACES) and _private(a["local"])]


def make_cert(ips: list[str], run=subprocess.run) -> None:
    d = folder()
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    names = [f"DNS:{re.sub(r'[^A-Za-z0-9-]', '-', socket.gethostname())}.local", *(f"IP:{ip}" for ip in ips)]
    with tempfile.TemporaryDirectory(dir=d) as t:                  # thư mục tạm quyền 0700: khóa không lộ lúc đang tạo
        conf, key, cert = Path(t, "c.cnf"), Path(t, "k"), Path(t, "c")
        conf.write_text("[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=NetAuto\n[ext]\n"
                        "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                        f"extendedKeyUsage=serverAuth\nsubjectAltName={','.join(names)}\n", encoding="utf-8")
        r = run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-sha256",
                 "-days", str(DAYS), "-config", str(conf), "-keyout", str(key), "-out", str(cert)],
                capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError("openssl không tạo được chứng chỉ: " + r.stderr.strip()[-300:])
        os.chmod(key, 0o600)
        os.replace(key, key_path())
        os.replace(cert, cert_path())


def cert_info(run=subprocess.run) -> dict | None:
    """{"fingerprint", "until", "ips", "expiring"} hoặc None nếu chưa có / không đọc được."""
    if not cert_path().is_file():
        return None
    base = ["openssl", "x509", "-in", str(cert_path()), "-noout"]
    r = run([*base, "-fingerprint", "-sha256", "-enddate", "-ext", "subjectAltName"], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    fp, end = re.search(r"Fingerprint=([0-9A-F:]+)", r.stdout), re.search(r"notAfter=(.+)", r.stdout)
    return {"fingerprint": fp.group(1) if fp else "?", "until": end.group(1).strip() if end else "?",
            "ips": re.findall(r"IP Address:([0-9.]+)", r.stdout),
            "expiring": run([*base, "-checkend", str(30 * 86400)], capture_output=True, text=True).returncode != 0}


# ---------------------------------------------------------------- dòng lệnh
def show(say=print) -> None:
    info, found = cert_info(), addresses()
    say("Xem từ thiết bị khác: " + ("ĐANG BẬT" if enabled() else "đang tắt"))
    if not info:
        say("Chưa có chứng chỉ. Bật bằng: python3 -m netauto.lan enable")
        return
    for iface, ip in found:
        say(f"  https://{ip}:{PORT}   ({iface})" + ("" if ip in info["ips"] else "   <- địa chỉ mới, chưa có trong chứng chỉ"))
    if not found:
        say("  Máy chưa nối mạng nội bộ nào.")
    say(f"Dấu vân tay chứng chỉ (SHA-256):\n  {info['fingerprint']}")
    say(f"Hết hạn: {info['until']}")


def main(argv=None, say=print) -> int:
    ap = argparse.ArgumentParser(description="Bật hoặc tắt việc xem web từ thiết bị khác trong mạng nội bộ (HTTPS)")
    ap.add_argument("action", choices=("enable", "disable", "status"))
    args = ap.parse_args(argv)
    if args.action == "disable":
        (folder() / "on").unlink(missing_ok=True)
        say("Đã tắt. Chạy để có hiệu lực: systemctl --user restart netauto-web")
        return 0
    if args.action == "enable":
        ips, info = [ip for _, ip in addresses()], cert_info()
        try:
            if info is None or info["expiring"] or not key_path().is_file() or set(ips) - set(info["ips"]):
                make_cert(ips)
                say("Đã tạo chứng chỉ mới (dấu vân tay thay đổi, trình duyệt sẽ hỏi lại một lần).")
            (folder() / "on").touch()
        except (OSError, RuntimeError) as exc:
            say(f"Lỗi: {exc}")
            return 1
        show(say)
        say("\nChạy để có hiệu lực: systemctl --user restart netauto-web")
        say(f"Nếu máy có bật tường lửa ufw: sudo ufw allow proto tcp from <mạng của bạn, vd 192.168.1.0/24> to any port {PORT}")
        return 0
    show(say)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Ngày 65: giám sát chờ lab dựng xong rồi mới chạy, để bật máy không sinh ra sự cố giả.

Chạy script thật với một `systemctl` giả: mỗi lần hỏi trả về trạng thái kế tiếp trong danh sách."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "monitor_start.sh"
FAKE = """#!/bin/bash
if [ "$1" = is-enabled ]; then echo "$FAKE_ENABLED"; exit 0; fi
n=$(cat "$FAKE_DIR/n" 2>/dev/null || echo 0); echo $((n + 1)) > "$FAKE_DIR/n"
set -- $FAKE_STATES; i=$((n + 1)); [ "$i" -gt "$#" ] && i=$#
echo "${!i}"
"""


def start(states, enabled="enabled", uptime=20, limit=300):
    """Trả về (đầu ra, số lần đã hỏi systemctl)."""
    with tempfile.TemporaryDirectory() as d:
        for name, text in (("systemctl", FAKE), ("sleep", "#!/bin/bash\n")):       # sleep giả: test không phải chờ thật
            p = Path(d) / name
            p.write_text(text)
            p.chmod(0o755)
        (Path(d) / "uptime").write_text(f"{uptime}.50 1.00\n")
        env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "FAKE_DIR": d, "FAKE_STATES": states, "FAKE_ENABLED": enabled,
               "NETAUTO_UPTIME_FILE": f"{d}/uptime", "NETAUTO_WAIT_LIMIT_S": str(limit), "NETAUTO_PYTHON": "/bin/echo"}
        res = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, timeout=60, env=env)
        assert res.returncode == 0, res.stderr
        return res.stdout, int((Path(d) / "n").read_text())


RUNS = "-m netauto.cli monitor --interval 5"


class TestWaiting(unittest.TestCase):
    def test_boot_waits_until_the_lab_is_built(self):
        out, _ = start("inactive inactive activating activating activating active")
        self.assertIn("Lab đang dựng", out)
        self.assertIn("Đã chờ 5 giây", out)
        self.assertIn(RUNS, out)

    def test_ordinary_restart_does_not_wait(self):
        out, asked = start("active", uptime=9000)
        self.assertEqual(out.strip(), RUNS)
        self.assertEqual(asked, 1)

    def test_a_failed_lab_is_reported_not_hidden(self):
        out, _ = start("failed")
        self.assertEqual(out.strip(), RUNS)

    def test_a_machine_without_the_lab_service_does_not_wait(self):
        out, _ = start("inactive", enabled="disabled")
        self.assertEqual(out.strip(), RUNS)

    def test_long_after_boot_a_stopped_lab_does_not_block_monitoring(self):
        out, _ = start("inactive", uptime=5000)
        self.assertEqual(out.strip(), RUNS)

    def test_it_gives_up_after_the_limit_and_monitors_anyway(self):
        out, _ = start("activating", limit=7)
        self.assertIn("Đã chờ 7 giây", out)
        self.assertIn(RUNS, out)


class TestScript(unittest.TestCase):
    def test_python_replaces_the_shell_so_stop_signals_reach_it(self):
        self.assertIn('exec "${NETAUTO_PYTHON:-/usr/bin/python3}" -m netauto.cli monitor', SCRIPT.read_text(encoding="utf-8"))

    def test_the_unit_uses_it(self):
        unit = (ROOT / "scripts" / "netauto-monitor.service").read_text(encoding="utf-8")
        self.assertIn("ExecStart=/bin/bash %h/netauto/scripts/monitor_start.sh", unit)
        self.assertIn("KillSignal=SIGINT", unit)


if __name__ == "__main__":
    unittest.main()

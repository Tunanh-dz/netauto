"""Ngày 58c: lab tự dựng lại khi khởi động máy (dịch vụ systemd netauto-lab, chạy bằng root).
Phần ghi CSDL và file trong repo phải chạy dưới tên chủ repo, không phải root."""
import getpass
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAB_SH = ROOT / "scripts" / "lab.sh"
TEXT = LAB_SH.read_text(encoding="utf-8")


def run(*args):
    return subprocess.run(["bash", str(LAB_SH), *args], capture_output=True, text=True, timeout=30)


def case_body(name: str) -> str:
    m = re.search(rf"^  {re.escape(name)}\)(.*?);;", TEXT, re.S | re.M)
    assert m, name
    return m.group(1)


class TestUnit(unittest.TestCase):
    def setUp(self):
        res = run("unit")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.unit = res.stdout

    def test_it_runs_once_after_docker_with_the_absolute_path(self):
        self.assertIn(f"ExecStart=/bin/bash {ROOT}/scripts/lab.sh boot\n", self.unit)
        for line in ("Type=oneshot", "RemainAfterExit=yes", "Requires=docker.service",
                     "After=docker.service network-online.target", "WantedBy=multi-user.target"):
            self.assertIn(line + "\n", self.unit)
        self.assertTrue(self.unit.isascii())          # giống các file .service khác của dự án

    def test_systemd_accepts_it(self):
        if not shutil.which("systemd-analyze"):
            self.skipTest("không có systemd-analyze")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "netauto-lab.service"
            p.write_text(self.unit, encoding="utf-8")
            res = subprocess.run(["systemd-analyze", "verify", str(p)], capture_output=True, text=True, timeout=60)
            self.assertNotIn("netauto-lab.service:", res.stderr)


class TestScript(unittest.TestCase):
    def test_syntax(self):
        self.assertEqual(subprocess.run(["bash", "-n", str(LAB_SH)]).returncode, 0)

    def test_boot_waits_for_docker_then_rebuilds_inside_a_maintenance_window(self):
        body = case_body("boot")
        order = [body.index(s) for s in ("wait_docker", "images", "window_start boot",
                                         'containerlab destroy', 'containerlab deploy', "as_owner bash lab/setup.sh")]
        self.assertEqual(order, sorted(order))

    def test_everything_that_writes_the_repo_runs_as_the_owner(self):
        self.assertIn("WID=$(as_owner python3 -m netauto.maintenance start", TEXT)
        self.assertIn("as_owner python3 -m netauto.maintenance end", TEXT)
        self.assertIn('as_owner docker build', TEXT)
        for name in ("up", "reset", "boot", "config"):
            self.assertIn("as_owner bash lab/setup.sh", case_body(name), name)
        self.assertNotRegex(TEXT, r"(?m)^\s*(?:\S+\)\s*)?bash lab/setup\.sh")   # không còn chỗ nào gọi trần
        self.assertNotIn("sudo containerlab", TEXT)                             # root thì không cần sudo

    def test_install_enables_without_rebuilding_now(self):
        body = case_body("install-boot")
        self.assertIn("/etc/systemd/system/netauto-lab.service", body)
        self.assertIn("systemctl enable netauto-lab.service", body)
        self.assertNotIn("--now", body)

    def test_usage_lists_the_new_commands(self):
        out = run().stdout
        for cmd in ("boot", "unit", "install-boot", "uninstall-boot"):
            self.assertIn(cmd, out)


class TestAsOwner(unittest.TestCase):
    """Chạy đúng hàm as_owner trong lab.sh: là root thì đổi sang chủ repo, không phải root thì giữ nguyên."""
    def test_who_runs_the_command(self):
        func = re.search(r"^as_owner\(\) \{.*?^\}", TEXT, re.S | re.M).group(0)
        root = os.geteuid() == 0
        owner = "nobody" if root else getpass.getuser()
        if root and not shutil.which("runuser"):
            self.skipTest("không có runuser")
        script = f'PYTHONPATH=x; OWNER={owner}\n{func}\nas_owner sh -c \'echo "$(id -un) $PYTHONPATH"\''
        res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), f"{owner} x")


if __name__ == "__main__":
    unittest.main()

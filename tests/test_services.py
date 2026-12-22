"""Ngày 56: cấu hình DHCP/DNS sinh từ intent (render → drift → push), không còn viết tay."""
import contextlib
import copy
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from netauto import audit, services
from netauto.intent import load_intent, validate_intent
from netauto.transport import Result

ROOT = Path(__file__).resolve().parent.parent
INTENT = load_intent(str(ROOT / "intent" / "network.yml"))


def lines(text):
    return [ln for ln in text.splitlines() if ln and not ln.startswith("#")]


def with_vlan40(intent):
    """Như khi tạo phòng ban Kế toán: VLAN 40 trên r1, có dải cấp phát và relay."""
    d = copy.deepcopy(intent)
    d["vlans"][40] = {"name": "Accounting", "subnet": "192.168.40.0/24", "gateway": "192.168.40.1",
                      "router": "r1"}
    d["services"]["dhcp"]["pools"][40] = {"start": "192.168.40.100", "end": "192.168.40.199"}
    d["services"]["relay"]["r1"] = [10, 30, 40]
    return d


def on_devices(intent):
    """Nội dung file trên thiết bị khi thiết bị đang đúng `intent`."""
    return {(services.owner(rel, intent), services.device_path(rel)): text
            for rel, text in services.files(intent).items()}


class FakeRun:
    """docker exec giả: nhớ file trong từng container, hiểu `cat <file>` và `cat > <file> <<EOF`."""

    def __init__(self, fail_on=(), files=None, corrupt=()):
        self.calls, self.fail_on = [], set(fail_on)
        self.files, self.corrupt = dict(files or {}), set(corrupt)

    def __call__(self, node, cmd, timeout=10):
        self.calls.append((node, cmd))
        if node in self.fail_on:
            return Result(False, "", "dnsmasq: lỗi cú pháp", 1)
        if cmd[0] == "cat":
            key = (node, cmd[1])
            if key not in self.files:
                return Result(False, "", "No such file", 1)
            return Result(True, self.files[key], "", 0)
        if cmd[0] == "sh" and cmd[2].startswith("cat > "):
            head, rest = cmd[2].split("\n", 1)
            text = rest[:rest.rindex("NETAUTO_EOF")]
            self.files[(node, head.split()[2])] = text + ("hỏng" if node in self.corrupt else "")
        return Result(True, "123\n", "", 0)

    def nodes(self):
        return [n for n, _ in self.calls]

    def changed(self):
        """Máy bị đụng tới (có lệnh khác đọc file và kiểm tra dnsmasq sống)."""
        return sorted({n for n, c in self.calls if c[0] != "cat" and c != services.DNSMASQ_ALIVE})


class TestRender(unittest.TestCase):
    def test_every_file_starts_with_do_not_edit(self):
        for rel, text in services.files(INTENT).items():
            self.assertTrue(text.startswith(services.HEADER), rel)

    def test_one_file_per_router_plus_the_server(self):
        self.assertEqual(set(services.files(INTENT)),
                         {services.SERVER_FILE, "lab/configs/r1-relay.conf", "lab/configs/r2-relay.conf"})

    def test_server_conf_has_ranges_options_reservation_and_names(self):
        ls = lines(services.server_conf(INTENT))
        self.assertIn("dhcp-range=set:v10,192.168.10.100,192.168.10.199,255.255.255.0,24h", ls)
        self.assertIn("dhcp-option=tag:v20,option:router,192.168.20.1", ls)
        self.assertIn("dhcp-option=option:dns-server,192.168.99.53", ls)
        self.assertIn("dhcp-host=02:00:00:10:00:50,may-in,192.168.10.50", ls)
        self.assertIn("host-record=h-eng.congty.local,192.168.20.10", ls)
        self.assertIn("host-record=gw-vlan99.congty.local,192.168.99.1", ls)

    def test_relay_conf_follows_the_intent(self):
        self.assertEqual([ln for ln in lines(services.relay_conf(INTENT, "r1")) if ln.startswith("dhcp-relay")],
                         ["dhcp-relay=192.168.10.1,192.168.99.53", "dhcp-relay=192.168.30.1,192.168.99.53"])
        self.assertEqual([ln for ln in lines(services.relay_conf(INTENT, "r2")) if ln.startswith("dhcp-relay")],
                         ["dhcp-relay=192.168.20.1,192.168.99.53"])

    def test_a_router_without_relays_gets_no_relay_lines(self):
        d = copy.deepcopy(INTENT)
        del d["services"]["relay"]["r2"]
        d["services"]["dhcp"]["pools"].pop(20)
        d["clients"].pop("laptop-eng")
        self.assertEqual(validate_intent(d), [])
        text = services.relay_conf(d, "r2")
        self.assertNotIn("dhcp-relay=", text)
        self.assertIn("không có VLAN nào cần relay", text)

    def test_same_intent_same_text(self):
        """Hàm thuần: thứ tự trong YAML không làm đổi file (diff chỉ hiện thay đổi thật)."""
        d = copy.deepcopy(INTENT)
        d["hosts"] = dict(reversed(list(d["hosts"].items())))
        d["services"]["dhcp"]["pools"] = dict(reversed(list(d["services"]["dhcp"]["pools"].items())))
        self.assertEqual(services.files(d), services.files(INTENT))

    def test_a_new_department_touches_only_the_server_and_its_router(self):
        before, after = services.files(INTENT), services.files(with_vlan40(INTENT))
        changed = {rel for rel in before if before[rel] != after[rel]}
        self.assertEqual({services.owner(rel, INTENT) for rel in changed}, {"srv", "r1"})
        self.assertIn("dhcp-relay=192.168.40.1,192.168.99.53", after["lab/configs/r1-relay.conf"])
        self.assertIn("host-record=gw-vlan40.congty.local,192.168.40.1", after[services.SERVER_FILE])


class TestRepoFilesMatchIntent(unittest.TestCase):
    def test_no_drift_in_the_repository(self):
        """Ai sửa tay file trong lab/configs hoặc sửa intent mà quên sinh lại, test này đỏ."""
        changes = services.drift(INTENT, ROOT)
        self.assertEqual(changes, {}, "\n".join(services.diff_text(r, h, w) for r, (h, w) in changes.items()))


class Sandbox(unittest.TestCase):
    """Một bản sao lab/configs trong thư mục tạm, để ghi file mà không đụng repo."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        shutil.copytree(ROOT / "lab" / "configs", self.root / "lab" / "configs")
        self.db = str(self.root / "audit.db")
        self.out = []

    def tearDown(self):
        self.tmp.cleanup()

    def say(self, text):
        self.out.append(text)


class TestDriftAndWrite(Sandbox):
    def test_a_hand_edit_is_drift(self):
        p = self.root / services.SERVER_FILE
        p.write_text(p.read_text(encoding="utf-8").replace("24h", "1h"), encoding="utf-8")
        self.assertEqual(list(services.drift(INTENT, self.root)), [services.SERVER_FILE])

    def test_write_in_place_keeps_the_inode_bind_mounts_follow(self):
        p = self.root / services.SERVER_FILE
        ino = os.stat(p).st_ino
        services.write_in_place(p, "ngắn\n")
        self.assertEqual((os.stat(p).st_ino, p.read_text(encoding="utf-8")), (ino, "ngắn\n"))


class TestPush(Sandbox):
    def push(self, intent, yes, run=None):
        self.run = run or FakeRun(files=on_devices(INTENT))
        return services.push(intent, "intent/network.yml", yes, root=self.root, run=self.run,
                             audit_db=self.db, say=self.say)

    def test_nothing_to_do(self):
        self.assertEqual(self.push(INTENT, yes=True), 0)
        self.assertEqual(self.run.changed(), [])              # chỉ đọc file trên thiết bị
        self.assertFalse(os.path.exists(self.db))

    def test_repo_in_sync_but_device_stale_is_still_pushed(self):
        """Đúng sự cố Ngày 56: repo đã là 12h, srv vẫn chạy file 24h. Bản đầu nói "không có gì
        thay đổi" vì chỉ so repo; giờ so thẳng với thiết bị nên phát hiện và cài lại."""
        d = copy.deepcopy(INTENT)
        d["services"]["dhcp"]["lease"] = "12h"
        for rel, text in services.files(d).items():
            services.write_in_place(self.root / rel, text)        # repo đã khớp intent mới
        self.assertEqual(self.push(d, yes=True), 0)                # thiết bị vẫn mang intent cũ
        self.assertEqual(self.run.changed(), ["srv"])
        self.assertIn(",12h", self.run.files[("srv", "/etc/dnsmasq.conf")])

    def test_repo_only_drift_rewrites_the_repo_and_touches_no_device(self):
        p = self.root / services.SERVER_FILE
        p.write_text("sửa tay\n", encoding="utf-8")
        self.assertEqual(self.push(INTENT, yes=True), 0)
        self.assertEqual(self.run.changed(), [])
        self.assertEqual(services.drift(INTENT, self.root), {})
        self.assertFalse(os.path.exists(self.db))

    def test_a_dead_dnsmasq_with_correct_config_is_restarted(self):
        """Ngày 57: giám sát báo service.dhcp down, lời khuyên là --push --yes; lệnh đó phải làm được
        việc dù cấu hình không lệch: khởi động lại đúng máy có dnsmasq chết, có nhật ký kiểm toán."""
        class Dead(FakeRun):
            def __call__(self, node, cmd, timeout=10):
                if cmd == services.DNSMASQ_ALIVE:
                    self.calls.append((node, cmd))
                    return Result(node != "srv", "", "", 0 if node != "srv" else 1)
                return super().__call__(node, cmd, timeout)
        run = Dead(files=on_devices(INTENT))
        self.assertEqual(self.push(INTENT, yes=True, run=run), 0)
        touched = [(n, c) for n, c in run.calls if c[0] != "cat" and c != services.DNSMASQ_ALIVE]
        self.assertEqual([n for n, _ in touched], ["srv"])
        self.assertIn("--conf-file=/etc/dnsmasq.conf", touched[0][1][-1])
        self.assertTrue(any("dnsmasq không chạy trên: srv" in t for t in self.out))
        conn = audit.connect(self.db)
        self.assertIn('"dead": ["srv"]', conn.execute("SELECT detail FROM audit").fetchone()["detail"])
        conn.close()

    def test_a_device_that_reads_back_wrong_is_an_error(self):
        run = FakeRun(files=on_devices(INTENT), corrupt={"srv"})
        self.assertEqual(self.push(with_vlan40(INTENT), yes=True, run=run), 4)
        self.assertTrue(any("đọc lại" in t and "không khớp" in t for t in self.out))

    def test_preview_changes_nothing(self):
        before = (self.root / services.SERVER_FILE).read_text(encoding="utf-8")
        self.assertEqual(self.push(with_vlan40(INTENT), yes=False), 2)
        self.assertEqual((self.root / services.SERVER_FILE).read_text(encoding="utf-8"), before)
        self.assertEqual(self.run.changed(), [])
        self.assertTrue(any("+dhcp-relay=192.168.40.1" in t for t in self.out))

    def test_apply_writes_restarts_only_the_affected_and_audits(self):
        d = with_vlan40(INTENT)
        self.assertEqual(self.push(d, yes=True), 0)
        self.assertEqual(services.drift(d, self.root), {})
        self.assertEqual(services.device_drift(d, self.run), {})
        self.assertEqual(self.run.changed(), ["r1", "srv"])
        conf = {n: c[-1] for n, c in self.run.calls if "--conf-file" in c[-1]}
        self.assertIn("--conf-file=/etc/dnsmasq.conf", conf["srv"])
        self.assertIn("--conf-file=/etc/dnsmasq-relay.conf", conf["r1"])
        conn = audit.connect(self.db)
        row = conn.execute("SELECT * FROM audit").fetchone()
        self.assertEqual((row["result"], row["nodes"]), ("THÀNH CÔNG", "r1,srv"))
        self.assertIn("netauto.services --push", row["detail"])
        self.assertTrue(audit.verify(conn)[0])
        conn.close()

    def test_a_failed_restart_is_reported_and_audited(self):
        run = FakeRun(files=on_devices(INTENT), fail_on={"r1"})
        self.assertEqual(self.push(with_vlan40(INTENT), yes=True, run=run), 4)
        conn = audit.connect(self.db)
        self.assertEqual(conn.execute("SELECT result FROM audit").fetchone()["result"], "LỖI")
        conn.close()
        self.assertTrue(any("r1: LỖI" in t for t in self.out))

    def test_no_audit_log_no_change(self):
        """Fail-closed như apply: không ghi được nhật ký thì không được đụng vào mạng."""
        if os.geteuid() == 0:
            self.skipTest("root ghi được mọi nơi")
        self.db = str(self.root / "khong-co-thu-muc" / "x" / "audit.db")
        os.chmod(self.root, 0o500)
        try:
            code = self.push(with_vlan40(INTENT), yes=True)
        finally:
            os.chmod(self.root, 0o700)
        self.assertEqual(code, 5)
        self.assertEqual(self.run.changed(), [])


class TestUp(Sandbox):
    def test_server_first_then_relays_then_clients(self):
        run = FakeRun()
        self.assertEqual(services.up(INTENT, root=self.root, run=run, say=self.say), 0)
        order = []
        for n in run.nodes():
            if not order or order[-1] != n:
                order.append(n)
        self.assertEqual(order, ["srv", "r1", "r2", "laptop-eng", "laptop-khach", "may-in"])

    def test_server_gets_mac_address_and_route_to_reach_the_relays(self):
        run = FakeRun()
        services.up(INTENT, root=self.root, run=run, say=self.say)
        srv = [c for n, c in run.calls if n == "srv"]
        self.assertIn(["ip", "link", "set", "eth1", "address", "02:00:00:99:00:53"], srv)
        self.assertIn(["ip", "addr", "replace", "192.168.99.53/24", "dev", "eth1"], srv)
        self.assertIn(["ip", "route", "replace", "default", "via", "192.168.99.1"], srv)

    def test_each_client_installs_the_script_sets_its_mac_and_sends_its_name(self):
        run = FakeRun()
        services.up(INTENT, root=self.root, run=run, say=self.say)
        cmds = [c[-1] for n, c in run.calls if n == "may-in"]
        self.assertIn("bound|renew)", cmds[0])                       # nội dung udhcpc.sh được cài vào
        self.assertIn("ip link set eth1 address 02:00:00:10:00:50", cmds[1])
        self.assertIn("-x hostname:may-in", cmds[1])

    def test_a_router_without_relays_has_dnsmasq_stopped(self):
        d = copy.deepcopy(INTENT)
        del d["services"]["relay"]["r2"]
        d["services"]["dhcp"]["pools"].pop(20)
        d["clients"].pop("laptop-eng")
        run = FakeRun()
        services.up(d, root=self.root, run=run, say=self.say)
        r2 = [c for n, c in run.calls if n == "r2"]
        self.assertEqual(r2[-1], services.STOP_CMD)
        self.assertFalse(any("--conf-file" in c[-1] for c in r2))

    def test_up_installs_every_file_on_its_device_and_reads_it_back(self):
        run = FakeRun()
        self.assertEqual(services.up(INTENT, root=self.root, run=run, say=self.say), 0)
        self.assertEqual(services.device_drift(INTENT, run), {})

    def test_up_also_rewrites_drifted_files(self):
        p = self.root / services.SERVER_FILE
        p.write_text("cũ\n", encoding="utf-8")
        services.up(INTENT, root=self.root, run=FakeRun(), say=self.say)
        self.assertEqual(services.drift(INTENT, self.root), {})

    def test_a_failure_gives_code_4(self):
        self.assertEqual(services.up(INTENT, root=self.root, run=FakeRun(fail_on={"laptop-eng"}),
                                     say=self.say), 4)


class TestCli(unittest.TestCase):
    def run_cli(self, *argv, run=None):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = services.main(list(argv), run=run or FakeRun(files=on_devices(INTENT)))
        return code, buf.getvalue()

    def test_status_when_devices_and_repo_match(self):
        code, out = self.run_cli("--intent", str(ROOT / "intent" / "network.yml"))
        self.assertEqual((code, out.strip()), (0, "Cấu hình DHCP/DNS trên thiết bị và trong repo khớp intent."))

    def test_status_shows_a_stale_device(self):
        stale = on_devices(INTENT)
        stale[("r2", "/etc/dnsmasq-relay.conf")] = "cũ\n"
        code, out = self.run_cli("--intent", str(ROOT / "intent" / "network.yml"), run=FakeRun(files=stale))
        self.assertEqual(code, 2)
        self.assertIn("(trên r2)", out)
        self.assertIn("1 file trên thiết bị, 0 file trong repo", out)

    def test_invalid_intent_is_refused(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False, encoding="utf-8") as fh:
            fh.write((ROOT / "intent" / "network.yml").read_text(encoding="utf-8")
                     .replace("relay: {r1: [10, 30], r2: [20]}", "relay: {r1: [10], r2: [20]}"))
        try:
            code, out = self.run_cli("--intent", fh.name)
        finally:
            os.unlink(fh.name)
        self.assertEqual(code, 1)
        self.assertIn("chưa có relay", out)


if __name__ == "__main__":
    unittest.main()

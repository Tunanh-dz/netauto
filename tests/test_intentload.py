"""Ngày 37: nạp nguyên một file intent từ web, an toàn.

Ràng buộc được khóa bằng test:
  1. Nội dung sai (YAML hỏng, intent không hợp lệ, quá lớn) bị từ chối trước khi chạm vào tệp hay thiết bị.
  2. Xem trước cho biết: khác biệt so với intent đang dùng, chỗ lab còn thiếu (máy, cổng), kế hoạch lệnh.
     Xem trước KHÔNG ghi gì.
  3. Nạp: mở bảo trì, lưu phiên bản cũ, ghi tệp, apply; apply không thành công thì TRẢ LẠI intent cũ.
     Luôn đóng bảo trì và ghi kiểm toán. Lab thiếu máy hoặc cổng thì từ chối (apply sẽ bị chặn).
  4. Mọi phiên bản đã nạp được lưu lại để xem và quay lại.
"""
import os
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import yaml

from netauto import auth, intentload, maintenance

FIXTURES = Path(__file__).resolve().parent / "fixtures"
BASE = (FIXTURES / "network_base.yml").read_text(encoding="utf-8")
LAB = (FIXTURES / "topology_base.clab.yml").read_text(encoding="utf-8")


def with_vlan40(text=BASE):
    data = yaml.safe_load(text)
    data["vlans"][40] = {"name": "Finance", "subnet": "192.168.40.0/24", "gateway": "192.168.40.1", "router": "r1"}
    data["switches"]["sw1"]["trunk"]["vlans"].append(40)
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)


def with_new_host(text=BASE):
    data = yaml.safe_load(with_vlan40(text))
    data["switches"]["sw1"]["access"]["eth4"] = 40
    data["hosts"]["h-fin"] = {"vlan": 40, "ip": "192.168.40.10/24"}
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)


class TestParse(unittest.TestCase):
    def test_valid_intent(self):
        data, errors = intentload.parse(BASE)
        self.assertEqual(errors, [])
        self.assertIn(10, data["vlans"])

    def test_broken_yaml_says_which_line(self):
        data, errors = intentload.parse("vlans:\n  10: {name: Sales\nrouters: [")
        self.assertIsNone(data)
        self.assertEqual(len(errors), 1)
        self.assertIn("dòng", errors[0])

    def test_invalid_intent_lists_every_problem(self):
        bad = BASE.replace("gateway: 192.168.10.1", "gateway: 10.9.9.9")
        data, errors = intentload.parse(bad)
        self.assertIsNone(data)
        self.assertTrue(any("VLAN 10" in e for e in errors))

    def test_empty_and_too_large_are_refused(self):
        self.assertTrue(intentload.parse("   ")[1])
        self.assertTrue(intentload.parse("#" * (intentload.MAX_BYTES + 1))[1])

    def test_not_a_mapping(self):
        self.assertTrue(intentload.parse("- a\n- b\n")[1])


class TestDiff(unittest.TestCase):
    def texts(self, new, old=BASE):
        return [c["text"] for c in intentload.diff(yaml.safe_load(old), yaml.safe_load(new))]

    def test_same_intent_has_no_change(self):
        self.assertEqual(intentload.diff(yaml.safe_load(BASE), yaml.safe_load(BASE)), [])

    def test_added_vlan_and_trunk_member(self):
        changes = intentload.diff(yaml.safe_load(BASE), yaml.safe_load(with_vlan40()))
        kinds = {(c["area"], c["kind"]) for c in changes}
        self.assertIn(("vlans", "add"), kinds)
        self.assertIn(("switches", "change"), kinds)
        joined = " ".join(c["text"] for c in changes)
        self.assertIn("VLAN 40", joined)
        self.assertIn("sw1", joined)

    def test_removed_host_is_a_removal(self):
        data = yaml.safe_load(BASE)
        del data["hosts"]["h-mgmt"]
        data["probes"] = [p for p in data["probes"] if "h-mgmt" not in (p["src"], p["dst"])]
        changes = intentload.diff(yaml.safe_load(BASE), data)
        self.assertIn(("hosts", "remove"), {(c["area"], c["kind"]) for c in changes})

    def test_changed_gateway_ip(self):
        new = BASE.replace("uplink: {port: eth2, ip: 10.0.12.1/30}", "uplink: {port: eth2, ip: 10.0.12.5/30}")
        joined = " ".join(self.texts(new))
        self.assertIn("r1", joined)
        self.assertIn("10.0.12.5/30", joined)

    def test_probe_added(self):
        data = yaml.safe_load(BASE)
        data["probes"].append({"src": "h-eng", "dst": "h-sales"})
        changes = intentload.diff(yaml.safe_load(BASE), data)
        self.assertIn(("probes", "add"), {(c["area"], c["kind"]) for c in changes})


class TestLabGaps(unittest.TestCase):
    def test_base_intent_fits_the_base_lab(self):
        self.assertEqual(intentload.lab_gaps(yaml.safe_load(BASE), yaml.safe_load(LAB)), [])

    def test_new_vlan_on_existing_ports_needs_nothing_new(self):
        self.assertEqual(intentload.lab_gaps(yaml.safe_load(with_vlan40()), yaml.safe_load(LAB)), [])

    def test_new_host_and_access_port_must_exist_in_the_lab(self):
        gaps = intentload.lab_gaps(yaml.safe_load(with_new_host()), yaml.safe_load(LAB))
        joined = " ".join(gaps)
        self.assertIn("h-fin", joined)
        self.assertIn("sw1:eth4", joined)


class Env(unittest.TestCase):
    """Thư mục tạm có intent + lab + CSDL, và một apply giả ghi lại lời gọi."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.intent_path = os.path.join(d, "network.yml")
        self.lab_path = os.path.join(d, "topology.clab.yml")
        self.db_path = os.path.join(d, "t.db")
        Path(self.intent_path).write_text(BASE, encoding="utf-8")
        Path(self.lab_path).write_text(LAB, encoding="utf-8")
        self.conn = sqlite3.connect(self.db_path)
        maintenance.ensure_schema(self.conn)
        intentload.ensure_schema(self.conn)
        self.applied, self.audits, self.planned = [], [], []
        self.apply_result = (0, "xong")
        up = mock.patch("netauto.flowcheck.verify", return_value={"ok": True, "up": 4, "total": 4, "down": [], "waited_s": 0.0})
        self.flows = up.start()
        self.addCleanup(up.stop)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def fake_apply(self, node, db_path, prune=False):
        self.applied.append({"node": node, "prune": prune,
                             "intent": Path(self.intent_path).read_text(encoding="utf-8"),
                             "windows": len(maintenance.windows_at(self.conn, maintenance.now()))})
        return self.apply_result

    def fake_record(self, db_path, result, nodes, detail):
        self.audits.append((result, detail))
        return len(self.audits)

    def fake_plan(self, path):
        self.planned.append(Path(path).read_text(encoding="utf-8"))
        return 2, "+ sw1 vlan 40"

    def load(self, text, **kw):
        return intentload.load(text, conn=self.conn, db_path=self.db_path, intent_path=self.intent_path,
                               lab_path=self.lab_path, run_apply=self.fake_apply, record=self.fake_record, **kw)

    def preview(self, text):
        return intentload.preview(text, intent_path=self.intent_path, lab_path=self.lab_path, run_plan=self.fake_plan)

    def all_windows_closed(self):
        windows = maintenance.list_windows(self.conn)
        return bool(windows) and all(w["closed_at"] for w in windows)

    def current(self):
        return Path(self.intent_path).read_text(encoding="utf-8")


class TestPreview(Env):
    def test_preview_reports_changes_and_plan_and_writes_nothing(self):
        new = with_vlan40()
        p = self.preview(new)
        self.assertTrue(p["ok"])
        self.assertTrue(p["changes"])
        self.assertEqual(p["gaps"], [])
        self.assertEqual(p["plan"]["exit_code"], 2)
        self.assertEqual(self.planned, [new])                # plan chạy trên NỘI DUNG MỚI
        self.assertEqual(self.current(), BASE)               # nhưng không ghi gì vào intent thật
        self.assertEqual(intentload.list_versions(self.conn), [])

    def test_preview_of_invalid_text_does_not_run_plan(self):
        p = self.preview("vlans: [")
        self.assertFalse(p["ok"])
        self.assertTrue(p["errors"])
        self.assertEqual(self.planned, [])

    def test_preview_with_lab_gaps_is_not_ok(self):
        p = self.preview(with_new_host())
        self.assertFalse(p["ok"])
        self.assertTrue(p["gaps"])

    def test_preview_of_the_same_intent_says_unchanged(self):
        p = self.preview(BASE)
        self.assertTrue(p["unchanged"])
        self.assertEqual(p["changes"], [])


class TestLoad(Env):
    def test_successful_load_writes_file_inside_a_maintenance_window(self):
        new = with_vlan40()
        r = self.load(new, note="thêm VLAN 40")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.current(), new)
        self.assertEqual(len(self.applied), 1)
        self.assertEqual(self.applied[0]["intent"], new)          # apply chạy SAU khi đã ghi intent mới
        self.assertEqual(self.applied[0]["windows"], 1)           # trong cửa sổ bảo trì
        self.assertFalse(self.applied[0]["prune"])
        self.assertTrue(self.all_windows_closed())                                   # đã đóng lại
        self.assertIn("NẠP INTENT", [a[0] for a in self.audits])

    def test_a_flow_that_never_comes_up_is_not_a_success(self):
        self.flows.return_value = {"ok": False, "up": 3, "total": 4, "down": ["h-a → h-b"], "waited_s": 30.0}
        new = with_vlan40()
        r = self.load(new)
        self.assertEqual((r["ok"], r["partial"]), (False, True))
        self.assertIn("h-a → h-b", r["message"])
        self.assertEqual(self.current(), new)                       # intent mới vẫn đang dùng, nói rõ điều đó
        self.assertEqual(self.audits[-1][0], "NẠP INTENT CHƯA HOÀN TẤT")
        self.assertTrue(self.all_windows_closed())

    def test_versions_keep_the_old_and_the_new_intent(self):
        new = with_vlan40()
        self.load(new, note="thêm VLAN 40")
        versions = intentload.list_versions(self.conn)
        self.assertEqual(len(versions), 2)
        newest, oldest = versions[0], versions[1]
        self.assertEqual(intentload.get_version(self.conn, newest["id"])["text"], new)
        self.assertEqual(intentload.get_version(self.conn, oldest["id"])["text"], BASE)
        self.assertEqual(newest["note"], "thêm VLAN 40")
        self.assertEqual(newest["sha"], intentload.sha(new))
        self.assertNotIn("text", newest)                          # danh sách không kèm nội dung (nhẹ)

    def test_the_old_version_is_not_stored_twice(self):
        self.load(with_vlan40())
        self.load(BASE)                                           # quay lại bản đầu
        shas = [v["sha"] for v in intentload.list_versions(self.conn)]
        self.assertEqual(len(shas), 3)

    def test_failed_apply_puts_the_old_intent_back(self):
        self.apply_result = (4, "đã hoàn tác")
        r = self.load(with_vlan40())
        self.assertFalse(r["ok"])
        self.assertEqual(r["stage"], "áp dụng")
        self.assertEqual(self.current(), BASE)
        self.assertTrue(self.all_windows_closed())
        self.assertIn("NẠP INTENT LỖI", [a[0] for a in self.audits])
        self.assertEqual([v["sha"] for v in intentload.list_versions(self.conn)], [intentload.sha(BASE)])

    def test_invalid_text_touches_nothing(self):
        r = self.load("vlans: [")
        self.assertFalse(r["ok"])
        self.assertEqual(self.current(), BASE)
        self.assertEqual(self.applied, [])

    def test_lab_gaps_are_refused_before_anything_changes(self):
        r = self.load(with_new_host())
        self.assertFalse(r["ok"])
        self.assertEqual(r["stage"], "hạ tầng")
        self.assertEqual(self.current(), BASE)
        self.assertEqual(self.applied, [])

    def test_same_intent_is_a_no_op(self):
        r = self.load(BASE)
        self.assertFalse(r["ok"])
        self.assertEqual(self.applied, [])

    def test_prune_is_passed_to_apply_only_when_asked(self):
        self.load(with_vlan40(), prune=True)
        self.assertTrue(self.applied[0]["prune"])


class TestRoles(unittest.TestCase):
    def test_loading_and_previewing_need_an_operator(self):
        self.assertEqual(auth.required_role("POST", "/api/intent/preview"), "operator")
        self.assertEqual(auth.required_role("POST", "/api/intent/load"), "operator")

    def test_reading_intent_and_versions_is_for_everyone(self):
        self.assertEqual(auth.required_role("GET", "/api/intent"), "viewer")
        self.assertEqual(auth.required_role("GET", "/api/intent/versions/3"), "viewer")


if __name__ == "__main__":
    unittest.main()

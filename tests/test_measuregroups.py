"""Ngày 42: số liệu cho tab Đo lường được chia mục: tên lỗi dễ hiểu, nhóm theo thiết bị, giải thích số lần thử tự sửa.

Mỗi loại lỗi (per_fault) có thêm:
  label        tên dễ hiểu cho người không chuyên mạng (cùng tên với khu Gây lỗi để đo)
  group        router | switch | host: thiết bị bị gây lỗi
  detect_only  số lần chỉ đo phát hiện (không cho tự sửa): vì sao "Phát hiện 6/6" mà "Tự sửa 5/5"
  few          True khi dưới FEW_RUNS lần đo: trung vị chưa đáng tin
Thứ tự: router, rồi switch, rồi máy trạm; trong mỗi nhóm theo thứ tự của nhãn.
"""
import unittest

from netauto import injections, labjobs, webdata
from test_webmeasure import add, make_conn, per_fault


class TestLabels(unittest.TestCase):
    def test_labels_live_next_to_the_faults_and_the_lab_uses_the_same_ones(self):
        self.assertEqual(set(injections.LABELS), set(injections.FAULTS))
        self.assertIs(labjobs.LABELS, injections.LABELS)

    def test_each_fault_carries_its_plain_label(self):
        conn = make_conn()
        add(conn, "r1-subif-down")
        p = per_fault(conn)["r1-subif-down"]
        self.assertEqual(p["label"], injections.LABELS["r1-subif-down"])
        self.assertTrue(p["description"])                    # tên kỹ thuật vẫn còn, cho dòng nhỏ


class TestGroups(unittest.TestCase):
    def test_device_group_follows_the_lab_naming(self):
        self.assertEqual(webdata.device_group("r1"), "router")
        self.assertEqual(webdata.device_group("sw2"), "switch")
        self.assertEqual(webdata.device_group("h-sales"), "host")

    def test_order_is_router_then_switch_then_host(self):
        conn = make_conn()
        for name in ("h-sales-gw-del", "sw1-trunk-vlan-del", "r2-subif-down", "r1-subif-down"):
            add(conn, name)
        conn.commit()
        rows = webdata.injection_list(conn)["per_fault"]
        self.assertEqual([p["group"] for p in rows], ["router", "router", "switch", "host"])
        self.assertEqual([p["fault"] for p in rows][:2], ["r1-subif-down", "r2-subif-down"])


class TestExplainCounts(unittest.TestCase):
    def test_detect_only_runs_explain_why_fixes_are_fewer(self):
        conn = make_conn()
        add(conn, "r1-subif-down", mode="detect")
        for i in range(5):
            add(conn, "r1-subif-down", fix=25, start=100 * (i + 1))
        p = per_fault(conn)["r1-subif-down"]
        self.assertEqual((p["detected"], p["fix_attempts"], p["detect_only"]), (6, 5, 1))

    def test_collect_runs_stay_out_of_the_measure_tab(self):
        """Ngày 45: lần thu dữ liệu là dữ liệu huấn luyện, không phải phép đo trong báo cáo."""
        conn = make_conn()
        add(conn, "r1-subif-down", mode="collect")
        add(conn, "r1-subif-down", mode="detect", start=100)
        add(conn, "r1-subif-down", fix=25, start=200)
        data = webdata.injection_list(conn)
        p = {x["fault"]: x for x in data["per_fault"]}["r1-subif-down"]
        self.assertEqual((p["runs"], p["fix_attempts"], p["detect_only"]), (2, 1, 1))
        self.assertEqual(data["summary"]["runs"], 2)
        self.assertTrue(all(r["mode"] != "collect" for r in data["items"]))
        self.assertEqual(data["collected"], 1)

    def test_many_collect_runs_do_not_push_out_the_report_numbers(self):
        """Một đêm thu được vài trăm lần: các lần đo tự sửa cũ vẫn phải nằm trong thống kê."""
        conn = make_conn()
        add(conn, "r1-subif-down", fix=25)
        for k in range(webdata.MAX_MEASURE_RUNS + 1):
            add(conn, "r2-subif-down", mode="collect", start=100 + k)
        p = {x["fault"]: x for x in webdata.injection_list(conn)["per_fault"]}
        self.assertIn("r1-subif-down", p)
        self.assertEqual(p["r1-subif-down"]["fixed"], 1)
        self.assertNotIn("r2-subif-down", p)

    def test_summary_counts_fixes_only_from_remediate_runs(self):
        """Tổng kết ở dòng lệnh (python3 -m netauto.injections) đọc mọi chế độ: mẫu bẩn không phải lần sửa."""
        conn = make_conn()
        add(conn, "r1-subif-down", mode="collect", fix=12)
        add(conn, "r1-subif-down", fix=25, start=100)
        s = injections.summarize(injections.list_injections(conn, 10))
        self.assertEqual((s["fixed"], s["fix_median"]), (1, 25.0))

    def test_dirty_collect_run_is_not_a_fix(self):
        """Lần thu dữ liệu bị ai đó sửa giữa chừng có closed_at, nhưng đó không phải máy tự sửa."""
        conn = make_conn()
        add(conn, "r1-subif-down", mode="collect", fix=12)
        add(conn, "r1-subif-down", fix=25, start=100)
        p = per_fault(conn)["r1-subif-down"]
        self.assertEqual(p["fix_values"], [25.0])
        self.assertEqual((p["fix_attempts"], p["fixed"]), (1, 1))

    def test_few_runs_are_flagged(self):
        conn = make_conn()
        for i in range(webdata.FEW_RUNS - 1):
            add(conn, "r1-subif-down", start=100 * i)
        self.assertTrue(per_fault(conn)["r1-subif-down"]["few"])
        add(conn, "r1-subif-down", start=10_000)
        self.assertFalse(per_fault(conn)["r1-subif-down"]["few"])


if __name__ == "__main__":
    unittest.main()

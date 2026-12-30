"""Bản hoàn thiện cuối (W1, W3): số liệu của luồng tính trên MỌI phép đo, không trên các điểm đã thưa đi để vẽ."""
import unittest
from pathlib import Path

from netauto import webdata
from test_webhistory import ago, hist, make_conn
from test_webhistory_summary import add_health, summary

PAGE = (Path(webdata.__file__).parent / "static/index.html").read_text(encoding="utf-8")


def add(conn, seconds_ago, received=5, rtt=1.0, sent=5, src="h-sales", dst="h-eng"):
    loss = 100.0 * (sent - received) / sent if sent else 100.0
    conn.execute("INSERT INTO probes (snapshot_id, at, src, dst, sent, received, loss_pct, rtt_avg, error) VALUES (1, ?, ?, ?, ?, ?, ?, ?, '')",
                 (ago(seconds_ago), src, dst, sent, received, loss, rtt if received else None))


def stats(conn, key="1h", i=0):
    return hist(conn, key)["flows"][i]["stats"]


class TestFlowStats(unittest.TestCase):
    def test_healthy_flow(self):
        conn = make_conn()
        for i, r in enumerate((1.0, 2.0, 6.0)):
            add(conn, 30 - i, rtt=r)
        self.assertEqual(stats(conn), {"samples": 3, "no_rtt": 0, "last_rtt": 6.0, "mean_rtt": 3.0, "max_rtt": 6.0, "sent": 15, "received": 15, "loss_pct": 0.0})

    def test_partial_loss_is_not_counted_as_a_measurement_without_rtt(self):
        conn = make_conn()
        add(conn, 30, received=3), add(conn, 20), add(conn, 10, received=0)
        s = stats(conn)
        self.assertEqual((s["no_rtt"], s["samples"]), (1, 3))          # một phép đo không có trả lời
        self.assertEqual(s["loss_pct"], round(100 * 7 / 15, 2))        # bảy trong mười lăm gói

    def test_mean_ignores_measurements_without_rtt_and_last_may_be_lost(self):
        conn = make_conn()
        add(conn, 20, rtt=4.0), add(conn, 10, received=0)
        s = stats(conn)
        self.assertEqual((s["mean_rtt"], s["max_rtt"], s["last_rtt"]), (4.0, 4.0, None))

    def test_all_lost_or_nothing_sent_gives_unknown_not_zero(self):
        conn = make_conn()
        add(conn, 10, received=0, sent=0)
        s = stats(conn)
        self.assertEqual((s["mean_rtt"], s["max_rtt"], s["loss_pct"], s["no_rtt"]), (None, None, None, 1))

    def test_more_than_the_chart_limit_uses_every_measurement(self):
        conn = make_conn()
        for i in range(2400):                                          # mười phép đo mỗi ô, một phép đo hỏng
            add(conn, 3599 - i, received=0 if i % 10 == 0 else 5, rtt=1.0)
        flow = hist(conn)["flows"][0]
        self.assertLessEqual(len(flow["points"]), webdata.MAX_POINTS)
        self.assertEqual((flow["stats"]["samples"], flow["stats"]["no_rtt"], flow["stats"]["loss_pct"], flow["stats"]["mean_rtt"]), (2400, 240, 10.0, 1.0))
        self.assertGreater(sum(p["rtt"] is None for p in flow["points"]) / len(flow["points"]), 0.5)      # điểm vẽ giữ điểm xấu: không dùng để tính tỷ lệ

    def test_exactly_at_the_limit_and_one_more(self):
        for n in (webdata.MAX_POINTS, webdata.MAX_POINTS + 1):
            conn = make_conn()
            for i in range(n):
                add(conn, 3000 - i)
            self.assertEqual(stats(conn)["samples"], n)

    def test_a_monitoring_gap_adds_nothing(self):
        conn = make_conn()
        add(conn, 3500, rtt=1.0), add(conn, 100, rtt=3.0)
        self.assertEqual((stats(conn)["samples"], stats(conn)["mean_rtt"]), (2, 2.0))

    def test_flow_no_longer_in_intent_keeps_its_own_numbers(self):
        conn = make_conn()
        add(conn, 20, rtt=1.0), add(conn, 20, rtt=9.0, src="h-ke-toan", dst="h-sales")
        self.assertEqual([f["stats"]["mean_rtt"] for f in hist(conn)["flows"]], [9.0, 1.0])


class TestDefinitions(unittest.TestCase):
    def test_summary_gives_numerator_and_denominator(self):
        conn = make_conn()
        for i, score in enumerate((100, 95, 40)):
            add_health(conn, 10 + i, score)
        s = summary(conn)
        self.assertEqual((s["healthy"], s["samples"]), (2, 3))

    def test_page_uses_server_stats_and_does_not_claim_uptime(self):
        self.assertIn("var q = fl.stats", PAGE)
        self.assertNotIn("Độ sẵn sàng", PAGE)
        self.assertIn("Vòng quét đạt từ 90 điểm, 1 giờ qua", PAGE)
        self.assertIn("quãng ngừng cũng nằm trong số này", PAGE)

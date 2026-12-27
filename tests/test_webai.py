"""Ngày 53: ý kiến AI trên tab Sự cố, và "Cách khắc phục" biết về phanh an toàn."""
import os
import unittest
from pathlib import Path
from unittest import mock

try:
    from fastapi.testclient import TestClient
    HAVE = True
except ImportError:
    HAVE = False

from netauto import aistore, rca_live, service, webdata
from test_dataset import Lab, iso
from test_rca_live import tiny_dataset

PAGE = Path(__file__).resolve().parent.parent / "src" / "netauto" / "static" / "index.html"
NOW = iso(100)


class AiLab:
    """CSDL tạm: 3 vòng r1 tắt eth1.10, hai sự cố gốc đang mở trên r1. #1 ghi sai kiểu lỗi (AI sẽ bất
    đồng), #2 đúng kiểu lỗi (AI đồng thuận). #1 có id nhỏ hơn nên không có AI thì nó được sửa trước."""

    def __init__(self, model=True):
        self.lab = Lab()
        self.conn, self.path = self.lab.conn, self.lab.path
        webdata.ensure_all(self.conn)
        rca_live._OPINIONS.clear()
        if model:
            rca_live.save(rca_live.train(tiny_dataset()), rca_live.model_path(self.path))
        first = self.lab.snap(iso(0), fault=True)
        self.lab.snap(iso(7), fault=True)
        self.lab.snap(iso(14), fault=True)
        for iid, kind in ((1, "wrong"), (2, "down")):
            self.conn.execute(
                "INSERT INTO incidents (id, node, check_code, severity, kind, message, opened_at, "
                "opened_snapshot, scope) VALUES (?, 'r1', 'router.subinterface', 'critical', ?, 'm', ?, ?, '10')",
                (iid, kind, iso(0), first))
        self.conn.commit()

    def close(self):
        self.lab.close()


class TestEventsCarryAi(unittest.TestCase):
    def tearDown(self):
        self.ai.close()

    def events(self, db_path=True):
        return webdata.incident_events(self.ai.conn, now=NOW, db_path=self.ai.path if db_path else None)

    def test_each_event_gets_an_opinion_and_the_brake_shows_where_it_holds(self):
        self.ai = AiLab()
        d = self.events()
        self.assertEqual(d["ai"], {"on": True, "note": None})
        by_id = {e["id"]: e["ai"] for e in d["events"]}
        self.assertEqual(by_id[2]["verdict"], rca_live.AGREE)
        self.assertIsNone(by_id[2]["held"])
        self.assertEqual(by_id[1]["verdict"], rca_live.DISAGREE)
        self.assertTrue(by_id[1]["held"].startswith(rca_live.VETO_PREFIX))
        self.assertEqual(by_id[2]["label_text"], "r1 tắt subinterface eth1.10 (gateway VLAN 10)")

    def test_without_a_model_the_tab_says_how_to_turn_ai_on(self):
        self.ai = AiLab(model=False)
        d = self.events()
        self.assertFalse(d["ai"]["on"])
        self.assertIn("--train", d["ai"]["note"])
        self.assertTrue(all(e["ai"] is None for e in d["events"]))

    def close_all(self):
        self.ai.conn.execute("UPDATE incidents SET closed_at = ?, closed_snapshot = 3", (iso(20),))
        self.ai.conn.commit()

    def test_a_closed_incident_shows_what_was_saved_then_not_a_new_calculation(self):
        """#5421 từng ghi 99% rồi xem lại ra 83%: từ nay xem lại chỉ đọc dòng đã lưu."""
        self.ai = AiLab()
        op = {"label": "r1-subif-down", "confidence": 0.42, "sure": False, "verdict": rca_live.AGREE, "extra": [],
              "rule_label": "mơ hồ", "steps": 2, "snapshots": [1, 2]}
        aistore.add(self.ai.conn, 2, aistore.DECISION, iso(15), op, decision=aistore.FIX, reason="đủ điều kiện")
        self.close_all()
        with mock.patch("netauto.rca_live.opinion", side_effect=AssertionError("không được tính lại")):
            d = self.events()
            advice = webdata.incident_advice(self.ai.conn, 2, now=NOW, db_path=self.ai.path)
        ev = next(e for e in d["events"] if e["id"] == 2)
        self.assertEqual((ev["ai"]["confidence"], ev["ai"]["saved"], ev["ai"]["at"]), (0.42, True, iso(15)))
        self.assertEqual(advice["ai"], ev["ai"])
        self.assertEqual(ev["ai_log"][0]["decision"], "fix")

    def test_an_old_closed_incident_says_nothing_was_saved(self):
        self.ai = AiLab()
        self.close_all()
        self.assertTrue(all(e["ai"] is None and e["ai_log"] == [] for e in self.events()["events"]))
        self.assertIn("chưa được lưu ở thời điểm đó", PAGE.read_text(encoding="utf-8"))

    def test_facts_around_an_incident_are_listed_without_a_cause(self):
        self.ai = AiLab()
        self.ai.conn.execute("INSERT INTO remediations (incident_id, node, check_code, started_at, finished_at, outcome, audit_id) "
                             "VALUES (2, 'r1', 'router.subinterface', ?, ?, 'fixed', 9)", (iso(16), iso(25)))
        self.close_all()
        by_id = {e["id"]: e for e in self.events()["events"]}
        self.assertEqual(by_id[1]["same_time"], [2])
        self.assertEqual([x["incident_id"] for x in by_id[1]["other_fixes"]], [2])
        self.assertEqual(by_id[1]["resolved_by"], "other")           # không gán công cho lần sửa của #2
        self.assertEqual(by_id[2]["other_fixes"], [])

    def test_the_status_says_whether_the_model_fits_this_network_with_no_incident_open(self):
        self.ai = AiLab()
        ok = webdata.overview(self.ai.conn, now=NOW, db_path=self.ai.path)["ai"]
        self.assertEqual((ok["on"], ok["state"], len(ok["model"]["id"])), (True, "ok", 12))
        with mock.patch("netauto.dataset.feature_names", return_value=["khác"]):
            bad = webdata.overview(self.ai.conn, now=NOW, db_path=self.ai.path)["ai"]
            self.close_all()
            self.assertFalse(self.events()["ai"]["on"])              # không còn sự cố mở vẫn phải nói AI đang nghỉ
        self.assertEqual((bad["on"], bad["state"]), (False, "mismatch"))

    def test_without_db_path_nothing_changes(self):
        self.ai = AiLab()
        d = self.events(db_path=False)
        self.assertIsNone(d["ai"])
        self.assertNotIn("ai", d["events"][0])


class TestAdviceKnowsTheBrake(unittest.TestCase):
    def setUp(self):
        self.ai = AiLab()

    def tearDown(self):
        self.ai.close()

    def advice(self, iid, db_path=True):
        return webdata.incident_advice(self.ai.conn, iid, now=NOW, db_path=self.ai.path if db_path else None)

    def test_the_held_incident_is_not_shown_as_will_fix(self):
        a = self.advice(1)
        self.assertEqual(a["decision"]["action"], "skip")
        self.assertTrue(a["decision"]["why"].startswith(rca_live.VETO_PREFIX))
        self.assertEqual(a["ai"]["verdict"], rca_live.DISAGREE)

    def test_the_turn_passes_to_the_incident_the_ai_agrees_with(self):
        a = self.advice(2)
        self.assertEqual(a["decision"]["action"], "fix")
        self.assertEqual(a["ai"]["verdict"], rca_live.AGREE)

    def test_without_db_path_the_old_answer_is_kept(self):
        a = self.advice(1, db_path=False)
        self.assertIsNone(a["ai"])
        self.assertEqual(a["decision"]["action"], "fix")       # sự cố id nhỏ nhất được lượt, như trước
        self.assertEqual(self.advice(2, db_path=False)["decision"]["action"], "skip")

    def test_json_ready(self):
        import json
        json.dumps(self.advice(2))
        json.dumps(webdata.incident_events(self.ai.conn, now=NOW, db_path=self.ai.path))


class TestPage(unittest.TestCase):
    def setUp(self):
        self.html = PAGE.read_text(encoding="utf-8")

    def test_cards_history_and_advice_show_the_ai(self):
        start = self.html.index("function eventCard")
        card = self.html[start:start + 2500]
        self.assertIn("aiTag(e.ai)", card)
        self.assertIn("aiSentence(e.ai)", card)
        self.assertIn("e.ai.held", card)
        start = self.html.index("function storySteps")             # Ngày 64: ý kiến AI nằm ở bước Phân tích nguyên nhân
        self.assertIn("aiSentence(view)", self.html[start:start + 2800])
        start = self.html.index("function renderAdvice")
        self.assertIn("a.ai", self.html[start:start + 1500])

    def test_words_and_colours_not_colour_alone(self):
        for text in ("AI: đồng thuận", "AI: cần xem", "AI: chưa chắc", "AI: chưa học loại này",
                     "Random Forest không tham gia"):
            self.assertIn(text, self.html)
        self.assertIn(".tag.ai-ok", self.html)
        self.assertIn(".tag.ai-look", self.html)

    def test_still_no_raw_html_from_the_network(self):
        self.assertNotIn("innerHTML", self.html)


@unittest.skipUnless(HAVE, "cần: pip install fastapi uvicorn httpx")
class TestApi(unittest.TestCase):
    def setUp(self):
        self.ai = AiLab()
        service.ensure_schema(self.ai.conn)
        from netauto import web
        self.client = TestClient(web.create_app(self.ai.path))

    def tearDown(self):
        self.ai.close()

    def test_events_and_advice_answer_with_the_ai(self):
        d = self.client.get("/api/events?state=open").json()
        self.assertTrue(d["ai"]["on"])
        self.assertTrue(any(e["ai"] and e["ai"]["held"] for e in d["events"]))
        a = self.client.get("/api/incidents/1/advice").json()
        self.assertEqual(a["ai"]["verdict"], rca_live.DISAGREE)


if __name__ == "__main__":
    unittest.main()

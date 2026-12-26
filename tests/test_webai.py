"""Ngày 53: ý kiến AI trên tab Sự cố, và "Cách khắc phục" biết về phanh an toàn."""
import os
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    HAVE = True
except ImportError:
    HAVE = False

from netauto import rca_live, service, webdata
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
        self.assertIn("aiSentence(e.ai)", self.html[start:start + 2500])
        start = self.html.index("function renderAdvice")
        self.assertIn("a.ai", self.html[start:start + 1500])

    def test_words_and_colours_not_colour_alone(self):
        for text in ("AI: đồng thuận", "AI: cần xem", "AI: chưa chắc", "AI: chưa học loại này",
                     "Ý kiến AI chưa bật"):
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

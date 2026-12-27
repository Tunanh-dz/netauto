"""P0: chỉ nói "xong" sau khi ping thấy luồng mới."""
import unittest
from pathlib import Path

from netauto import flowcheck
from netauto.probe import ProbeResult

INTENT = str(Path(__file__).resolve().parent / "fixtures" / "network_base.yml")


class TestVerify(unittest.TestCase):
    def run_it(self, answers, host=None, timeout_s=30):
        """answers(src, lần thứ mấy) -> số gói nhận được trên 5."""
        self.asked, now = [], [0.0]

        def probe(src, dst, ip):
            self.asked.append((src, dst))
            got = answers(src, self.asked.count((src, dst)))
            return ProbeResult(src, dst, ip, 5, got, 1.0, 1.0, 1.0)

        def sleep(s):
            now[0] += s
        return flowcheck.verify(INTENT, host, timeout_s=timeout_s, probe=probe, sleep=sleep, clock=lambda: now[0])

    def test_all_up_returns_at_once(self):
        r = self.run_it(lambda s, n: 5)
        self.assertEqual((r["ok"], r["up"], r["down"], r["waited_s"]), (True, r["total"], [], 0.0))

    def test_waits_for_routing_and_does_not_reprobe_good_flows(self):
        r = self.run_it(lambda s, n: 5 if s != "h-sales" or n >= 3 else 0)
        self.assertTrue(r["ok"])
        self.assertGreater(r["waited_s"], 0)
        self.assertEqual(sum(1 for s, _ in self.asked if s == "h-guest"), 1)

    def test_gives_up_and_names_the_dead_flows(self):
        r = self.run_it(lambda s, n: 0 if s == "h-guest" else 5, timeout_s=6)
        self.assertFalse(r["ok"])
        self.assertTrue(all(d.startswith("h-guest → ") for d in r["down"]))
        self.assertEqual(r["up"] + len(r["down"]), r["total"])

    def test_only_the_asked_host(self):
        self.run_it(lambda s, n: 5, host="h-guest")
        self.assertTrue(self.asked and all("h-guest" in x for x in self.asked))

    def test_no_flow_to_measure_is_not_a_success(self):
        r = self.run_it(lambda s, n: 5, host="h-khong-co")
        self.assertEqual((r["ok"], r["total"]), (False, 0))


if __name__ == "__main__":
    unittest.main()

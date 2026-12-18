import unittest

from eval.load import MIX, render, summarize_level


def rec(i, status="completed", reason=None, first=200.0, total=900.0, tokens=(100, 10), cost=None):
    return {"i": i, "status": status, "reason": reason, "client_first_text_ms": first, "client_total_ms": total,
            "input_tokens": tokens[0], "output_tokens": tokens[1], "llm_calls": 1, "cost": cost, "request_id": f"r{i}"}


class LoadSummaryTest(unittest.TestCase):
    def test_success_rate_failures_and_throughput(self):
        recs = [rec(i, first=100.0 + i, total=500.0 + i) for i in range(8)] + [rec(8, "failed", "llm_unavailable"), rec(9, "failed", "deadline")]
        s = summarize_level(recs, wall_s=5.0, concurrency=4)
        self.assertEqual((s["requests"], s["success"], s["errors"]), (10, 8, 2))
        self.assertEqual(s["failures"], {"failed:llm_unavailable": 1, "failed:deadline": 1})
        self.assertAlmostEqual(s["throughput_rps"], 2.0)
        self.assertAlmostEqual(s["first_text_ms_p50"], 103.5)                     # только успешные запросы
        self.assertEqual(s["input_tokens"], 1000)

    def test_provider_429_and_retries_come_from_traces(self):
        traces = {"r0": {"llm_calls": [{"error": "LLMRateLimited", "retry": 0}, {"error": None, "retry": 1}]},
                  "r1": {"llm_calls": [{"error": None, "retry": 0}]}}
        s = summarize_level([rec(0), rec(1)], 2.0, 2, traces)
        self.assertEqual((s["provider_429_calls"], s["retried_llm_calls"]), (1, 1))

    def test_cost_is_none_unless_every_request_has_it(self):
        self.assertIsNone(summarize_level([rec(0, cost=0.1), rec(1)], 1.0, 1)["cost"])
        self.assertAlmostEqual(summarize_level([rec(0, cost=0.1), rec(1, cost=0.2)], 1.0, 1)["cost"], 0.3)

    def test_all_failed_does_not_crash_and_render_works(self):
        s = summarize_level([rec(0, "failed", "x")], 1.0, 1)
        self.assertIsNone(s["first_text_ms_p50"])
        self.assertIn("| 1 | 1 | 0 | 1 |", render("cfg", [s]))

    def test_mix_is_fixed_and_uses_known_users(self):
        self.assertEqual(len(MIX), 6)
        self.assertTrue({u for u, _ in MIX} <= {"alice", "anton", "olga", "boris"})


if __name__ == "__main__":
    unittest.main()

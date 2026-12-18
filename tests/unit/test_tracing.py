import unittest

from app.tracing import build_spans, clean_attrs


class TracingTest(unittest.TestCase):
    def test_attrs_are_primitives_without_secrets_or_none(self):
        a = clean_attrs({"ok": 1, "s": "x", "none": None, "api_key": "sk-1", "Authorization": "Bearer x", "obj": {"a": [1]},
                         "long": "я" * 600, "flag": True})
        self.assertEqual(a["ok"], 1)
        self.assertNotIn("none", a)
        self.assertNotIn("api_key", a)
        self.assertNotIn("Authorization", a)
        self.assertEqual(a["obj"], '{"a": [1]}')
        self.assertEqual(len(a["long"]), 501)
        self.assertIs(a["flag"], True)
        kept = clean_attrs({"input_tokens": 5, "llm.output_tokens": 7, "access_token": "x", "user.token": "y"})
        self.assertEqual(kept, {"input_tokens": 5, "llm.output_tokens": 7})            # счётчики остаются, секреты нет

    def test_span_tree_is_ordered_clamped_and_rooted(self):
        stages = [{"name": "tool.get_account", "start": 5.0, "end": 6.0}, {"name": "prepare", "start": 1.0, "end": 2.0},
                  {"name": "llm.call", "start": 2.0, "end": 99.0, "attrs": {"llm.input_tokens": 10}},
                  {"name": "early", "start": -5.0, "end": 0.5}]
        spans = build_spans(t_start=0.0, t_end=10.0, root_attrs={"request_id": "r1"}, stages=stages)
        self.assertEqual(spans[0].name, "chat.request")
        self.assertEqual([s.name for s in spans[1:]], ["early", "prepare", "llm.call", "tool.get_account"])
        self.assertTrue(all(s.parent == 0 for s in spans[1:]))
        self.assertTrue(all(0.0 <= s.start <= s.end <= 10.0 for s in spans))      # дочерние спаны не выходят за запрос
        self.assertEqual(spans[3].attrs["llm.input_tokens"], 10)

    def test_end_never_precedes_start(self):
        spans = build_spans(t_start=5.0, t_end=1.0, root_attrs={}, stages=[{"name": "x", "start": 2.0, "end": 1.0}])
        self.assertGreaterEqual(spans[0].end, spans[0].start)
        self.assertGreaterEqual(spans[1].end, spans[1].start)


if __name__ == "__main__":
    unittest.main()

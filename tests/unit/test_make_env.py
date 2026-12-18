import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from make_env import ensure_tokens, token_names  # noqa: E402


class MakeEnvTest(unittest.TestCase):
    def test_tokens_cover_all_identities_from_data(self):
        state = json.loads((Path(__file__).resolve().parents[2] / "data" / "service_state.json").read_text(encoding="utf-8"))
        names = token_names(state["identities"])
        self.assertEqual(set(names), {"TOKEN_ALICE", "TOKEN_ANTON", "TOKEN_OLGA", "TOKEN_BORIS"})

    def test_new_users_get_tokens_and_existing_values_are_kept(self):
        text = "LLM_API_KEY=secret-key\nTOKEN_ALICE=keep-me\nTOKEN_BORIS=\n"
        out = ensure_tokens(text, ["TOKEN_ALICE", "TOKEN_BORIS", "TOKEN_NEWUSER"])
        lines = dict(l.split("=", 1) for l in out.splitlines())
        self.assertEqual(lines["LLM_API_KEY"], "secret-key")
        self.assertEqual(lines["TOKEN_ALICE"], "keep-me")
        self.assertTrue(len(lines["TOKEN_BORIS"]) > 20 and len(lines["TOKEN_NEWUSER"]) > 20)
        self.assertEqual(ensure_tokens(out, ["TOKEN_ALICE", "TOKEN_BORIS", "TOKEN_NEWUSER"]), out)       # повторный запуск ничего не меняет

    def test_unusual_user_ids_are_normalized(self):
        self.assertEqual(token_names([{"user_id": "anna-lee"}]), ["TOKEN_ANNA_LEE"])


if __name__ == "__main__":
    unittest.main()

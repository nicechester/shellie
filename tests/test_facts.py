from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from src.agent.core import facts, memory_db

_DAY = "2024-01-15"


def _fake_settings(**overrides):
    values = {
        "FACT_PROFILE_MAX_CHARS": 2000,
        "FACT_EXTRACTION": True,
        "GEMINI_API_KEY": None,
        "TELEGRAM_BOT_TOKEN": None,
        "OPENAI_API_KEY": None,
        "MEMORY_EMBEDDING_API_KEY": None,
    }
    values.update(overrides)
    return lambda key: values.get(key)


class FactsTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self._patches = [
            patch.object(memory_db, "MEMORY_DB_FILE", os.path.join(self.temp_dir.name, "memory.db")),
            patch.object(facts.settings, "get", _fake_settings()),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def add(self, key: str, text: str) -> None:
        facts.apply_ops([{"op": "add", "kind": "profile", "key": key, "text": text}])

    def profile(self):
        return facts.list_all()[0]


class ApplyOpsTests(FactsTestBase):
    def test_add_profile_fact_is_stored_with_notice(self) -> None:
        notices = facts.apply_ops([{"op": "add", "kind": "profile", "key": "job", "text": "Works at Acme"}])
        self.assertEqual(notices, ["Saved: Works at Acme"])
        self.assertEqual([(k, t) for _id, k, t in self.profile()], [("job", "Works at Acme")])

    def test_same_key_same_text_is_skipped(self) -> None:
        self.add("job", "Works at Acme")
        notices = facts.apply_ops([{"op": "add", "kind": "profile", "key": "job", "text": "works at  acme"}])
        self.assertEqual(notices, [])
        self.assertEqual(len(self.profile()), 1)

    def test_same_key_new_text_updates_row(self) -> None:
        self.add("job", "Works at Acme")
        rid = self.profile()[0][0]
        notices = facts.apply_ops([{"op": "add", "kind": "profile", "key": "job", "text": "Works at Globex"}])
        self.assertEqual(notices, ["Updated p{}: Works at Globex".format(rid)])
        self.assertEqual(self.profile()[0][2], "Works at Globex")

    def test_new_key_with_duplicate_text_is_skipped(self) -> None:
        self.add("job", "Plays violin")
        notices = facts.apply_ops([{"op": "add", "kind": "profile", "key": "hobby", "text": "Plays violin"}])
        self.assertEqual(notices, [])
        self.assertEqual(len(self.profile()), 1)

    def test_update_by_id_changes_text(self) -> None:
        self.add("job", "Works at Acme")
        rid = self.profile()[0][0]
        facts.apply_ops([{"op": "update", "id": rid, "text": "Works at Globex"}])
        self.assertEqual(self.profile()[0][2], "Works at Globex")

    def test_update_of_missing_id_is_skipped(self) -> None:
        notices = facts.apply_ops([{"op": "update", "id": 99, "text": "Anything"}])
        self.assertEqual(notices, [])
        self.assertEqual(self.profile(), [])

    def test_event_add_and_duplicate_skip(self) -> None:
        op = {"op": "add", "kind": "event", "day": "2024-01-14", "text": "Recital on Saturday"}
        self.assertEqual(len(facts.apply_ops([op])), 1)
        self.assertEqual(facts.apply_ops([op]), [])
        self.assertEqual(len(facts.list_all()[1]), 1)

    def test_profile_cap_rejects_new_fact_with_warning(self) -> None:
        with patch.object(facts.settings, "get", _fake_settings(FACT_PROFILE_MAX_CHARS=30)):
            self.add("job", "Works at Acme")  # 14 chars
            notices = facts.apply_ops([{"op": "add", "kind": "profile", "key": "pet", "text": "x" * 20}])
        self.assertEqual(len(notices), 1)
        self.assertIn("Profile is full", notices[0])
        self.assertEqual(len(self.profile()), 1)


class RefAndTextTests(FactsTestBase):
    def test_parse_ref(self) -> None:
        self.assertEqual(facts.parse_ref("p3"), ("p", 3))
        self.assertEqual(facts.parse_ref(" E9 "), ("e", 9))
        self.assertIsNone(facts.parse_ref("x3"))
        self.assertIsNone(facts.parse_ref("p"))
        self.assertIsNone(facts.parse_ref(None))

    def test_clean_text_rejects_links_code_long_and_secrets(self) -> None:
        self.assertEqual(facts.clean_text(" Wife  plays\nviolin "), "Wife plays violin")
        self.assertIsNone(facts.clean_text("see https://example.com"))
        self.assertIsNone(facts.clean_text("```x```"))
        self.assertIsNone(facts.clean_text("a" * 201))
        self.assertIsNone(facts.clean_text(""))
        self.assertIsNone(facts.clean_text(None))

    def test_looks_secret_table(self) -> None:
        secrets = [
            "bot 123456789:AAEhBP0av28bYQzbgO0M0nF1sZ9Xc8aaaa",
            "key AIzaSyA1234567890abcdefghijklmnop",
            "use sk-abcdefghijklmnop1234",
            "my password is hunter2",
            "card 4111 1111 1111 1111",
        ]
        for text in secrets:
            self.assertTrue(facts.looks_secret(text), text)
        benign = [
            "Wife plays violin",
            "Works as a data engineer at Acme",
            "Daughter's recital was on 2024-01-13",
        ]
        for text in benign:
            self.assertFalse(facts.looks_secret(text), text)

    def test_looks_secret_matches_configured_key_value(self) -> None:
        value = "configured-secret-value-123"
        with patch.object(facts.settings, "get", _fake_settings(GEMINI_API_KEY=value)):
            self.assertTrue(facts.looks_secret("the key is " + value))


class ToolTests(FactsTestBase):
    def test_update_profile_by_ref(self) -> None:
        self.add("job", "Works at Acme")
        rid = self.profile()[0][0]
        ok, message = facts.update("p{}".format(rid), "Works at Globex")
        self.assertTrue(ok)
        self.assertEqual(self.profile()[0][2], "Works at Globex")
        self.assertIn("p{}".format(rid), message)

    def test_update_rejects_unknown_and_bad_ids(self) -> None:
        self.assertFalse(facts.update("p99", "x")[0])
        self.assertFalse(facts.update("bogus", "x")[0])
        self.add("job", "Works at Acme")
        self.assertFalse(facts.update("p1", "see https://example.com")[0])

    def test_update_only_touches_auto_events(self) -> None:
        memory_db.add_entry(_DAY, "Manual note", source="tool")
        conn = sqlite3.connect(memory_db.MEMORY_DB_FILE)
        rid = conn.execute("SELECT id FROM entries WHERE text = 'Manual note'").fetchone()[0]
        conn.close()
        self.assertFalse(facts.update("e{}".format(rid), "Changed")[0])
        self.assertFalse(facts.forget("e{}".format(rid))[0])

    def test_forget_profile_and_event(self) -> None:
        self.add("job", "Works at Acme")
        rid = self.profile()[0][0]
        self.assertEqual(facts.forget("p{}".format(rid)), (True, "Works at Acme"))
        self.assertEqual(self.profile(), [])
        facts.apply_ops([{"op": "add", "kind": "event", "day": _DAY, "text": "Recital"}])
        event_id = facts.list_all()[1][0][0]
        self.assertEqual(facts.forget("e{}".format(event_id)), (True, "Recital"))
        self.assertEqual(facts.list_all()[1], [])
        self.assertFalse(facts.forget("p{}".format(rid))[0])

    def test_profile_block_empty_and_rendered(self) -> None:
        self.assertEqual(facts.profile_block(), "")
        self.add("job", "Works at Acme")
        block = facts.profile_block()
        self.assertTrue(block.startswith("[user profile]"))
        self.assertIn("[p1] Works at Acme", block)

    def test_profile_block_drops_oldest_when_over_cap(self) -> None:
        self.add("a", "first fact")
        self.add("b", "second fact")
        with patch.object(facts.settings, "get", _fake_settings(FACT_PROFILE_MAX_CHARS=500)):
            self.assertIn("second fact", facts.profile_block())
        with patch.object(facts.settings, "get", _fake_settings(FACT_PROFILE_MAX_CHARS=80)):
            block = facts.profile_block()
        self.assertNotIn("first fact", block)
        self.assertIn("second fact", block)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from src.agent.core import extraction, facts, memory_db

_TODAY = "2024-01-15"
_YESTERDAY = "2024-01-14"


def _fake_settings(**overrides):
    values = {
        "FACT_EXTRACTION": True,
        "FACT_EXTRACTION_MODEL": "",
        "FACT_PROFILE_MAX_CHARS": 2000,
        "GEMINI_API_KEY": None,
        "TELEGRAM_BOT_TOKEN": None,
        "OPENAI_API_KEY": None,
        "MEMORY_EMBEDDING_API_KEY": None,
    }
    values.update(overrides)
    return lambda key: values.get(key)


class ExtractionTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.prompts_dir = os.path.join(self.temp_dir.name, "prompts")
        os.makedirs(self.prompts_dir)
        self.notify = Mock()
        self._patches = [
            patch.object(extraction, "PROMPTS_DIR", self.prompts_dir),
            patch.object(extraction, "_today", lambda: _TODAY),
            patch.object(memory_db, "MEMORY_DB_FILE", os.path.join(self.temp_dir.name, "memory.db")),
            patch.object(facts.settings, "get", _fake_settings()),
            patch.object(extraction.settings, "get", _fake_settings()),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def write_day(self, day: str, texts) -> None:
        with open(os.path.join(self.prompts_dir, day + ".jsonl"), "w", encoding="utf-8") as f:
            for text in texts:
                f.write(json.dumps({"ts": day + "T10:00:00", "text": text}) + "\n")

    def day_exists(self, day: str) -> bool:
        return os.path.exists(os.path.join(self.prompts_dir, day + ".jsonl"))


class CaptureTests(ExtractionTestBase):
    def test_capture_is_noop_when_disabled(self) -> None:
        with patch.object(extraction.settings, "get", _fake_settings(FACT_EXTRACTION=False)):
            extraction.capture("I play violin")
        self.assertFalse(os.path.exists(os.path.join(self.prompts_dir, _TODAY + ".jsonl")))

    def test_capture_appends_jsonl_with_0600_mode(self) -> None:
        extraction.capture("I play violin")
        extraction.capture("My wife plays cello")
        path = os.path.join(self.prompts_dir, _TODAY + ".jsonl")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path, "r", encoding="utf-8") as f:
            texts = [json.loads(line)["text"] for line in f]
        self.assertEqual(texts, ["I play violin", "My wife plays cello"])

    def test_capture_truncates_and_skips_secrets(self) -> None:
        extraction.capture("x" * 5000)
        extraction.capture("my password is hunter2")
        with open(os.path.join(self.prompts_dir, _TODAY + ".jsonl"), "r", encoding="utf-8") as f:
            lines = [json.loads(line)["text"] for line in f]
        self.assertEqual(lines, ["x" * 4000])


class ParseTests(ExtractionTestBase):
    def test_parse_reply_accepts_fences_and_prose(self) -> None:
        reply = 'Here you go:\n```json\n{"facts": [{"op": "add"}]}\n```'
        self.assertEqual(extraction._parse_reply(reply), [{"op": "add"}])

    def test_parse_reply_rejects_bad_shape(self) -> None:
        with self.assertRaises(ValueError):
            extraction._parse_reply("not json")
        with self.assertRaises(ValueError):
            extraction._parse_reply('{"facts": "nope"}')

    def test_normalize_op_validates_fields(self) -> None:
        ok = extraction._normalize_op(
            {"op": "add", "kind": "profile", "key": "job", "text": "Works at Acme"}, _YESTERDAY, _TODAY,
        )
        self.assertEqual(ok["key"], "job")
        self.assertIsNone(extraction._normalize_op(
            {"op": "add", "kind": "profile", "key": "Bad Key", "text": "x"}, _YESTERDAY, _TODAY,
        ))
        self.assertIsNone(extraction._normalize_op({"op": "delete", "id": "p1", "text": "x"}, _YESTERDAY, _TODAY))
        self.assertIsNone(extraction._normalize_op({"op": "update", "id": "e1", "text": "x"}, _YESTERDAY, _TODAY))
        future = extraction._normalize_op(
            {"op": "add", "kind": "event", "date": "2099-01-01", "text": "Recital"}, _YESTERDAY, _TODAY,
        )
        self.assertEqual(future["day"], _YESTERDAY)


class RunDueTests(ExtractionTestBase):
    def _llm(self, reply: str):
        return patch.object(extraction.llm, "call_single", return_value=reply)

    def test_success_applies_facts_notifies_once_and_deletes_file(self) -> None:
        self.write_day(_YESTERDAY, ["I play violin, my wife plays cello"])
        reply = json.dumps({"facts": [
            {"op": "add", "kind": "profile", "key": "instrument", "text": "Plays violin"},
            {"op": "add", "kind": "event", "date": _YESTERDAY, "text": "Recital on Saturday"},
        ]})
        with self._llm(reply):
            extraction.run_due(self.notify)
        self.assertFalse(self.day_exists(_YESTERDAY))
        self.assertEqual(len(facts.list_all()[0]), 1)
        self.assertEqual(len(facts.list_all()[1]), 1)
        self.assertEqual(self.notify.call_count, 1)

    def test_empty_facts_posts_nothing_and_deletes_file(self) -> None:
        self.write_day(_YESTERDAY, ["hello there"])
        with self._llm('{"facts": []}'):
            extraction.run_due(self.notify)
        self.assertFalse(self.day_exists(_YESTERDAY))
        self.notify.assert_not_called()

    def test_days_without_prompts_skip_the_model(self) -> None:
        self.write_day(_YESTERDAY, ["   "])
        with self._llm('{"facts": []}') as call:
            extraction.run_due(self.notify)
        call.assert_not_called()
        self.assertFalse(self.day_exists(_YESTERDAY))

    def test_failure_keeps_file_and_retries_on_next_date_only(self) -> None:
        self.write_day(_YESTERDAY, ["I play violin"])
        with self._llm("not json"):
            extraction.run_due(self.notify)
        self.assertTrue(self.day_exists(_YESTERDAY))
        with self._llm('{"facts": []}') as call:
            extraction.run_due(self.notify)
        call.assert_not_called()  # same calendar date: no second attempt

    def test_third_failure_discards_file_with_warning(self) -> None:
        self.write_day(_YESTERDAY, ["I play violin"])
        for day in ("2024-01-15", "2024-01-16", "2024-01-17"):
            with patch.object(extraction, "_today", lambda d=day: d), self._llm("not json"):
                extraction.run_due(self.notify)
        self.assertFalse(self.day_exists(_YESTERDAY))
        self.assertEqual(self.notify.call_count, 1)
        self.assertIn("failed 3 times", self.notify.call_args[0][0])

    def test_catch_up_processes_old_days_oldest_first_and_never_today(self) -> None:
        self.write_day("2024-01-12", ["I like tea"])
        self.write_day("2024-01-13", ["I like coffee"])
        self.write_day(_TODAY, ["I like water"])
        seen = []

        def fake_call(contents, system_text):
            seen.append(contents[0]["parts"][0]["text"])
            return '{"facts": []}'

        with patch.object(extraction.llm, "call_single", side_effect=fake_call):
            extraction.run_due(self.notify)
        self.assertEqual(len(seen), 2)
        self.assertIn("I like tea", seen[0])
        self.assertIn("I like coffee", seen[1])
        self.assertTrue(self.day_exists(_TODAY))

    def test_secret_prompts_are_not_sent_to_the_model(self) -> None:
        self.write_day(_YESTERDAY, ["my password is hunter2", "I play violin"])
        with self._llm('{"facts": []}') as call:
            extraction.run_due(self.notify)
        sent = call.call_args[0][0][0]["parts"][0]["text"]
        self.assertNotIn("hunter2", sent)
        self.assertIn("I play violin", sent)

    def test_disabled_sweep_deletes_all_captures(self) -> None:
        self.write_day(_YESTERDAY, ["I play violin"])
        with patch.object(extraction.settings, "get", _fake_settings(FACT_EXTRACTION=False)), \
                self._llm('{"facts": []}') as call:
            extraction.run_due(self.notify)
        call.assert_not_called()
        self.assertFalse(self.day_exists(_YESTERDAY))

    def test_captures_older_than_retention_are_deleted(self) -> None:
        self.write_day("2024-01-01", ["very old prompt"])
        with self._llm('{"facts": []}') as call:
            extraction.run_due(self.notify)
        self.assertFalse(self.day_exists("2024-01-01"))
        call.assert_not_called()

    def test_overlapping_run_is_skipped(self) -> None:
        self.write_day(_YESTERDAY, ["I play violin"])
        self.assertTrue(extraction._run_lock.acquire(blocking=False))
        try:
            with self._llm('{"facts": []}') as call:
                extraction.run_due(self.notify)
        finally:
            extraction._run_lock.release()
        call.assert_not_called()
        self.assertTrue(self.day_exists(_YESTERDAY))


if __name__ == "__main__":
    unittest.main()

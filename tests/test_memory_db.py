from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from src.agent.core import memory, memory_db

_TODAY = "2024-01-15"
_YESTERDAY = "2024-01-14"
_MODEL = "gemini-embedding-001"


def _fake_settings(**overrides):
    values = {
        "MEMORY_EMBEDDINGS": False,
        "MEMORY_EMBEDDING_MODEL": _MODEL,
        "MEMORY_EMBEDDING_PROVIDER": "gemini",
        "MEMORY_EMBEDDING_URL": "http://127.0.0.1:8765",
    }
    values.update(overrides)
    return lambda key: values[key]


class MemoryDbTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.memory_dir = os.path.join(self.temp_dir.name, "memory")
        os.makedirs(self.memory_dir)
        self._patches = [
            patch.object(memory_db, "MEMORY_DB_FILE", os.path.join(self.temp_dir.name, "memory.db")),
            patch.object(memory_db.settings, "get", _fake_settings()),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def write_day(self, day: str, lines) -> None:
        with open(os.path.join(self.memory_dir, "{}.md".format(day)), "w", encoding="utf-8") as f:
            for line in lines:
                f.write("- {}\n".format(line))

    def count_rows(self) -> int:
        conn = sqlite3.connect(memory_db.MEMORY_DB_FILE)
        try:
            return conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        finally:
            conn.close()


class TestSchemaAndAdd(MemoryDbTestBase):
    def test_schema_idempotent_and_dedup(self) -> None:
        self.assertTrue(memory_db.add_entry(_YESTERDAY, "User likes tea"))
        self.assertTrue(memory_db.add_entry(_YESTERDAY, "User likes tea"))
        self.assertFalse(memory_db.add_entry(_YESTERDAY, "   "))
        self.assertEqual(self.count_rows(), 1)

    @unittest.skipUnless(memory_db.fts5_available(), "sqlite build without FTS5")
    def test_fts_query_sanitization(self) -> None:
        memory_db.add_entry(_YESTERDAY, "Deploy script lives in ~/bin")
        # Punctuation and FTS operators must not raise a syntax error.
        self.assertEqual(memory_db.search('deploy" OR NEAR( (', 5)[0]["text"], "Deploy script lives in ~/bin")
        self.assertEqual(memory_db.search("!!! ???", 5), [])


@unittest.skipUnless(memory_db.fts5_available(), "sqlite build without FTS5")
class TestRanking(MemoryDbTestBase):
    def test_bm25_orders_by_relevance(self) -> None:
        memory_db.add_entry(_YESTERDAY, "Coffee in the morning")
        memory_db.add_entry(_YESTERDAY, "Coffee coffee coffee beans from Ethiopia")
        hits = memory_db.search("coffee", 5)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["text"], "Coffee coffee coffee beans from Ethiopia")

    def test_limit_respected(self) -> None:
        for i in range(4):
            memory_db.add_entry(_YESTERDAY, "note number {}".format(i))
        self.assertEqual(len(memory_db.search("note", 2)), 2)


class TestMigration(MemoryDbTestBase):
    def test_import_legacy_imports_and_archives(self) -> None:
        self.write_day(_YESTERDAY, ["first fact", "second fact"])
        self.write_day(_TODAY, ["today fact"])
        with open(os.path.join(self.memory_dir, "MEMORY.md"), "w", encoding="utf-8") as f:
            f.write("core rules\n")
        self.assertEqual(memory_db.import_legacy(self.memory_dir, _TODAY), 2)
        self.assertEqual(self.count_rows(), 2)
        self.assertFalse(os.path.exists(os.path.join(self.memory_dir, "{}.md".format(_YESTERDAY))))
        self.assertTrue(os.path.exists(os.path.join(self.memory_dir, "archive", "{}.md".format(_YESTERDAY))))
        self.assertTrue(os.path.exists(os.path.join(self.memory_dir, "{}.md".format(_TODAY))))
        self.assertTrue(os.path.exists(os.path.join(self.memory_dir, "MEMORY.md")))

    def test_reingest_after_crash_is_idempotent(self) -> None:
        self.write_day(_YESTERDAY, ["same fact"])
        memory_db.ingest_day_file(self.memory_dir, _YESTERDAY)
        # Simulate a crash after commit: the file is back in memory/.
        self.write_day(_YESTERDAY, ["same fact"])
        memory_db.ingest_day_file(self.memory_dir, _YESTERDAY)
        self.assertEqual(self.count_rows(), 1)

    def test_archive_never_overwritten(self) -> None:
        os.makedirs(os.path.join(self.memory_dir, "archive"))
        with open(os.path.join(self.memory_dir, "archive", "{}.md".format(_YESTERDAY)), "w") as f:
            f.write("- old\n")
        self.write_day(_YESTERDAY, ["new"])
        memory_db.ingest_day_file(self.memory_dir, _YESTERDAY)
        self.assertTrue(os.path.exists(os.path.join(self.memory_dir, "archive", "{}-2.md".format(_YESTERDAY))))
        with open(os.path.join(self.memory_dir, "archive", "{}.md".format(_YESTERDAY))) as f:
            self.assertEqual(f.read(), "- old\n")


class TestRolloverAndRecall(MemoryDbTestBase):
    def test_rollover_ingests_previous_day(self) -> None:
        self.write_day(_YESTERDAY, ["rolled over fact"])
        with patch.object(memory, "MEMORY_DIR", self.memory_dir), patch.object(memory, "_today", lambda: _TODAY):
            with patch.object(memory, "_last_rollover_day", _YESTERDAY):
                with patch.object(memory_db, "backfill_all", lambda *a, **k: 0):
                    memory.recall("rolled", 5)
        self.assertEqual(self.count_rows(), 1)

    def test_recall_includes_today_file(self) -> None:
        self.write_day(_TODAY, ["User prefers metric units"])
        hits = memory_db.recall("metric", 5, self.memory_dir, _TODAY)
        self.assertEqual(hits[0]["text"], "User prefers metric units")

    def test_grep_fallback_when_fts5_unavailable(self) -> None:
        os.makedirs(os.path.join(self.memory_dir, "archive"))
        with open(os.path.join(self.memory_dir, "archive", "{}.md".format(_YESTERDAY)), "w") as f:
            f.write("- archived pizza preference\n")
        self.write_day(_TODAY, ["pizza on friday"])
        with patch.object(memory_db, "fts5_available", lambda: False):
            hits = memory_db.recall("pizza", 5, self.memory_dir, _TODAY)
        self.assertEqual({h["day"] for h in hits}, {_YESTERDAY, _TODAY})

    def test_recall_falls_back_on_operational_error(self) -> None:
        self.write_day(_YESTERDAY, ["broken index fact"])
        with patch.object(memory_db, "search", side_effect=sqlite3.OperationalError("boom")):
            hits = memory_db.recall("broken", 5, self.memory_dir, _TODAY)
        self.assertEqual(hits[0]["text"], "broken index fact")


class TestExport(MemoryDbTestBase):
    def test_export_roundtrip(self) -> None:
        memory_db.add_entry(_YESTERDAY, "alpha")
        memory_db.add_entry(_YESTERDAY, "beta")
        memory_db.add_entry(_TODAY, "gamma")
        dest = os.path.join(self.temp_dir.name, "export")
        self.assertEqual(memory_db.export_markdown(dest), 3)
        with open(os.path.join(dest, "{}.md".format(_YESTERDAY)), encoding="utf-8") as f:
            self.assertEqual(f.read(), "- alpha\n- beta\n")


class TestEmbeddings(MemoryDbTestBase):
    def test_failed_embedding_keeps_entry_and_backfill_fills_gap(self) -> None:
        memory_db.add_entry(_YESTERDAY, "vector me")
        with patch.object(memory_db.settings, "get", _fake_settings(MEMORY_EMBEDDINGS=True)):
            with patch.object(memory_db, "embed_text", lambda *a: None):
                self.assertEqual(memory_db.backfill_all(), 0)
            self.assertEqual(self.count_rows(), 1)
            with patch.object(memory_db, "embed_text", lambda *a: [1.0, 0.0]):
                self.assertEqual(memory_db.backfill_all(), 1)

    def test_model_change_triggers_reembed(self) -> None:
        memory_db.add_entry(_YESTERDAY, "model bound")
        with patch.object(memory_db.settings, "get", _fake_settings(MEMORY_EMBEDDINGS=True)):
            with patch.object(memory_db, "embed_text", lambda *a: [1.0, 0.0]):
                memory_db.backfill_all()
            with patch.object(memory_db, "embed_text", return_value=[0.0, 1.0]) as embed:
                with patch.object(
                    memory_db.settings, "get", _fake_settings(MEMORY_EMBEDDINGS=True, MEMORY_EMBEDDING_MODEL="other")
                ):
                    self.assertEqual(memory_db.backfill_all(), 1)
                embed.assert_called_once()

    def test_disabled_makes_no_embedding_call(self) -> None:
        memory_db.add_entry(_YESTERDAY, "no network")
        with patch.object(memory_db, "embed_text") as embed:
            memory_db.search("network", 5)
            self.assertEqual(memory_db.backfill_all(), 0)
        embed.assert_not_called()

    def test_pack_unpack_cosine_and_rrf(self) -> None:
        vec = memory_db.unpack_vec(memory_db.pack_vec([1.0, 2.0, 3.0]))
        self.assertAlmostEqual(memory_db.cosine(vec, [1.0, 2.0, 3.0]), 1.0, places=5)
        self.assertEqual(memory_db.cosine([0.0, 0.0], [1.0, 1.0]), 0.0)
        fused = memory_db.rrf([[1, 2, 3], [3, 1]])
        self.assertEqual(fused[0][0], 1)


class TestCoreWarning(unittest.TestCase):
    def test_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "MEMORY.md")
            with patch.object(memory, "MEMORY_FILE", path):
                self.assertIsNone(memory.core_size_warning())
                with open(path, "w") as f:
                    f.write("x" * (memory.CORE_WARN_BYTES + 1))
                self.assertIn("threshold", memory.core_size_warning())


class OpenAiEmbeddingTests(MemoryDbTestBase):
    def test_tag_names_provider_and_model(self) -> None:
        with patch.object(memory_db.settings, "get", _fake_settings(
            MEMORY_EMBEDDING_PROVIDER="openai", MEMORY_EMBEDDING_MODEL="all-MiniLM-L6-v2"
        )):
            self.assertEqual(memory_db.embedding_tag(), "openai:all-MiniLM-L6-v2")

    def test_embed_sends_bearer_and_parses_response(self) -> None:
        reply = {"data": [{"embedding": [0.5, 0.25]}]}
        with patch.object(memory_db.settings, "get", _fake_settings(
            MEMORY_EMBEDDING_PROVIDER="openai", MEMORY_EMBEDDING_URL="http://127.0.0.1:8766/v1",
            MEMORY_EMBEDDING_API_KEY="k-test", MEMORY_EMBEDDING_MODEL="all-MiniLM-L6-v2",
        )), patch("src.agent.utils.http.http_post_h", return_value=(reply, 200, {})) as post:
            self.assertEqual(memory_db.embed_text("hello", "RETRIEVAL_DOCUMENT"), [0.5, 0.25])
        url, body = post.call_args[0]
        self.assertEqual(url, "http://127.0.0.1:8766/v1/embeddings")
        self.assertEqual(body, {"input": "hello", "model": "all-MiniLM-L6-v2"})
        self.assertEqual(post.call_args[1]["headers"]["Authorization"], "Bearer k-test")

    def test_embed_failure_returns_none_without_key_in_log(self) -> None:
        with patch.object(memory_db.settings, "get", _fake_settings(
            MEMORY_EMBEDDING_PROVIDER="openai", MEMORY_EMBEDDING_URL="http://127.0.0.1:8766/v1",
            MEMORY_EMBEDDING_API_KEY="k-test", MEMORY_EMBEDDING_MODEL="m",
        )), patch("src.agent.utils.http.http_post_h", return_value=({}, 503, {})), \
                self.assertLogs("shellie.memory", level="WARNING") as logs:
            self.assertIsNone(memory_db.embed_text("hello", "RETRIEVAL_DOCUMENT"))
        self.assertNotIn("k-test", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()

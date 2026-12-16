from __future__ import annotations

import datetime
import logging
import os
import threading
from typing import Any, Dict, List, Optional

from src.agent.config import MEMORY_DIR, MEMORY_FILE
from src.agent.core import memory_db

_LOGGER = logging.getLogger("shellie.memory")

_NO_MEMORY_MESSAGE = "No memory entries found."

# Core MEMORY.md is injected in full on every call; warn when it grows past this.
CORE_WARN_BYTES = 4000


def _today() -> str:
    """Return today's local date as YYYY-MM-DD. Wrapped so tests can patch it."""
    return datetime.date.today().isoformat()


# Day the housekeeping last ran. Initialised to today so importing this module
# (and tests that never change the date) never trigger a rollover.
_last_rollover_day = _today()


def maintain() -> None:
    """Startup and day-rollover housekeeping: import finished dated files into
    the database, start embedding backfill when new rows need it, and log warnings.
    Never raises, so a memory problem cannot stop the agent."""
    global _last_rollover_day
    today = _today()
    _last_rollover_day = today
    try:
        if not memory_db.fts5_available():
            _LOGGER.warning("SQLite FTS5 unavailable; memory recall uses grep over Markdown files")
        imported = memory_db.import_legacy(MEMORY_DIR, today)
        if imported:
            _LOGGER.info("Imported %d dated memory entries into the database", imported)
        # Background so a slow embedding API never delays startup or chat.
        threading.Thread(target=memory_db.backfill_all, daemon=True).start()
        warning = core_size_warning()
        if warning:
            _LOGGER.warning(warning)
    except Exception:
        _LOGGER.exception("Memory maintenance failed")


def _maybe_rollover() -> None:
    if _today() != _last_rollover_day:
        maintain()


def core_size_warning() -> Optional[str]:
    """Warning text when core MEMORY.md is over CORE_WARN_BYTES, else None."""
    try:
        size = os.path.getsize(MEMORY_FILE)
    except OSError:
        return None
    if size <= CORE_WARN_BYTES:
        return None
    return "Core memory is {} bytes (threshold {}); trim MEMORY.md.".format(size, CORE_WARN_BYTES)


def recall(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Ranked dated-memory search for the recall_memory tool."""
    _maybe_rollover()
    return memory_db.recall(query, limit, MEMORY_DIR, _today())


def export(dest_dir: str) -> int:
    """Write the database back to Markdown, one file per day. Returns entries written."""
    return memory_db.export_markdown(dest_dir)


def _dated_memory_path(day: str) -> str:
    return os.path.join(MEMORY_DIR, "{}.md".format(day))


def _read_stripped(path: str) -> str:
    if not os.path.exists(path):
        return ""
    with open(path, "r", encoding="utf-8") as f:
        return f.read().strip()


def read_memory() -> str:
    _maybe_rollover()
    core = _read_stripped(MEMORY_FILE)
    today = _today()
    dated_content = _read_stripped(_dated_memory_path(today))

    sections = []
    if core:
        sections.append(core)
    if dated_content:
        sections.append("## {}\n{}".format(today, dated_content))

    if not sections:
        return _NO_MEMORY_MESSAGE

    return "\n\n".join(sections)


def append_memory(content: str) -> str:
    _maybe_rollover()
    normalized = " ".join(content.strip().split())

    if not normalized:
        return "Nothing to save."

    line = f"- {normalized}\n"

    path = _dated_memory_path(_today())

    if os.path.exists(path) and os.path.getsize(path) > 0:
        with open(path, "rb") as f:
            f.seek(-1, 2)
            last_byte = f.read(1)

        if last_byte != b"\n":
            line = "\n" + line

    with open(path, "a", encoding="utf-8") as f:
        f.write(line)

    return "Memory saved."

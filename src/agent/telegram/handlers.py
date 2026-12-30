from __future__ import annotations

import difflib
import html
import json
import logging
import os
import queue
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.agent.config import settings, MEMORY_DIR, SHELLIE_WORKSPACE
from src.agent.core import chat_admin, extraction, facts, mcp, mcp_oauth, scheduler, tasks, updater
from src.agent.core.gemini import get_retry_status, parse_response, run_tool
from src.agent.core.llm import call_llm
from src.agent.core.memory import core_size_warning, export as export_memory, read_memory
from src.agent.core.shell import execute_shell, execute_shell_in
from src.agent.telegram import files as tg_files
from src.agent.telegram.client import (
    answer_callback_query,
    delete_message,
    edit_message_text,
    send_chat_action,
    send_message,
)
from src.agent.version import __version__

_LOGGER = logging.getLogger("shellie.telegram.handlers")

# Gemini contents history (user/model turns only). Settings and bypass
# commands are never added here (P6). Worker thread only after queue introduced.
_history: List[Dict[str, Any]] = []
# Rolling summary of turns compacted out of _history (issue #42). Injected
# ahead of the verbatim history on each call; cleared with _history.
_summary: str = ""
_last_activity: float = 0.0

# Task persistence (issue #4): guards every tasks.* file-mutating call and
# the epoch counter used to detect/abandon an in-flight continuation chain
# after /reset, /kill or /discard.
_task_lock = threading.Lock()
_task_epoch: int = 0
_active_continuation: int = 0  # worker writes; /queue reads (best-effort, no lock)

# Pending uploads to fold into the next LLM message (issue #6): each entry is
# {"path", "att", "size", "mode", "mime", "reason"} where mode/mime/reason
# come from tg_files.classify_upload. Only touched by the main (polling)
# thread — process_update and its helpers run there, never from the queue
# worker thread.
_pending_uploads: List[Dict[str, Any]] = []
_MAX_PENDING_UPLOADS = 5

# media_group_id of the most recently saved upload, used to ask the
# "what should I do with it?" question at most once per album. Same
# main-thread-only model as _pending_uploads.
_last_media_group_id: Optional[str] = None

# /browse listing index: ids referenced from inline-keyboard callback_data
# (d:<id> / f:<id>) -> (abs_path, is_dir). Only touched by the main (polling)
# thread — process_update and its helpers (including callback_query updates,
# which are also processed on the main polling thread) run there, never from
# the queue worker thread. _ls_next_id only ever increments for the life of
# the process (never reset, not even on /reset) so an old listing's tap
# always either resolves to its original path or reports "expired", never a
# different file.
_ls_index: Dict[int, Tuple[str, bool]] = {}
_ls_next_id: int = 1
_LS_INDEX_MAX = 1000
_BROWSE_MAX_ENTRIES = 98
_BROWSE_LABEL_MAX = 40
_CALLBACK_RE = re.compile(r"^([df]):(\d{1,9})$")
_MCP_PROPOSAL_RE = re.compile(r"^mcp:([yn]):([0-9a-f]{8})$")
_UPDATE_RE = re.compile(r"^upd:([yn]):(\d{1,6}\.\d{1,6}\.\d{1,6})$")
_PROPOSAL_ID_RE = re.compile(r"proposal ([0-9a-f]{8}) ")


# Shell mode (issue #18): a single in-place "terminal" message where every
# subsequent chat message runs as a shell command. Same single-instance,
# unlocked global model as _ls_index above — only ever touched by the main
# (polling) thread (process_update and its helpers, including callback_query
# updates), never by the queue worker thread. Tied to exactly one chat_id;
# messages from other chats flow through the normal (non-shell) path.
class _ShellSession:
    __slots__ = ("chat_id", "message_id", "entries", "cwd")

    def __init__(self, chat_id: int) -> None:
        self.chat_id = chat_id
        self.message_id: Optional[int] = None
        self.entries: List[Tuple[str, str, str]] = []  # (prompt_cwd, cmd, output) - raw/unescaped
        self.cwd = SHELLIE_WORKSPACE


_shell_session: Optional[_ShellSession] = None

_SHELL_EXIT_DATA = "s:exit"
_SHELL_MARKUP: Dict[str, Any] = {
    "inline_keyboard": [[{"text": "❌ Exit shell mode", "callback_data": _SHELL_EXIT_DATA}]]
}
_TERM_MAX = 3800
_TERM_CMD_MAX = 300
_SHELL_DELETE_INPUT = True

_SETTINGS_TOKENS = ("/settings", "/get", "/env", "/set", "/unset")
_BYPASS_TOKENS = (
    "/mem", "/memory", "/forget", "/restart", "/reset", "/sh", "/help", "/queue", "/kill", "/systemlog",
    "/continue", "/discard", "/file", "/browse", "/shell", "/schedule", "/update",
)


def _version_header() -> str:
    """Bold version line prepended to read-only command replies."""
    return "<b>Shellie v{}</b>\n".format(_esc(__version__))


_HELP_TEXT = (
    "<b>Bypass commands</b> (no LLM)\n"
    "<code>!&lt;cmd&gt;</code> / <code>/sh &lt;cmd&gt;</code> — run shell command\n"
    "<code>!!</code> / <code>/shell</code> — toggle shell mode (every message runs as a shell command; "
    "<code>!!</code> / <code>exit</code> / ❌ to leave)\n"
    "<code>/mem</code> — show long-term memory (<code>/mem export</code> writes dated memories to memory/export/)\n"
    "<code>/memory</code> — list saved profile facts and events with their ids\n"
    "<code>/forget &lt;id&gt;</code> — delete a saved fact or event (ids such as <code>p3</code> or <code>e9</code>)\n"
    "<code>/reset</code> — clear conversation history\n"
    "<code>/restart</code> — restart the process\n"
    "<code>/update</code> — update to the latest release tag (asks first, then restarts)\n"
    "<code>/queue</code> — show task queue status\n"
    "<code>/kill</code> — drain queue and discard pending tasks\n"
    "<code>/continue</code> — resume the unfinished task\n"
    "<code>/discard</code> — drop the unfinished task\n"
    "<code>/systemlog [N]</code> — show last N log lines (default 50)\n"
    "<code>/file &lt;path&gt;</code> — send a file from the host\n"
    "<code>/browse [path]</code> — browse files; tap a file to download it, a folder to open it\n"
    "<code>/schedule [list|add|rm|on|off|run] ...</code> — manage recurring/one-shot scheduled prompts\n"
    "<code>/help</code> — show this message\n"
    "\n"
    "<b>Settings commands</b>\n"
    "<code>/settings</code> / <code>/env</code> — list settings\n"
    "<code>/get KEY</code> / <code>/env KEY</code> — read one setting\n"
    "<code>/set KEY VALUE</code> — apply an override\n"
    "<code>/unset KEY</code> — remove an override\n"
    "\n"
    "<b>Files</b>\n"
    "Files sent to the bot (documents, photos, videos, audio, voice notes) are saved to the workspace.\n"
    "\n"
    "<b>MCP servers</b>\n"
    "<code>/mcp</code> — login state of OAuth servers\n"
    "<code>/mcp auth &lt;server&gt;</code> / <code>/mcp finish &lt;server&gt; &lt;URL&gt;</code> — OAuth login\n"
    "<code>/mcp logout &lt;server&gt;</code> — forget a login\n"
    "\n"
    "<b>Add an MCP server</b> — just ask in chat, e.g. "
    "<i>add MCP server bank at https://… with OAuth …</i>. "
    "Shellie shows the details with ✅ Confirm / ✖ Cancel; nothing changes until you confirm.\n"
    "1. For an OAuth server, confirm, then open the approval link on your own device and grant access.\n"
    "2. The browser then fails to load the redirect page. Copy the full address from the address bar and send "
    "<code>/mcp finish &lt;server&gt; &lt;URL&gt;</code>.\n"
    "3. Check the result with <code>/mcp</code>.\n"
    "\n"
    "Servers that need a static header or a client secret are set in the local web settings, "
    "not from chat. Use an SSH tunnel: <code>ssh -L 8321:127.0.0.1:8321 &lt;pi-user&gt;@&lt;pi-host&gt;</code>, "
    "then open http://127.0.0.1:8321 and edit <code>MCP_SERVERS</code>.\n"
    "\n"
    "<b>Skills</b>\n"
    "Ask in chat to add, change or remove a skill (e.g. <i>create a skill that …</i>). "
    "Changes are announced with 🧩.\n"
    "\n"
    "<b>Anything else</b> — sent to the LLM"
)

_FENCE_RE = re.compile(r"```(?:[^\n`]*\n)?(.*?)```", re.DOTALL)
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_CODE_RE = re.compile(r"`([^`]+?)`")


def _reset_history() -> None:
    global _history, _summary
    _history = []
    _summary = ""


def _drain_queue() -> int:
    drained = 0
    while True:
        try:
            item: _QueueItem = _task_queue.get_nowait()
            _task_queue.task_done()
            drained += 1
            if item.kind == "scheduled" and item.schedule_id is not None:
                scheduler.mark_finished(item.schedule_id)
        except queue.Empty:
            break
    return drained


def process_update(update: Dict[str, Any]) -> None:
    cq = update.get("callback_query")
    if isinstance(cq, dict):
        _handle_callback(cq)
        return

    message = update.get("message")
    if not isinstance(message, dict):
        return
    chat = message.get("chat")
    if not isinstance(chat, dict) or "id" not in chat:
        return
    from_user = message.get("from")
    if not isinstance(from_user, dict) or "id" not in from_user:
        return

    chat_id = chat["id"]
    user_id = from_user["id"]
    message_id = message.get("message_id")

    # Auth check comes before anything else (fail-closed, silent) so that
    # files from other users are never downloaded.
    allowed = settings.get("ALLOWED_USER_ID")
    if allowed is None or user_id != allowed:
        _LOGGER.warning("Unauthorized access: user_id=%s", user_id)
        return

    att = tg_files.extract_attachment(message)
    if att is not None:
        _handle_incoming_file(chat_id, user_id, message, att)
        return

    text = message.get("text")
    if not isinstance(text, str) or not text:
        return

    if _shell_session is not None and _shell_session.chat_id == chat_id:
        _handle_shell_text(chat_id, message_id, text)
        return
    stripped = text.strip()
    if stripped == "!!" or (_first_token_command(text) == "/shell" and len(stripped.split()) == 1):
        _enter_shell_mode(chat_id)
        return

    if _handle_settings_command(chat_id, message_id, text):
        return
    if _handle_mcp_command(chat_id, message_id, text):
        return
    if _handle_bypass_command(chat_id, text):
        return
    try:
        extraction.capture(text)
    except Exception:
        _LOGGER.debug("Prompt capture for fact extraction failed", exc_info=True)
    text, refs = _consume_uploads(text)
    _task_queue.put(_QueueItem(chat_id, text, user_id=user_id, attachments=refs))


def _consume_uploads(text: str) -> Tuple[str, List[Dict[str, Any]]]:
    """Fold pending uploads into `text`: newest-first selection of up to
    MAX_INLINE_ATTACHMENTS attachments within the shared INLINE_MEDIA_MAX_BYTES
    budget, a "[system]" note per pending upload (in upload order), and the
    selected refs (in upload order) to attach to the next LLM turn."""
    if not _pending_uploads:
        return text, []

    selected: List[Dict[str, Any]] = []
    notes_by_index: Dict[int, str] = {}
    running_total = 0
    count = 0

    for idx in range(len(_pending_uploads) - 1, -1, -1):
        entry = _pending_uploads[idx]
        mode = entry.get("mode")
        size = entry.get("size") or 0
        included = (
            mode != "none"
            and count < tg_files.MAX_INLINE_ATTACHMENTS
            and running_total + size <= tg_files.INLINE_MEDIA_MAX_BYTES
        )
        if included:
            selected.append(entry)
            count += 1
            running_total += size
            status = "Its content is attached to this message."
        elif mode == "none" and entry.get("reason") == "type":
            status = "It cannot be attached directly; use your tools on the saved path."
        elif mode == "none" and entry.get("reason") == "size":
            status = "It is too large to attach, so only the path is available."
        else:
            status = "It was not attached (per-message attachment limit); use your tools on the saved path."
        notes_by_index[idx] = tg_files.upload_note(entry["path"], entry["att"], status)

    selected.reverse()  # newest-first -> upload order
    notes = [notes_by_index[i] for i in range(len(_pending_uploads))]
    refs = [
        {
            "path": entry["path"],
            "name": entry["att"].get("file_name") or os.path.basename(entry["path"]),
            "mime": entry.get("mime"),
            "mode": entry.get("mode"),
            "size": entry.get("size"),
        }
        for entry in selected
    ]

    combined = "\n".join(notes) + "\n\n" + text
    _pending_uploads.clear()
    return combined, refs


def _handle_incoming_file(
    chat_id: int, user_id: int, message: Dict[str, Any], att: Dict[str, Any]
) -> None:
    global _last_media_group_id
    send_chat_action(chat_id)
    path, err = tg_files.save_incoming(att)
    if err:
        send_message(chat_id, "⚠️ Upload failed: {}".format(_esc(err)))
        return

    try:
        size = os.path.getsize(path)
        size_str = tg_files.format_size(size)
    except OSError:
        size = 0
        size_str = "?"

    mode, mime, reason = tg_files.classify_upload(att, path, size)
    _pending_uploads.append(
        {"path": path, "att": att, "size": size, "mode": mode, "mime": mime, "reason": reason}
    )
    while len(_pending_uploads) > _MAX_PENDING_UPLOADS:
        _pending_uploads.pop(0)

    caption = message.get("caption")
    has_caption = isinstance(caption, str) and bool(caption.strip())
    shell_active = _shell_session is not None and _shell_session.chat_id == chat_id
    media_group_id = message.get("media_group_id")
    is_voice = att.get("kind") == "voice"

    reply = "📥 Saved: <code>{}</code> ({})".format(_esc(path), size_str)
    if shell_active and has_caption:
        reply += " (caption ignored in shell mode)"
    elif (
        not shell_active
        and not has_caption
        and not is_voice
        and (media_group_id is None or media_group_id != _last_media_group_id)
    ):
        reply += "\nWhat would you like me to do with it? I'll include it with your next message."
    send_message(chat_id, reply)

    _last_media_group_id = media_group_id

    if not shell_active and (has_caption or is_voice):
        prompt = caption if has_caption else "[voice note — transcribe it first, then respond]"
        text, refs = _consume_uploads(prompt)
        _task_queue.put(_QueueItem(chat_id, text, user_id=user_id, attachments=refs))


# ---------------------------------------------------------------------------
# Shell mode (issue #18): "!!" toggles a persistent in-place terminal message
# where every subsequent chat message runs as a shell command.
# ---------------------------------------------------------------------------


def _handle_shell_text(chat_id: int, message_id: Optional[int], text: str) -> None:
    session = _shell_session
    if session is None:
        return

    stripped = text.strip()
    if stripped == "!!" or stripped == "exit" or (_first_token_command(text) == "/shell" and len(stripped.split()) == 1):
        _exit_shell_mode()
        return

    if _first_token_command(text) == "/reset":
        _handle_bypass_command(chat_id, text)
        return

    cmd = stripped
    if cmd.startswith("!"):
        cmd = cmd[1:]
    if not cmd.strip():
        return

    send_chat_action(chat_id)
    prompt_cwd = session.cwd
    session.entries.append((prompt_cwd, cmd, "(running…)"))
    _shell_show(session, _SHELL_MARKUP)

    out, session.cwd = execute_shell_in(cmd, session.cwd)
    session.entries[-1] = (prompt_cwd, cmd, out)
    _shell_show(session, _SHELL_MARKUP)

    if _SHELL_DELETE_INPUT and message_id is not None:
        delete_message(chat_id, message_id)


def _prompt_path(cwd: str) -> str:
    home = os.path.expanduser("~")
    if cwd == home:
        return "~"
    prefix = home + os.sep
    if cwd.startswith(prefix):
        return "~" + cwd[len(home):]
    return cwd


def _render_terminal(session: "_ShellSession", exited: bool = False) -> str:
    if exited:
        header = "🐚 <b>Shell mode</b> — exited"
    else:
        header = (
            "🐚 <b>Shell mode</b> — <code>{}</code>\n"
            "Each message runs as a shell command; <code>cd</code> persists in this session "
            "(variables/exports do not). Send <code>!!</code> or <code>exit</code>, or tap ❌, to leave."
        ).format(_esc(session.cwd))

    def _pre_for(entries: List[Tuple[str, str, str]]) -> str:
        if not entries:
            raw = "{}$ ".format(_prompt_path(session.cwd))
        else:
            lines = []
            for prompt_cwd, cmd, out in entries:
                disp_cmd = cmd if len(cmd) <= _TERM_CMD_MAX else cmd[:_TERM_CMD_MAX] + "…"
                lines.append("{}$ {}\n{}".format(_prompt_path(prompt_cwd), disp_cmd, out))
            raw = "\n".join(lines)
        if exited:
            raw += "\n[exited]"
        return "<pre>{}</pre>".format(html.escape(raw))

    # Drop oldest entries permanently until the rendered HTML fits, keeping
    # at least one entry around for the hard-trim fallback below.
    while len(session.entries) > 1:
        text = header + "\n" + _pre_for(session.entries)
        if len(text) <= _TERM_MAX:
            return text
        session.entries.pop(0)

    text = header + "\n" + _pre_for(session.entries)
    if len(text) <= _TERM_MAX or not session.entries:
        return text

    # A single entry is still too big: hard-trim its output, keeping the
    # tail, instead of dropping it entirely.
    prompt_cwd, cmd, out = session.entries[0]
    disp_cmd = cmd if len(cmd) <= _TERM_CMD_MAX else cmd[:_TERM_CMD_MAX] + "…"
    fixed_raw = "{}$ {}\n".format(_prompt_path(prompt_cwd), disp_cmd)
    exited_raw = "\n[exited]" if exited else ""
    fixed_len = (
        len(header) + 1 + len("<pre>") + len("</pre>")
        + len(html.escape(fixed_raw)) + len(html.escape(exited_raw))
    )
    budget = max(0, _TERM_MAX - fixed_len)

    tail_len = min(len(out), budget)
    while True:
        trimmed_n = len(out) - tail_len
        if trimmed_n <= 0:
            candidate = out
        else:
            tail = out[-tail_len:] if tail_len > 0 else ""
            note = "… ({} chars trimmed — redirect to a file and use /file)\n".format(trimmed_n)
            candidate = note + tail
        # Escaping can inflate the text (&/</>) even when the raw tail fits,
        # so the budget check must always run on the escaped candidate.
        if len(html.escape(candidate)) <= budget or tail_len <= 0:
            tail_text = candidate
            break
        tail_len = int(tail_len * 0.9)

    return header + "\n" + _pre_for([(prompt_cwd, cmd, tail_text)])


def _sent_message_id(resp: Any) -> Optional[int]:
    if isinstance(resp, dict):
        result = resp.get("result")
        if isinstance(result, dict):
            mid = result.get("message_id")
            if isinstance(mid, int):
                return mid
    return None


def _shell_show(session: "_ShellSession", markup: Dict[str, Any]) -> None:
    text = _render_terminal(session)
    if session.message_id is not None and edit_message_text(
        session.chat_id, session.message_id, text, reply_markup=markup
    ):
        return
    resp = send_message(session.chat_id, text, reply_markup=markup)
    session.message_id = _sent_message_id(resp)


def _enter_shell_mode(chat_id: int) -> None:
    global _shell_session
    session = _ShellSession(chat_id)
    _shell_session = session
    _shell_show(session, _SHELL_MARKUP)
    _LOGGER.info("shell_mode on chat_id=%s", chat_id)


def _exit_shell_mode(notify: bool = True) -> bool:
    global _shell_session
    session = _shell_session
    _shell_session = None
    if session is None:
        return False

    text = _render_terminal(session, exited=True)
    if session.message_id is not None:
        edit_message_text(
            session.chat_id, session.message_id, text, reply_markup={"inline_keyboard": []}
        )

    if notify:
        send_message(session.chat_id, "🐚 Shell mode off — messages go to the LLM again.")
    _LOGGER.info("shell_mode off")
    return True


def _first_token_command(text: str) -> str:
    parts = text.split(None, 1)
    if not parts:
        return ""
    return parts[0].split("@", 1)[0]


def _esc(value: Any) -> str:
    return html.escape(str(value))


def _row_map() -> Dict[str, Dict[str, Any]]:
    return {row["key"]: row for row in settings.rows(mask=True)}


# ---------------------------------------------------------------------------
# Settings commands (dev-plan §6.4), excluded from LLM history, HTML output.
# ---------------------------------------------------------------------------


def _settings_listing_text() -> str:
    lines = []
    for row in settings.rows(mask=True):
        value = row["value"]
        if len(value) > 60:
            value = value[:60] + "…"
        marker = " [🔒web-only]" if not row["telegram_editable"] else ""
        lines.append(
            "{} = {} [{}]{} ({})".format(
                row["key"], value, row["source"], marker, row["apply_timing"]
            )
        )
    body = "\n".join(lines)
    return "<pre>{}</pre>".format(html.escape(body))


def _unknown_key_reply(key: str, known_keys: List[str]) -> str:
    suggestion = difflib.get_close_matches(key, known_keys, n=1)
    if suggestion:
        return "❓ Unknown key: {}. Did you mean {}? Use /settings to list all keys.".format(
            _esc(key), _esc(suggestion[0])
        )
    return "❓ Unknown key: {}. Use /settings to list all keys.".format(_esc(key))


def _get_key_detail(key: str) -> str:
    rows = _row_map()
    if key not in rows:
        return _unknown_key_reply(key, list(rows.keys()))
    row = rows[key]
    lock_note = "allowed" if row["telegram_editable"] else "🔒 web UI only"
    lines = [
        "<b>{}</b>".format(key),
        "value: {}".format(_esc(row["value"])),
        "source: {}".format(_esc(row["source"])),
        "default: {}".format(_esc(row["default"])),
        "constraint: {}".format(_esc(row["constraint"])),
        "apply timing: {}".format(_esc(row["apply_timing"])),
        "description: {}".format(_esc(row["description"])),
        "Telegram editable: {}".format(lock_note),
    ]
    return "\n".join(lines)


def _set_usage_reply() -> str:
    keys = [row["key"] for row in settings.rows(mask=False) if row["telegram_editable"]]
    return (
        "Usage: /set KEY VALUE (empty value not allowed; restore default with /unset KEY)\n"
        "Editable keys: {}".format(_esc(", ".join(keys)))
    )


def _blocked_key_reply(chat_id: int, message_id: Optional[int], key: str, secret: bool) -> str:
    port = settings.get("WEB_PORT")
    reply = "🔒 {} can only be changed via the local web UI (http://127.0.0.1:{}/) for security.".format(key, port)
    if secret:
        if message_id is not None:
            delete_message(chat_id, message_id)
        reply += " Attempted to delete the message. The secret may still be visible in chat history — consider rotating it."
    return reply


def _format_update_result(key: str, result: Any) -> str:
    if not result.ok:
        if "_persist" in result.errors:
            return "❌ Save failed, no changes applied."
        return "⚠️ {}: {}".format(key, _esc(result.errors.get(key, "unknown error")))
    if not result.applied:
        return "ℹ️ No change (already the same value)"
    old_val, new_val = result.changes[key]
    apply_timing = _row_map()[key]["apply_timing"]
    return "✅ {}: {} → {} (apply: {})".format(key, _esc(old_val), _esc(new_val), _esc(apply_timing))


def _format_unset_result(key: str, result: Any) -> str:
    if not result.ok:
        if "_persist" in result.errors:
            return "❌ Save failed, no changes applied."
        return "⚠️ {}: {}".format(key, _esc(result.errors.get(key, "unknown error")))
    if not result.applied:
        return "ℹ️ No change (no override was set)"
    _, new_val = result.changes[key]
    source = _row_map()[key]["source"]
    return "✅ {}: override removed → {} ({})".format(key, _esc(new_val), _esc(source))


def _handle_set(chat_id: int, message_id: Optional[int], key: str, value: str) -> str:
    key = key.strip().upper()
    rows = _row_map()
    if key not in rows:
        return _unknown_key_reply(key, list(rows.keys()))
    row = rows[key]
    if not row["telegram_editable"]:
        return _blocked_key_reply(chat_id, message_id, key, row["secret"])
    if not value:
        return _set_usage_reply()
    if "\n" in value and key != "SYSTEM_PROMPT":
        return "⚠️ {}: value cannot contain newlines".format(key)
    result = settings.update({key: value}, actor="telegram")
    return _format_update_result(key, result)


def _handle_unset(chat_id: int, message_id: Optional[int], key: str) -> str:
    key = key.strip().upper()
    rows = _row_map()
    if key not in rows:
        return _unknown_key_reply(key, list(rows.keys()))
    row = rows[key]
    if not row["telegram_editable"]:
        return _blocked_key_reply(chat_id, message_id, key, row["secret"])
    result = settings.unset(key, actor="telegram")
    return _format_unset_result(key, result)


def _handle_settings_command(chat_id: int, message_id: Optional[int], text: str) -> bool:
    cmd = _first_token_command(text)
    if cmd not in _SETTINGS_TOKENS:
        return False

    version_header = _version_header()

    if cmd == "/settings":
        send_message(chat_id, version_header + _settings_listing_text())
        return True

    if cmd == "/get" or cmd == "/env":
        rest = text.split(None, 1)
        key = rest[1].split()[0] if len(rest) > 1 and rest[1].strip() else ""
        if not key:
            send_message(chat_id, version_header + _settings_listing_text())
        else:
            send_message(chat_id, version_header + _get_key_detail(key.strip().upper()))
        return True

    if cmd == "/set":
        parts = text.split(None, 2)
        if len(parts) < 2:
            send_message(chat_id, _set_usage_reply())
            return True
        key = parts[1]
        value = parts[2].strip() if len(parts) > 2 else ""
        send_message(chat_id, _handle_set(chat_id, message_id, key, value))
        return True

    if cmd == "/unset":
        rest = text.split(None, 1)
        key = rest[1].split()[0] if len(rest) > 1 and rest[1].strip() else ""
        if not key:
            send_message(chat_id, "Usage: /unset KEY")
            return True
        send_message(chat_id, _handle_unset(chat_id, message_id, key.strip().upper()))
        return True

    return False


# ---------------------------------------------------------------------------
# /browse listing (issue #16): inline-keyboard buttons (tap a file to
# download it, a folder to open it) generated from a directory listing.
# ---------------------------------------------------------------------------


def _ls_register(path: str, is_dir: bool) -> int:
    global _ls_next_id
    entry_id = _ls_next_id
    _ls_next_id += 1
    _ls_index[entry_id] = (path, is_dir)
    while len(_ls_index) > _LS_INDEX_MAX:
        del _ls_index[min(_ls_index)]
    return entry_id


def _build_listing(
    dir_path: str, entries: List[Dict[str, Any]], total: int
) -> Tuple[str, Dict[str, Any]]:
    lines = ["📂 <code>{}</code> ({} entries)".format(_esc(dir_path), total)]
    if not entries:
        lines.append("(empty)")
    if total > len(entries):
        lines.append("… {} more not shown (use !ls or a narrower path)".format(total - len(entries)))
    text = "\n".join(lines)

    rows: List[List[Dict[str, Any]]] = []

    if dir_path != "/":
        parent_id = _ls_register(os.path.dirname(dir_path), True)
        rows.append([{"text": "⬆️ ..", "callback_data": "d:{}".format(parent_id)}])

    for entry in entries:
        name = entry["name"]
        label = name if len(name) <= _BROWSE_LABEL_MAX else name[:_BROWSE_LABEL_MAX] + "…"
        if entry["is_dir"]:
            entry_id = _ls_register(entry["path"], True)
            rows.append([{"text": "📁 {}/".format(label), "callback_data": "d:{}".format(entry_id)}])
        else:
            entry_id = _ls_register(entry["path"], False)
            size = entry.get("size")
            size_str = tg_files.format_size(size) if isinstance(size, int) else "?"
            rows.append([{"text": "📄 {} · {}".format(label, size_str), "callback_data": "f:{}".format(entry_id)}])

    return text, {"inline_keyboard": rows}


def _listing_for(raw: Optional[str]) -> Tuple[Optional[str], Optional[Dict[str, Any]], Optional[str]]:
    dir_path, err = tg_files.resolve_dir(raw)
    if err:
        return None, None, err
    entries, total, err = tg_files.list_dir(dir_path, limit=_BROWSE_MAX_ENTRIES)
    if err:
        return None, None, err
    text, markup = _build_listing(dir_path, entries, total)
    return text, markup, None


def _send_listing(chat_id: int, raw: Optional[str]) -> None:
    text, markup, err = _listing_for(raw)
    if err:
        send_message(chat_id, "⚠️ " + _esc(err))
        return
    send_message(chat_id, text, reply_markup=markup)


def _handle_mcp_proposal_callback(
    cq_id: Any, chat_id: int, message_id: int, yes: bool, pid: str
) -> None:
    """Confirm or cancel a model-proposed MCP server change. Only the allowed user reaches here."""
    summary = chat_admin.describe(pid) or "MCP server request"
    if not yes:
        chat_admin.discard(pid)
        edit_message_text(chat_id, message_id, "✖ Cancelled: " + _esc(summary), reply_markup={"inline_keyboard": []})
        answer_callback_query(cq_id, "Cancelled")
        return

    ok, msg, entry = chat_admin.confirm(pid)
    edit_message_text(
        chat_id, message_id, ("✅ " if ok else "⚠️ ") + _esc(msg), reply_markup={"inline_keyboard": []}
    )
    answer_callback_query(cq_id, "Done" if ok else "Not applied")
    if ok and entry is not None and isinstance(entry.get("oauth"), dict):
        _send_mcp_auth_link(chat_id, entry)


def _update_plan_text(plan: updater.Plan) -> str:
    lines = ["⬆️ <b>{}</b>".format(_esc(plan.message))]
    if plan.commits:
        lines.append("")
        lines.extend("• " + _esc(subject) for subject in plan.commits)
    if plan.file_count:
        lines.append("")
        lines.append("{} file(s) changed".format(plan.file_count))
        lines.extend("<code>{}</code>".format(_esc(path)) for path in plan.files)
    lines.append("")
    lines.append("Confirm to fast-forward to this release and restart.")
    return "\n".join(lines)


def _handle_update(chat_id: int) -> None:
    """/update: show the release plan; the confirm button runs the update."""
    plan = updater.check()
    if plan.state != updater.UPDATE or plan.latest is None:
        send_message(chat_id, _version_header() + _esc(plan.message))
        return
    markup = {
        "inline_keyboard": [[
            {"text": "⬆️ Update to {}".format(plan.latest), "callback_data": "upd:y:" + plan.latest},
            {"text": "Cancel", "callback_data": "upd:n:" + plan.latest},
        ]]
    }
    send_message(chat_id, _version_header() + _update_plan_text(plan), reply_markup=markup)


def _handle_update_callback(
    cq_id: Any, chat_id: int, message_id: int, yes: bool, tag: str
) -> None:
    """Confirm or cancel an /update prompt. apply() re-checks everything before touching git."""
    if not yes:
        edit_message_text(chat_id, message_id, "✖ Update to {} cancelled.".format(_esc(tag)),
                          reply_markup={"inline_keyboard": []})
        answer_callback_query(cq_id, "Cancelled")
        return
    answer_callback_query(cq_id, "Updating…")
    ok, msg = updater.apply(tag)
    if not ok:
        edit_message_text(chat_id, message_id, "⚠️ " + _esc(msg), reply_markup={"inline_keyboard": []})
        return
    edit_message_text(chat_id, message_id, "✅ " + _esc(msg), reply_markup={"inline_keyboard": []})
    _handle_restart(chat_id)


def _handle_callback(cq: Dict[str, Any]) -> None:
    cq_id = cq.get("id")
    from_user = cq.get("from")
    if not isinstance(from_user, dict) or "id" not in from_user:
        return
    uid = from_user["id"]

    allowed = settings.get("ALLOWED_USER_ID")
    if allowed is None or uid != allowed:
        _LOGGER.warning("Unauthorized callback: user_id=%s", uid)
        return

    msg = cq.get("message")
    chat = msg.get("chat") if isinstance(msg, dict) else None
    message_id = msg.get("message_id") if isinstance(msg, dict) else None
    if not isinstance(chat, dict) or "id" not in chat or message_id is None:
        answer_callback_query(cq_id)
        return
    chat_id = chat["id"]

    data = str(cq.get("data") or "")
    if data == _SHELL_EXIT_DATA:
        if _shell_session is not None and _shell_session.chat_id == chat_id:
            _exit_shell_mode()
            answer_callback_query(cq_id, "Shell mode off")
        else:
            answer_callback_query(cq_id, "Shell mode is not active.")
        return

    pm = _MCP_PROPOSAL_RE.match(data)
    if pm:
        _handle_mcp_proposal_callback(cq_id, chat_id, message_id, pm.group(1) == "y", pm.group(2))
        return

    um = _UPDATE_RE.match(data)
    if um:
        _handle_update_callback(cq_id, chat_id, message_id, um.group(1) == "y", um.group(2))
        return

    m = _CALLBACK_RE.match(data)
    if not m:
        answer_callback_query(cq_id, "Unknown action")
        return

    n = int(m.group(2))
    if n not in _ls_index:
        answer_callback_query(
            cq_id, "This listing has expired — send /browse again.", show_alert=True
        )
        return
    path, is_dir = _ls_index[n]

    if is_dir:
        text, markup, err = _listing_for(path)
        if err:
            answer_callback_query(cq_id, err, show_alert=True)
            return
        if not edit_message_text(chat_id, message_id, text, reply_markup=markup):
            send_message(chat_id, text, reply_markup=markup)
        answer_callback_query(cq_id)
        return

    answer_callback_query(cq_id, "Sending {}…".format(os.path.basename(path)))
    ok, msg2 = tg_files.send_file(chat_id, path)
    if not ok:
        send_message(chat_id, "⚠️ " + _esc(msg2))


# ---------------------------------------------------------------------------
# Bypass commands (LLM 0%), excluded from LLM history.
# ---------------------------------------------------------------------------


def _retry_status_lines(status: Dict[str, Any]) -> List[str]:
    try:
        phase = status.get("phase")
        if phase == "idle" or phase is None:
            return []

        model_html = html.escape(str(status.get("model") or ""))
        remaining = "{:.0f}".format(max(0.0, (status.get("until") or 0.0) - time.time()))
        a = status.get("attempt")
        m = status.get("max_attempts")
        reason = status.get("reason")

        lines: List[str] = []

        if phase == "calling":
            if model_html:
                lines.append("📡 Calling model: <code>{}</code>".format(model_html))
            else:
                lines.append("📡 Calling model")
        elif phase == "cooldown":
            if reason == "429_rpm":
                lines.append("⏳ 429 (RPM) cooldown: {}s left — <code>{}</code> retry {}/{}".format(
                    remaining, model_html, a, m
                ))
            elif reason == "5xx":
                lines.append("⏳ Server error (5xx) retry wait: {}s left — <code>{}</code> attempt {}/{}".format(
                    remaining, model_html, a, m
                ))
            elif reason == "transport":
                lines.append("⏳ Network error retry wait: {}s left — <code>{}</code> attempt {}/{}".format(
                    remaining, model_html, a, m
                ))
            elif reason == "chain_cooldown":
                lines.append("⏳ All models failed, full retry wait: {}s left ({}/{})".format(
                    remaining, a, m
                ))
            else:
                lines.append("⏳ Retry wait: {}s left".format(remaining))

        return lines
    except Exception:
        return []


def _queue_status_text() -> str:
    depth = _task_queue.qsize()
    active = _queue_active_item
    lines = ["<b>Queue status</b>"]
    if active is not None:
        preview = html.escape(active.text[:80])
        lines.append("🔄 Processing: <code>{}</code>".format(preview))
        if _active_continuation > 0:
            lines.append(
                "Auto-continuation: {}/{}".format(
                    _active_continuation, settings.get("FC_MAX_CONTINUATIONS")
                )
            )
    else:
        lines.append("💤 Idle")
    lines.extend(_retry_status_lines(get_retry_status()))
    lines.append("Queued items: {}".format(depth))
    return "\n".join(lines)


def _run_shell_bypass(chat_id: int, command: str) -> None:
    send_chat_action(chat_id)
    send_message(chat_id, "⚙️ <code>{}</code>".format(html.escape(command)))
    output = execute_shell(command)
    send_message(chat_id, "<pre>{}</pre>".format(html.escape(output)))


# ---------------------------------------------------------------------------
# /schedule bypass command (issue #5): manage recurring/one-shot scheduled
# prompts. All output HTML-escaped (D5).
# ---------------------------------------------------------------------------

_SCHEDULE_USAGE = (
    "Usage:\n"
    "<code>/schedule</code> or <code>/schedule list</code> — list schedules\n"
    "<code>/schedule add &lt;spec&gt; &lt;prompt&gt;</code> — add a schedule\n"
    "<code>/schedule rm &lt;id&gt;</code> — remove a schedule\n"
    "<code>/schedule on|off &lt;id&gt;</code> — enable/disable a schedule\n"
    "<code>/schedule run &lt;id&gt;</code> — run a schedule now\n"
    "\n"
    "Spec grammar (local time, minimum interval 15 minutes):\n"
    "<code>M H DOM MON DOW</code> — 5-field cron, e.g. <code>0 9 * * 1-5</code> or <code>*/30 * * * *</code>\n"
    "If both DOM and DOW are restricted, a day matches when either matches.\n"
    "Legacy forms still accepted:\n"
    "<code>daily HH:MM[,HH:MM...]</code>\n"
    "<code>weekdays HH:MM[,HH:MM...]</code>\n"
    "<code>weekly mon,tue,... HH:MM[,HH:MM...]</code>\n"
    "<code>hourly :MM</code>\n"
    "<code>every N(m|h)</code>\n"
    "<code>at YYYY-MM-DD HH:MM</code> (one-shot)"
)


def _strip_ok_prefix(message: str) -> str:
    return message[len("OK: "):] if message.startswith("OK: ") else message


def _send_schedule_result(chat_id: int, ok: bool, message: str) -> None:
    prefix = "✅ " if ok else "⚠️ "
    send_message(chat_id, prefix + _esc(_strip_ok_prefix(message) if ok else message))


def _parse_schedule_id(arg: str) -> Optional[int]:
    try:
        return int(arg.strip())
    except (ValueError, AttributeError):
        return None


def _schedule_id_action(
    chat_id: int, arg: str, action: Callable[[int], Tuple[bool, str]]
) -> None:
    sid = _parse_schedule_id(arg)
    if sid is None:
        send_message(chat_id, _SCHEDULE_USAGE)
        return
    ok, message = action(sid)
    _send_schedule_result(chat_id, ok, message)


def _handle_schedule_run(chat_id: int, arg: str) -> None:
    sid = _parse_schedule_id(arg)
    if sid is None:
        send_message(chat_id, _SCHEDULE_USAGE)
        return
    entry = scheduler.run_now(sid)
    if entry is None:
        send_message(chat_id, "⚠️ unknown id or already running")
        return
    if not enqueue_scheduled(entry):
        # Mirrors the ticker's own cleanup (tick()): an enqueue that never
        # actually queues anything must not leave the id stuck in-flight.
        scheduler.mark_finished(sid)
        send_message(chat_id, "⚠️ Failed to queue the run (no ALLOWED_USER_ID configured).")
        return
    send_message(chat_id, "✅ Running schedule #{} now.".format(sid))


def _handle_schedule_command(chat_id: int, text: str) -> None:
    parts = text.split(None, 1)
    rest = parts[1].strip() if len(parts) > 1 else ""
    rest_tokens = rest.split(None, 1)
    sub = rest_tokens[0].lower() if rest_tokens else "list"

    if sub == "list":
        entries = scheduler.list_entries()
        if not entries:
            send_message(chat_id, "No schedules.")
            return
        send_message(chat_id, "<pre>{}</pre>".format(_esc(scheduler.format_list(entries))))
        return

    if sub == "add":
        spec_and_prompt = rest_tokens[1] if len(rest_tokens) > 1 else ""
        parsed, prompt, err = scheduler.split_spec_prompt(spec_and_prompt)
        if err:
            send_message(chat_id, "⚠️ " + _esc(err))
            return
        ok, message = scheduler.add(parsed, prompt)
        _send_schedule_result(chat_id, ok, message)
        return

    arg = rest_tokens[1].strip() if len(rest_tokens) > 1 else ""

    if sub in ("rm", "remove"):
        _schedule_id_action(chat_id, arg, scheduler.remove)
        return
    if sub in ("on", "enable"):
        _schedule_id_action(chat_id, arg, lambda sid: scheduler.set_enabled(sid, True))
        return
    if sub in ("off", "disable"):
        _schedule_id_action(chat_id, arg, lambda sid: scheduler.set_enabled(sid, False))
        return
    if sub == "run":
        _handle_schedule_run(chat_id, arg)
        return

    send_message(chat_id, _SCHEDULE_USAGE)


# ---------------------------------------------------------------------------
# /mcp command (issue #25): OAuth login for MCP servers. The approval link is
# opened on the user's own device; the redirect URL is pasted back here.
# All output HTML-escaped (D5).
# ---------------------------------------------------------------------------

_MCP_USAGE = (
    "Usage:\n"
    "<code>/mcp</code> — list OAuth MCP servers and login state\n"
    "<code>/mcp auth &lt;server&gt;</code> — get the approval link\n"
    "<code>/mcp finish &lt;server&gt; &lt;pasted URL&gt;</code> — complete the login\n"
    "<code>/mcp logout &lt;server&gt;</code> — forget the stored login"
)


def _mcp_oauth_entry(name: str) -> Optional[Dict[str, Any]]:
    entry = mcp.find_server(name)
    if entry is None or not isinstance(entry.get("oauth"), dict):
        return None
    return entry


def _send_mcp_auth_link(chat_id: int, entry: Dict[str, Any]) -> bool:
    """Send the OAuth approval link for a server. Returns False if it could not start."""
    name = entry["name"]
    ok, result = mcp_oauth.begin(entry)
    if not ok:
        send_message(chat_id, "⚠️ " + _esc(result))
        return False
    send_message(
        chat_id,
        "🔐 Approval link for <b>{name}</b> (valid 15 minutes):\n{url}\n\n"
        "Open it on the device where you will approve access and sign in. "
        "The browser will then fail to load the redirect page; that is expected. "
        "Copy the full address from the address bar and send:\n"
        "<code>/mcp finish {name} &lt;URL&gt;</code>".format(name=_esc(name), url=_esc(result)),
    )
    return True


def _handle_mcp_command(chat_id: int, message_id: Optional[int], text: str) -> bool:
    if _first_token_command(text) != "/mcp":
        return False

    tokens = text.split()
    sub = tokens[1].lower() if len(tokens) > 1 else "status"
    name = tokens[2] if len(tokens) > 2 else ""

    if sub == "status":
        oauth_servers = [e for e in mcp.configured_servers() if isinstance(e.get("oauth"), dict)]
        if not oauth_servers:
            send_message(chat_id, "No MCP servers with OAuth configured.")
            return True
        lines = [
            "{}: {}".format(e["name"], "connected" if mcp_oauth.is_connected(e) else "not connected")
            for e in oauth_servers
        ]
        send_message(chat_id, "<pre>{}</pre>".format(_esc("\n".join(lines))))
        return True

    if sub not in ("auth", "finish", "logout") or not name:
        send_message(chat_id, _MCP_USAGE)
        return True

    entry = _mcp_oauth_entry(name)
    if entry is None:
        send_message(chat_id, "⚠️ " + _esc("No OAuth MCP server named '{}' in MCP_SERVERS.".format(name)))
        return True

    if sub == "auth":
        _send_mcp_auth_link(chat_id, entry)
        return True

    if sub == "finish":
        pasted = tokens[3] if len(tokens) > 3 else ""
        if not pasted:
            send_message(chat_id, _MCP_USAGE)
            return True
        # The pasted URL carries a one-time authorization code: remove it from the chat.
        if message_id is not None:
            delete_message(chat_id, message_id)
        ok, msg = mcp_oauth.finish(entry, pasted)
        if ok:
            mcp.reset_session(name)
        send_message(chat_id, ("✅ " if ok else "⚠️ ") + _esc(msg))
        return True

    # sub == "logout"
    removed = mcp_oauth.logout(name)
    mcp.reset_session(name)
    msg = "Stored login for {} removed.".format(name) if removed else "No stored login for {}.".format(name)
    send_message(chat_id, _esc(msg))
    return True


def _handle_restart(chat_id: int) -> None:
    has_systemd = bool(os.environ.get("INVOCATION_ID"))
    xpc = os.environ.get("XPC_SERVICE_NAME")
    has_launchd = xpc not in (None, "", "0")
    prefix = ""
    if not (has_systemd or has_launchd):
        prefix = "⚠️ Running without a service manager. Will not restart automatically.\n"
    send_message(chat_id, prefix + "🔄 Shutting down process. Service manager will restart it...")
    sys.exit(0)


_MEMORY_EVENT_LIMIT = 50


def _memory_listing_text() -> str:
    """/memory: saved profile facts and recent auto events, each with its id."""
    profile, events = facts.list_all()
    cap = settings.get("FACT_PROFILE_MAX_CHARS")
    used = sum(len(text) for _rid, _key, text in profile)
    lines = ["🧠 <b>Saved facts</b> (profile {}/{} chars)".format(used, cap)]
    if not settings.get("FACT_EXTRACTION"):
        lines.append("Automatic extraction is off (FACT_EXTRACTION).")
    lines.append("")
    lines.append("<b>Profile</b>" if profile else "No profile facts.")
    for rid, key, text in profile:
        lines.append("<code>p{}</code> {}: {}".format(rid, _esc(key), _esc(text)))
    lines.append("")
    lines.append("<b>Events</b>" if events else "No dated events.")
    for rid, day, text in events[:_MEMORY_EVENT_LIMIT]:
        lines.append("<code>e{}</code> {}: {}".format(rid, _esc(day), _esc(text)))
    if used >= cap:
        lines.append("")
        lines.append("⚠️ Profile is full. Use /forget to free space.")
    lines.append("")
    lines.append("Delete with <code>/forget p3</code> or <code>/forget e9</code>.")
    return "\n".join(lines)


def _handle_forget_command(chat_id: int, text: str) -> None:
    tokens = text.split()
    if len(tokens) != 2:
        send_message(chat_id, "Usage: <code>/forget p3</code> or <code>/forget e9</code> (ids from /memory)")
        return
    ok, message = facts.forget(tokens[1])
    if ok:
        send_message(chat_id, "🧠 Forgotten: " + _esc(message))
    else:
        send_message(chat_id, "🧠 " + _esc(message))


def notify_user(text: str) -> None:
    """HTML notice to the allowed user, used by the fact-extraction batch on its own thread.
    No-op when no user is configured."""
    user_id = settings.get("ALLOWED_USER_ID")
    if user_id is None:
        return
    send_message(user_id, text)


def _handle_bypass_command(chat_id: int, text: str) -> bool:
    global _last_media_group_id
    if text.startswith("!"):
        _run_shell_bypass(chat_id, text[1:])
        return True

    cmd = _first_token_command(text)

    if cmd not in _BYPASS_TOKENS:
        return False

    if cmd == "/sh":
        parts = text.split(None, 1)
        shell_cmd = parts[1] if len(parts) > 1 else ""
        if not shell_cmd.strip():
            send_message(chat_id, "Usage: /sh <command>")
            return True
        _run_shell_bypass(chat_id, shell_cmd)
        return True

    if cmd == "/mem":
        tokens = text.split()
        if len(tokens) > 1 and tokens[1].lower() == "export":
            export_dir = os.path.join(MEMORY_DIR, "export")
            count = export_memory(export_dir)
            send_message(
                chat_id,
                "🧠 Exported {} entries to <code>{}</code>".format(count, html.escape(export_dir)),
            )
            return True
        reply = "🧠 <b>Long-term memory (core + today)</b>\n\n<pre>{}</pre>".format(html.escape(read_memory()))
        warning = core_size_warning()
        if warning:
            reply += "\n\n⚠️ {}".format(html.escape(warning))
        send_message(chat_id, reply)
        return True

    if cmd == "/memory":
        send_message(chat_id, _memory_listing_text())
        return True

    if cmd == "/forget":
        _handle_forget_command(chat_id, text)
        return True

    if cmd == "/reset":
        _reset_history()
        _pending_uploads.clear()
        _last_media_group_id = None
        _ls_index.clear()
        drained = _drain_queue()
        msg = "🔄 Conversation context cleared."
        if drained:
            msg += " ({} queued items removed)".format(drained)
        if _abandon_task("reset") is not None:
            msg += " Unfinished task discarded."
        if _exit_shell_mode(notify=False):
            msg += " Shell mode off."
        send_message(chat_id, msg)
        return True

    if cmd == "/kill":
        drained = _drain_queue()
        active = _queue_active_item
        active_note = " The item being processed will stop after it finishes." if active else ""
        msg = "🗑️ {} queued items removed.{}".format(drained, active_note)
        if _abandon_task("kill") is not None:
            msg += " Unfinished task discarded."
        send_message(chat_id, msg)
        return True

    if cmd == "/continue":
        with _task_lock:
            record = tasks.load_task()
        if record is None or record.get("chat_id") != chat_id:
            send_message(chat_id, "No unfinished task to continue.")
            return True
        active = _queue_active_item
        if active is not None and active.task_id == record["task_id"]:
            send_message(chat_id, "That task is already in progress.")
            return True
        _task_queue.put(
            _QueueItem(chat_id, "/continue", user_id=None, kind="continue", task_id=record["task_id"])
        )
        age = tasks.format_age(time.time() - record["created_at"])
        send_message(chat_id, "Resuming the unfinished task (started {} ago).".format(age))
        return True

    if cmd == "/discard":
        with _task_lock:
            record = tasks.load_task()
        if record is None or record.get("chat_id") != chat_id:
            send_message(chat_id, "No unfinished task to discard.")
            return True
        active = _queue_active_item
        _abandon_task("discard")
        age = tasks.format_age(time.time() - record["created_at"])
        msg = "Unfinished task discarded (started {} ago).".format(age)
        if active is not None and active.task_id == record["task_id"]:
            msg += " The current step will finish, but it will not continue."
        send_message(chat_id, msg)
        return True

    if cmd == "/systemlog":
        parts = text.split(None, 1)
        try:
            n = int(parts[1]) if len(parts) > 1 else 50
            n = max(1, min(n, 500))
        except ValueError:
            n = 50
        if os.environ.get("INVOCATION_ID"):
            # Running under systemd: stdout goes to the journal, not agent.log.
            command = "journalctl --user-unit=shellie.service -n {} --no-pager -o cat".format(n)
        else:
            log_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))), "agent.log")
            command = "tail -{} {}".format(n, log_path)
        output = execute_shell(command)
        send_message(chat_id, "<pre>{}</pre>".format(html.escape(output)))
        return True

    if cmd == "/restart":
        _handle_restart(chat_id)
        return True

    if cmd == "/update":
        _handle_update(chat_id)
        return True

    if cmd == "/help":
        send_message(chat_id, _version_header() + _HELP_TEXT)
        return True

    if cmd == "/queue":
        send_message(chat_id, _queue_status_text())
        return True

    if cmd == "/file":
        parts = text.split(None, 1)
        if len(parts) < 2 or not parts[1].strip():
            send_message(chat_id, _esc("Usage: /file <path> (relative to workspace or absolute)"))
            return True
        ok, msg = tg_files.send_file(chat_id, parts[1])
        if not ok:
            send_message(chat_id, "⚠️ " + _esc(msg))
        return True

    if cmd == "/shell":
        _enter_shell_mode(chat_id)
        return True

    if cmd == "/browse":
        parts = text.split(None, 1)
        _send_listing(chat_id, parts[1] if len(parts) > 1 else None)
        return True

    if cmd == "/schedule":
        _handle_schedule_command(chat_id, text)
        return True

    return False


# ---------------------------------------------------------------------------
# Minimal markdown -> Telegram HTML converter (D5).
# ---------------------------------------------------------------------------


def _convert_plain_segment(segment: str) -> str:
    escaped = html.escape(segment)
    escaped = _BOLD_RE.sub(lambda m: "<b>{}</b>".format(m.group(1)), escaped)
    escaped = _CODE_RE.sub(lambda m: "<code>{}</code>".format(m.group(1)), escaped)
    return escaped


def _markdown_to_html(text: str) -> str:
    result: List[str] = []
    last_end = 0
    for match in _FENCE_RE.finditer(text):
        before = text[last_end:match.start()]
        if before:
            result.append(_convert_plain_segment(before))
        result.append("<pre>{}</pre>".format(html.escape(match.group(1))))
        last_end = match.end()
    tail = text[last_end:]
    if tail:
        result.append(_convert_plain_segment(tail))
    return "".join(result)


# ---------------------------------------------------------------------------
# Task queue: LLM messages are enqueued by process_update and processed
# serially by a single worker thread.
# ---------------------------------------------------------------------------



class _QueueItem:
    __slots__ = (
        "chat_id", "text", "user_id", "kind", "task_id", "attachments",
        "schedule_id", "schedule_name", "history_out",
    )

    def __init__(
        self,
        chat_id: int,
        text: str,
        user_id: Optional[int] = None,
        kind: str = "message",
        task_id: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        schedule_id: Optional[int] = None,
        schedule_name: Optional[str] = None,
        history_out: bool = True,
    ) -> None:
        self.chat_id = chat_id
        self.text = text
        self.user_id = user_id
        self.kind = kind
        self.task_id = task_id
        self.attachments = list(attachments or [])
        self.schedule_id = schedule_id
        self.schedule_name = schedule_name
        self.history_out = history_out


_task_queue: queue.Queue = queue.Queue()  # unbounded
_queue_active_item: Optional[_QueueItem] = None  # worker thread only (read by /queue on main)

# Schedule kinds whose runs are folded into the normal conversation history;
# "every"/"hourly" interval pings are not (issue #5).
_SCHEDULE_HISTORY_KINDS = ("daily", "weekdays", "weekly")


def enqueue_scheduled(entry: Dict[str, Any]) -> bool:
    """Ticker-thread callback (src.agent.core.scheduler.start_ticker): enqueue
    a due scheduled prompt. Runs on the scheduler's daemon thread — touches
    only settings.get() and the thread-safe _task_queue.put(), never Telegram
    or any other module global. Never logs the prompt text."""
    uid = settings.get("ALLOWED_USER_ID")
    if not uid:
        return False

    schedule_id = entry.get("id")
    spec = str(entry.get("spec") or "")
    prompt = str(entry.get("prompt") or "")
    name = str(entry.get("name") or "")
    kind = spec.split()[0].lower() if spec.split() else ""

    wrapped = (
        "[scheduled run #{} ({}) — the user set this up in advance and is not actively "
        "chatting; do it now and report the result concisely. Do not change schedules "
        "unless this task says to.]\n\n{}"
    ).format(schedule_id, spec, prompt)

    _task_queue.put(
        _QueueItem(
            uid, wrapped, user_id=uid, kind="scheduled",
            schedule_id=schedule_id, schedule_name=name,
            history_out=(kind in _SCHEDULE_HISTORY_KINDS),
        )
    )
    return True


def start_queue_worker() -> None:
    t = threading.Thread(target=_queue_worker, daemon=True, name="shellie-queue-worker")
    t.start()


def _queue_worker() -> None:
    global _queue_active_item
    while True:
        item: _QueueItem = _task_queue.get()
        _queue_active_item = item
        try:
            _process_llm_item(item)
        except Exception:
            _LOGGER.exception("Unexpected error in queue worker for chat_id=%s", item.chat_id)
            try:
                send_message(item.chat_id, "⚠️ An error occurred while processing.")
            except Exception:
                _LOGGER.debug("Failed to send worker error notice", exc_info=True)
        finally:
            _queue_active_item = None
            _task_queue.task_done()


_CONT_PROMPT_EMBED_CHARS = 4000
_CONT_WRAPUP_EMBED_CHARS = 6000

_CONT_STOP_HINTS = {
    "exhausted": (
        "Auto-continuation limit ({max}) reached; the task is not finished yet. "
        "Send /continue to keep going or /discard to drop it."
    ),
    "limit": (
        "The task is not finished yet. Send /continue to keep going or /discard to drop it."
    ),
    "loop": (
        "No progress is being made, so auto-continuation was stopped. "
        "Send /continue to try again or /discard to drop it."
    ),
    "no_progress": (
        "No progress is being made, so auto-continuation was stopped. "
        "Send /continue to try again or /discard to drop it."
    ),
    "error": (
        "The task stopped because of an error. Send /continue to retry or /discard to drop it."
    ),
}


def _build_continuation_prompt(record: Dict[str, Any], label: str) -> str:
    """Build a self-contained continuation prompt (works after idle reset,
    restart, or CONTEXT_TURNS=0 since it embeds the original request and the
    last wrap-up rather than relying on _history)."""
    prompt = record["prompt"][:_CONT_PROMPT_EMBED_CHARS]
    last_wrapup = record.get("last_wrapup", "")

    if last_wrapup:
        wrapup = last_wrapup[:_CONT_WRAPUP_EMBED_CHARS]
        return (
            "[system] Continuation ({label}) of an unfinished task. The previous turn stopped because the tool-call budget ran out.\n\n"
            "Original request:\n<<<\n{prompt}\n>>>\n\n"
            "Your last progress summary:\n<<<\n{wrapup}\n>>>\n\n"
            "Now EXECUTE the remaining unfinished work using your tools. Do not repeat steps that are already done. Do NOT reply with a plan, a summary, or instructions for the user — perform the remaining actions yourself with tool calls. Only after the remaining actions have actually been executed, give the final answer with concrete results (files created, URLs, ids)."
        ).format(label=label, prompt=prompt, wrapup=wrapup)

    return (
        "[system] Continuation ({label}) of a task that was interrupted before it finished (for example by a process restart). Some steps may already have run.\n\n"
        "Original request:\n<<<\n{prompt}\n>>>\n\n"
        "First check the current state (files, outputs) with your tools before acting, and do not repeat work that is already done. Then EXECUTE the remaining work — do NOT reply with a plan, a summary, or instructions for the user. Only after the remaining actions have actually been executed, give the final answer with concrete results (files created, URLs, ids)."
    ).format(label=label, prompt=prompt)


def _abandon_task(by: str) -> Optional[Dict[str, Any]]:
    """Discard the current task file (if any) and bump the epoch so any
    in-flight continuation chain notices and abandons itself."""
    global _task_epoch
    with _task_lock:
        record = tasks.load_task()
        _task_epoch += 1
        tasks.delete_task()
    if record is not None:
        _LOGGER.info("task_abandoned task_id=%s by=%s", record["task_id"], by)
    return record


def _run_task_chain(
    item: _QueueItem, record: Dict[str, Any], epoch: int, outcome: str, wrapup: str
) -> None:
    """Drive the auto-continuation loop for one task until it finishes,
    gets stopped, or is abandoned by a concurrent /reset, /kill or /discard.
    """
    global _active_continuation
    while True:
        with _task_lock:
            if _task_epoch != epoch:
                _LOGGER.info("task_abandoned task_id=%s", record["task_id"])
                return

        if outcome in ("done", "blocked"):
            with _task_lock:
                if _task_epoch == epoch:
                    tasks.delete_task(record["task_id"])
            _LOGGER.info(
                "task_done task_id=%s continuations=%d outcome=%s",
                record["task_id"], record["continuations"], outcome,
            )
            return

        max_cont = settings.get("FC_MAX_CONTINUATIONS")

        if outcome == "limit" and record["last_wrapup"] and wrapup.strip() == record["last_wrapup"].strip():
            outcome = "no_progress"

        if outcome == "limit" and wrapup and record["continuations"] < max_cont:
            record["continuations"] += 1
            record["last_wrapup"] = wrapup
            record["stop_reason"] = None
            with _task_lock:
                if _task_epoch != epoch:
                    return
                tasks.save_task(record)
            n = record["continuations"]
            _active_continuation = n
            _LOGGER.info(
                "task_continuation task_id=%s n=%d max=%d", record["task_id"], n, max_cont
            )
            send_message(
                item.chat_id,
                "Continuing the remaining work automatically ({}/{})...".format(n, max_cont),
            )
            outcome, wrapup = _handle_llm(
                item.chat_id, _build_continuation_prompt(record, "{}/{}".format(n, max_cont)),
                history_out=item.history_out,
            )
            continue

        if outcome == "limit" and max_cont > 0 and record["continuations"] >= max_cont:
            stop_reason = "exhausted"
        else:
            stop_reason = outcome

        if wrapup:
            record["last_wrapup"] = wrapup
        record["stop_reason"] = stop_reason
        with _task_lock:
            if _task_epoch != epoch:
                return
            tasks.save_task(record)
        _LOGGER.info(
            "task_stopped task_id=%s reason=%s continuations=%d",
            record["task_id"], stop_reason, record["continuations"],
        )
        hint = _CONT_STOP_HINTS.get(stop_reason, _CONT_STOP_HINTS["limit"])
        if stop_reason == "exhausted":
            hint = hint.format(max=max_cont)
        send_message(item.chat_id, hint)
        return


def _process_continue_item(item: _QueueItem) -> None:
    with _task_lock:
        epoch = _task_epoch
        record = tasks.load_task()
        if record is None or record["task_id"] != item.task_id:
            record = None
        else:
            record["continuations"] = 0
            record["stop_reason"] = None
            tasks.save_task(record)

    if record is None:
        send_message(
            item.chat_id, "That task was already finished or discarded; nothing to continue."
        )
        return

    item.task_id = record["task_id"]
    outcome, wrapup = _handle_llm(item.chat_id, _build_continuation_prompt(record, "manual"))
    _run_task_chain(item, record, epoch, outcome, wrapup)


def _process_scheduled_item(item: _QueueItem) -> None:
    """Run one scheduled-prompt queue item (issue #5). Always marks the
    schedule finished (scheduler's at-most-once inflight dedup) regardless of
    outcome. Never touches conversation history/idle state on input
    (history_in/touch_activity False); history_out follows item.history_out
    (daily/weekdays/weekly only)."""
    try:
        send_message(
            item.chat_id,
            "⏰ Scheduled run #{} {}".format(item.schedule_id, _esc(item.schedule_name or "")),
        )

        with _task_lock:
            epoch = _task_epoch
            existing = tasks.load_task()
            record = None
            if existing is None:
                record = tasks.new_task(item.chat_id, item.user_id, item.text)
                if not tasks.save_task(record):
                    _LOGGER.warning("task_save_failed task_id=%s", record["task_id"])
                item.task_id = record["task_id"]

        if record is not None:
            _LOGGER.info(
                "task_created task_id=%s chat_id=%s schedule_id=%s",
                record["task_id"], item.chat_id, item.schedule_id,
            )
            outcome, wrapup = _handle_llm(
                item.chat_id, item.text,
                history_in=False, touch_activity=False, history_out=item.history_out,
            )
            _run_task_chain(item, record, epoch, outcome, wrapup)
            return

        _LOGGER.info("schedule_run_no_task schedule_id=%s", item.schedule_id)
        outcome, _wrapup = _handle_llm(
            item.chat_id, item.text,
            history_in=False, touch_activity=False, history_out=item.history_out,
        )
        if outcome == "limit":
            send_message(
                item.chat_id,
                "Scheduled run hit the tool-call limit; auto-continuation was skipped to "
                "keep your unfinished task. Run it again with /schedule run {}.".format(
                    item.schedule_id
                ),
            )
    finally:
        if item.schedule_id is not None:
            scheduler.mark_finished(item.schedule_id)


def _process_llm_item(item: _QueueItem) -> None:
    """Process one LLM queue item. call_llm already handles all retries
    internally (RPM sleep + exponential backoff across the whole chain).
    If it still raises, propagate so the worker can notify the user.
    """
    global _active_continuation
    try:
        if item.kind == "continue":
            _process_continue_item(item)
            return

        if item.kind == "scheduled":
            _process_scheduled_item(item)
            return

        with _task_lock:
            epoch = _task_epoch
            existing = tasks.load_task()
            if existing is not None:
                _LOGGER.info("task_replaced old_task_id=%s", existing["task_id"])
            record = tasks.new_task(item.chat_id, item.user_id, item.text)
            if not tasks.save_task(record):
                _LOGGER.warning("task_save_failed task_id=%s", record["task_id"])
            item.task_id = record["task_id"]

        _LOGGER.info("task_created task_id=%s chat_id=%s", record["task_id"], item.chat_id)

        outcome, wrapup = _handle_llm(item.chat_id, item.text, attachments=item.attachments)
        item.attachments = []
        _run_task_chain(item, record, epoch, outcome, wrapup)
    finally:
        _active_continuation = 0


def _trimmed_history(context_turns: int) -> List[Dict[str, Any]]:
    if context_turns <= 0:
        return []
    limit = context_turns * 2
    turns = list(_history[-limit:]) if len(_history) > limit else list(_history)
    if _summary:
        return [
            {"role": "user", "parts": [{"text": "[Summary of earlier conversation, for context only]\n" + _summary}]},
            {"role": "model", "parts": [{"text": "Understood."}]},
        ] + turns
    return turns


def _trim_history_pairs(context_turns: int) -> None:
    global _history, _summary
    if context_turns <= 0:
        _history = []
        _summary = ""
        return
    limit = min(context_turns * 4, _HISTORY_HARD_CAP)
    if len(_history) > limit:
        _history = _history[-limit:]


# Hard cap on retained history entries (issue #42): headroom above 2*CONTEXT_TURNS
# so compaction can run before the next turn trims anything verbatim.
_HISTORY_HARD_CAP = 200

_COMPACT_INSTRUCTION = (
    "Summarize the conversation below so it can serve as context for later turns. "
    "Keep it under about 1500 characters. Preserve facts, decisions, file paths, "
    "names, and open tasks. Write the summary in the user's language. "
    "Output only the summary."
)
_TRANSCRIPT_TURN_MAX = 2000
_TRANSCRIPT_MAX = 20000


def _history_to_transcript(turns: List[Dict[str, Any]]) -> str:
    """Render text parts of the given turns as a "User:" / "Assistant:"
    transcript. Each turn is truncated, and the whole transcript keeps only
    its most recent characters."""
    lines: List[str] = []
    for turn in turns:
        texts = [
            p["text"] for p in turn.get("parts", [])
            if isinstance(p, dict) and isinstance(p.get("text"), str)
        ]
        body = "\n".join(texts)
        if not body:
            continue
        if len(body) > _TRANSCRIPT_TURN_MAX:
            body = body[:_TRANSCRIPT_TURN_MAX] + "..."
        label = "User" if turn.get("role") == "user" else "Assistant"
        lines.append("{}: {}".format(label, body))
    transcript = "\n\n".join(lines)
    return transcript[-_TRANSCRIPT_MAX:]


def _compact_history(context_turns: int) -> None:
    """Fold turns older than the verbatim window into _summary (issue #42).

    Never raises. The summarizer call runs without a cooldown notifier and
    without tools. Results are applied only if _history still starts with the
    same turn it started with, so a /reset or other change during the call is
    respected. Summaries and transcripts are never logged.
    """
    global _history, _summary
    try:
        if context_turns <= 0 or len(_history) <= 2 * context_turns:
            return
        keep = 2 * max(1, context_turns // 2)
        older = _history[:-keep]
        first = older[0]

        previous = ""
        if _summary:
            previous = "Previous summary:\n" + _summary + "\n\n"
        prompt = (
            _COMPACT_INSTRUCTION + "\n\n" + previous
            + "Conversation to summarize:\n" + _history_to_transcript(older)
        )
        summary_text = ""
        reason = ""
        try:
            response, _model = call_llm(
                [{"role": "user", "parts": [{"text": prompt}]}], allow_tools=False
            )
            parsed = parse_response(response)
            if parsed.blocked:
                reason = "blocked"
            else:
                summary_text = parsed.text.strip()
                if not summary_text:
                    reason = "empty"
        except Exception as exc:
            reason = type(exc).__name__

        if not (_history and _history[0] is first):
            _LOGGER.info("history_compact_discarded reason=history_changed")
            return
        if summary_text:
            _summary = summary_text
            _history = _history[-keep:]
            _LOGGER.info(
                "history_compacted older=%d kept=%d summary_len=%d",
                len(older), keep, len(summary_text),
            )
            return
        _LOGGER.warning("history_compact_failed reason=%s", reason)
        _history = _history[-2 * context_turns:]
    except Exception:
        _LOGGER.warning("history_compact_error", exc_info=False)


def _make_cooldown_notifier(chat_id: int) -> Callable[[int, int, float], None]:
    """Best-effort Telegram notice sent while call_llm() is cooling down
    between whole-chain retry passes. Never recorded into history/context.
    """

    def _notify(attempt: int, max_retries: int, delay: float) -> None:
        try:
            send_message(
                chat_id,
                "⏳ All models failed to respond. Retrying in {}s… ({}/{})".format(
                    int(delay), attempt, max_retries
                ),
            )
        except Exception:
            _LOGGER.debug("Failed to send cooldown notice", exc_info=True)

    return _notify


def _typing_keepalive(chat_id: int, stop: threading.Event) -> None:
    """Send sendChatAction every 4s until stop is set. Runs in a daemon thread."""
    while not stop.wait(4):
        try:
            send_chat_action(chat_id)
        except Exception:
            _LOGGER.debug("sendChatAction failed in keepalive", exc_info=True)


# ---------------------------------------------------------------------------
# Function-call loop limit handling (issue #9): a hard iteration cap and a
# same-call/same-result repeat detector both hand off to a tools-disabled
# wrap-up turn instead of silently dropping the conversation.
# ---------------------------------------------------------------------------

_FC_REPEAT_LIMIT = 3

_FC_WRAPUP_LIMIT_NOTE = (
    "[system] Tool-call budget exhausted ({} iterations). Tools are now disabled. "
    "Using only the tool results gathered so far, give the user your best final answer: "
    "what was done, what was found, and what remains unfinished."
)
_FC_WRAPUP_LOOP_NOTE = (
    "[system] The same tool calls returned the same results {} times in a row, so tool use "
    "has been stopped. Using the results gathered so far, give the user your best final "
    "answer and briefly explain what blocked progress."
)

_FC_LIMIT_NOTICE = "⚠️ Stopped after reaching the tool-call limit ({} calls). Summarizing the results so far."
_FC_LOOP_NOTICE = "⚠️ Stopped: the same tool call repeated {} times in a row."
_FC_NO_TEXT_FALLBACK = "(Could not generate a summary response.)"


def _iteration_signature(calls_and_results: List[Tuple[str, Dict[str, Any], Any]]) -> Tuple[Any, ...]:
    """Order-independent signature of one iteration's (name, args, result)
    triples, so reordered parallel batches still match. Results are included
    on purpose so real polling (same command, changing output) is not
    flagged as a repeat.
    """
    entries = []
    for name, args, result in calls_and_results:
        args_json = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
        result_key = result if isinstance(result, str) else repr(result)
        entries.append((name, args_json, result_key))
    return tuple(sorted(entries))


def _fc_wrapup(
    chat_id: int,
    contents: List[Dict[str, Any]],
    user_turn: Dict[str, Any],
    context_turns: int,
    reason: str,
    n: int,
    last_text: str,
    on_cooldown: Callable[[int, int, float], None],
    history_out: bool = True,
) -> str:
    """Send one tools-disabled final-answer request using the tool results
    gathered so far, then reply and (if any text is produced and history_out
    is True) save history. Never runs tools; never raises. Returns the final
    wrap-up text produced (may be "" if no text was produced).
    """
    if reason == "loop":
        note = _FC_WRAPUP_LOOP_NOTE.format(n)
        notice = _FC_LOOP_NOTICE.format(n)
    else:
        note = _FC_WRAPUP_LIMIT_NOTE.format(n)
        notice = _FC_LIMIT_NOTICE.format(n)

    # contents[-1] is the functionResponse user turn just appended by the
    # caller — a locally-built dict, safe to mutate. Never creates a second
    # consecutive user turn.
    contents[-1]["parts"].append({"text": note})

    final_text = last_text
    finish_reason: Optional[str] = None
    wrapup_model: Optional[str] = None
    try:
        response, wrapup_model = call_llm(contents, on_cooldown=on_cooldown, allow_tools=False)
    except Exception:
        _LOGGER.warning("fc_wrapup_failed reason=%s", reason, exc_info=True)
    else:
        parsed = parse_response(response)
        finish_reason = parsed.finish_reason
        if not parsed.blocked and parsed.text:
            final_text = parsed.text
        _LOGGER.info("fc_wrapup reason=%s model=%s text_len=%d", reason, wrapup_model, len(final_text))

    reply = notice
    if final_text:
        reply += "\n\n" + _markdown_to_html(final_text)
    else:
        reply += "\n\n" + _FC_NO_TEXT_FALLBACK
    if finish_reason == "MAX_TOKENS":
        reply += "\n\n⚠️ Response was truncated at the maximum token limit (MAX_TOKENS)."
    send_message(chat_id, reply)

    if final_text and history_out:
        _history.append(user_turn)
        _history.append({"role": "model", "parts": [{"text": final_text}]})
        _trim_history_pairs(context_turns)

    return final_text


def _run_tool_for_chat(chat_id: int, name: str, args: Dict[str, Any]) -> str:
    """Dispatch a single function call. send_file needs the chat_id (not
    exposed to the model), so it is intercepted here rather than routed
    through the generic run_tool registry. view_file is intercepted earlier,
    in the FC loop itself (before this dispatcher is ever called), since it
    needs the shared per-request media budget rather than just the chat_id.
    manage_schedule is intercepted here too, to surface model-made schedule
    changes in chat (prompt-injection visibility, issue #5)."""
    if name == "send_file":
        try:
            return tg_files.send_file(chat_id, str(args.get("path", "")), args.get("caption") or None)[1]
        except Exception as exc:
            return "Error: {}".format(exc)
    if name == "manage_skill":
        result = run_tool(name, args)
        if isinstance(result, str) and result.startswith("OK:") and not result.startswith("OK: user skills"):
            try:
                send_message(chat_id, "🧩 " + _esc(result))
            except Exception:
                _LOGGER.debug("Failed to send skill change notice", exc_info=True)
        return result
    if name == "propose_mcp_server":
        result = run_tool(name, args)
        match = _PROPOSAL_ID_RE.search(result) if isinstance(result, str) else None
        summary = chat_admin.describe(match.group(1)) if match else None
        if summary is not None:
            try:
                send_message(
                    chat_id,
                    "🔌 " + _esc(summary),
                    reply_markup={"inline_keyboard": [[
                        {"text": "✅ Confirm", "callback_data": "mcp:y:" + match.group(1)},
                        {"text": "✖ Cancel", "callback_data": "mcp:n:" + match.group(1)},
                    ]]},
                )
            except Exception:
                _LOGGER.debug("Failed to send MCP proposal", exc_info=True)
        return result
    if name in ("update_memory", "forget_memory"):
        result = run_tool(name, args)
        if isinstance(result, str) and result.startswith("OK:"):
            try:
                send_message(chat_id, "🧠 " + _esc(result))
            except Exception:
                _LOGGER.debug("Failed to send memory change notice", exc_info=True)
        return result
    if name == "manage_schedule":
        result = run_tool(name, args)
        if isinstance(result, str) and result.startswith("OK:"):
            try:
                send_message(chat_id, "🗓️ " + _esc(result))
            except Exception:
                _LOGGER.debug("Failed to send schedule change notice", exc_info=True)
        return result
    return run_tool(name, args)


def _initial_media_budget(user_turn: Dict[str, Any]) -> Dict[str, Any]:
    """Seed the view_file per-request media budget from any inlineData parts
    already present in this turn's uploads, so view_file tool calls share the
    same MAX_INLINE_ATTACHMENTS / INLINE_MEDIA_MAX_BYTES budget as uploads."""
    count = 0
    total_bytes = 0
    for part in user_turn.get("parts", []):
        inline = part.get("inlineData") if isinstance(part, dict) else None
        if isinstance(inline, dict):
            data = inline.get("data")
            if isinstance(data, str):
                count += 1
                total_bytes += len(data) * 3 // 4
    return {"count": count, "bytes": total_bytes, "seen": set()}


def _run_view_file(args: Dict[str, Any], budget: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    """Resolve and attach a file for the view_file LLM tool, sharing the same
    per-request media budget as uploaded attachments. Never raises; never
    logs file content (caller must not log the returned text either)."""
    try:
        ref, err = tg_files.resolve_view_target(str(args.get("path", "")))
        if err:
            return "Error: " + err, []

        if ref["path"] in budget["seen"]:
            return (
                "{} is already attached earlier in this request; refer to it.".format(ref["name"]),
                [],
            )

        over_bytes = budget["bytes"] + ref["size"] > tg_files.INLINE_MEDIA_MAX_BYTES
        over_count = ref["mode"] == "media" and budget["count"] >= tg_files.MAX_INLINE_ATTACHMENTS
        if over_bytes or over_count:
            return (
                "Error: view_file limit for this request reached (max 5 attachments / 5 MB). "
                "Answer with what you have, or tell the user to ask again in a new message."
            ), []

        part, _placeholder = tg_files.build_attachment_part(ref)

        if "inlineData" not in part:
            budget["bytes"] += ref["size"]
            return part["text"], []

        budget["count"] += 1
        budget["bytes"] += ref["size"]
        budget["seen"].add(ref["path"])
        return (
            "The file {} ({}, {}) is attached after the tool results in this message.".format(
                ref["name"], ref["mime"], tg_files.format_size(ref["size"])
            ),
            [{"text": "[view_file: {}]".format(ref["path"])}, part],
        )
    except Exception as exc:
        return "Error: {}".format(exc), []


def _run_llm_turn(
    chat_id: int,
    contents: List[Dict[str, Any]],
    user_turn: Dict[str, Any],
    context_turns: int,
    history_out: bool = True,
) -> Tuple[str, str]:
    fc_max_loops = settings.get("FC_MAX_LOOPS")
    loop_count = 0
    last_text = ""
    on_cooldown = _make_cooldown_notifier(chat_id)
    budget = _initial_media_budget(user_turn)

    trace: List[str] = []
    prev_sig: Optional[Tuple[Any, ...]] = None
    repeat_count = 0

    while True:
        response, _model = call_llm(contents, on_cooldown=on_cooldown)
        parsed = parse_response(response)

        if parsed.blocked:
            reason = parsed.block_reason or "unknown"
            send_message(chat_id, "⚠️ Response was blocked: {}".format(html.escape(str(reason))))
            return "blocked", ""

        if parsed.text:
            last_text = parsed.text

        if parsed.function_calls:
            if loop_count >= fc_max_loops:
                _LOGGER.warning(
                    "fc_limit_reached loops=%d max=%d pending=%s trace=%s",
                    loop_count, fc_max_loops, [name for name, _ in parsed.function_calls], trace,
                )
                wrapup_text = _fc_wrapup(
                    chat_id, contents, user_turn, context_turns,
                    reason="limit", n=fc_max_loops, last_text=last_text, on_cooldown=on_cooldown,
                    history_out=history_out,
                )
                return "limit", wrapup_text

            contents.append(parsed.raw_content)
            response_parts = []
            extra_parts: List[Dict[str, Any]] = []
            triples: List[Tuple[str, Dict[str, Any], Any]] = []
            for name, args in parsed.function_calls:
                _LOGGER.info("tool_call name=%s args=%r", name, args)
                if name == "view_file":
                    # Never log view_file's result: a text file's content
                    # (or a media attachment note) must not hit the log.
                    result, more_parts = _run_view_file(args, budget)
                    extra_parts.extend(more_parts)
                    _LOGGER.info(
                        "tool_result name=view_file attached=%s len=%d",
                        bool(more_parts), len(result),
                    )
                else:
                    result = _run_tool_for_chat(chat_id, name, args)
                    _LOGGER.info("tool_result name=%s result=%r", name, result[:200] if isinstance(result, str) else result)
                response_parts.append(
                    {"functionResponse": {"name": name, "response": {"output": result}}}
                )
                triples.append((name, args, result))
            # Media parts (from view_file) go after all functionResponses so
            # every call in the batch is answered before any inline data.
            contents.append({"role": "user", "parts": response_parts + extra_parts})
            loop_count += 1

            trace.append(",".join(name for name, _, _ in triples))
            sig = _iteration_signature(triples)
            repeat_count = repeat_count + 1 if sig == prev_sig else 1
            prev_sig = sig

            if repeat_count >= _FC_REPEAT_LIMIT:
                calls_desc = [
                    "{}({})".format(name, json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)[:200])
                    for name, args, _ in triples
                ]
                _LOGGER.warning(
                    "fc_loop_detected loops=%d repeats=%d calls=%s trace=%s",
                    loop_count, repeat_count, calls_desc, trace,
                )
                wrapup_text = _fc_wrapup(
                    chat_id, contents, user_turn, context_turns,
                    reason="loop", n=repeat_count, last_text=last_text, on_cooldown=on_cooldown,
                    history_out=history_out,
                )
                return "loop", wrapup_text
            continue

        if loop_count > 0:
            _LOGGER.info("fc_turn_done loops=%d trace=%s", loop_count, trace)

        reply = _markdown_to_html(parsed.text) if parsed.text else "No response."
        if parsed.finish_reason == "MAX_TOKENS":
            reply += "\n\n⚠️ Response was truncated at the maximum token limit (MAX_TOKENS)."
        send_message(chat_id, reply)

        if history_out:
            _history.append(user_turn)
            _history.append(parsed.raw_content)
            _trim_history_pairs(context_turns)
        return "done", ""


def _handle_llm(
    chat_id: int,
    text: str,
    attachments: Optional[List[Dict[str, Any]]] = None,
    history_in: bool = True,
    history_out: bool = True,
    touch_activity: bool = True,
) -> Tuple[str, str]:
    global _last_activity

    if touch_activity:
        now = time.time()
        idle_minutes = settings.get("IDLE_RESET_MINUTES")
        if idle_minutes and idle_minutes > 0 and _last_activity and (now - _last_activity) > idle_minutes * 60:
            _reset_history()
        _last_activity = now

    context_turns = settings.get("CONTEXT_TURNS")

    refs = attachments or []
    parts: List[Dict[str, Any]] = []
    placeholders: List[str] = []
    if refs:
        mimes = []
        total_bytes = 0
        for ref in refs:
            part, placeholder = tg_files.build_attachment_part(ref)
            parts.append(part)
            placeholders.append(placeholder)
            mimes.append(str(ref.get("mime")))
            total_bytes += ref.get("size") or 0
        _LOGGER.info("attachments n=%d mimes=%s bytes=%d", len(refs), ",".join(mimes), total_bytes)

    user_turn = {"role": "user", "parts": parts + [{"text": text}]}

    send_chat_action(chat_id)

    stop_typing = threading.Event()
    typing_thread = threading.Thread(
        target=_typing_keepalive, args=(chat_id, stop_typing), daemon=True
    )
    typing_thread.start()
    try:
        # Runs after the typing indicator starts: the summarizer call can be slow.
        if history_in:
            _compact_history(context_turns)
        contents = (_trimmed_history(context_turns) if history_in else []) + [user_turn]
        return _run_llm_turn(chat_id, contents, user_turn, context_turns, history_out=history_out)
    except Exception as exc:
        _LOGGER.exception("Error in LLM track")
        send_message(chat_id, "⚠️ An error occurred: {}".format(html.escape(str(exc))))
        return "error", ""
    finally:
        stop_typing.set()
        if placeholders:
            # _history holds this same dict object (appended by _run_llm_turn
            # or _fc_wrapup on success) — mutating "parts" here strips
            # inlineData/text-content from retained history with no other
            # bookkeeping. Harmless if the turn was never saved (error path).
            # FC-loop turns (including view_file media/text parts appended
            # inside _run_llm_turn) live only in the local `contents` list,
            # never in `_history` — only this user_turn ever needs stripping.
            user_turn["parts"] = [{"text": p} for p in placeholders] + [{"text": text}]


def notify_pending_task() -> None:
    """Called once at startup (from __main__) to notify the owner about an
    unfinished task left over from a previous run. Never raises, never
    auto-resumes anything."""
    with _task_lock:
        record = tasks.load_task()
    if record is None:
        return

    user_id = record.get("user_id")
    if user_id is not None and user_id != settings.get("ALLOWED_USER_ID"):
        with _task_lock:
            tasks.delete_task(record["task_id"])
        _LOGGER.warning("Task file owner mismatch; discarding task_id=%s", record["task_id"])
        return

    preview = html.escape(record["prompt"][:80])
    age = tasks.format_age(time.time() - record["created_at"])
    lines = [
        "An unfinished task exists (started {} ago):".format(age),
        "<code>{}</code>".format(preview),
    ]
    if record.get("stop_reason") is None:
        lines.append("It was interrupted before finishing.")
    lines.append("/continue to resume, /discard to drop it. Sending a new request will replace it.")
    message = "\n".join(lines)

    try:
        send_message(record["chat_id"], message)
    except Exception:
        _LOGGER.debug("Failed to send pending task notice", exc_info=True)

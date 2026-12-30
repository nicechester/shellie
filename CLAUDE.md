# Shellie — Project Context

Shellie (formerly "Free Secretary") is a zero-dependency personal Telegram agent:
Python 3.8+ **standard library only** (no pip), targeting macOS / Linux PC /
Raspberry Pi (POSIX only). It replaces OpenClaw. Goals: <30MB RSS, ~0.1s shell
bypass, 24/7 via launchd/systemd.

## Hard rules

1. **Do NOT build, run, or test** — no unittest runs, no `python3 -m src.agent`,
   no lint. Chester verifies on his machine. (Global policy; applies to subagents.)
2. **Stdlib only, Python 3.8 floor.** Every module starts with
   `from __future__ import annotations`. No 3.9+ APIs (no dict `|` merge,
   `str.removeprefix/removesuffix`, `functools.cache`, `zoneinfo`,
   `subprocess process_group=`, `match`). Use `typing.Dict/List/Optional` in
   runtime type expressions; `start_new_session=True` for process groups.
3. **Language:** all docs, code comments, and docstrings in **English**.
   App user-facing string literals (Telegram replies, web UI, logs) in **English**.
   Conversation with Chester in English.
4. **Settings are read at CALL time**, never at import time and never cached in
   module constants. Import-time side effects allowed: path constants +
   `os.makedirs` only (config.py). Final-review greps enforce this.
5. **Never log/render secrets.** TELEGRAM_BOT_TOKEN / GEMINI_API_KEY /
   MCP_SERVERS are masked everywhere (`mask_secret_value`, `mask_token`);
   Gemini key goes in the `x-goog-api-key` header, never URLs; child shells get
   an env with bot/API secrets stripped.

## Architecture (src/agent/)

- `config.py` — path constants (BASE_DIR, MEMORY_DIR/FILE, SKILLS_DIR,
  OFFSET_FILE, SETTINGS_FILE), pure `parse_dotenv()`, re-exports `settings`.
- `settings.py` — `SettingSpec` catalog (**33 keys**) + `SettingsStore`
  singleton: 3 layers (defaults < .env/os.environ read once at startup <
  settings.json overrides), copy-on-write lock-free reads, serialized
  all-or-nothing `update/unset` with per-key prechecks, atomic 0600 persist,
  `on_change` hooks run outside the lock, audit log. Secrets + ALLOWED_USER_ID
  are **web-only** (blocked for actor="telegram"). ⚠️ `SettingSpec.precheck`
  is shared global state on the CATALOG objects — tests must clean up with
  `addCleanup(register_precheck, key, None)`.
- `core/shell.py` — POSIX shell engine: resolution chain (SHELL_PATH `auto` →
  /bin/zsh on darwin → $SHELL → login shell → /bin/sh; `/etc/shells` + X_OK
  validated), `Popen([shell, "-c", cmd], start_new_session=True)` with cwd =
  SHELLIE_WORKSPACE (user workspace, not repo root; separate from config dir),
  timeout → killpg SIGTERM → 2s → SIGKILL, `kill_active()` for SIGTERM handler,
  per-OS PATH augmentation, output = stdout + `[stderr]` + `[exit N]`, truncation,
  quote-repair preflight (`\'`/`\"` over-escape detection via `shell -n` parse
  check, auto-repair candidates, quoting hint appended on syntax errors); `execute_shell_in` (EXIT-trap `$PWD` capture via `__SHELLIE_PWD_FILE` env var, mkstemp 0600 in SHELLIE_HOME, cwd kept on timeout or missing/replaced trap, workspace fallback when the stored dir is gone, POSIX shells only; preflight still runs on the original command).
- `core/memory.py` — core `memory/MEMORY.md` (permanent, never auto-written) +
  dated files `memory/YYYY-MM-DD.md` (append_memory target, one-line entries).
  `read_memory()` injects **core + today only**; older memories are grep-searched
  on demand (hint injected into system prompt).
- `core/facts.py` — keyed profile facts (`facts` table in memory.db, `p<n>` ids, 2000-char cap via FACT_PROFILE_MAX_CHARS) and auto events (`entries` rows with source='auto', `e<n>` ids); `apply_ops` (add/update only), `update`/`forget` (only auto rows; never MEMORY.md), `profile_block()` injected by `build_system_instruction`, `looks_secret()` deny check.
- `core/extraction.py` — FACT_EXTRACTION (off by default): `capture()` appends typed prompts to `memory/prompts/YYYY-MM-DD.jsonl` (0600); daemon thread compiles finished days at 3:00 local (startup catch-up) via `llm.call_single` (FACT_EXTRACTION_MODEL or last chain entry); 3 attempts per day then discard; one 🧠 notice per run. `/memory` lists facts with ids, `/forget <id>` deletes; LLM tools `update_memory` / `forget_memory`.
- `core/updater.py` — `/update` (issue #64): `check()` fetches origin tags and picks the newest `X.Y.Z` tag; `apply(tag)` re-checks, then `git merge --ff-only refs/tags/<tag>` and verifies the on-disk version. Pure git, no Telegram. Refuses dirty tracked files, diverged history, non-git installs. Restart is done by `/restart`'s path in handlers. Bypass command only, never an LLM tool.
- `core/tasks.py` — task-file CRUD: atomic 0600 `current.json` under
  `SHELLIE_HOME/tasks`, single slot, 3-day expiry, corrupt files preserved as
  `.corrupt-*` for debugging.
- `core/scheduler.py` — recurring scheduled prompts: 5-field cron (preferred; DOM/DOW Vixie OR rule when both restricted),
  legacy grammar still accepted (daily/weekdays/weekly/hourly/every with comma-separated times, aligned to local midnight,
  min 15m floor, plus one-shot `at YYYY-MM-DD HH:MM` form; new schedules store cron where exactly equivalent),
  `describe_spec()` plain-English rendering, optional short name (≤60 chars) per entry, pure `next_run()` logic.
  Two files, both atomic 0600 with corrupt-file quarantine: `schedules.json` (version 2, indented, definitions only)
  and `schedule_state.json` (last/next run by id; rewritten on ticks and runs, never the definitions); version 1
  `schedules.json` migrates on load. 20s daemon ticker (`start_ticker(enqueue)`) started from `_run_polling_loop` only,
  save-before-enqueue at-most-once, grace 600s skip-missed (10 min downtime → skipped, never replayed), per-schedule
  inflight dedup via `mark_finished()`. Max 20 schedules; integer ids never reused; expiry is N/A (user-managed).
  `list_entries() -> List[Dict]`, `get_schedule(id)`, `add(spec, prompt, name)`, `update_schedule(id, spec, prompt, name)`,
  `remove(id)`, `set_enabled(id, bool)` return (ok, message) tuples (success messages begin "OK: "); shared plain-text
  `format_list(entries)`. Ticker thread touches only scheduler+settings+_task_queue.put, never Telegram. Calls
  `enqueue_scheduled(entry)` when a prompt is due (posts ⏰ notice, runs independently — never replaces interactive tasks).
  Model-made changes via manage_schedule announced in chat with 🗓️ (prompt-injection visibility). Issue #5.
- `core/llm.py` — `call_llm()` walks the mixed `LLM_MODEL_CHAIN` (`gemini/<m>` and `openai/<m>` entries, read per call; issue #33): per-entry `attempt_model()` from each adapter, pass/cooldown logic here. `core/openai.py` — OpenAI-compatible backend (#13): converts the Gemini-shaped history to chat messages and maps replies back to the Gemini shape, so `parse_response()` is shared; simpler retry (model fallback on 404/408/429/5xx, chain cooldown, no same-model 5xx retries). Gemini key stays required (web search uses it).
- `core/gemini.py` — model-chain fallback (429 / RESOURCE_EXHAUSTED / 5xx /
  transport → next model; snapshot of chain/key/timeouts at call start), plus
  whole-chain retry with cooldown (GEMINI_MAX_RETRIES passes, delay = server
  `retryDelay` hint or exponential backoff from GEMINI_RETRY_BASE_DELAY_SEC,
  capped at 300s; `on_cooldown` callback for caller notification). 5xx same-model
  retry: exponential backoff from `_5XX_RETRY_BASE_SEC=10` (10s/20s/40s),
  `_5XX_MAX_RETRIES=3` attempts before falling back. RPM vs RPD detection:
  QuotaFailure.quotaId "PerDay" → RPD (fall back); otherwise RPM (sleep
  server-hinted delay and retry once, then fall back). `ToolEntry` registry:
  execute_shell (dynamic description) + append_memory + execute_web_search
  (google_search grounding via SEARCH_MODEL) + send_file + view_file + manage_schedule. Skills auto-discovery —
  `skills/*.md` procedure docs only (first non-empty line, `#` stripped, 80 chars;
  README.md and `_`-prefixed files excluded; `_`-prefixed `.py` helpers are called
  from the procedures, never listed); only the one-line summary goes into the system
  prompt, the LLM `cat`s the full .md on demand and follows its steps — `[execution environment]` block
  (OS/arch/shell/cwd, local time in YYYY-MM-DD HH:MM with TZ and UTC offset, computed at call time),
  robust `parse_response()` (multi functionCall parts,
  thought-part skip, blocked/finishReason handling). Live retry state (calling /
  cooldown reason 429_rpm·5xx·transport·chain_cooldown, model, until, attempt)
  is published copy-on-write via `get_retry_status()` for display only; reset to
  idle in `call_llm`'s finally.
- `core/mcp.py` — HTTP MCP client (Streamable HTTP JSON-RPC): initialize →
  tools/list → tools/call, Mcp-Session-Id support, 300s TTL cache invalidated by
  config fingerprint, tools exposed as `mcp_<server>_<tool>`. **No stdio, no
  SSE** (SSE servers skipped with a warning). Configured via MCP_SERVERS key
  (JSON array, secret/web-only).
- `core/mcp_oauth.py` — OAuth code+PKCE login for MCP servers (#25), copy-paste
  flow via `/mcp auth|finish|logout`; tokens in SHELLIE_HOME/mcp_oauth.json
  (0600), bound to the server's url/token_url/client_id; refresh on demand.
  Locks are never held across network calls.
- `telegram/files.py` — attachment detection, filename sanitization, unique-path
  claiming, `save_incoming` to SHELLIE_WORKSPACE root with 0600 + collision
  suffixes, `resolve_send_path` with .env/settings.json blocked, `send_file`,
  `resolve_dir` / `list_dir` (hidden files skipped, dirs-first casefold sort, `LS_MAX_ENTRIES=100`);
  `resolve_mime` / `classify_upload` (media|text|none + reason, NUL sniff first 8KB) /
  `build_attachment_part` (worker-side base64 → camelCase inlineData, unavailable fallback, history placeholder);
  caps `INLINE_MEDIA_MAX_BYTES=5MB` total, `MAX_INLINE_ATTACHMENTS=5`, `INLINE_TEXT_MAX_BYTES=100KB`;
  Telegram limits 20 MB download / 50 MB upload.
- `telegram/client.py` — call-time token URLs, long-poll get_updates (allowed_updates
  now `["message", "callback_query"]`, failures return `{"_status", "_error"}` for backoff),
  `split_message` (4096, `<pre>` continuity, HTML→plain retry), `send_message` with
  optional reply_markup (attached on last chunk only), `edit_message_text` (returns True
  on ok or "message is not modified" 400), `answer_callback_query` (try/except, log at
  DEBUG), get_me/delete_message, `register_prechecks()`, `get_file`/`download_file`/
  `send_document` (multipart, call-time token, masked errors).
- `telegram/handlers.py` — routing: auth (fail-closed; unauthorized = **silent**
  + warn log) → attachments → shell mode if active (every message → execute_shell,
  `!cmd` tolerated, `exit`/`!!`/`/shell` (both toggle)/❌ `s:exit` callback/`/reset` leave; module-global
  `_shell_session` main-thread only; terminal message edited in place, `_TERM_MAX=3800`
  top-trim + single-entry tail hard-trim; session tracks `cwd` (shown in terminal header),
  `cd` persists within session; user command messages deleted best-effort;
  captions ignored while active) → settings commands (`/settings /get /set /unset` + read-only alias `/env` [= `/settings`,
  `/env KEY` = `/get KEY`], excluded from history) → bypass (`!`, `/sh`, `/mem`, `/reset` = context + queue drain,
  `/restart` = process exit, `/queue` = queue status + live Gemini retry/cooldown (remaining seconds, attempt), `/kill` = drain queue
  without history reset, `/systemlog [N]` = tail agent.log last N lines (default
  50, max 500); service-manager detection warns if none; `/file <path>` = send
  file to user, `/browse [path]` = inline-keyboard directory listing (one button per row,
  ≤98 entries + parent `⬆️ ..` row; folders `d:<id>` edit listing in place, files
  `f:<id>` answer callback then send via send_file; callback auth on from.id fail-closed
  SILENT; index map ≤1000 ids referenced from callback_data, ids only increment, cleared
  by `/reset`), `/schedule [add|rm|on|off] ...` = manage recurring prompts (list, add, remove, enable, disable);
  thread-safe `enqueue_scheduled(entry)` callback from ticker (posts ⏰ notice, runs independently no task persistence),
  `/continue` / `/discard` = resume/drop unfinished task from task
  file; `_pending_uploads` (lazy base64 on worker, refs only, max 5, /reset clears,
  media_group_id dedupes no-caption), _QueueItem carries refs, user turn = media parts +
  text, history stripped in place in _handle_llm's finally, task files never contain base64,
  saved to SHELLIE_WORKSPACE) → LLM track (FC loop: `view_file` intercepted — media appended as sibling parts after the functionResponses in the same user turn, per-turn budget 5 parts / 5 MB shared with upload attachments, duplicate paths refused, results not logged, loop turns never retained in history;
  all functionCalls answered in one user-role turn, FC_MAX_LOOPS cap (1–50, default 15) + repeat-loop detection (3 identical call+result iterations) → tools-disabled wrap-up call (toolConfig NONE), turn preserved in history;
  on reaching FC_MAX_LOOPS, auto-continuation up to FC_MAX_CONTINUATIONS times,
  epoch-guarded, task state persisted; CONTEXT_TURNS pairs + IDLE_RESET_MINUTES idle reset). Task queue: LLM messages
  serialized via `queue.Queue` + single worker thread; `_process_llm_item` is
  now a thin wrapper — all retry/cooldown logic lives in `core/llm.py`. Output
  is Telegram HTML.
- `web/` — settings UI on 127.0.0.1 only (hard constant), single-thread
  HTTPServer in one daemon thread (lazy `http.server` import), security gate:
  Host → Origin → Sec-Fetch-Site → (POST: 415/411/413 → parse → CSRF), PRG.
  `WebServerManager.start()/reconcile()/stop()`; port change = start-new-first
  then swap, rollback via actor="system". `shutdown()` always from a separate
  thread. Setup-required mode (D10): missing required keys → web only, polling
  starts when filled. ⚠️ `_notice`/`_pending_old_values` are module globals —
  reset between tests.
- `__main__.py` — POSIX guard, `.shellie.lock` flock single-instance,
  SIGTERM/SIGINT handler (kill_active → web stop → exit 0), offset committed to
  `.update_offset` **before** process_update (at-most-once; prevents /restart
  loop), exponential backoff (1→60s) on poll failures incl. 401/409, token-change
  detection (bot id changed → offset reset).

## Key decisions

D1 fail-closed auth · D2 secrets in .env (600) · D3 Python ≥3.8 (Chester's Mac
is 3.8.2) · D4 offset file, at-most-once · D5 Telegram HTML · D6 context =
N turns + idle reset · D7 chain flash→pro→lite · D8 skills = `.md` procedure docs
the LLM reads and follows; deterministic logic lives in `_`-prefixed helper scripts
that the procedure runs via execute_shell (`manage_skill` creates `.md` only) · D9 settings.json overlay · D10 setup-required mode · D11 web =
no login + Host/Origin/CSRF · D12 launchd + systemd user unit, POSIX only.

## Commands

- Run: `./run.sh` or `PYTHONPATH=. python3 -m src.agent`
- Tests: `PYTHONPATH=. python3 -m unittest discover tests -v`
- Service install: `sh launchd/install.sh` (Darwin→launchd, Linux→systemd user
  unit; Linux boot-start needs `loginctl enable-linger $USER`)

## Status (2026-10-24)

Phases 0–9 all implemented; issue #4 v1+v2 (auto-continuation + task persistence) implemented. Recent changes:
- `GEMINI_TIMEOUT_SEC` default raised 60 → 120s.
- 5xx same-model retry base raised 1s → 10s (10s/20s/40s).
- Redundant flat-60s retry loop in `_process_llm_item` removed; `call_gemini`
  owns all retry/cooldown logic.
- Added `/kill`, `/systemlog [N]` bypass commands; `/reset` now also drains queue.
- `execute_web_search` tool added (google_search grounding via SEARCH_MODEL).
- Workspace directory split: SHELLIE_HOME (~/.shellie/) for config/context;
  SHELLIE_WORKSPACE (~/workspace) for job outputs/generated code; cwd set to
  SHELLIE_WORKSPACE; both configurable via env vars; issue #3.
- `execute_shell` now preflights commands for over-escaped quotes (e.g. `\'`
  inside single quotes): parse-checks via `shell -n`, auto-repairs when a
  candidate rewrite parses cleanly, and otherwise appends a quoting hint to
  the tool result on shell syntax errors, so the model can self-correct
  instead of exhausting the FC loop budget on broken escaping.
- `skills/gws.md` gained a quoting-rules section (no backslash-escaped quotes;
  `'` for single quotes inside JSON; payload files for large JSON) and its
  bad `--json-values '[[\"a\"...]]'` example was fixed (it was teaching the
  model the exact over-escape pattern). New `skills/sheet_from_csv.md` + helper
  `skills/_sheet_from_csv.py`: CSV → new/existing spreadsheet via argv-based gws calls (no shell quoting).
- Issue #4 v1+v2: new `core/tasks.py` (single-slot `current.json` CRUD, atomic
  0600 writes, corrupt-file quarantine, 3-day expiry, `format_age`); handlers
  drive an epoch-guarded auto-continuation chain (`_run_task_chain`) when a turn
  hits FC_MAX_LOOPS — bounded by the new `FC_MAX_CONTINUATIONS` setting (0–5,
  default 2, 22nd key), stopped on repeat-loop/no-progress/error; task file
  created at task start, updated on each wrap-up, deleted on completion or
  `/reset` `/kill` `/discard`; new `/continue` `/discard` bypass commands;
  `notify_pending_task()` on startup asks (never auto-resumes, D4 reasoning);
  continuation prompts are self-contained (embed original request + last
  wrap-up). Tests: tests/test_tasks.py (new), ContinuationTests +
  TaskCommandTests in test_handlers.py, settings boundary tests.
- Issue #16 implemented: Telegram file transfer (upload to SHELLIE_WORKSPACE, `/file`
  bypass command + `send_file` LLM tool, streaming 64KB, no new settings keys);
  `/browse` inline-keyboard UI (callback_query handling added to allowed_updates,
  `answer_callback_query` + `edit_message_text` support).
- Issue #18 implemented: `!!` shell mode with in-place terminal message (s:exit inline button, /reset clears, not persisted).
- Issue #6 implemented — multimodal uploads to Gemini (inlineData media + inline text files, 5MB/5-attachment/100KB caps, no-caption follow-up question, history stripping).
- Issue #22 implemented — `view_file` tool (vision on existing workspace files; #6 history placeholders now point to view_file).
- Issue #5 implemented — scheduled prompts (`/schedule` bypass commands, `manage_schedule` LLM tool, recurring daily/weekdays/weekly/hourly/every with comma time lists, min 15m, aligned to local midnight; per-schedule inflight dedup, save-before-enqueue, 10min grace skip-missed; ticker only touches scheduler+settings+queue.put, never Telegram; ⏰ notice on run start; daily/weekdays/weekly add to history, interval results are not).
- Issue #13 implemented: OpenAI-compatible LLM backend support (`core/openai.py`).
- Issue #33 implemented: mixed `LLM_MODEL_CHAIN` fallback across Gemini and OpenAI-compatible models.
- Issue #25 implemented: MCP OAuth (code + PKCE) via `/mcp auth|finish|logout`, tokens in `SHELLIE_HOME/mcp_oauth.json`; prompt-driven MCP/skill setup with Telegram Confirm for MCP changes.
- Issue #39 implemented: version shown at startup and in `/help`, `/settings`, `/env`, `/get` (`src/agent/version.py`); bumped to 1.1.0, then 1.1.1 in the #25 release.
- Issue #45 implemented (PR #47): `manage_skill` creates `.md` skills only; existing `.py` skills can still be updated.
- Issue #46 (in progress, branch `issue-46-migrate-py-skills`): repo skills migrated to `.md` — `sample_skill.py` removed, `sheet_from_csv` / `slides_create` now `.md` skills with `_`-prefixed helpers. User skills in `~/.shellie/skills/` are migrated on Chester's machine.
- Issue #42 implemented: `IDLE_RESET_MINUTES` default 30 → 1440 (24h); history over 2×`CONTEXT_TURNS` is auto-compacted into a rolling summary (tools-off LLM call, falls back to plain trimming on failure); hard history cap `min(4×CONTEXT_TURNS, 200)`.

Outstanding:
1. Chester: run tests + acceptance playbook (PR #47 and the #46 changes are untested).
2. Open decision: whether to migrate OpenClaw data (memories/settings).
3. Chester: migrate user `.py` skills in `~/.shellie/skills/` to `.md` (#46).

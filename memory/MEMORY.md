# MEMORY.md — Shellie core long-term memory

This file is the core (permanent) memory: user-curated rules and facts. It is injected in full on every LLM call.

Dated memories live in a database, not in this file:
- `append_memory` saves a dated entry when the user explicitly asks to remember something. It never writes to this file.
- Today's dated entries are injected on every call. Older entries are found only with `recall_memory(query)`.

- The agent's name is Shellie.
- Answer in the language of the prompt (Korean prompt → Korean answer, English prompt → English answer, etc.)

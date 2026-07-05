# Groundhog — Build Handoff

_Last updated: 2026-06-29_

## Status

Full **lean** build scaffolded and **verified offline**. The single
`groundhog` CLI runs end-to-end with the LLM and Cognee calls faked. Live
runs against real services are **not yet done** — they need credentials and
a Cueberry checkout (see [What's left](#whats-left)).

This directory is **not yet a git repo**.

## What got built

All seven build-plan steps are implemented.

| Module | Step | What it does |
|---|---|---|
| `src/groundhog/gitwalker.py` | 1 | Walks git history → `Commit` records. Cheap `--numstat` oversized-diff skip (>500 changed lines → flagged, diff never fetched). `--no-merges`. |
| `src/groundhog/extract.py` | 2 | OpenRouter (default `google/gemini-2.5-flash`), one call per eligible commit → `correction` / `choice` / `none`. LLM only judges (type/decision/outcome); `source`/`files_touched`/`date` are stamped from git. Stdlib `urllib` HTTP call (no LLM SDK); injectable completer for tests. |
| `src/groundhog/ingest.py` + `memstore.py` | 3 | Batch extraction across history → reviewable `extracted_memories.json` + the file→records path index. |
| `src/groundhog/cognee_client.py` | 4 | `remember` / `recall` over Cognee Cloud — only these two ops. `self_improvement=False` keeps Improve out of scope. Lazy `cognee` import. Single dataset. |
| `src/groundhog/hook.py` | 5 | PreToolUse: parse stdin → deterministic path-match gate → build NL query → Cognee `recall` → differentiated `additionalContext`. Never blocks. Falls back to local record text if recall fails. |
| `src/groundhog/cli.py` | — | `ingest` / `remember` / `hook` subcommands, each with `--dry-run`. |
| `claude-hook-settings.example.json` | 6 | PreToolUse hook snippet (fires on `Edit\|Write\|MultiEdit`, no path scoping). |
| `README.md` | 7 | Setup, env vars, run order, demo-readiness checklist. |
| `tests/test_pipeline.py` | — | 4 offline tests (fake LLM + recall). |

## Key design decisions (as implemented)

- **Per-commit** extraction — not author+day or PR grouping. Cueberry is
  solo-committer with no merge commits, so each commit is the unit.
- **Oversized skip** measured via `--numstat` (which also yields
  `files_touched`); the full patch is fetched only for under-threshold
  commits, so a 600-line lockfile commit never loads its diff.
- **LLM judges, git stamps.** `files_touched` must be real — it's the hook
  gate — so it comes from git, never the model.
- **Two types, differentiated framing:** `correction` → `⚠️` ("tried before,
  broke"), `choice` → `ℹ️` ("already decided, here's why").
- **Gate then recall.** The path-match gate (edited path `endswith` a stored
  relative path) decides *whether* to query; Cognee `recall` decides *what*
  to surface. Recall failure → local fallback so the demo still fires.
- **Scope discipline:** only `remember` + `recall`. Multi-repo registry,
  incremental ingest, dataset picker, semantic gating, and `improve`/`forget`
  are **cut** — do not reintroduce unless asked.

## How it's verified

`python tests/test_pipeline.py` → **4/4 pass** (fully offline). Covers:
walker oversized-skip, extraction dropping `none` + stamping git fields,
`parse_response` rejecting bad JSON/types/empty decisions and tolerating
fenced JSON, and the hook gate + ⚠️/ℹ️ framing + silent-when-no-match.

Also confirmed manually: `compileall` clean; `groundhog ingest --dry-run`
prints the commit table; `remember --dry-run` prints formatted records;
`hook` reads real CLI stdin and resolves `GROUNDHOG_MEMORIES`; missing
OpenRouter key exits cleanly (code 2).

## What's left

Everything remaining needs things absent from this environment:

1. A **Cueberry checkout** to walk.
2. **`OPENROUTER_API_KEY`** for real extraction (optional `OPENROUTER_MODEL`,
   default `google/gemini-2.5-flash`). Copy `.env.example` → `.env`.
3. **Cognee Cloud creds**: `COGNEE_API_URL`, `COGNEE_API_KEY`.
4. SDKs: `pip install cognee` (extraction uses stdlib `urllib`, no LLM SDK).

Then, the live run:

```bash
pip install -e .
groundhog ingest --repo /path/to/cueberry --dry-run     # sanity-check the walk
groundhog ingest --repo /path/to/cueberry --limit 20    # sample quality first
groundhog ingest --repo /path/to/cueberry               # full -> extracted_memories.json
#   >>> EYEBALL extracted_memories.json HERE <<<
groundhog remember --dry-run
groundhog remember                                      # bulk-write to Cognee Cloud
# merge claude-hook-settings.example.json into Cueberry's .claude/settings.json
# then do one real Edit on the demo file and confirm the warning fires
```

## Open items

- **Lock the demo incident/file** — candidate is the RabbitMQ consumer
  reconnection issue; not finalized.
- **`git init`** this folder — nothing is version-controlled yet.
- **Tune the 500-line threshold** if a full Cueberry walk filters something
  obviously important or lets through obvious noise.
- The exact `cognee.serve` / `recall` return shapes are grounded from docs
  but not exercised live — `cognee_client.py` isolates them in one place;
  `_stringify_recall` is defensive about the return type.

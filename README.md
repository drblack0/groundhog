# Groundhog

A memory layer for coding agents. Groundhog mines a repo's **real git
history** for past technical decisions — bug fixes and deliberate
architecture choices — and surfaces them automatically to Claude Code via a
`PreToolUse` hook, right before the agent edits a file tied to one of those
past decisions. The goal: stop an agent from silently repeating a mistake
that was already made and fixed once, or re-deciding something already
settled.

Built for the WeMakeDevs × Cognee hackathon. Cognee Cloud is the memory
backend. Lean, single-repo build.

## How it works

Two phases, one CLI (`groundhog`):

**Ingestion (offline, pre-baked).** Walk the repo commit-by-commit →
classify each commit with Gemini 2.5 Flash into `correction` / `choice` /
`none` → collect the real ones into a reviewable JSON file → bulk-write into
Cognee Cloud with `remember`.

**Live hook.** On every `Edit`/`Write`, a deterministic path-match gate
checks whether the edited file appears in any stored memory's
`files_touched`. On a hit, it builds a natural-language query and runs
Cognee `recall`, then prints a differentiated, **informational-only** note
(never blocks):

- `correction` → `⚠️` "this was tried before and caused a problem"
- `choice` → `ℹ️` "this was already decided, here's why"

## Install

```bash
pip install -e .              # core + console script. Extraction uses OpenRouter
                              # over stdlib urllib, so no LLM SDK is needed.
pip install cognee fastembed  # memory backend + local embeddings
```

`fastembed` runs the embedding model locally via ONNX — no server, no API
key, no GPU. The model itself (~90 MB for `all-MiniLM-L6-v2`) downloads and
caches automatically on the first `remember`/`hook` call; there's no separate
download step.

## Environment

Copy `.env.example` to `.env` and fill it in:

```bash
cp .env.example .env
```

The CLI auto-loads `.env` (via `python-dotenv`) from the working directory or
any parent — no `source`/`export` needed. Variables already set in your shell
take precedence over the file.

| Variable | Used by | Purpose |
|---|---|---|
| `OPENROUTER_API_KEY` | `ingest` | OpenRouter key for extraction (`sk-or-...`) |
| `OPENROUTER_MODEL` | `ingest` | Model slug (default `google/gemini-2.5-flash`) |
| `OPENROUTER_BASE_URL` | `ingest` | Optional API base override |
| `GROUNDHOG_DATASET` | `remember`, `hook` | Cognee dataset name (default `groundhog`) |
| `GROUNDHOG_MEMORIES` | `ingest`, `remember`, `hook` | Path to the intermediate file (default `./extracted_memories.json`) |

### Memory backend: local Cognee (default, recommended)

Run Cognee fully local — no cloud account. **Leave `COGNEE_API_URL` /
`COGNEE_API_KEY` unset** and configure Cognee's own LLM + embedding providers:
OpenRouter for the LLM, FastEmbed for embeddings (both shipped in
`.env.example`).

| Variable | Purpose |
|---|---|
| `LLM_PROVIDER="custom"` | Use a LiteLLM-prefixed custom model |
| `LLM_MODEL="openrouter/google/gemini-2.5-flash"` | Cognee's graph-extraction LLM |
| `LLM_ENDPOINT="https://openrouter.ai/api/v1"` | OpenRouter base |
| `LLM_API_KEY="sk-or-..."` | OpenRouter key (same one is fine) |
| `EMBEDDING_PROVIDER="fastembed"` | Local, in-process embeddings |
| `EMBEDDING_MODEL="sentence-transformers/all-MiniLM-L6-v2"` | Default FastEmbed model |
| `EMBEDDING_DIMENSIONS=384` | Must match the model |
| `EMBEDDING_MAX_TOKENS=256` | Must match the model |

### Memory backend: Cognee Cloud (alternative)

Set `COGNEE_API_URL` and `COGNEE_API_KEY` (`ck_...`) instead, and the `LLM_*`
/ `EMBEDDING_*` vars are not needed — the managed instance handles both.

## Run order

```bash
# 1. Sanity-check the walk (no LLM, no keys needed):
groundhog ingest --repo /path/to/cueberry --dry-run

# 2. Sample extraction quality on a few commits first:
groundhog ingest --repo /path/to/cueberry --limit 20

# 3. Full extraction -> writes extracted_memories.json:
groundhog ingest --repo /path/to/cueberry

#    >>> EYEBALL extracted_memories.json HERE before writing to the cloud <<<

# 4. Preview, then bulk-write into Cognee Cloud:
groundhog remember --dry-run
groundhog remember

# 5. Wire the hook into the DEMO repo's .claude/settings.json
#    (see claude-hook-settings.example.json), then test an edit.
```

### Wiring the hook

Merge `claude-hook-settings.example.json` into the **demo repo's**
`.claude/settings.json` (Cueberry's, not Groundhog's). It fires
`groundhog hook` on `Edit|Write|MultiEdit` with no path scoping — all
filtering lives inside the hook. `groundhog` must be on `PATH` and
`extracted_memories.json` reachable (or set `GROUNDHOG_MEMORIES`).

The hook needs the local `extracted_memories.json` for the path-match gate,
so keep it alongside the demo repo (or point `GROUNDHOG_MEMORIES` at it).
If Cognee `recall` fails or returns nothing, the hook falls back to the
locally stored record text — so it still fires during a demo even if the
cloud round-trip hiccups.

## CLI

```
groundhog ingest   --repo PATH [--out FILE] [--limit N] [--max-diff-lines 500] [--dry-run]
groundhog remember [--in FILE] [--dataset NAME] [--dry-run]
groundhog hook     [--memories FILE]      # reads a tool-call payload on stdin
```

## Layout

```
src/groundhog/
  gitwalker.py     # walk git history -> Commit records, oversized-diff skip
  extract.py       # Gemini 2.5 Flash extraction (correction|choice|none)
  ingest.py        # batch extraction -> reviewable JSON
  memstore.py      # the intermediate file + path index
  cognee_client.py # remember() / recall() over Cognee Cloud (only these two ops)
  hook.py          # PreToolUse gate + recall + differentiated output
  cli.py           # argparse entrypoint
tests/test_pipeline.py   # offline, fakes the LLM + recall
```

## Tests

```bash
python tests/test_pipeline.py     # or: python -m pytest tests/
```

Fully offline — Gemini and Cognee are injected as fakes.

## Scope

Only Cognee's `remember` (write) and `recall` (read) are used. `improve` and
`forget` are out of scope — `remember` is called with
`self_improvement=False` so no Improve pass runs. Multi-repo support,
incremental ingestion, and semantic relevance *gating* are also out of scope
for this build.

## End-to-end / demo readiness

Steps 1–2 and the hook gate are verified offline (`tests/`). The full
end-to-end run requires things not present in this environment:

- a **Cueberry checkout** to walk,
- a **Gemini API key** for real extraction,
- **Cognee Cloud credentials** for `remember` / `recall`.

Before the live demo: run the full ingest, review `extracted_memories.json`,
`remember` it, wire the hook into Cueberry's `.claude/settings.json`, and do
one real `Edit` on the demo file (candidate: the RabbitMQ consumer
reconnection incident) to confirm the warning fires.

## Disclaimer

This project was built using [Claude Code](https://claude.com/claude-code),
Anthropic's agentic coding tool.

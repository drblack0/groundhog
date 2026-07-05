"""Step 5: the PreToolUse hook.

Claude Code invokes ``groundhog hook`` before every ``Edit``/``Write`` tool
call, piping a JSON payload on stdin. This module:

1. Pulls the target file path(s) out of the payload.
2. Runs the **deterministic path-match gate** against the locally stored
   ``files_touched`` index. No semantics here — predictable and fast.
3. On a gate hit, builds a natural-language query and **genuinely exercises
   Cognee recall** to fetch the relevant past decision(s).
4. Prints a **differentiated, informational-only** note: ``⚠️`` for
   corrections (this was tried and didn't work), ``ℹ️`` for choices (this
   was already decided, here's why). Never blocks the tool call.

The note is emitted as a PreToolUse ``additionalContext`` JSON object so
Claude Code injects it into the model's context. Exit is always 0 with no
permission decision, so the tool call proceeds normally.

If Cognee is unreachable or returns nothing, we fall back to the locally
stored record text — so the hook still surfaces the memory (important for a
live demo) even when the cloud round-trip fails.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Optional

from groundhog.memstore import build_path_index, default_memories_path, load_memories

# Tool inputs that carry a single file path under these keys.
_PATH_KEYS = ("file_path", "filePath", "path", "notebook_path")


def _read_payload(stdin_text: str) -> dict:
    try:
        return json.loads(stdin_text) if stdin_text.strip() else {}
    except json.JSONDecodeError:
        return {}


def extract_target_paths(payload: dict) -> list[str]:
    """Pull file path(s) from a Claude Code tool-call payload.

    Handles Edit/Write/MultiEdit shapes. Returns absolute-or-relative paths
    exactly as given by Claude Code.
    """
    tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
    paths: list[str] = []
    for key in _PATH_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val:
            paths.append(val)
    # MultiEdit / batched edits: list of edits each possibly carrying a path.
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for edit in edits:
            if isinstance(edit, dict):
                for key in _PATH_KEYS:
                    val = edit.get(key)
                    if isinstance(val, str) and val:
                        paths.append(val)
    return paths


def _gate(paths: list[str], index: dict[str, list[dict]]) -> list[dict]:
    """Deterministic path-match gate.

    A stored record matches if an edited path ends with the record's stored
    file path (handles absolute Claude paths vs. repo-relative stored paths).
    Returns the de-duplicated list of matching records.
    """
    matched: list[dict] = []
    seen: set[str] = set()
    for stored_path, records in index.items():
        for p in paths:
            norm = p.replace("\\", "/")
            if norm == stored_path or norm.endswith("/" + stored_path):
                for rec in records:
                    key = f"{rec.get('source')}::{stored_path}"
                    if key not in seen:
                        seen.add(key)
                        matched.append(rec)
                break
    return matched


def build_recall_query(paths: list[str], matched: list[dict]) -> str:
    """Construct the natural-language query handed to Cognee recall."""
    files = ", ".join(sorted({os.path.basename(p) for p in paths}))
    return (
        f"What past technical decisions, corrections, or pitfalls relate to "
        f"changes in {files}? Summarize what was tried, what failed, and what "
        f"was decided."
    )


def _try_recall(query: str) -> Optional[str]:
    """Run Cognee recall; return its text, or None on any failure."""
    try:
        from groundhog.cognee_client import CogneeClient

        text = CogneeClient().recall(query)
        return text or None
    except Exception:
        # Hook must never break the tool call. Fall back to local records.
        return None


def _local_fallback(matched: list[dict]) -> str:
    parts = []
    for rec in matched:
        line = rec["decision"]
        if rec.get("outcome"):
            line += f" — {rec['outcome']}"
        parts.append(f"({rec.get('source', '?')}) {line}")
    return "\n".join(parts)


def render_note(matched: list[dict], recall_text: Optional[str]) -> str:
    """Build the differentiated, type-aware note.

    Corrections dominate the framing when present (higher signal: "this was
    tried and broke"); otherwise it's an FYI about a prior choice.
    """
    has_correction = any(r["type"] == "correction" for r in matched)
    body = recall_text or _local_fallback(matched)

    if has_correction:
        header = (
            "⚠️ Groundhog — past correction relevant to this file. Something "
            "like this was tried before and caused a problem; check before "
            "repeating it:"
        )
    else:
        header = (
            "ℹ️ Groundhog — past decision relevant to this file. This was "
            "already decided here; context:"
        )
    return f"{header}\n{body}"


def render_user_message(
    paths: list[str], matched: list[dict], recall_text: Optional[str]
) -> str:
    """A short, user-facing line confirming a memory was hit.

    Unlike :func:`render_note` (which feeds the model via ``additionalContext``
    and is invisible to the user), this is surfaced through ``systemMessage`` so
    the user sees that Groundhog matched and which backend answered. Names the
    file(s) being *edited*, not every file in the matched memories.
    """
    has_correction = any(r["type"] == "correction" for r in matched)
    icon, kind = ("⚠️", "correction") if has_correction else ("ℹ️", "decision")
    n = len(matched)
    noun = "memory" if n == 1 else "memories"
    backend = "Cognee recall" if recall_text else "local memory (recall empty)"
    files = ", ".join(sorted({os.path.basename(p) for p in paths}))
    return f"{icon} Groundhog: {backend} hit — {n} past {kind}-related {noun} for {files}."


def _emit_context(note: str, user_message: Optional[str] = None) -> None:
    """Print the PreToolUse hook JSON (non-blocking).

    ``additionalContext`` goes to the model; ``systemMessage`` is shown to the
    user so they can see when a Cognee memory is surfaced.
    """
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": note,
        }
    }
    if user_message:
        out["systemMessage"] = user_message
    print(json.dumps(out))


def run_hook(
    stdin_text: str,
    *,
    memories_path: Optional[str] = None,
    recall_fn=None,
) -> int:
    """Entry point. Always returns 0 — the hook never blocks a tool call.

    `recall_fn` is injectable for testing; defaults to the real Cognee call.
    """
    payload = _read_payload(stdin_text)
    paths = extract_target_paths(payload)
    if not paths:
        return 0

    path = memories_path or default_memories_path()
    if not os.path.exists(path):
        return 0
    try:
        records = load_memories(path)
    except (json.JSONDecodeError, OSError):
        return 0

    matched = _gate(paths, build_path_index(records))
    if not matched:
        return 0  # gate closed — stay silent

    query = build_recall_query(paths, matched)
    recall = (recall_fn or _try_recall)(query)
    _emit_context(
        render_note(matched, recall), render_user_message(paths, matched, recall)
    )
    return 0

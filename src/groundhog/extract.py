"""Step 2: extract a structured decision record from a single commit.

One LLM call per (non-oversized) commit, via OpenRouter's OpenAI-compatible
chat-completions API. The model is asked to classify the commit into one of
three buckets and, when it's a real decision, describe it:

* ``correction`` — something was tried, it caused a problem, and it was
  fixed by switching to a different approach.
* ``choice`` — a deliberate decision that was never reverted.
* ``none`` — no decision-shaped content (formatting, routine feature add,
  dependency bump, etc.). These are dropped.

Design notes:

* **The LLM only judges and describes** (``type``, ``decision``,
  ``outcome``). The fields the hook depends on — ``source``,
  ``files_touched``, ``date`` — are filled deterministically from the git
  commit, never from the model. ``files_touched`` in particular is the
  hook's path-match gate, so it must come from git, not a hallucination.

* **Offline seam.** The OpenRouter call is injected as a ``complete_fn``
  taking a prompt string and returning the model's raw text. Tests (and dry
  runs) pass a fake; production passes :func:`openrouter_completer`. The HTTP
  call uses only the standard library (``urllib``), so no SDK install is
  needed for a live run.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import asdict
from typing import Callable, Optional

from groundhog.gitwalker import Commit

# Default model on OpenRouter. Override with the OPENROUTER_MODEL env var.
OPENROUTER_MODEL = "google/gemini-2.5-flash"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# A function that takes a prompt and returns the model's raw text response.
Completer = Callable[[str], str]

_VALID_TYPES = {"correction", "choice"}

PROMPT_TEMPLATE = """\
You are analyzing a single git commit to decide whether it records a durable \
*technical decision* worth remembering for future engineers working in this \
repository.

Classify the commit into exactly one of:

- "correction": something was tried or in place, it caused a concrete problem \
(bug, outage, regression, bad behavior), and this commit fixes it by switching \
to a different approach. The lesson is "the old way doesn't work here".
- "choice": a deliberate architecture / library / design decision that was \
made on purpose and not later reverted. The lesson is "this was decided, and \
why".
- "none": no durable decision. Pure formatting, comments, version bumps, \
routine feature additions with no debugging story, trivial renames, etc.

Be conservative: when in doubt between a real decision and "none", choose \
"none". Most commits are "none".

Return ONLY a JSON object, no markdown fences, with this shape:

{{
  "type": "correction" | "choice" | "none",
  "decision": "one or two sentences: what was decided or changed",
  "outcome": "one or two sentences: what problem it solved / why it matters"
}}

For "none", set "decision" and "outcome" to empty strings.

--- COMMIT MESSAGE ---
{message}

--- DIFF ---
{diff}
"""

# Keep prompts bounded even for in-threshold commits.
_MAX_DIFF_CHARS = 24_000


def build_prompt(commit: Commit) -> str:
    """Render the extraction prompt for one commit."""
    diff = commit.diff or ""
    if len(diff) > _MAX_DIFF_CHARS:
        diff = diff[:_MAX_DIFF_CHARS] + "\n…[diff truncated]…"
    return PROMPT_TEMPLATE.format(message=commit.message, diff=diff)


def _strip_json(text: str) -> str:
    """Best-effort strip of markdown fences / surrounding prose."""
    text = text.strip()
    if text.startswith("```"):
        # ```json\n...\n```  ->  ...
        text = text.split("\n", 1)[-1] if "\n" in text else text
        if text.endswith("```"):
            text = text[: -len("```")]
        text = text.strip()
        if text.startswith("json"):
            text = text[len("json"):].strip()
    # If there's leading/trailing prose, grab the outermost object.
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    return text


def parse_response(text: str, commit: Commit) -> Optional[dict]:
    """Turn a raw model response into a memory record, or None.

    Returns None when the commit is "none", the JSON can't be parsed, or the
    declared type is invalid — in all those cases the commit simply isn't
    remembered. The deterministic fields are stamped from the commit here.
    """
    try:
        obj = json.loads(_strip_json(text))
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None

    decision_type = str(obj.get("type", "")).strip().lower()
    if decision_type not in _VALID_TYPES:
        return None

    decision = str(obj.get("decision", "")).strip()
    outcome = str(obj.get("outcome", "")).strip()
    if not decision:
        return None

    return {
        "type": decision_type,
        "decision": decision,
        "outcome": outcome,
        # Deterministic, from git — never the model:
        "source": commit.sha,
        "files_touched": list(commit.files_touched),
        "date": commit.short_date,
    }


def extract_decision(commit: Commit, complete_fn: Completer) -> Optional[dict]:
    """Extract a memory record from one commit, or None.

    Oversized commits are skipped without an LLM call (their diff was never
    fetched). The caller is expected to honor this too, but we guard here so
    the function is safe to call on any commit.
    """
    if commit.oversized or not commit.diff:
        return None
    raw = complete_fn(build_prompt(commit))
    return parse_response(raw, commit)


def openrouter_completer(
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    timeout: float = 60.0,
) -> Completer:
    """Build a `Completer` backed by OpenRouter's chat-completions API.

    Uses only the standard library (``urllib``), so a live run needs no SDK
    install. Reads config from the environment when not passed:

    * ``OPENROUTER_API_KEY`` — required (``sk-or-...``).
    * ``OPENROUTER_MODEL`` — model slug (default ``google/gemini-2.5-flash``).
    * ``OPENROUTER_BASE_URL`` — override the API base (default OpenRouter).
    """
    api_key = api_key or os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        raise RuntimeError(
            "No OpenRouter API key. Set OPENROUTER_API_KEY (or pass api_key=...)."
        )
    model = model or os.environ.get("OPENROUTER_MODEL") or OPENROUTER_MODEL
    base_url = (
        base_url or os.environ.get("OPENROUTER_BASE_URL") or OPENROUTER_BASE_URL
    )
    endpoint = base_url.rstrip("/") + "/chat/completions"

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        # Optional attribution headers OpenRouter recommends.
        "HTTP-Referer": "https://github.com/groundhog",
        "X-Title": "groundhog",
    }

    def complete(prompt: str) -> str:
        body = json.dumps(
            {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.0,
                "response_format": {"type": "json_object"},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            endpoint, data=body, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:  # pragma: no cover - net-dependent
            detail = exc.read().decode("utf-8", "replace")
            raise RuntimeError(
                f"OpenRouter request failed ({exc.code}): {detail}"
            ) from exc
        except urllib.error.URLError as exc:  # pragma: no cover - net-dependent
            raise RuntimeError(f"OpenRouter request failed: {exc.reason}") from exc

        try:
            return payload["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(
                f"Unexpected OpenRouter response shape: {payload!r}"
            ) from exc

    return complete


# Convenience for callers that want to serialize a Commit alongside results
# during debugging.
def commit_summary(commit: Commit) -> dict:
    d = asdict(commit)
    d.pop("diff", None)  # too large / noisy for summaries
    return d

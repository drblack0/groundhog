"""Step 3: batch extraction across a repo's full history.

Walks every commit, runs extraction on the eligible ones, and collects the
non-empty results into the intermediate file for human review. Deliberately
*does not* write to Cognee — that's a separate, post-review step
(``groundhog remember``) so the extracted set can be eyeballed first.
"""

from __future__ import annotations

import sys
from typing import Callable, Optional

from groundhog.extract import Completer, extract_decision
from groundhog.gitwalker import DEFAULT_MAX_DIFF_LINES, walk_commits
from groundhog.memstore import save_memories


def run_extraction(
    repo: str,
    complete_fn: Completer,
    *,
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
    limit: Optional[int] = None,
    progress: Optional[Callable[[str], None]] = None,
) -> list[dict]:
    """Walk `repo` and return extracted memory records.

    `limit` caps how many *eligible* (non-oversized) commits are sent to the
    LLM — useful for sampling quality before a full run. `progress` is called
    with a status line per eligible commit.
    """
    def emit(msg: str) -> None:
        if progress:
            progress(msg)

    records: list[dict] = []
    walked = oversized = eligible = 0

    for commit in walk_commits(repo, max_diff_lines=max_diff_lines):
        walked += 1
        if commit.oversized:
            oversized += 1
            continue
        if limit is not None and eligible >= limit:
            continue
        eligible += 1

        record = extract_decision(commit, complete_fn)
        subject = commit.message.splitlines()[0] if commit.message else ""
        if record:
            records.append(record)
            tag = record["type"].upper()
            emit(f"[{eligible:>4}] {commit.sha}  +{tag:<10} {subject[:56]}")
        else:
            emit(f"[{eligible:>4}] {commit.sha}   -none       {subject[:56]}")

    emit(
        f"\nWalked {walked} commits — {eligible} eligible, "
        f"{oversized} skipped (large) — extracted {len(records)} memories."
    )
    return records


def run_ingest(
    repo: str,
    out_path: str,
    complete_fn: Completer,
    *,
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
    limit: Optional[int] = None,
) -> list[dict]:
    """Full step-3 run: extract, then write the intermediate file."""
    records = run_extraction(
        repo,
        complete_fn,
        max_diff_lines=max_diff_lines,
        limit=limit,
        progress=lambda m: print(m, file=sys.stderr),
    )
    save_memories(out_path, records, repo=repo)
    print(f"Wrote {len(records)} memories to {out_path}", file=sys.stderr)
    return records

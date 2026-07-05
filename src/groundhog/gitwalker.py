"""Walk a repository's git history into structured per-commit records.

This is step 1 of the ingestion pipeline. It turns `git log` into an
iterable of `Commit` objects carrying everything the extraction step needs:
the commit message, the diff, the SHA, the date, and the list of files
touched.

Two deliberate design points from the build plan:

* **Per-commit granularity.** One `Commit` per git commit, no grouping by
  day or PR. Cueberry is a solo-committer repo with no merge commits, so
  each commit is already a coherent unit.

* **Oversized-diff skip.** Commits whose diff exceeds a line threshold
  (~500 by default) are flagged `oversized` and have their `diff` left as
  `None`. Large diffs here are far more likely to be lockfiles / generated
  code than a real "decision" commit, so the extraction step skips them
  entirely rather than truncating. We detect size cheaply via `--numstat`
  (which also gives us `files_touched`) and only fetch the full patch for
  commits that pass the threshold — so we never load a huge diff into
  memory just to discard it.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field

# Field separator for `git show -s --format=...`. Uses the ASCII unit
# separator (0x1f), which will not appear in commit metadata, so we can
# split the formatted output unambiguously even when messages contain
# newlines, tabs, etc.
_FS = "\x1f"

DEFAULT_MAX_DIFF_LINES = 500


@dataclass
class Commit:
    """A single commit, ready for (or excluded from) extraction."""

    sha: str  # short hash, e.g. "a1b2c3d"
    full_sha: str
    date: str  # committer date, ISO-8601 (e.g. "2026-06-29T21:59:00+00:00")
    message: str  # full commit message (subject + body)
    files_touched: list[str] = field(default_factory=list)
    diff: str | None = None  # None when oversized (not fetched)
    diff_line_count: int = 0  # insertions + deletions across all files
    oversized: bool = False

    @property
    def short_date(self) -> str:
        """The date portion only (YYYY-MM-DD)."""
        return self.date[:10]


class GitError(RuntimeError):
    """A git invocation failed."""


def _git(repo_path: str, *args: str) -> str:
    """Run a git command in `repo_path` and return stdout as text."""
    proc = subprocess.run(
        ["git", "-C", repo_path, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        cmd = " ".join(["git", "-C", repo_path, *args])
        raise GitError(f"`{cmd}` failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def is_git_repo(repo_path: str) -> bool:
    """True if `repo_path` is inside a git work tree."""
    try:
        return _git(repo_path, "rev-parse", "--is-inside-work-tree").strip() == "true"
    except GitError:
        return False


def list_shas(repo_path: str, *, newest_first: bool = True) -> list[str]:
    """Return all (non-merge) commit SHAs in the repo.

    Order doesn't matter for correctness; newest-first is the git default.
    Merges are excluded — Cueberry has none, but this keeps the walk clean
    on any repo by avoiding ambiguous multi-parent diffs.
    """
    args = ["log", "--no-merges", "--format=%H"]
    if not newest_first:
        args.append("--reverse")
    out = _git(repo_path, *args)
    return [line for line in out.splitlines() if line]


def _read_meta(repo_path: str, sha: str) -> tuple[str, str, str]:
    """Return (short_sha, iso_date, message) for one commit."""
    fmt = f"%h{_FS}%cI{_FS}%B"
    out = _git(repo_path, "show", "-s", f"--format={fmt}", sha)
    short, date, message = out.split(_FS, 2)
    return short.strip(), date.strip(), message.strip()


def _read_numstat(repo_path: str, sha: str) -> tuple[list[str], int]:
    """Return (files_touched, total_changed_lines) for one commit.

    `--numstat` emits one line per file: ``<added>\\t<deleted>\\t<path>``.
    Binary files report added/deleted as ``-``; those contribute 0 to the
    line count but still count as a touched file.
    """
    out = _git(repo_path, "show", "--format=", "--numstat", sha)
    files: list[str] = []
    total = 0
    for line in out.splitlines():
        if not line.strip():
            continue
        added, deleted, path = line.split("\t", 2)
        files.append(path)
        if added != "-":
            total += int(added)
        if deleted != "-":
            total += int(deleted)
    return files, total


def _read_patch(repo_path: str, sha: str) -> str:
    """Return the full diff for one commit (no commit header)."""
    return _git(repo_path, "show", "--format=", "--patch", "--no-color", sha).strip()


def get_commit(
    repo_path: str,
    sha: str,
    *,
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
) -> Commit:
    """Build a `Commit` for one SHA, applying the oversized-diff skip.

    The full patch is fetched only when the commit is under the threshold,
    so oversized commits cost just two cheap metadata calls.
    """
    short, date, message = _read_meta(repo_path, sha)
    files, total = _read_numstat(repo_path, sha)
    oversized = total > max_diff_lines
    diff = None if oversized else _read_patch(repo_path, sha)
    return Commit(
        sha=short,
        full_sha=sha,
        date=date,
        message=message,
        files_touched=files,
        diff=diff,
        diff_line_count=total,
        oversized=oversized,
    )


def walk_commits(
    repo_path: str,
    *,
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
    newest_first: bool = True,
):
    """Yield a `Commit` for every commit in `repo_path`.

    Oversized commits are still yielded (with `diff=None`,
    `oversized=True`) so callers can count/report them; the extraction
    step is responsible for skipping the LLM call on those.
    """
    if not is_git_repo(repo_path):
        raise GitError(f"{repo_path!r} is not a git repository")
    for sha in list_shas(repo_path, newest_first=newest_first):
        yield get_commit(repo_path, sha, max_diff_lines=max_diff_lines)

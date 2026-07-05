"""The `groundhog` command-line entrypoint.

Subcommands:

* ``groundhog ingest``   — walk a repo, extract decision records via Gemini,
  write the reviewable intermediate file (``extracted_memories.json``).
* ``groundhog remember`` — bulk-write the reviewed intermediate file into
  Cognee Cloud.
* ``groundhog hook``     — PreToolUse hook; reads a tool-call payload on
  stdin and surfaces matching past decisions.

The ingest/remember split is intentional: the extracted set is meant to be
eyeballed on disk before anything is written to the cloud.
"""

from __future__ import annotations

import argparse
import sys

from groundhog import __version__
from groundhog.gitwalker import DEFAULT_MAX_DIFF_LINES, GitError, walk_commits
from groundhog.memstore import default_memories_path


def _cmd_ingest(args: argparse.Namespace) -> int:
    # Dry run: just walk and show what the extractor *would* see. No LLM,
    # no API key needed — useful for sanity-checking the walk + skip logic.
    if args.dry_run:
        try:
            commits = list(walk_commits(args.repo, max_diff_lines=args.max_diff_lines))
        except GitError as exc:
            print(f"groundhog: {exc}", file=sys.stderr)
            return 1
        oversized = [c for c in commits if c.oversized]
        eligible = [c for c in commits if not c.oversized]
        print(f"Repo:            {args.repo}")
        print(f"Commits walked:  {len(commits)}")
        print(f"Eligible:        {len(eligible)}  (diff ≤ {args.max_diff_lines} lines)")
        print(f"Skipped (large): {len(oversized)}")
        for c in commits:
            flag = "SKIP " if c.oversized else "     "
            subject = c.message.splitlines()[0] if c.message else ""
            print(
                f"{flag}{c.sha}  {c.short_date}  "
                f"{c.diff_line_count:>5}L  {len(c.files_touched):>3}f  {subject[:60]}"
            )
        return 0

    # Real run: needs OpenRouter.
    from groundhog.extract import openrouter_completer
    from groundhog.ingest import run_ingest

    try:
        complete_fn = openrouter_completer()
    except RuntimeError as exc:
        print(f"groundhog: {exc}", file=sys.stderr)
        return 2
    try:
        run_ingest(
            args.repo,
            args.out,
            complete_fn,
            max_diff_lines=args.max_diff_lines,
            limit=args.limit,
        )
    except GitError as exc:
        print(f"groundhog: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_remember(args: argparse.Namespace) -> int:
    from groundhog.memstore import load_memories

    try:
        records = load_memories(args.infile)
    except (OSError, ValueError) as exc:
        print(f"groundhog: cannot read {args.infile}: {exc}", file=sys.stderr)
        return 1

    print(f"Loaded {len(records)} memories from {args.infile}", file=sys.stderr)
    if args.dry_run:
        from groundhog.cognee_client import _format_record

        for rec in records:
            print("-" * 60)
            print(_format_record(rec))
        print("-" * 60)
        print(f"[dry-run] would write {len(records)} memories to Cognee", file=sys.stderr)
        return 0

    from groundhog.cognee_client import CogneeClient

    client = CogneeClient(dataset=args.dataset) if args.dataset else CogneeClient()
    try:
        written = client.remember_records(records)
    except RuntimeError as exc:
        print(f"groundhog: {exc}", file=sys.stderr)
        return 2
    print(f"Wrote {written} memories to Cognee dataset '{client.dataset}'", file=sys.stderr)
    return 0


def _cmd_hook(args: argparse.Namespace) -> int:
    from groundhog.hook import run_hook

    stdin_text = sys.stdin.read()
    return run_hook(stdin_text, memories_path=args.memories)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="groundhog",
        description=(
            "A git-history memory layer for coding agents. Mines past "
            "technical decisions and surfaces them to Claude Code."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # ingest -----------------------------------------------------------------
    ingest = sub.add_parser(
        "ingest", help="Walk a repo and extract decision records to a JSON file."
    )
    ingest.add_argument("--repo", required=True, help="Path to the git repo to ingest.")
    ingest.add_argument(
        "--out",
        default=default_memories_path(),
        help="Intermediate file to write (default: extracted_memories.json).",
    )
    ingest.add_argument(
        "--max-diff-lines",
        type=int,
        default=DEFAULT_MAX_DIFF_LINES,
        help=f"Skip commits with diffs over this many lines (default: {DEFAULT_MAX_DIFF_LINES}).",
    )
    ingest.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Cap eligible commits sent to the LLM (for sampling quality).",
    )
    ingest.add_argument(
        "--dry-run",
        action="store_true",
        help="Walk and print the commit table only; no LLM call, no API key needed.",
    )
    ingest.set_defaults(func=_cmd_ingest)

    # remember ---------------------------------------------------------------
    remember = sub.add_parser(
        "remember", help="Bulk-write a reviewed intermediate file into Cognee Cloud."
    )
    remember.add_argument(
        "--in",
        dest="infile",
        default=default_memories_path(),
        help="Intermediate file to read (default: extracted_memories.json).",
    )
    remember.add_argument(
        "--dataset", default=None, help="Cognee dataset name (default: $GROUNDHOG_DATASET or 'groundhog')."
    )
    remember.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be written to Cognee; make no network calls.",
    )
    remember.set_defaults(func=_cmd_remember)

    # hook -------------------------------------------------------------------
    hook = sub.add_parser(
        "hook", help="PreToolUse hook entrypoint (reads a tool-call payload on stdin)."
    )
    hook.add_argument(
        "--memories",
        default=None,
        help="Path to the memories file (default: $GROUNDHOG_MEMORIES or ./extracted_memories.json).",
    )
    hook.set_defaults(func=_cmd_hook)

    return parser


def _load_dotenv() -> None:
    """Load a local ``.env`` into the process environment, if present.

    Uses ``python-dotenv`` when installed; a missing package or missing file
    is a silent no-op so the CLI still works without either. Real environment
    variables already set take precedence over ``.env`` (``override=False``).
    """
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return
    load_dotenv(find_dotenv(usecwd=True), override=False)


def main(argv: list[str] | None = None) -> int:
    _load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

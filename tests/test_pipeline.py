"""Offline tests for the Groundhog pipeline.

No network, no API keys: the Gemini call and Cognee recall are injected as
fakes. Runnable two ways:

    python -m pytest tests/
    python tests/test_pipeline.py     # plain self-runner, no pytest needed
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from groundhog import hook
from groundhog.extract import parse_response
from groundhog.gitwalker import Commit, walk_commits
from groundhog.ingest import run_extraction
from groundhog.memstore import build_path_index, load_memories, save_memories


def _make_repo(path: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def git(*args):
        subprocess.run(["git", "-C", path, *args], check=True,
                       env=env, capture_output=True)

    subprocess.run(["git", "init", "-q", path], check=True, capture_output=True)
    with open(os.path.join(path, "consumer.py"), "w") as fh:
        fh.write("def connect():\n    pass\n")
    git("add", "-A"); git("commit", "-qm", "fix: reconnect consumer with retry loop")
    with open(os.path.join(path, "big.txt"), "w") as fh:
        fh.write("\n".join(str(i) for i in range(600)))
    git("add", "-A"); git("commit", "-qm", "chore: generated big file")


def _fake_gemini(prompt: str) -> str:
    if "reconnect consumer" in prompt:
        return json.dumps({"type": "correction",
                           "decision": "Switched to a retry-with-backoff reconnect loop.",
                           "outcome": "Consumer survives broker disconnects."})
    return json.dumps({"type": "none", "decision": "", "outcome": ""})


def test_walker_skips_oversized():
    with tempfile.TemporaryDirectory() as d:
        _make_repo(d)
        commits = list(walk_commits(d, max_diff_lines=500))
        oversized = [c for c in commits if c.oversized]
        assert len(commits) == 2
        assert len(oversized) == 1 and oversized[0].diff is None
        assert "big.txt" in oversized[0].files_touched


def test_extraction_drops_none_and_stamps_git_fields():
    with tempfile.TemporaryDirectory() as d:
        _make_repo(d)
        records = run_extraction(d, _fake_gemini)
        assert len(records) == 1
        rec = records[0]
        assert rec["type"] == "correction"
        assert rec["files_touched"] == ["consumer.py"]   # from git, not the LLM
        assert rec["date"] and rec["source"]


def test_parse_response_rejects_bad_type_and_empty_decision():
    c = Commit(sha="x", full_sha="x", date="2026-01-01", message="m",
               files_touched=["a"], diff="d", diff_line_count=1)
    assert parse_response('{"type":"bogus","decision":"d"}', c) is None
    assert parse_response('{"type":"choice","decision":""}', c) is None
    assert parse_response('not json', c) is None
    ok = parse_response('```json\n{"type":"choice","decision":"d","outcome":"o"}\n```', c)
    assert ok and ok["type"] == "choice"  # fenced JSON tolerated


def _run_hook_capture(payload: dict, path: str, recall_fn) -> str:
    buf = io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        rc = hook.run_hook(json.dumps(payload), memories_path=path, recall_fn=recall_fn)
    finally:
        sys.stdout = old
    assert rc == 0
    return buf.getvalue()


def test_hook_gate_and_framing():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "mem.json")
        save_memories(path, [
            {"type": "correction", "decision": "retry loop", "outcome": "stable",
             "source": "c0a", "files_touched": ["consumer.py"], "date": "2026-01-01"},
            {"type": "choice", "decision": "use Postgres", "outcome": "txns",
             "source": "dead", "files_touched": ["config.py"], "date": "2026-01-01"},
        ], repo="x")

        # Gate hit on absolute path -> correction framing, uses recall text.
        out = _run_hook_capture(
            {"tool_input": {"file_path": "/abs/repo/consumer.py"}},
            path, recall_fn=lambda q: "RECALLED")
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert ctx.startswith("⚠️") and "RECALLED" in ctx

        # Choice framing, recall fails -> local fallback.
        out = _run_hook_capture(
            {"tool_input": {"file_path": "/abs/repo/config.py"}},
            path, recall_fn=lambda q: None)
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert ctx.startswith("ℹ️") and "Postgres" in ctx

        # Gate closed -> silent.
        out = _run_hook_capture(
            {"tool_input": {"file_path": "/abs/repo/unrelated.py"}},
            path, recall_fn=lambda q: "NOPE")
        assert out == ""


def _main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  {t.__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_main())

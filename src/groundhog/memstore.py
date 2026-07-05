"""The local intermediate memory file and its path index.

`extracted_memories.json` is the reviewable artifact produced by
``groundhog ingest`` (step 3) and consumed by both ``groundhog remember``
(the Cognee write, step 4) and ``groundhog hook`` (the path-match gate,
step 5).

Shape on disk:

    {
      "repo": "<path>",
      "generated_at": "<iso>",
      "memories": [ { ...record... }, ... ]
    }

Each record is the schema produced by :mod:`groundhog.extract`.
"""

from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import datetime, timezone

DEFAULT_MEMORIES_FILENAME = "extracted_memories.json"


def default_memories_path() -> str:
    """Resolve where the intermediate file lives.

    ``GROUNDHOG_MEMORIES`` wins; otherwise ``extracted_memories.json`` in the
    current working directory. The hook relies on this so it can find the
    index without extra flags.
    """
    return os.environ.get("GROUNDHOG_MEMORIES") or DEFAULT_MEMORIES_FILENAME


def save_memories(path: str, records: list[dict], *, repo: str) -> None:
    payload = {
        "repo": repo,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "memories": records,
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def load_memories(path: str) -> list[dict]:
    """Load the records list. Tolerates a bare list for convenience."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, list):
        return data
    return data.get("memories", [])


def build_path_index(records: list[dict]) -> dict[str, list[dict]]:
    """Map each touched file path to the records that touched it.

    This is the hook's deterministic relevance gate: an edited file is
    "interesting" iff it appears as a key here.
    """
    index: dict[str, list[dict]] = defaultdict(list)
    for rec in records:
        for path in rec.get("files_touched", []):
            index[path].append(rec)
    return dict(index)

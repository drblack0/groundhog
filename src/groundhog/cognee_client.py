"""Thin wrapper around the two Cognee Cloud ops Groundhog uses.

Only ``remember`` (ingestion write) and ``recall`` (hook-time retrieval).
``improve`` and ``forget`` are out of scope — note that we explicitly pass
``self_improvement=False`` to ``remember`` so Cognee does *not* kick off an
Improve pass on our behalf.

The Cognee SDK is async and imported lazily, so the rest of the package
(git walk, extraction, dry runs) works without ``cognee`` installed. The
single place that talks to Cognee is isolated here behind a small sync
surface: :class:`CogneeClient`.

Cloud auth comes from env:

* ``COGNEE_API_URL``  — your managed instance, e.g. ``https://x.cognee.ai``
* ``COGNEE_API_KEY``  — ``ck_...``

Single dataset by design (``GROUNDHOG_DATASET``, default ``groundhog``); no
multi-repo registry or dataset picker.
"""

from __future__ import annotations

import asyncio
import os
from typing import Optional

DEFAULT_DATASET = os.environ.get("GROUNDHOG_DATASET", "groundhog")


def _format_record(record: dict) -> str:
    """Render one extracted memory as the text we store in Cognee.

    We store a compact natural-language statement (not raw JSON) so Cognee's
    graph extraction has prose to work with, while still embedding the
    structured anchors (type, source SHA, files) so recall can surface them.
    """
    kind = "Past correction" if record["type"] == "correction" else "Past decision"
    files = ", ".join(record.get("files_touched", []))
    lines = [
        f"{kind} in this repository.",
        f"Decision: {record['decision']}",
    ]
    if record.get("outcome"):
        lines.append(f"Outcome: {record['outcome']}")
    lines.append(f"Commit: {record.get('source', '?')} ({record.get('date', '?')})")
    if files:
        lines.append(f"Files: {files}")
    return "\n".join(lines)


class CogneeClient:
    """Sync facade over the async Cognee Cloud SDK."""

    def __init__(
        self,
        *,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        dataset: str = DEFAULT_DATASET,
    ) -> None:
        self.api_url = api_url or os.environ.get("COGNEE_API_URL")
        self.api_key = api_key or os.environ.get("COGNEE_API_KEY")
        self.dataset = dataset
        self._served = False

    def _cognee(self):
        """Import cognee lazily and point it at the cloud instance once."""
        try:
            import cognee
        except ImportError as exc:  # pragma: no cover - env-dependent
            raise RuntimeError(
                "cognee is not installed. `pip install cognee`."
            ) from exc
        if not self._served and self.api_url and self.api_key:
            # Route all SDK calls to the managed cloud instance.
            asyncio.get_event_loop().run_until_complete(
                cognee.serve(url=self.api_url, api_key=self.api_key)
            )
            self._served = True
        return cognee

    # -- remember -----------------------------------------------------------

    def remember_records(self, records: list[dict]) -> int:
        """Bulk-write extracted memory records into the dataset.

        Returns the number of records written. Each record is stored as one
        permanent memory tagged with a node-set for its type, so recall can
        distinguish corrections from choices.
        """
        cognee = self._cognee()

        async def _run() -> int:
            written = 0
            for rec in records:
                await cognee.remember(
                    _format_record(rec),
                    dataset_name=self.dataset,
                    node_set=[f"groundhog:{rec['type']}"],
                    self_improvement=False,  # Improve is out of scope.
                )
                written += 1
            return written

        return asyncio.get_event_loop().run_until_complete(_run())

    # -- recall -------------------------------------------------------------

    def recall(self, query_text: str) -> str:
        """Run a semantic recall against the dataset; return result text."""
        cognee = self._cognee()

        async def _run():
            return await cognee.recall(query_text=query_text, datasets=[self.dataset])

        result = asyncio.get_event_loop().run_until_complete(_run())
        return _stringify_recall(result)


def _stringify_recall(result) -> str:
    """Normalize whatever recall returns into displayable text."""
    if result is None:
        return ""
    if isinstance(result, str):
        return result.strip()
    if isinstance(result, (list, tuple)):
        parts = [_stringify_recall(r) for r in result]
        return "\n".join(p for p in parts if p)
    # dict-ish or object: try common fields, else str().
    for attr in ("text", "answer", "content"):
        val = result.get(attr) if isinstance(result, dict) else getattr(result, attr, None)
        if val:
            return str(val).strip()
    return str(result).strip()

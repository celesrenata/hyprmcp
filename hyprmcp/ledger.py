"""Change ledger: persistent rolling history of reversible mutations.

Records state-mutating tool invocations with enough metadata to reverse each
change, so an agent (or the user) can undo what was done. Inspired by the
change-ledger design from the retired ``ii-desktop-mcp`` branch, adapted to
hyprmcp's synchronous, typed-error architecture.

Design notes:

- Entries live in a single JSON file under ``$XDG_STATE_HOME/hyprmcp`` (or
  ``~/.local/state/hyprmcp``). FIFO eviction keeps the file bounded.
- Corrupt JSON is backed up to ``.bak`` and the ledger starts fresh rather
  than crashing the server.
- Rollbacks are never recorded as new entries (undoing an undo would be
  surprising).
- Every mutating tool that supports rollback records an entry *before* the
  mutation is attempted, capturing the previous state needed to reverse it.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MAX_ENTRIES = 50


def _default_ledger_path() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME", "~/.local/state")
    return Path(state_home).expanduser() / "hyprmcp" / "change-ledger.json"


@dataclass
class ChangeEntry:
    """A single record in the change ledger.

    Attributes:
        id: Unique UUID4 identifier for the entry.
        timestamp: ISO 8601 timestamp (UTC) of when the change was recorded.
        tool_name: Name of the tool that mutated state.
        params: Parameters passed to the tool (for context / replay).
        previous_state: State captured before the mutation, sufficient to
            reverse it. Shape depends on ``tool_name``.
        description: Human-readable summary of the change.
        reversible: Whether an inverse operation is known for this entry.
    """

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    tool_name: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    previous_state: dict[str, Any] = field(default_factory=dict)
    description: str = ""
    reversible: bool = True


class ChangeLedger:
    """Persistent rolling history of reversible changes.

    Persists entries to a JSON file. Enforces ``MAX_ENTRIES`` with FIFO
    eviction (oldest entries removed when capacity exceeded).
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or _default_ledger_path()

    @property
    def path(self) -> Path:
        return self._path

    def record(
        self,
        tool_name: str,
        params: dict[str, Any],
        previous_state: dict[str, Any],
        description: str,
        reversible: bool = True,
    ) -> str:
        """Record a change entry and return its UUID."""
        entry = ChangeEntry(
            tool_name=tool_name,
            params=params,
            previous_state=previous_state,
            description=description,
            reversible=reversible,
        )
        entries = self._load()
        entries.append(entry)
        if len(entries) > MAX_ENTRIES:
            entries = entries[-MAX_ENTRIES:]
        self._save(entries)
        return entry.id

    def entries(self) -> list[ChangeEntry]:
        """Return all entries, newest first."""
        return list(reversed(self._load()))

    def get(self, entry_id: str) -> ChangeEntry | None:
        for entry in self._load():
            if entry.id == entry_id:
                return entry
        return None

    def remove(self, entry_id: str) -> bool:
        entries = self._load()
        kept = [e for e in entries if e.id != entry_id]
        if len(kept) == len(entries):
            return False
        self._save(kept)
        return True

    def remove_many(self, entry_ids: list[str]) -> None:
        ids = set(entry_ids)
        self._save([e for e in self._load() if e.id not in ids])

    # -- persistence ---------------------------------------------------------

    def _load(self) -> list[ChangeEntry]:
        if not self._path.exists():
            return []
        try:
            raw = self._path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise TypeError(f"expected dict at top level, got {type(data).__name__}")
            entries_data = data.get("entries", [])
            if not isinstance(entries_data, list):
                raise TypeError("entries must be a list")
            return [
                ChangeEntry(
                    id=e.get("id", str(uuid.uuid4())),
                    timestamp=e.get("timestamp", ""),
                    tool_name=e.get("tool_name", ""),
                    params=e.get("params", {}) or {},
                    previous_state=e.get("previous_state", {}) or {},
                    description=e.get("description", ""),
                    reversible=e.get("reversible", True),
                )
                for e in entries_data
                if isinstance(e, dict)
            ]
        except (
            json.JSONDecodeError,
            TypeError,
            KeyError,
            AttributeError,
            UnicodeDecodeError,
            ValueError,
        ) as exc:
            bak = self._path.with_suffix(".json.bak")
            logger.warning(
                "Corrupt change ledger at %s (%s). Backing up to %s and starting fresh.",
                self._path,
                exc,
                bak,
            )
            try:
                self._path.rename(bak)
            except OSError as rename_err:
                logger.warning("Failed to rename corrupt ledger: %s", rename_err)
            return []

    def _save(self, entries: list[ChangeEntry]) -> None:
        os.makedirs(self._path.parent, exist_ok=True)
        data = {"entries": [asdict(e) for e in entries]}
        # Atomic write: temp file + rename.
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._path)


# Module-level default ledger.
ledger = ChangeLedger()
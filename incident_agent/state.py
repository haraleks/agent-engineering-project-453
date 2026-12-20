"""Локальное состояние инцидента между запусками."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .contracts import Refusal
from .journal import write_atomically

IDENTITY = ("repository", "incidentKey", "release")


class State:
    def __init__(self, path: str, identity: dict[str, str]) -> None:
        self.path = Path(path)
        self.identity = identity
        self.saved = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except OSError, ValueError:
            raise Refusal("STATE_INVALID", "cannot read statePath") from None
        if not isinstance(saved, dict):
            raise Refusal("STATE_INVALID", "statePath must contain an object")
        if any(saved.get(name) != self.identity[name] for name in IDENTITY):
            raise Refusal("STATE_INPUT_MISMATCH")
        return saved

    def save(self, stage: str, base_sha: str, publication: dict[str, Any]) -> None:
        """Прежние поля публикации сохраняются, чтобы повтор не потерял ссылку на PR."""
        self.saved = {
            **self.identity,
            "stage": stage,
            "baseSha": base_sha,
            "updatedAt": datetime.now(UTC).isoformat(),
            "publication": {**self._previous(publication), **publication},
        }
        write_atomically(self.path, self.saved)

    def _previous(self, publication: dict[str, Any]) -> dict[str, Any]:
        """Результат CI относится к одному проверенному состоянию и не накапливается."""
        previous = self.saved.get("publication", {})
        if "ciStatus" not in publication:
            return previous
        return {name: value for name, value in previous.items() if name != "ciDetail"}

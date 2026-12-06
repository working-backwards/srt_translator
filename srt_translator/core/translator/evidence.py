"""Writes rejected model replies and non-clean attempts as JSON run artifacts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class EvidenceRecorder:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._count = 0

    def record(self, label: str, payload: dict[str, Any]) -> str:
        """Write one evidence file and return its path. Raises OSError on failure."""
        self.root.mkdir(parents=True, exist_ok=True)
        self._count += 1
        path = self.root / f"{self._count:04d}-{label}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(path)

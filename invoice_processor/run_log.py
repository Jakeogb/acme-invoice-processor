"""Saved records of each run.

logs/audit.jsonl       one line per step, added as it happens
logs/results/*.json    the full outcome of each invoice
"""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from .models import Event, Result


class RunLog:
    """Records one invoice. Opened before processing, so a log that can't be
    written stops the run before any money moves."""

    def __init__(self, folder: str | Path, source_file: str):
        self._folder = Path(folder)
        self._source_file = source_file
        started = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        self.run_id = f"{started}-{uuid.uuid4().hex[:6]}"
        (self._folder / "results").mkdir(parents=True, exist_ok=True)
        self.write(Event(stage="start", message=f"Processing {source_file}"))

    def write(self, event: Event) -> None:
        line = {
            "at": event.at.isoformat(timespec="milliseconds"),
            "run_id": self.run_id,
            "file": self._source_file,
            "stage": event.stage,
            "model": event.model,
            "message": event.message,
        }
        with open(self._folder / "audit.jsonl", "a", encoding="utf-8") as file:
            file.write(json.dumps(line, ensure_ascii=False) + "\n")

    def save_result(self, result: Result) -> Path:
        path = self._folder / "results" / f"{self.run_id}_{Path(self._source_file).stem}.json"
        path.write_text(json.dumps(as_record(result), indent=2, ensure_ascii=False), "utf-8")
        return path


def as_record(result: Result) -> dict:
    """The result as plain data, without repeating the whole document."""
    return result.model_dump(mode="json", exclude={"invoice": {"source_text"}})

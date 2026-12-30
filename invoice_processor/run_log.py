"""Saved records of each run.

logs/audit.jsonl       one line per step, added as it happens
logs/results/*.json    the full outcome of each invoice
logs/originals/*       a copy of each file as it arrived
"""

import json
import shutil
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from .database import match_key
from .models import Decision, Event, Result
from .workflow import InvoiceWorkflow


_AUDIT_LOCK = threading.Lock()  # several invoices share the audit file


def write_audit(folder: Path, run_id: str, source_file: str, event: Event) -> None:
    line = {
        "at": event.at.isoformat(timespec="milliseconds"),
        "run_id": run_id,
        "file": source_file,
        "stage": event.stage,
        "model": event.model,
        "message": event.message,
    }
    with _AUDIT_LOCK, open(folder / "audit.jsonl", "a", encoding="utf-8") as file:
        file.write(json.dumps(line, ensure_ascii=False) + "\n")


def _save(path: Path, record: dict) -> None:
    # Renamed into place, so nobody reads a half-written result.
    unfinished = path.with_suffix(".tmp")
    unfinished.write_text(json.dumps(record, indent=2, ensure_ascii=False), "utf-8")
    unfinished.replace(path)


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
        write_audit(self._folder, self.run_id, self._source_file, event)

    def save_result(self, result: Result) -> Path:
        path = self._folder / "results" / f"{self.run_id}_{Path(self._source_file).stem}.json"
        _save(path, as_record(result))
        return path


def as_record(result: Result) -> dict:
    """The result as plain data, without repeating the whole document."""
    record = result.model_dump(mode="json", exclude={"invoice": {"source_text"}})
    return {**record, "next_steps": result.next_steps(), "marks": result.marks()}


def process_and_log(
    workflow: InvoiceWorkflow,
    file: Path,
    folder: str | Path,
    on_event: Callable[[Event], None] | None = None,
) -> tuple[Result, Path]:
    """Process one invoice, recording each step before anyone is shown it."""
    log = RunLog(folder, file.name)

    def report(event: Event) -> None:
        log.write(event)
        if on_event:
            on_event(event)

    try:
        originals = Path(folder) / "originals"
        originals.mkdir(exist_ok=True)
        shutil.copyfile(file, originals / f"{log.run_id}{file.suffix.lower()}")
        result = workflow.process(file, on_event=report)
    except Exception as error:
        log.write(Event(stage="error", message=repr(error)))
        raise
    return result, log.save_result(result)


def original_file(folder: str | Path, run_id: str) -> Path | None:
    """The copy kept for this run, if there is one."""
    for path in (Path(folder) / "originals").glob("*"):
        if path.stem == run_id:
            return path
    return None


def saved_results(folder: str | Path) -> list[dict]:
    """Every saved result, newest first, each with the run's id."""
    records = []
    for path in (Path(folder) / "results").glob("*.json"):
        try:
            record = json.loads(path.read_text("utf-8"))
            record["finished_at"] = record["events"][-1]["at"]
        except (ValueError, KeyError, IndexError):
            continue  # not one of ours, or cut short
        records.append({**record, "run_id": path.name.split("_")[0]})
    return sorted(records, key=lambda r: r["finished_at"], reverse=True)


def update_result(folder: str | Path, run_id: str, changes: dict) -> dict:
    """Change one saved result, such as when a person settles a hold."""
    for path in (Path(folder) / "results").glob("*.json"):
        if path.name.split("_")[0] == run_id:
            record = json.loads(path.read_text("utf-8")) | changes
            _save(path, record)
            return record
    raise FileNotFoundError(f"No saved result for {run_id}")


def latest_with(records: list[dict], decision: Decision) -> list[dict]:
    """Invoices whose latest result is this decision. Expects newest first."""
    latest: dict[tuple, dict] = {}
    for record in records:
        invoice = record["invoice"] or {}
        if invoice.get("invoice_number"):
            key = (
                match_key(invoice.get("vendor") or ""),
                invoice["invoice_number"],
                invoice.get("revision"),
            )
        else:
            key = (record["source_file"],)
        latest.setdefault(key, record)
    return [r for r in latest.values() if r["decision"] == decision]


def archive_results(folder: str | Path) -> None:
    """Set saved results aside, without deleting them, for a fresh start."""
    results = Path(folder) / "results"
    if results.is_dir():
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
        results.rename(results.with_name(f"results-until-{stamp}"))

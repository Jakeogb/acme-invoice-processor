"""The invoice desk: one queue for uploads and the inbox folder.

Several invoices are checked at once, but files with the same invoice number take
turns. The first is settled before the next, so a copy is seen as a copy.

The inbox folder stands in for Acme's invoice email. Files saved there are
picked up and processed without anyone clicking, then moved to inbox/checked.
"""

import logging
import shutil
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .agents import Agents, OfflineAgents
from .config import DEFAULT_SETTINGS
from .database import Database
from .models import Event, Invoice
from .readers import SUPPORTED_TYPES, quick_look
from .run_log import archive_results, process_and_log
from .workflow import InvoiceWorkflow

log = logging.getLogger(__name__)

RECENT = 30  # finished jobs the page can still ask about


@dataclass
class Job:
    path: Path
    origin: str  # "upload" or "inbox"
    temporary: bool = False  # our own copy, to delete afterwards
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "waiting"  # then "checking", "done" or "failed"
    preview: Invoice | None = None  # a quick reading to show until it is checked
    events: list[Event] = field(default_factory=list)
    started: float | None = None
    run_id: str | None = None

    @property
    def key(self) -> str:
        return (self.preview and self.preview.invoice_number) or self.id

    def as_record(self) -> dict:
        preview = self.preview and self.preview.model_dump(mode="json", exclude={"source_text"})
        return {
            "id": self.id,
            "source_file": self.path.name,
            "origin": self.origin,
            "status": self.status,
            "invoice": preview,
            "events": [e.model_dump(mode="json") for e in self.events],
            "seconds": int(time.monotonic() - self.started) if self.started else 0,
            "run_id": self.run_id,
        }


class InvoiceDesk:
    """Checks a few invoices at once, in the order they arrive."""

    def __init__(
        self,
        database: Database,
        log_dir: str | Path,
        as_of: date | None = None,
        agents: Agents | None = None,
        inbox: str | Path | None = None,
    ):
        self._database = database
        self._log_dir = Path(log_dir)
        self._as_of = as_of
        self._agents = agents or OfflineAgents()
        self.inbox = Path(inbox) if inbox else None
        self.unsupported: list[str] = []  # inbox files we can't read
        self._waiting: deque[Job] = deque()
        self._current: list[Job] = []
        self._finished: deque[Job] = deque(maxlen=RECENT)
        self._lock = threading.Lock()
        self._workers = 0
        self._sizes: dict[Path, tuple] = {}  # inbox files seen on the last look
        self._taken: dict[Path, tuple] = {}  # inbox files already in the queue

    # --- Queue ---

    def add(self, path: Path, origin: str, temporary: bool = False) -> Job:
        job = Job(path=path, origin=origin, temporary=temporary, preview=quick_look(path))
        with self._lock:
            self._waiting.append(job)
            if self._workers < DEFAULT_SETTINGS.invoices_at_once:
                self._workers += 1
                # Not a daemon: closing the app must not cut a payment short.
                threading.Thread(target=self._work).start()
        return job

    def jobs(self) -> list[dict]:
        """Everything in progress, then recently finished, newest first."""
        with self._lock:
            jobs = [*self._current, *self._waiting, *reversed(self._finished)]
        return [job.as_record() for job in jobs]

    def stop(self) -> None:
        """Finish the invoices being checked, then stop. Waiting inbox files stay put."""
        with self._lock:
            dropped, self._waiting = list(self._waiting), deque()
        for job in dropped:
            _discard(job)

    def reset(self) -> None:
        """Archive the results and forget payments. Call this before any work starts."""
        archive_results(self._log_dir)
        self._database.clear_payments()

    def _work(self) -> None:
        while True:
            with self._lock:
                busy = {job.key for job in self._current}
                job = next((job for job in self._waiting if job.key not in busy), None)
                if not job:
                    # Anything left waits for a copy of itself. The worker on
                    # that copy looks here again when it finishes.
                    self._workers -= 1
                    return
                self._waiting.remove(job)
                self._current.append(job)
            outcome = "failed"
            try:
                self._process(job)
                outcome = "done"
            except Exception:
                log.exception("Could not process %s", job.path.name)
            finally:
                try:
                    self._tidy(job)
                except OSError:
                    log.warning("Could not move or delete %s", job.path)
                job.status = outcome  # last, so "done" means tidied up too
                with self._lock:
                    self._finished.append(job)
                    self._current.remove(job)

    def _process(self, job: Job) -> None:
        job.started = time.monotonic()
        job.status = "checking"
        workflow = InvoiceWorkflow(self._database, self._agents, as_of=self._as_of)
        _, saved = process_and_log(workflow, job.path, self._log_dir, job.events.append)
        job.run_id = saved.name.split("_")[0]

    def _tidy(self, job: Job) -> None:
        _discard(job)
        if job.origin == "inbox" and job.path.exists():
            folder = job.path.parent / "checked"
            folder.mkdir(exist_ok=True)
            target = folder / job.path.name
            if target.exists():
                target = folder / f"{job.path.stem}_{job.id}{job.path.suffix}"
            shutil.move(job.path, target)
            self._taken.pop(job.path, None)

    # --- Inbox folder ---

    def watch(self, every: float = 1.0) -> None:
        """Look in the inbox folder from now on, in the background."""

        def look() -> None:
            while True:
                try:
                    self.scan()
                except OSError:
                    log.exception("Could not look in the inbox folder")
                time.sleep(every)

        threading.Thread(target=look, daemon=True).start()

    def scan(self) -> None:
        """Queue files that have stopped changing since the last look."""
        if not self.inbox:
            return
        self.inbox.mkdir(parents=True, exist_ok=True)
        sizes, unsupported = {}, []
        for path in sorted(self.inbox.iterdir()):
            if not path.is_file() or path.name.startswith((".", "~$")):
                continue
            if path.suffix.lower() not in SUPPORTED_TYPES:
                unsupported.append(path.name)
                continue
            about = path.stat()
            size = (about.st_size, about.st_mtime_ns)
            if self._taken.get(path) == size:
                continue
            if self._sizes.get(path) == size and _can_open(path):
                self._taken[path] = size
                self.add(path, "inbox")
            else:
                sizes[path] = size
        self._sizes, self.unsupported = sizes, unsupported


def _can_open(path: Path) -> bool:
    try:
        with open(path, "rb"):
            return True
    except OSError:
        return False  # still being copied, or open elsewhere


def _discard(job: Job) -> None:
    if job.temporary:
        shutil.rmtree(job.path.parent, ignore_errors=True)

"""A local web page over the same workflow, database and logs as the command line.

For one person on their own computer: it has no login, so it only listens on
this machine and refuses requests that other websites try to send to it.
"""

import argparse
import json
import queue
import tempfile
import threading
from datetime import date
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, Response, abort, jsonify, request
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename

from .agents import Agents, OfflineAgents
from .database import Database
from .live_agents import MissingKeyError, create_agents
from .models import Event
from .readers import SUPPORTED_TYPES
from .run_log import archive_results, process_and_log, saved_results, waiting_for_a_person
from .workflow import InvoiceWorkflow

DATA = Path(__file__).parent.parent / "data"
SAMPLE_FOLDERS = {"Provided invoices": "invoices", "Our test invoices": "extra_invoices"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024


def create_app(
    db: str | Path = "inventory.db",
    log_dir: str | Path = "logs",
    as_of: date | None = None,
    live: Agents | None = None,
) -> Flask:
    """live is the real AI, or None when no key is set up."""
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    database = Database(db)
    database.initialize()
    busy = threading.Lock()  # one invoice at a time

    @app.before_request
    def only_from_this_page():
        # The Host check stops a site that points its own name at this computer.
        # Browsers won't let another site send the custom header.
        if request.host.rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
            abort(403, "This page only works on this computer.")
        if request.method == "POST" and request.headers.get("X-Invoice-Page") != "1":
            abort(403, "This request didn't come from the invoice page.")

    @app.after_request
    def add_headers(response):
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(HTTPException)
    def explain(error):
        return jsonify(error=error.description), error.code

    @app.get("/")
    def page():
        return app.send_static_file("index.html")

    @app.get("/api/state")
    def state():
        records = saved_results(log_dir)
        return jsonify(
            live_mode=live.mode if live else None,
            file_types=sorted(SUPPORTED_TYPES),
            samples=[[title, list(_samples(folder))] for title, folder in SAMPLE_FOLDERS.items()],
            on_hold=[_summary(r) for r in waiting_for_a_person(records)],
            history=[_summary(r) for r in records],
            total_paid=str(database.total_paid()),
        )

    @app.get("/api/results/<run_id>")
    def result(run_id):
        for record in saved_results(log_dir):
            if record["run_id"] == run_id:
                return jsonify(record)
        abort(404, "That result is no longer here.")

    @app.post("/api/process")
    def process():
        if request.form.get("ai") == "simulated":
            agents: Agents = OfflineAgents()
        elif live:
            agents = live
        else:
            abort(400, "No AI key is set up. Add one to .env, or use simulated AI.")

        upload, sample = request.files.get("file"), request.form.get("sample", "")
        if upload:
            given = Path(upload.filename or "")
            name = (secure_filename(given.stem) or "invoice") + given.suffix.lower()
            if given.suffix.lower() not in SUPPORTED_TYPES:
                abort(400, f"Use one of these file types: {', '.join(sorted(SUPPORTED_TYPES))}")
        elif sample not in _all_samples():
            abort(400, "Choose an invoice first.")
        if not busy.acquire(blocking=False):
            abort(409, "Another invoice is still being processed.")

        folder = None
        try:
            if upload:
                folder = tempfile.TemporaryDirectory()
                file = Path(folder.name) / name
                upload.save(file)
            else:
                file = _all_samples()[sample]
            workflow = InvoiceWorkflow(database, agents, as_of=as_of)
            messages: queue.Queue = queue.Queue()

            def work():
                try:
                    messages.put(_run(workflow, file, messages))
                finally:
                    if folder:
                        folder.cleanup()
                    busy.release()
                    messages.put(None)

            # In its own thread, so closing the page can't interrupt a payment.
            threading.Thread(target=work).start()
        except Exception:
            if folder:
                folder.cleanup()
            busy.release()
            raise
        return Response(_lines(messages), mimetype="application/x-ndjson")

    def _run(workflow: InvoiceWorkflow, file: Path, messages: queue.Queue) -> dict:
        def show(event: Event) -> None:
            messages.put({"event": event.model_dump(mode="json")})

        try:
            outcome, saved = process_and_log(workflow, file, log_dir, show)
        except Exception:
            app.logger.exception("Could not process %s", file.name)
            return {"error": "Something went wrong with this invoice. The log has the details."}
        return {
            "run_id": saved.name.split("_")[0],
            "document": outcome.invoice.source_text if outcome.invoice else "",
        }

    @app.post("/api/reset")
    def reset():
        if not busy.acquire(blocking=False):
            abort(409, "Wait for the current invoice to finish first.")
        try:
            archive_results(log_dir)
            database.clear_payments()
        finally:
            busy.release()
        return jsonify(ok=True)

    return app


def _samples(folder: str) -> dict[str, Path]:
    files = sorted(p for p in (DATA / folder).glob("*") if p.suffix.lower() in SUPPORTED_TYPES)
    return {f"{folder}/{p.name}": p for p in files}


def _all_samples() -> dict[str, Path]:
    return {name: p for f in SAMPLE_FOLDERS.values() for name, p in _samples(f).items()}


def _summary(record: dict) -> dict:
    invoice = record["invoice"] or {}
    fields = ("run_id", "finished_at", "source_file", "decision", "paid", "mode", "reasons")
    about = ("invoice_number", "revision", "vendor", "total", "currency")
    return {f: record[f] for f in fields} | {f: invoice.get(f) for f in about}


def _lines(messages: queue.Queue):
    while (message := messages.get()) is not None:
        yield json.dumps(message) + "\n"


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="web.py", description="Open the invoice page locally.")
    parser.add_argument("--port", type=int, default=8000, help="(default: %(default)s)")
    parser.add_argument("--db", default="inventory.db", help="database file (%(default)s)")
    parser.add_argument("--log_dir", default="logs", help="where to save logs (%(default)s)")
    parser.add_argument(
        "--as_of",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="treat this as today's date (default: the real date)",
    )
    options = parser.parse_args(arguments)
    load_dotenv(Path(__file__).parent.parent / ".env")
    try:
        live = create_agents()
    except MissingKeyError:
        live = None
    app = create_app(options.db, options.log_dir, options.as_of, live)
    print(f"Open http://127.0.0.1:{options.port} (press Ctrl+C to stop)")
    app.run(host="127.0.0.1", port=options.port, threaded=True)
    return 0

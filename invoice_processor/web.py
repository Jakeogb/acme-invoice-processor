"""A local web page over the same workflow, database and logs as the command line.

For one person on their own computer: it has no login, so it only listens on
this machine and refuses requests that other websites try to send to it.
"""

import argparse
import tempfile
from datetime import date
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, abort, jsonify, request
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename

from .agents import Agents
from .config import DEFAULT_SETTINGS
from .database import Database
from .desk import DeskBusyError, InvoiceDesk
from .live_agents import MissingKeyError, create_agents
from .models import Decision
from .readers import SUPPORTED_TYPES, read_invoice
from .run_log import latest_with, saved_results

DATA = Path(__file__).parent.parent / "data"
SAMPLE_FOLDERS = {"Provided invoices": "invoices", "Our test invoices": "extra_invoices"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024


def create_app(
    db: str | Path = "inventory.db",
    log_dir: str | Path = "logs",
    as_of: date | None = None,
    live: Agents | None = None,
    inbox: str | Path | None = None,
) -> Flask:
    """live is the real AI, or None when no key is set up.

    The desk is kept at app.extensions["desk"], so the caller can start and stop it.
    """
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    database = Database(db)
    database.initialize()
    desk = app.extensions["desk"] = InvoiceDesk(database, log_dir, as_of, live, inbox)
    samples = [
        [title, [_about_sample(name, path) for name, path in _samples(folder).items()]]
        for title, folder in SAMPLE_FOLDERS.items()
    ]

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

    def refuse_real_ai_without_a_key():
        if not live:
            abort(400, "No AI key is set up. Add one to .env, or use simulated AI.")

    @app.get("/api/activity")
    def activity():
        """Asked for often, so it stays small. A new version means new results."""
        results = Path(log_dir) / "results"
        return jsonify(
            version=str(results.stat().st_mtime_ns) if results.is_dir() else "",
            jobs=desk.jobs(),
            real_ai=desk.real_ai,
            unsupported=desk.unsupported,
        )

    @app.get("/api/state")
    def state():
        records = saved_results(log_dir)
        return jsonify(
            live_mode=live.mode if live else None,
            file_types=sorted(SUPPORTED_TYPES),
            second_check_over=str(DEFAULT_SETTINGS.scrutiny_threshold),
            inbox=str(desk.inbox.resolve()) if desk.inbox else None,
            samples=samples,
            on_hold=[_summary(r) for r in latest_with(records, Decision.HOLD)],
            paid=[_summary(r) for r in records if r["paid"]],
            rejected=[_summary(r) for r in latest_with(records, Decision.REJECT)],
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
        if desk.real_ai:
            refuse_real_ai_without_a_key()
        if upload := request.files.get("file"):
            given = Path(upload.filename or "")
            if given.suffix.lower() not in SUPPORTED_TYPES:
                abort(400, f"Use one of these file types: {', '.join(sorted(SUPPORTED_TYPES))}")
            name = (secure_filename(given.stem) or "invoice") + given.suffix.lower()
            path = Path(tempfile.mkdtemp()) / name
            upload.save(path)
            job = desk.add(path, "upload", temporary=True)
        elif path := _all_samples().get(request.form.get("sample", "")):
            job = desk.add(path, "sample")
        else:
            abort(400, "Choose an invoice first.")
        return jsonify(job=job.id)

    @app.post("/api/ai")
    def choose_ai():
        """Applies to every invoice from now on, including the inbox."""
        real = request.form.get("ai") == "real"
        if real:
            refuse_real_ai_without_a_key()
        desk.real_ai = real
        return jsonify(real_ai=real)

    @app.post("/api/reset")
    def reset():
        try:
            desk.reset()
        except DeskBusyError:
            abort(409, "Wait until every invoice has been checked, then start over.")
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


def _about_sample(name: str, path: Path) -> dict:
    invoice = read_invoice(path)
    about = {f: getattr(invoice, f) for f in ("vendor", "invoice_number", "revision", "currency")}
    return {"name": name, **about, "total": str(invoice.total)}


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="web.py", description="Open the invoice page locally.")
    parser.add_argument("--port", type=int, default=8000, help="(default: %(default)s)")
    parser.add_argument("--db", default="inventory.db", help="database file (%(default)s)")
    parser.add_argument("--log_dir", default="logs", help="where to save logs (%(default)s)")
    parser.add_argument(
        "--inbox",
        default="inbox",
        help="folder that stands in for the invoice email (%(default)s)",
    )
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
    app = create_app(options.db, options.log_dir, options.as_of, live, options.inbox)
    desk = app.extensions["desk"]
    desk.watch()
    print(f"Open http://127.0.0.1:{options.port} (press Ctrl+C to stop)")
    print(f"Invoices saved to {desk.inbox.resolve()} are checked automatically")
    try:
        app.run(host="127.0.0.1", port=options.port, threaded=True)
    finally:
        desk.stop()
    return 0

"""A local web page over the same workflow, database and logs as the command line.

For one person on their own computer: it has no login, so it only listens on
this machine and refuses requests that other websites try to send to it.
Whoever uses it is treated as a VP; see approvals.py.
"""

import argparse
import sys
import tempfile
from datetime import date
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, abort, jsonify, request, send_file
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename

from .agents import Agents
from .approvals import DEMO_USER, Approvals, CannotSettleError, NotAllowedError, User
from .config import DEFAULT_SETTINGS
from .database import Database
from .desk import InvoiceDesk
from .live_agents import MissingKeyError, create_agents
from .models import Decision
from .readers import SUPPORTED_TYPES
from .run_log import latest_with, original_file, saved_results

MAX_UPLOAD_BYTES = 5 * 1024 * 1024


def create_app(
    db: str | Path = "inventory.db",
    log_dir: str | Path = "logs",
    as_of: date | None = None,
    agents: Agents | None = None,
    inbox: str | Path | None = None,
    signed_in_user: User = DEMO_USER,
) -> Flask:
    """Without agents, the AI is simulated. The logs say which was used.

    The desk is kept at app.extensions["desk"], so the caller can start and stop it.
    """
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    database = Database(db)
    database.initialize()
    desk = app.extensions["desk"] = InvoiceDesk(database, log_dir, as_of, agents, inbox)
    approvals = Approvals(database, log_dir, signed_in_user)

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

    @app.get("/api/activity")
    def activity():
        """Asked for often, so it stays small. A new version means new results."""
        results = Path(log_dir) / "results"
        return jsonify(
            version=str(results.stat().st_mtime_ns) if results.is_dir() else "",
            jobs=desk.jobs(),
            unsupported=desk.unsupported,
        )

    @app.get("/api/state")
    def state():
        records = saved_results(log_dir)
        on_hold = latest_with(records, Decision.HOLD)
        waiting = {r["run_id"] for r in on_hold}
        for record in records:
            # Held, then added again: only the latest check is still waiting.
            held = record["decision"] == Decision.HOLD
            record["replaced"] = held and record["run_id"] not in waiting
        return jsonify(
            second_check_over=str(DEFAULT_SETTINGS.scrutiny_threshold),
            on_hold=[_summary(r) for r in on_hold],
            paid=[_summary(r) for r in records if r["paid"]],
            rejected=[_summary(r) for r in latest_with(records, Decision.REJECT)],
            skipped=[_summary(r) for r in latest_with(records, Decision.DUPLICATE)],
            history=[_summary(r) for r in records],
            total_paid=str(database.total_paid()),
        )

    @app.get("/api/results/<run_id>")
    def result(run_id):
        for record in saved_results(log_dir):
            if record["run_id"] == run_id:
                held = any(r["run_id"] == run_id for r in approvals.waiting())
                return jsonify(
                    {
                        **record,
                        "original": bool(original_file(log_dir, run_id)),
                        "can_settle": held and approvals.user.can_settle_holds,
                        "cannot_pay": approvals.cannot_pay(record) if held else None,
                    }
                )
        abort(404, "That result is no longer here.")

    @app.post("/api/results/<run_id>/<any(approve, reject):decision>")
    def settle(run_id, decision):
        try:
            approvals.settle(run_id, Decision(decision))
        except NotAllowedError as error:
            abort(403, str(error))
        except CannotSettleError as error:
            abort(409, str(error))
        return jsonify(done=True)

    @app.get("/api/originals/<run_id>")
    def original(run_id):
        path = original_file(log_dir, run_id)
        if not path:
            abort(404, "The original file is no longer here.")
        # Always plain text or a PDF, so nothing in an invoice can run as a page.
        kind = "application/pdf" if path.suffix == ".pdf" else "text/plain"
        return send_file(path.resolve(), mimetype=kind)

    @app.post("/api/process")
    def process():
        upload = request.files.get("file")
        if not upload:
            abort(400, "Choose an invoice first.")
        given = Path(upload.filename or "")
        if given.suffix.lower() not in SUPPORTED_TYPES:
            abort(400, f"Use one of these file types: {', '.join(sorted(SUPPORTED_TYPES))}")
        name = (secure_filename(given.stem) or "invoice") + given.suffix.lower()
        path = Path(tempfile.mkdtemp()) / name
        upload.save(path)
        return jsonify(job=desk.add(path, "upload", temporary=True).id)

    return app


def _summary(record: dict) -> dict:
    invoice = record["invoice"] or {}
    fields = ("run_id", "finished_at", "source_file", "decision", "paid", "mode", "reasons", "replaced")
    about = ("invoice_number", "revision", "vendor", "total", "currency")
    summary = {f: record[f] for f in fields} | {f: invoice.get(f) for f in about}
    return summary | {"settled_by": record.get("settled_by")}


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="web.py", description="Open Acme Invoice Processor on this computer."
    )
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
    parser.add_argument(
        "--offline",
        action="store_true",
        help="offline mode: stand-in code instead of real AI; needs no key or internet",
    )
    parser.add_argument(
        "--reset_payments",
        action="store_true",
        help="for demos: archive old results and forget payments before starting",
    )
    options = parser.parse_args(arguments)
    load_dotenv(Path(__file__).parent.parent / ".env")
    try:
        agents = create_agents(options.offline)
    except MissingKeyError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    app = create_app(options.db, options.log_dir, options.as_of, agents, options.inbox)
    desk = app.extensions["desk"]
    if options.reset_payments:
        desk.reset()
    desk.watch()
    print(f"Open http://127.0.0.1:{options.port} (press Ctrl+C to stop)")
    if options.offline:
        print("Offline mode: stand-in code reviews invoices, not real AI")
    else:
        print(f"Regular mode: real AI reviews invoices, {agents.mode}")
    print(f"Invoices saved to {desk.inbox.resolve()} are checked automatically")
    try:
        app.run(host="127.0.0.1", port=options.port, threaded=True)
    finally:
        desk.stop()
    return 0

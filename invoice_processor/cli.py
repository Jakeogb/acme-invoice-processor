"""The command line: read options, process each invoice, show and log the result."""

import argparse
import contextlib
import json
import sys
from collections import Counter
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from .database import Database
from .live_agents import MissingKeyError, create_agents
from .models import Decision, Event, Result
from .payment import mock_payment
from .readers import SUPPORTED_TYPES
from .run_log import RunLog, as_record
from .workflow import InvoiceWorkflow

LABELS = {
    Decision.APPROVE: "APPROVED",
    Decision.HOLD: "ON HOLD",
    Decision.REJECT: "REJECTED",
    Decision.DUPLICATE: "DUPLICATE, SKIPPED",
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py", description="Read, check, approve and pay invoices."
    )
    parser.add_argument(
        "--invoice_path", required=True, help="an invoice file, or a folder of invoices"
    )
    parser.add_argument(
        "--offline", action="store_true", help="simulate the AI; needs no key or internet"
    )
    parser.add_argument("--json", action="store_true", help="print results as JSON only")
    parser.add_argument(
        "--as_of",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="treat this as today's date (default: the real date)",
    )
    parser.add_argument("--db", default="inventory.db", help="database file (%(default)s)")
    parser.add_argument("--log_dir", default="logs", help="where to save logs (%(default)s)")
    parser.add_argument(
        "--reset_payments",
        action="store_true",
        help="for demos: forget earlier payments, so the same invoices can be paid again",
    )
    return parser


def main(arguments: list[str] | None = None) -> int:
    """Return 0 if every invoice got a decision, 1 if any crashed, 2 for bad input."""
    options = _parser().parse_args(arguments)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):  # older Windows consoles lack some characters
            stream.reconfigure(errors="replace")
    load_dotenv(Path(__file__).parent.parent / ".env")

    path = Path(options.invoice_path)
    if path.is_dir():
        files = sorted(p for p in path.iterdir() if p.suffix.lower() in SUPPORTED_TYPES)
    else:
        files = [path] if path.is_file() else []
    if not files:
        return _fail(f"No invoice found at {path}")
    try:
        agents = create_agents(options.offline)
    except MissingKeyError as error:
        return _fail(str(error))

    database = Database(options.db)
    database.initialize()
    if options.reset_payments:
        database.clear_payments()
    workflow = InvoiceWorkflow(
        database,
        agents,
        as_of=options.as_of,
        send_payment=_quiet_payment if options.json else mock_payment,
    )

    results, crashed = [], 0
    if not options.json:
        print(f"AI: {agents.mode}")
    for file in files:
        try:
            results.append(_process(workflow, file, options))
        except Exception as error:  # one bad file must not stop the rest
            crashed += 1
            print(f"{file.name}: failed unexpectedly: {error!r}", file=sys.stderr)

    if options.json:
        records = [as_record(r) for r in results]
        print(json.dumps(records if path.is_dir() else records[:1], indent=2, ensure_ascii=False))
    elif len(files) > 1:
        _print_summary(results)
    return 1 if crashed else 0


def _fail(message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return 2


def _quiet_payment(vendor, amount):
    """Keep the bank's message out of JSON output."""
    with contextlib.redirect_stdout(sys.stderr):
        return mock_payment(vendor, amount)


def _process(workflow: InvoiceWorkflow, file: Path, options) -> Result:
    log = RunLog(options.log_dir, file.name)

    def report(event: Event) -> None:
        log.write(event)
        if not options.json:
            print(f"  [{event.stage}] {event.message}", flush=True)

    if not options.json:
        print(f"\n{file.name}")
    try:
        result = workflow.process(file, on_event=report)
    except Exception as error:
        log.write(Event(stage="error", message=repr(error)))
        raise
    saved = log.save_result(result)
    if not options.json:
        _print_result(result, saved)
    return result


def _amount(result: Result) -> str:
    invoice = result.invoice
    if invoice is None or invoice.total is None:
        return "no total"
    return f"{invoice.total:,.2f} {invoice.currency}"


def _print_result(result: Result, saved: Path) -> None:
    invoice = result.invoice
    if invoice:
        number, vendor = invoice.invoice_number or "no number", invoice.vendor or "no vendor"
        print(f"\n  {number} | {vendor} | {_amount(result)}")
    print(f"  Decision: {LABELS[result.decision]}{' and paid' if result.paid else ''}")
    for reason in result.reasons:
        print(f"    - {reason}")
    steps = next_steps(result)
    if steps:
        print("  What to do next:")
        for step in steps:
            print(f"    - {step}")
    print(f"  Saved: {saved}")


def next_steps(result: Result) -> list[str]:
    """What a person should do about an invoice that was stopped."""
    if result.decision not in (Decision.HOLD, Decision.REJECT) or not result.report:
        return []
    blocking = [f for f in result.report.findings if f.severity in ("hold", "reject")]
    return list(dict.fromkeys(f.next_step for f in blocking if f.next_step))


def _print_summary(results: list[Result]) -> None:
    print("\nSummary")
    for result in results:
        label = LABELS[result.decision] + (" and paid" if result.paid else "")
        print(f"  {result.source_file:<28}{_amount(result):>16}  {label}")
    counts = Counter(LABELS[r.decision] for r in results)
    print("  " + " | ".join(f"{label}: {count}" for label, count in counts.items()))
    paid = sum(r.invoice.total for r in results if r.paid)
    print(f"  Total paid: {paid:,.2f} USD")

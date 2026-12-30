"""The command line: read options, process each invoice, show and log the result."""

import argparse
import contextlib
import json
import sys
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from .config import DEFAULT_SETTINGS
from .database import Database
from .live_agents import MissingKeyError, create_agents
from .models import Decision, Event, Result
from .readers import SUPPORTED_TYPES, quick_look
from .run_log import as_record, process_and_log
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
        "--offline",
        action="store_true",
        help="offline mode: stand-in code instead of real AI; needs no key or internet",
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
    workflow = InvoiceWorkflow(database, agents, as_of=options.as_of)

    # With --json, progress and the bank's messages go to stderr.
    with contextlib.redirect_stdout(sys.stderr) if options.json else contextlib.nullcontext():
        print(f"AI: {agents.mode}")
        finished = _process_all(workflow, files, options.log_dir)
    results = [finished[file] for file in files if file in finished]
    crashed = len(files) - len(results)

    if options.json:
        records = [as_record(r) for r in results]
        print(json.dumps(records if path.is_dir() else records[:1], indent=2, ensure_ascii=False))
    elif len(files) > 1:
        _print_summary(results)
    return 1 if crashed else 0


def _fail(message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return 2


def _process_all(workflow: InvoiceWorkflow, files: list[Path], log_dir: str) -> dict[Path, Result]:
    """Process several invoices at once. Leaves out any that crashed.

    Files with the same invoice number run in order, one after the other, so a
    copy or revision is compared with what was already paid.
    """
    if len(files) == 1:
        print(f"\n{files[0].name}")
    else:
        print(f"Processing {len(files)} files, up to {DEFAULT_SETTINGS.invoices_at_once} at once")
    groups: dict[str, list[Path]] = {}
    for file in files:
        look = quick_look(file)
        groups.setdefault((look and look.invoice_number) or str(file), []).append(file)
    finished: dict[Path, Result] = {}

    def work(group: list[Path]) -> None:
        for file in group:
            # One invoice prints as it goes. Several each print in one piece.
            lines = [] if len(files) == 1 else [f"\n{file.name}"]
            say = (lambda line: print(line, flush=True)) if len(files) == 1 else lines.append
            try:
                finished[file] = _process(workflow, file, log_dir, say)
            except Exception as error:  # one bad file must not stop the rest
                print(f"{file.name}: failed unexpectedly: {error!r}", file=sys.stderr)
            if len(files) > 1:
                print("\n".join(lines) + "\n", end="", flush=True)

    with ThreadPoolExecutor(DEFAULT_SETTINGS.invoices_at_once) as pool:
        list(pool.map(work, groups.values()))
    return finished


def _process(
    workflow: InvoiceWorkflow, file: Path, log_dir: str, say: Callable[[str], None]
) -> Result:
    def show(event: Event) -> None:
        say(f"  [{event.stage}] {event.message}")

    result, saved = process_and_log(workflow, file, log_dir, show)
    _print_result(result, saved, say)
    return result


def _amount(result: Result) -> str:
    invoice = result.invoice
    if invoice is None or invoice.total is None:
        return "no total"
    return f"{invoice.total:,.2f} {invoice.currency}"


def _print_result(result: Result, saved: Path, say: Callable[[str], None]) -> None:
    invoice = result.invoice
    if invoice:
        number, vendor = invoice.invoice_number or "no number", invoice.vendor or "no vendor"
        say(f"\n  {number} | {vendor} | {_amount(result)}")
    say(f"  Decision: {LABELS[result.decision]}{' and paid' if result.paid else ''}")
    for reason in result.reasons:
        say(f"    - {reason}")
    steps = result.next_steps()
    if steps:
        say("  What to do next:")
        for step in steps:
            say(f"    - {step}")
    say(f"  Saved: {saved}")


def _print_summary(results: list[Result]) -> None:
    print("\nSummary")
    for result in results:
        label = LABELS[result.decision] + (" and paid" if result.paid else "")
        print(f"  {result.source_file:<28}{_amount(result):>16}  {label}")
    counts = Counter(LABELS[r.decision] for r in results)
    print("  " + " | ".join(f"{label}: {count}" for label, count in counts.items()))
    paid = sum(r.invoice.total for r in results if r.paid)
    print(f"  Total paid: {paid:,.2f} USD")

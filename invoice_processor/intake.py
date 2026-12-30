"""Read an invoice, using the AI reader to double-check messy formats.

JSON, CSV and XML have named fields, so fixed rules read them exactly. Text and
PDF get two independent readings. Where the two disagree, the AI looks again
once; if they still disagree, the invoice is held.
"""

import re
from decimal import Decimal
from pathlib import Path

from .agents import AgentError, Agents
from .database import match_key
from .models import Invoice, Issue, RawInvoice
from .normalize import build_invoice, fix_digits, parse_number
from .readers import read_invoice

_FREE_TEXT = {".txt", ".pdf"}
_COMPARED = ("invoice_number", "vendor", "invoice_date", "due_date", "total", "currency")


def can_reread(path: str | Path) -> bool:
    return Path(path).suffix.lower() in _FREE_TEXT


def take_in(
    path: str | Path, agents: Agents, feedback: list[str] | None = None
) -> tuple[Invoice, list[str]]:
    """Return the invoice and notes for the audit trail."""
    by_rules = read_invoice(path)
    if not can_reread(path):
        return by_rules, ["Read exactly from named fields; no AI needed"]

    text, name = by_rules.source_text, by_rules.source_file
    notes: list[str] = []
    problems: list[str] = list(feedback or [])
    by_ai: Invoice | None = None
    for attempt in (1, 2):
        try:
            raw = agents.extract(text, problems)
        except AgentError as error:
            notes.append(f"AI reader unavailable ({error}); used the rule-based reading")
            return by_rules, notes
        if raw is None:
            return by_rules, ["Rule-based reading only"]
        by_ai = build_invoice(raw, name, text)
        problems = _invented(raw, text) + _differences(by_rules, by_ai)
        if not problems:
            break
        if attempt == 1:
            notes.append("AI looked again because: " + "; ".join(problems))

    if problems:
        base = by_rules if by_rules.items else by_ai
        issues = [Issue(field="reading", message=p) for p in problems]
        return base.model_copy(update={"issues": base.issues + issues}), notes

    if _complete(by_rules):
        return by_rules, [*notes, "AI and rule-based readings agree"]
    # The rules missed something and the AI supplied it. Keep any money the AI
    # did not account for on record, so it can't quietly vanish.
    kept = [i for i in by_rules.issues if not _explained(i, by_ai)]
    kept = [i for i in kept if i not in by_ai.issues]
    notes.append("AI filled in details the rule-based reader missed")
    return by_ai.model_copy(update={"issues": by_ai.issues + kept}), notes


def _complete(invoice: Invoice) -> bool:
    return bool(
        invoice.invoice_number
        and invoice.vendor
        and invoice.items
        and invoice.total is not None
        and (invoice.due_date or invoice.due_date_raw)
        and not [i for i in invoice.issues if i.field == "text"]
    )


def _lines(invoice: Invoice) -> list[tuple]:
    return sorted(
        (match_key(i.name), str(i.quantity and i.quantity.normalize()),
         str(i.unit_price and i.unit_price.normalize()))
        for i in invoice.items
    )


def _differences(rules: Invoice, ai: Invoice) -> list[str]:
    """Only values the rules found are compared; gaps are the AI's to fill."""
    found = []
    for field in _COMPARED:
        first, second = getattr(rules, field), getattr(ai, field)
        if first is None or (field == "currency" and rules.currency_assumed):
            continue
        same = match_key(first) == match_key(second or "") if field == "vendor" else first == second
        if not same:
            found.append(f"{field}: read as {first} and as {second}")
    if rules.items and _lines(rules) != _lines(ai):
        found.append(f"line items: read as {_describe(rules)} and as {_describe(ai)}")
    return found


def _describe(invoice: Invoice) -> str:
    return ", ".join(f"{i.quantity} x {i.name} at {i.unit_price}" for i in invoice.items) or "none"


def _numbers(text: str) -> set[Decimal]:
    tokens = re.findall(r"[\dOo][\dOo.,]*", text)
    values = (parse_number(fix_digits(t.rstrip(".,"))) for t in tokens)
    return {v for v in values if v is not None}


def _invented(raw: RawInvoice, text: str) -> list[str]:
    """Values the AI returned that are not in the document."""
    def squash(value: str) -> str:
        return re.sub(r"\s+", "", value).lower()

    document, numbers = squash(text), _numbers(text)
    problems = []
    for field in ("invoice_number", "vendor", "invoice_date", "due_date"):
        value = getattr(raw, field)
        if value and squash(value) not in document:
            problems.append(f"{field}: {value!r} is not in the document")
    amounts = [(f, getattr(raw, f)) for f in ("subtotal", "tax_amount", "shipping", "total")]
    for position, line in enumerate(raw.items, start=1):
        if line.name and squash(line.name) not in document:
            problems.append(f"item {position}: {line.name!r} is not in the document")
        amounts += [
            (f"item {position} {f}", getattr(line, f))
            for f in ("quantity", "unit_price", "line_total")
        ]
    for field, value in amounts:
        parsed = parse_number(fix_digits(value.strip())) if value else None
        if parsed is not None and abs(parsed) not in numbers:
            problems.append(f"{field}: {value!r} is not in the document")
    return problems


def _explained(issue: Issue, ai: Invoice) -> bool:
    """True if every amount on a line the rules couldn't read was read by the AI."""
    if issue.field != "text":
        return False
    amounts = {parse_number(m) for m in re.findall(r"[$€£]\s*[\d,]+(?:\.\d+)?", issue.message)}
    known = {ai.subtotal, ai.tax_amount, ai.shipping, ai.total}
    for line in ai.items:
        known |= {line.unit_price, line.line_total}
    return bool(amounts) and amounts <= known

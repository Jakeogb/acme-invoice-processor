"""The shapes of data passed between stages.

Every reader produces a RawInvoice (text exactly as found). One function,
normalize.build_invoice, turns that into an Invoice. The LLM reader will
return a RawInvoice too, so AI output goes through the same checks.
"""

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


class RawLineItem(BaseModel):
    name: str | None = None
    quantity: str | None = None
    unit_price: str | None = None
    line_total: str | None = None
    note: str | None = None


class Issue(BaseModel):
    """Something on the invoice that could not be read reliably."""

    field: str
    message: str


class RawInvoice(BaseModel):
    invoice_number: str | None = None
    revision: str | None = None
    vendor: str | None = None
    vendor_alias: str | None = None
    vendor_address: str | None = None
    sender_email: str | None = None
    invoice_date: str | None = None
    due_date: str | None = None
    items: list[RawLineItem] = Field(default_factory=list)
    subtotal: str | None = None
    tax_rate: str | None = None
    tax_amount: str | None = None
    shipping: str | None = None
    total: str | None = None
    currency: str | None = None
    payment_terms: str | None = None
    notes: str | None = None
    issues: list[Issue] = Field(default_factory=list)


class Correction(BaseModel):
    """A character-level fix, kept so nothing is changed silently."""

    field: str
    raw: str
    value: str


class LineItem(BaseModel):
    raw_name: str
    name: str
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    line_total: Decimal | None = None
    note: str | None = None


class Invoice(BaseModel):
    source_file: str
    source_text: str = Field(repr=False)
    invoice_number: str | None = None
    revision: str | None = None
    vendor: str | None = None
    vendor_alias: str | None = None
    vendor_address: str | None = None
    sender_email: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    # Kept because an unusable value ("yesterday") differs from a missing one.
    due_date_raw: str | None = None
    items: list[LineItem] = Field(default_factory=list)
    subtotal: Decimal | None = None
    tax_rate: Decimal | None = None
    tax_amount: Decimal | None = None
    shipping: Decimal | None = None
    total: Decimal | None = None
    currency: str
    currency_assumed: bool = False
    payment_terms: str | None = None
    notes: str | None = None
    corrections: list[Correction] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)


class Severity(StrEnum):
    INFO = "info"
    WARN = "warn"
    HOLD = "hold"
    REJECT = "reject"


class Outcome(StrEnum):
    PASS = "pass"  # may go on to approval; not yet approved
    HOLD = "hold"
    REJECT = "reject"
    DUPLICATE = "duplicate"


class Finding(BaseModel):
    code: str
    severity: Severity
    message: str
    next_step: str | None = None
    # Where it is on the invoice: a field name, or "item 0" for the first line.
    marks: list[str] = Field(default_factory=list)


class ValidationReport(BaseModel):
    invoice_number: str | None
    outcome: Outcome
    needs_second_check: bool
    findings: list[Finding]

    def codes(self) -> set[str]:
        return {f.code for f in self.findings}


# --- What the agents say ----------------------------------------------------


class Review(BaseModel):
    """The simulated VP's decision."""

    decision: Literal["approve", "hold", "reject"]
    summary: str
    reasons: list[str]


class Critique(BaseModel):
    """A check of the reviewer's reasoning."""

    agrees: bool
    problems: list[str]


class Misread(BaseModel):
    field: str
    document_says: str


class SecondCheck(BaseModel):
    """The stricter look at the original document for large invoices."""

    safe_to_pay: bool
    reasons: list[str]
    misreads: list[Misread]


# --- The result of a run ----------------------------------------------------


class Decision(StrEnum):
    APPROVE = "approve"
    HOLD = "hold"
    REJECT = "reject"
    DUPLICATE = "duplicate"


class Event(BaseModel):
    """One step in the audit trail."""

    stage: str
    message: str
    model: str | None = None  # which model said it, if any
    verdict: Literal["ok", "hold", "reject"] | None = None  # if this step reached one
    at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class Result(BaseModel):
    source_file: str
    mode: str
    decision: Decision
    reasons: list[str]
    paid: bool = False
    invoice: Invoice | None = None
    report: ValidationReport | None = None
    review: Review | None = None
    critique: Critique | None = None
    second_check: SecondCheck | None = None
    events: list[Event] = Field(default_factory=list)

    def next_steps(self) -> list[str]:
        """What a person should do about an invoice that was stopped."""
        if self.decision not in (Decision.HOLD, Decision.REJECT):
            return []
        if not self.report:
            return ["Open the original document, because it could not be read"]
        if self.decision == Decision.REJECT:
            return [
                "Do not pay. Ask the vendor for a corrected invoice, "
                "using contact details already on file"
            ]
        steps = list(dict.fromkeys(f.next_step for f in self._blocking() if f.next_step))
        if steps:
            return steps
        last = self.events[-1] if self.events else None
        if last and last.stage == "payment":
            return ["Check with the bank before trying again"]
        if self.review and self.critique and (self.second_check or not self._needs_second_check()):
            return ["Confirm with the vendor using contact details already on file"]
        return ["Add this invoice again once the AI is available"]

    def marks(self) -> list[str]:
        """Which parts of the invoice stopped it."""
        found = [mark for f in self._blocking() for mark in f.marks]
        notes = (self.invoice.notes or "") if self.invoice else ""
        if self.decision == Decision.HOLD and not found and notes:
            said = " ".join(self.reasons).lower()
            words = notes.lower().split()
            phrases = (" ".join(words[i : i + 4]) for i in range(len(words) - 3))
            if re.search(r"\bnotes?\b", said) or any(p in said for p in phrases):
                found.append("notes")
        return list(dict.fromkeys(found))

    def _needs_second_check(self) -> bool:
        return bool(self.report and self.report.needs_second_check)

    def _blocking(self) -> list[Finding]:
        findings = self.report.findings if self.report else []
        return [f for f in findings if f.severity in ("hold", "reject")]

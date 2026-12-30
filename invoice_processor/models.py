"""The shapes of data passed between stages.

Every reader produces a RawInvoice (text exactly as found). One function,
normalize.build_invoice, turns that into an Invoice. The LLM reader will
return a RawInvoice too, so AI output goes through the same checks.
"""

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
        if self.decision not in (Decision.HOLD, Decision.REJECT) or not self.report:
            return []
        blocking = [f for f in self.report.findings if f.severity in ("hold", "reject")]
        return list(dict.fromkeys(f.next_step for f in blocking if f.next_step))

"""The business rules. Fixed code, no AI, so results are repeatable.

Each rule returns findings. The most severe finding decides the outcome:
reject, then hold, then pass. "Pass" means ready for approval, not approved.
"""

import json
import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from .config import DEFAULT_SETTINGS, Settings
from .database import Database, fingerprint, match_key, same_contents, vendor_key
from .models import Finding, Invoice, Outcome, Severity, ValidationReport

INFO, WARN, HOLD, REJECT = Severity.INFO, Severity.WARN, Severity.HOLD, Severity.REJECT

_PRESSURE = re.compile(
    r"\burgent\b|\bimmediate(?:ly)?\b|\bfinal notice\b|\bact now\b|\bavoid penalt", re.IGNORECASE
)
_RISKY_PAYMENT = re.compile(
    r"\bwire\b|\bgift cards?\b|\bbitcoin\b|\bcrypto(?:currency)?\b"
    r"|\bnew bank (?:account|details)\b",
    re.IGNORECASE,
)
# The usual payment scam: "pay a different account, and don't call us about it".
# Either half is enough to hold an invoice of any size.
_REDIRECT = re.compile(
    r"\b(?:bank(?:ing)?|remittance|payment|account) (?:details|information|instructions)"
    r" (?:have|has) (?:been )?(?:changed|updated)\b"
    r"|\b(?:updated|changed|new) (?:bank(?:ing)?|remittance|payment)"
    r" (?:details|account|information|instructions)\b",
    re.IGNORECASE,
)
_NO_CHECKING = re.compile(
    r"\b(?:do not|don't) (?:(?:call|contact|phone|email)\b[^.]{0,60}?\b)?(?:verify|confirm)\b",
    re.IGNORECASE,
)
# Domain endings that are cheap and often abused. A hint, never proof.
_LOW_TRUST_DOMAINS = (".biz", ".xyz", ".top", ".click", ".icu")


def validate(
    invoice: Invoice,
    database: Database,
    settings: Settings = DEFAULT_SETTINGS,
    as_of: date | None = None,
) -> ValidationReport:
    as_of = as_of or date.today()
    findings = [
        *_check_required(invoice),
        *_check_vendor(invoice, database),
        *_check_readability(invoice),
        *_check_items(invoice, database, settings),
        *_check_math(invoice, settings),
        *_check_extra_charges(invoice, settings),
        *_check_currency(invoice, settings),
        *_check_history(invoice, database),
        *_check_rejections(invoice, database),
    ]
    # Order matters: suspicion counts for more when real checks failed too.
    findings += _check_fraud(invoice, findings, settings)
    findings += _check_payment_scam(invoice)
    findings += _check_dates(invoice, as_of, settings)
    findings += _note_size(invoice, settings)

    severities = {f.severity for f in findings}
    if any(f.code == "duplicate" for f in findings):
        outcome = Outcome.DUPLICATE
    elif REJECT in severities:
        outcome = Outcome.REJECT
    elif HOLD in severities:
        outcome = Outcome.HOLD
    else:
        outcome = Outcome.PASS
    return ValidationReport(
        invoice_number=invoice.invoice_number,
        outcome=outcome,
        needs_second_check=(invoice.total or 0) > settings.scrutiny_threshold,
        findings=findings,
    )


def _show(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _money(value: Decimal, currency: str = "USD") -> str:
    amount = f"{abs(value):,.2f}"
    sign = "-" if value < 0 else ""
    return f"{sign}${amount}" if currency == "USD" else f"{sign}{amount} {currency}"


def _check_required(invoice: Invoice) -> list[Finding]:
    findings = []

    def add(
        code: str, severity: Severity, message: str, next_step: str | None = None, *, at: str = ""
    ):
        findings.append(
            Finding(
                code=code,
                severity=severity,
                message=message,
                next_step=next_step,
                marks=[at] if at else [],
            )
        )

    if not invoice.vendor:
        add("missing_vendor", REJECT, "No vendor name", at="vendor")
    if not invoice.invoice_number:
        add(
            "missing_invoice_number",
            HOLD,
            "No invoice number",
            "Ask the vendor for it",
            at="invoice_number",
        )
    if not invoice.items:
        add("no_items", HOLD, "No line items found", "Check the original document")
    if invoice.total is None:
        add("missing_total", HOLD, "No usable total", "Check the original document", at="total")
    elif invoice.total <= 0:
        shown = _money(invoice.total, invoice.currency)
        add("non_positive_total", REJECT, f"Total is {shown}, not a payable amount", at="total")
    if invoice.due_date is None:
        if invoice.due_date_raw:
            message = f"Due date {invoice.due_date_raw!r} is not a usable date"
        else:
            message = "No due date"
        next_step = "Confirm the due date with the vendor"
        add("missing_due_date", HOLD, message, next_step, at="due_date")

    for position, line in enumerate(invoice.items):
        label, at = line.raw_name or "unnamed item", f"item {position}"
        if not line.name:
            next_step = "Check the original document"
            add("incomplete_line", HOLD, "A line has no item name", next_step, at=at)
        if line.quantity is None or line.unit_price is None:
            add(
                "incomplete_line",
                HOLD,
                f"{label}: quantity or unit price is missing",
                "Check the original document",
                at=at,
            )
        if line.quantity is not None and line.quantity <= 0:
            message = f"{label}: quantity is {_show(line.quantity)}"
            add("non_positive_quantity", REJECT, message, at=at)
        if line.unit_price is not None and line.unit_price < 0:
            add(
                "negative_price",
                HOLD,
                f"{label}: unit price is negative",
                "Ask the vendor whether this is a credit",
                at=at,
            )
    return findings


def _check_vendor(invoice: Invoice, database: Database) -> list[Finding]:
    """Only vendors Acme has already approved can be paid without a person."""
    if not invoice.vendor or database.is_approved_vendor(invoice.vendor):
        return []
    message = f"{invoice.vendor} is not an approved vendor"
    if similar := database.similar_vendor(invoice.vendor):
        message = f"{invoice.vendor} is close to {similar}, but is not an approved vendor"
    return [
        Finding(
            code="unapproved_vendor",
            severity=HOLD,
            message=message,
            next_step="Verify the company before paying, without using contact details "
            "from this invoice",
            marks=["vendor"],
        )
    ]


def _check_readability(invoice: Invoice) -> list[Finding]:
    findings = [
        Finding(
            code="unreadable_value",
            severity=HOLD,
            message=f"{issue.field}: {issue.message}",
            next_step="Check the original document",
        )
        for issue in invoice.issues
        if issue.field != "due_date" or invoice.due_date is not None  # else already reported
    ]
    findings += [
        Finding(
            code="corrected_value",
            severity=INFO,
            message=f"{fix.field}: read {fix.raw!r} as {fix.value}",
        )
        for fix in invoice.corrections
    ]
    return findings


def _check_items(invoice: Invoice, database: Database, settings: Settings) -> list[Finding]:
    findings = []
    billed: dict[str, Decimal] = defaultdict(Decimal)
    known = {}
    unknown: dict[str, str] = {}
    places: dict[str, list[str]] = defaultdict(list)
    for position, line in enumerate(invoice.items):
        if not line.name:
            continue
        item = database.find_item(line.name)
        if item is None:
            name = unknown.setdefault(match_key(line.name), line.name)
            places[name].append(f"item {position}")
            continue
        known[item.item] = item
        places[item.item].append(f"item {position}")
        # Negative lines are rejected elsewhere; don't let them hide an overage.
        billed[item.item] += max(line.quantity or Decimal(0), Decimal(0))
        for finding in _check_price(line, item, invoice.currency, settings):
            finding.marks = [f"item {position}"]
            findings.append(finding)

    for name in unknown.values():
        findings.append(
            Finding(
                code="unknown_item",
                severity=HOLD,
                message=f"{name} is not in inventory",
                next_step="Check the purchase order, then add the item or dispute the line",
                marks=places[name],
            )
        )
    # Compare the total per item: lines can each fit while their sum does not.
    for name, quantity in billed.items():
        stock = known[name].stock
        if quantity <= stock:
            continue
        findings.append(
            Finding(
                code="out_of_stock" if stock <= 0 else "exceeds_stock",
                severity=HOLD,
                message=f"Bills for {_show(quantity)} {name}; inventory shows {stock}",
                next_step="Check receiving records and the purchase order",
                marks=places[name],
            )
        )
    return findings


def _check_price(line, item, currency: str, settings: Settings) -> list[Finding]:
    if line.unit_price is None or line.unit_price < 0 or currency != settings.base_currency:
        return []  # reported elsewhere, or not comparable
    price, reference = line.unit_price, item.reference_price
    if reference is None:
        return [
            Finding(
                code="no_reference_price",
                severity=HOLD,
                message=f"{line.raw_name}: no reference price to compare {_money(price)} with",
                next_step="Check the price on the purchase order",
            )
        ]
    if price == reference:
        return []
    change = abs(price - reference) / reference * 100
    direction = "above" if price > reference else "below"
    message = (
        f"{line.raw_name}: {_money(price)} each is {change:.1f}% {direction} "
        f"the {_money(reference)} reference"
    )
    if price > reference * (1 + settings.price_tolerance):
        return [
            Finding(
                code="price_too_high",
                severity=HOLD,
                message=message,
                next_step="Check that the purchase order agrees to this price",
            )
        ]
    return [Finding(code="price_differs", severity=INFO, message=message)]


def _check_math(invoice: Invoice, settings: Settings) -> list[Finding]:
    findings = []
    currency = invoice.currency

    def compare(what: str, stated: Decimal | None, expected: Decimal, at: str):
        if stated is None or abs(stated - expected) <= settings.money_tolerance:
            return
        findings.append(
            Finding(
                code="math_error",
                severity=HOLD,
                message=(
                    f"{what} states {_money(stated, currency)} but works out to "
                    f"{_money(expected, currency)} "
                    f"(off by {_money(stated - expected, currency)})"
                ),
                next_step="Ask the vendor for a corrected invoice",
                marks=[at],
            )
        )

    if any(line.quantity is None or line.unit_price is None for line in invoice.items):
        return []  # can't be checked; already held as incomplete
    if not invoice.items:
        return []

    for position, line in enumerate(invoice.items):
        expected = line.quantity * line.unit_price
        compare(f"{line.raw_name} line", line.line_total, expected, f"item {position}")
    line_sum = sum((line.quantity * line.unit_price for line in invoice.items), Decimal(0))
    compare("Subtotal", invoice.subtotal, line_sum, "subtotal")
    expected_tax = None if invoice.tax_rate is None else line_sum * invoice.tax_rate
    if expected_tax is not None:
        compare("Tax", invoice.tax_amount, expected_tax, "tax")
    tax = invoice.tax_amount if invoice.tax_amount is not None else expected_tax or Decimal(0)
    compare("Total", invoice.total, line_sum + tax + (invoice.shipping or Decimal(0)), "total")
    return findings


def _check_extra_charges(invoice: Invoice, settings: Settings) -> list[Finding]:
    """Tax and shipping add up correctly at any size, so they need their own limits."""
    items = sum(
        (i.quantity * i.unit_price for i in invoice.items if i.quantity and i.unit_price),
        Decimal(0),
    )
    findings = []
    for name, amount, limit in (
        ("Tax", invoice.tax_amount, settings.max_tax_share),
        ("Shipping", invoice.shipping, settings.max_shipping_share),
    ):
        if amount is None or items <= 0 or amount <= items * limit:
            continue
        findings.append(
            Finding(
                code="extra_charge_too_high",
                severity=HOLD,
                message=f"{name} is {_money(amount, invoice.currency)}, "
                f"{amount / items * 100:.0f}% of the items; the limit is {limit * 100:.0f}%",
                next_step=f"Ask the vendor to explain the {name.lower()} charge",
                marks=[name.lower()],
            )
        )
    return findings


def _check_currency(invoice: Invoice, settings: Settings) -> list[Finding]:
    if invoice.currency != settings.base_currency:
        return [
            Finding(
                code="foreign_currency",
                severity=HOLD,
                message=f"Billed in {invoice.currency}, not {settings.base_currency}",
                next_step="Confirm the exchange rate and how to pay",
                marks=["total"],
            )
        ]
    if invoice.currency_assumed:
        message = f"No currency stated; assumed {settings.base_currency}"
        return [Finding(code="currency_assumed", severity=INFO, message=message)]
    return []


def _compared(new: Decimal | None, paid: Decimal) -> str:
    if new is None or new == paid:
        return "different"
    return f"{_money(abs(new - paid))} {'more' if new > paid else 'less'}"


def _check_history(invoice: Invoice, database: Database) -> list[Finding]:
    """Pay each vendor's invoice number once."""
    if not invoice.invoice_number:
        return []
    findings = []
    mine = fingerprint(invoice)
    for paid in database.payments():
        same_vendor = paid.vendor_key == vendor_key(invoice.vendor)
        same_number = paid.invoice_number == invoice.invoice_number
        if same_vendor != same_number and same_contents(paid.fingerprint, mine):
            # Changing the number or the vendor's name doesn't make it a new bill.
            changed = "vendor" if same_vendor else "invoice number"
            findings.append(
                Finding(
                    code="looks_already_paid",
                    severity=HOLD,
                    message=f"Same {changed}, items and total as {paid.invoice_number}, "
                    "which was already paid",
                    next_step="Check whether this is a new order or the same bill again",
                    marks=["invoice_number" if same_vendor else "vendor", "total"],
                )
            )
        elif not same_number:
            continue
        elif not same_vendor:
            # Two vendors can legitimately use the same number.
            findings.append(
                Finding(
                    code="number_used_by_other_vendor",
                    severity=WARN,
                    message=f"{invoice.invoice_number} was already paid to a different vendor",
                )
            )
        elif not paid.confirmed:
            findings.append(
                Finding(
                    code="payment_unconfirmed",
                    severity=HOLD,
                    message=f"An earlier payment of {invoice.invoice_number} was never confirmed",
                    next_step="Check with the bank whether the money was sent",
                )
            )
        elif paid.fingerprint == mine:
            findings.append(
                Finding(
                    code="duplicate",
                    severity=WARN,
                    message=f"{invoice.invoice_number} was already paid; this is the same bill",
                )
            )
        else:
            findings.append(
                Finding(
                    code="changed_after_payment",
                    severity=HOLD,
                    message=(
                        f"{invoice.invoice_number} was already paid at {_money(paid.total)}; "
                        f"this version is {_compared(invoice.total, paid.total)}"
                    ),
                    next_step="Decide whether any difference is owed",
                    marks=["invoice_number", "total"],
                )
            )
    return findings


def _check_rejections(invoice: Invoice, database: Database) -> list[Finding]:
    """A bill a person turned down can't come back and be paid automatically."""
    if not invoice.items or invoice.total is None:
        return []  # too little to recognize it by
    mine = fingerprint(invoice)
    vendor, number = json.loads(mine)[:2]
    before = database.rejections()
    if mine in before:
        message = f"{number or 'This bill'} was already rejected; this is the same bill"
        return [
            Finding(
                code="already_rejected", severity=REJECT, message=message, marks=["invoice_number"]
            )
        ]
    for old in before:
        old_vendor, old_number = json.loads(old)[:2]
        if old_vendor == vendor and (old_number == number or same_contents(old, mine)):
            return [
                Finding(
                    code="rejected_before",
                    severity=HOLD,
                    message=f"Looks like {old_number or 'a bill'}, which was rejected",
                    next_step="Check that the reason it was rejected has been fixed",
                    marks=["invoice_number"],
                )
            ]
    return []


def _check_fraud(
    invoice: Invoice, earlier: list[Finding], settings: Settings
) -> list[Finding]:
    signals, marks = [], []
    for pattern, sign in ((_PRESSURE, "pressure to pay"), (_RISKY_PAYMENT, "risky payment method")):
        if match := pattern.search(invoice.source_text):
            signals.append(f"{sign} ({match[0]!r})")
            marks += [
                field
                for field in ("payment_terms", "notes")
                if pattern.search(getattr(invoice, field) or "")
            ]
    # "Upon receipt" is ordinary wording: still held, but not suspicious.
    if (
        invoice.due_date is None
        and invoice.due_date_raw
        and "receipt" not in invoice.due_date_raw.lower()
    ):
        signals.append(f"nonsensical due date ({invoice.due_date_raw!r})")
    if (invoice.sender_email or "").lower().endswith(_LOW_TRUST_DOMAINS):
        signals.append(f"low-trust sender domain ({invoice.sender_email.split('@')[-1]})")
    if not signals:
        return []

    summary = "; ".join(signals)
    if len(signals) < settings.fraud_signal_limit:
        return [Finding(code="fraud_signal", severity=WARN, message=f"Warning sign: {summary}")]
    # The bad due date is itself a signal, so it can't also be the failed check.
    failed = any(
        f.severity in (HOLD, REJECT) and f.code != "missing_due_date" for f in earlier
    )
    return [
        Finding(
            code="suspected_fraud",
            severity=REJECT if failed else HOLD,
            message=f"Several warning signs: {summary}",
            next_step="Confirm with the vendor using contact details already on file",
            marks=list(dict.fromkeys(marks)),
        )
    ]


def _check_payment_scam(invoice: Invoice) -> list[Finding]:
    text, notes = (" ".join((t or "").split()) for t in (invoice.source_text, invoice.notes))
    found = [match[0] for p in (_REDIRECT, _NO_CHECKING) if (match := p.search(text))]
    if not found:
        return []
    return [
        Finding(
            code="payment_scam",
            severity=HOLD,
            message="Possible payment scam: " + " and ".join(f'"{words}"' for words in found),
            next_step="Confirm with the vendor using contact details already on file",
            marks=["notes"] if any(words in notes for words in found) else [],
        )
    ]


def _check_dates(invoice: Invoice, as_of: date, settings: Settings) -> list[Finding]:
    findings = []
    # One day of slack, because a vendor's time zone can be ahead of ours.
    if invoice.invoice_date and invoice.invoice_date > as_of + timedelta(days=1):
        findings.append(
            Finding(
                code="future_invoice_date",
                severity=HOLD,
                message=f"Dated {invoice.invoice_date}, which is in the future",
                next_step="Ask the vendor for a corrected invoice",
                marks=["invoice_date"],
            )
        )
    if invoice.due_date is None:
        return findings
    if invoice.due_date < as_of:
        days = (as_of - invoice.due_date).days
        message = f"Past due by {days} day{'' if days == 1 else 's'}"
        findings.append(Finding(code="past_due", severity=WARN, message=message))
    if invoice.invoice_date and invoice.due_date < invoice.invoice_date:
        message = f"Due {invoice.due_date}, before the invoice date {invoice.invoice_date}"
        findings.append(
            Finding(
                code="due_before_invoice",
                severity=HOLD,
                message=message,
                next_step="Ask the vendor for a corrected invoice",
                marks=["invoice_date", "due_date"],
            )
        )
    terms = re.search(r"\bnet\s*(\d{1,3})\b", invoice.payment_terms or "", re.IGNORECASE)
    if terms and invoice.invoice_date:
        expected = invoice.invoice_date + timedelta(days=int(terms[1]))
        if abs((invoice.due_date - expected).days) > settings.terms_tolerance_days:
            message = f"Due {invoice.due_date}, but {terms[0]} terms mean {expected}"
            findings.append(Finding(code="terms_mismatch", severity=WARN, message=message))
    return findings


def _note_size(invoice: Invoice, settings: Settings) -> list[Finding]:
    if invoice.total is None or invoice.currency != settings.base_currency:
        return []
    if invoice.total > settings.scrutiny_threshold:
        message = f"Over {_money(settings.scrutiny_threshold)}: needs a second check"
        return [Finding(code="over_threshold", severity=INFO, message=message)]
    if invoice.total >= settings.near_limit_floor:
        message = f"Just under the {_money(settings.scrutiny_threshold)} limit"
        return [Finding(code="near_limit", severity=INFO, message=message)]
    return []

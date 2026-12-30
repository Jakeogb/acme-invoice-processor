"""Turn text as found on an invoice into typed, comparable values.

Rule: fix only what is unambiguous and log it; otherwise report the value as
unreadable. Never guess.
"""

import re
from datetime import date, datetime
from decimal import Decimal

from .config import DEFAULT_SETTINGS
from .models import Correction, Invoice, Issue, LineItem, RawInvoice

DATE_FORMATS = (
    "%Y-%m-%d",
    "%m/%d/%Y",  # US order: Acme is a US company billing in USD
    "%b %d %Y",
    "%B %d %Y",
    "%d-%b-%Y",
    "%d %b %Y",
    "%d %B %Y",
)
CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP"}
CURRENCY_CODES = "USD|EUR|GBP|CAD|AUD|JPY|CHF|MXN|CNY|INR"

# Plain or correctly comma-grouped. "3.750,00" fails on purpose: reading it as
# 3.75 would be worse than reporting it as unreadable.
_NUMBER = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+")


def fix_digits(text: str) -> str:
    """Repair a letter O used as a zero: '2O26' to '2026', '500.OO' to '500.00'."""
    previous = None
    while previous != text:
        previous = text
        text = re.sub(r"(?<=\d)[Oo]|(?<=\d\.)[Oo]|[Oo](?=\d)", "0", text)
    return text


def parse_number(raw: str) -> Decimal | None:
    # Quantities and prices often carry wording: "x12", "qty 5", "$400.00 each".
    text = re.sub(r"^\s*(?:x|qty:?|@)\s*(?=[\d$€£-])", "", raw, flags=re.IGNORECASE)
    text = re.sub(r"(?<=\d)\s*(?:each|ea\.?|units?|pcs)\s*$", "", text, flags=re.IGNORECASE)
    text = re.sub(rf"[$€£\s]|{CURRENCY_CODES}", "", text)
    negative = False
    if text.startswith("(") and text.endswith(")"):  # accounting style
        negative, text = True, text[1:-1]
    elif text[:1] in ("-", "−"):
        negative, text = True, text[1:]
    if not _NUMBER.fullmatch(text):
        return None
    value = Decimal(text.replace(",", ""))
    return -value if negative else value


def parse_rate(raw: str) -> Decimal | None:
    """'6%' and '0.06' both become 0.06."""
    text = raw.strip()
    value = parse_number(text.removesuffix("%"))
    if value is None:
        return None
    return value / 100 if text.endswith("%") or value > 1 else value


def parse_date(raw: str) -> date | None:
    text = re.sub(r"\s+", " ", raw.replace(",", " ")).strip()
    for pattern in DATE_FORMATS:
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


def normalize_invoice_number(raw: str) -> str:
    """'INV 1012', '#INV-1012' and '1012' all become 'INV-1012'."""
    text = raw.strip().lstrip("#").strip().upper()
    match = re.fullmatch(r"(?:INV[\s\-#]*)?(\d+)", text)
    return f"INV-{match[1]}" if match else text


# Spelled out so "Widgets Inc." and "Widgets Incorporated" are one vendor. Never
# removed: "Widgets LLC" and "Widgets Inc." can be different companies.
_COMPANY_ENDINGS = {
    "inc": "incorporated",
    "co": "company",
    "corp": "corporation",
    "ltd": "limited",
    "llc": "limited liability company",
}


def standard_vendor(raw: str) -> str:
    """'Widgets, Inc.' and 'WIDGETS INCORPORATED' both become 'widgets incorporated'."""
    text = re.sub(r"\bl\.\s?l\.\s?c\b", "llc", raw.lower())
    words = re.sub(r"[\W_]+", " ", text).split()
    # Endings can stack ("Trading Co., Ltd."), but the first word is always the name.
    for i in range(len(words) - 1, 0, -1):
        if words[i] not in _COMPANY_ENDINGS and words[i] not in _COMPANY_ENDINGS.values():
            break
        words[i] = _COMPANY_ENDINGS.get(words[i], words[i])
    return " ".join(words)


def split_item_name(raw: str) -> tuple[str, str | None]:
    """'WidgetA (rush order)' becomes ('WidgetA', 'rush order')."""
    match = re.fullmatch(r"(.+?)\s*\(([^()]*)\)", raw.strip())
    return (match[1], match[2].strip() or None) if match else (raw.strip(), None)


def _blank_to_none(text: str | None) -> str | None:
    return (text.strip() or None) if text else None


class _Reader:
    """Parses fields while collecting every correction and unreadable value."""

    def __init__(self, issues: list[Issue]):
        self.issues = list(issues)
        self.corrections: list[Correction] = []

    def read(self, field, raw, parse):
        raw = _blank_to_none(raw)
        if raw is None:
            return None
        value = parse(raw)
        if value is not None:
            return value
        fixed = fix_digits(raw)
        value = parse(fixed) if fixed != raw else None
        if value is None:
            self.issues.append(Issue(field=field, message=f"could not read {raw!r}"))
        else:
            self.corrections.append(Correction(field=field, raw=raw, value=str(value)))
        return value


def _currency(raw: RawInvoice, source_text: str, reader: _Reader) -> tuple[str, bool]:
    stated = _blank_to_none(raw.currency)
    if stated:
        return CURRENCY_SYMBOLS.get(stated, stated.upper()), False
    found = {code for symbol, code in CURRENCY_SYMBOLS.items() if symbol in source_text}
    codes = set(re.findall(rf"\b(?:{CURRENCY_CODES})\b", source_text))
    found |= codes
    # "$ ... CAD" means Canadian dollars, not two currencies.
    if "$" in source_text and codes and "USD" not in codes:
        found.discard("USD")
    if len(found) > 1:
        reader.issues.append(
            Issue(field="currency", message=f"mentions several: {', '.join(sorted(found))}")
        )
        found -= {DEFAULT_SETTINGS.base_currency}
        return sorted(found)[0], False
    if found:
        return found.pop(), False
    return DEFAULT_SETTINGS.base_currency, True


def build_invoice(raw: RawInvoice, source_file: str, source_text: str) -> Invoice:
    reader = _Reader(raw.issues)
    items = []
    for position, line in enumerate(raw.items, start=1):
        raw_name = _blank_to_none(line.name) or ""
        name, name_note = split_item_name(raw_name)
        # Named in words: "items[2]" means different lines to different readers.
        where = f"line {position} ({raw_name or 'no name'})"
        items.append(
            LineItem(
                raw_name=raw_name,
                name=name,
                quantity=reader.read(f"{where} quantity", line.quantity, parse_number),
                unit_price=reader.read(f"{where} unit price", line.unit_price, parse_number),
                line_total=reader.read(f"{where} amount", line.line_total, parse_number),
                note=_blank_to_none(line.note) or name_note,
            )
        )

    number = _blank_to_none(raw.invoice_number)
    values = {
        "invoice_date": reader.read("invoice_date", raw.invoice_date, parse_date),
        "due_date": reader.read("due_date", raw.due_date, parse_date),
        "subtotal": reader.read("subtotal", raw.subtotal, parse_number),
        "tax_rate": reader.read("tax_rate", raw.tax_rate, parse_rate),
        "tax_amount": reader.read("tax_amount", raw.tax_amount, parse_number),
        "shipping": reader.read("shipping", raw.shipping, parse_number),
        "total": reader.read("total", raw.total, parse_number),
    }
    currency, assumed = _currency(raw, source_text, reader)
    return Invoice(
        source_file=source_file,
        source_text=source_text,
        invoice_number=normalize_invoice_number(number) if number else None,
        revision=_blank_to_none(raw.revision),
        vendor=_blank_to_none(raw.vendor),
        vendor_alias=_blank_to_none(raw.vendor_alias),
        vendor_address=_blank_to_none(raw.vendor_address),
        sender_email=_blank_to_none(raw.sender_email),
        due_date_raw=_blank_to_none(raw.due_date),
        items=items,
        currency=currency,
        currency_assumed=assumed,
        payment_terms=_blank_to_none(raw.payment_terms),
        notes=_blank_to_none(raw.notes),
        corrections=reader.corrections,
        issues=reader.issues,
        **values,
    )

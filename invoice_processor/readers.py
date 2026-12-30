"""Read an invoice file into an Invoice, one reader per format.

These readers use fixed rules, no AI. Text they can't account for is reported
as an issue rather than dropped, so a missed line can't go unnoticed.
"""

import csv
import io
import json
import re
import threading
import xml.etree.ElementTree as ET
from decimal import Decimal
from pathlib import Path

import pymupdf

from .models import Invoice, Issue, RawInvoice, RawLineItem
from .normalize import build_invoice

_PDF_LOCK = threading.Lock()  # PyMuPDF can't be used by two threads at once


class InvoiceReadError(Exception):
    """The file can't be read as a single invoice."""


def read_invoice(path: str | Path) -> Invoice:
    path = Path(path)
    if not path.is_file():
        raise InvoiceReadError(f"File not found: {path}")
    reader = _READERS.get(path.suffix.lower())
    if reader is None:
        supported = ", ".join(sorted(_READERS))
        raise InvoiceReadError(f"Unsupported file type {path.suffix!r}. Supported: {supported}")
    text = _pdf_text(path) if path.suffix.lower() == ".pdf" else _decode(path)
    if not text.strip():
        raise InvoiceReadError(f"{path.name} contains no readable text")
    return build_invoice(reader(text), path.name, text)


def _decode(path: Path) -> str:
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _text(value) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    return str(value)


def _set(raw: RawInvoice, field: str, value: str | None) -> None:
    """Keep the first value; report a second that disagrees."""
    value = (value or "").strip()
    if not value:
        return
    current = getattr(raw, field)
    if current is None:
        setattr(raw, field, value)
    elif current != value:
        raw.issues.append(
            Issue(field=field, message=f"stated twice: {current!r} and {value!r}")
        )


# --- JSON -------------------------------------------------------------------


def _read_json(text: str) -> RawInvoice:
    try:
        # Decimal keeps money exact; NaN and Infinity stay text and are reported.
        data = json.loads(text, parse_float=Decimal, parse_constant=str)
    except json.JSONDecodeError as error:
        raise InvoiceReadError(f"Invalid JSON: {error}") from error
    if not isinstance(data, dict):
        raise InvoiceReadError("JSON does not contain a single invoice object")
    lines = data.get("line_items") or []
    if not isinstance(lines, list) or not all(isinstance(line, dict) for line in lines):
        raise InvoiceReadError("JSON line_items is not a list of items")

    vendor = data.get("vendor")
    vendor = vendor if isinstance(vendor, dict) else {"name": vendor}
    return RawInvoice(
        invoice_number=_text(data.get("invoice_number")),
        revision=_text(data.get("revision")),
        vendor=_text(vendor.get("name")),
        vendor_address=_text(vendor.get("address")),
        invoice_date=_text(data.get("date")),
        due_date=_text(data.get("due_date")),
        items=[
            RawLineItem(
                name=_text(line.get("item")),
                quantity=_text(line.get("quantity")),
                unit_price=_text(line.get("unit_price")),
                line_total=_text(line.get("amount")),
                note=_text(line.get("note")),
            )
            for line in lines
        ],
        subtotal=_text(data.get("subtotal")),
        tax_rate=_text(data.get("tax_rate")),
        tax_amount=_text(data.get("tax_amount")),
        shipping=_text(data.get("shipping")),
        total=_text(data.get("total")),
        currency=_text(data.get("currency")),
        payment_terms=_text(data.get("payment_terms")),
        notes=_text(data.get("notes")),
    )


# --- XML --------------------------------------------------------------------


def _read_xml(text: str) -> RawInvoice:
    # Invoices need no DTD, and DTDs enable entity-expansion attacks.
    if "<!DOCTYPE" in text.upper():
        raise InvoiceReadError("XML with a DOCTYPE is not accepted")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as error:
        raise InvoiceReadError(f"Invalid XML: {error}") from error
    if root.tag != "invoice":
        raise InvoiceReadError("XML does not contain a single invoice")

    def get(path: str) -> str | None:
        return root.findtext(path)

    return RawInvoice(
        invoice_number=get("header/invoice_number"),
        revision=get("header/revision"),
        vendor=get("header/vendor"),
        invoice_date=get("header/date"),
        due_date=get("header/due_date"),
        currency=get("header/currency"),
        items=[
            RawLineItem(
                name=item.findtext("name"),
                quantity=item.findtext("quantity"),
                unit_price=item.findtext("unit_price"),
                line_total=item.findtext("amount"),
                note=item.findtext("note"),
            )
            for item in root.findall("line_items/item")
        ],
        subtotal=get("totals/subtotal"),
        tax_rate=get("totals/tax_rate"),
        tax_amount=get("totals/tax_amount"),
        shipping=get("totals/shipping"),
        total=get("totals/total"),
        payment_terms=get("payment_terms"),
        notes=get("notes"),
    )


# --- CSV --------------------------------------------------------------------

_CSV_FIELDS = {
    "invoice number": "invoice_number",
    "revision": "revision",
    "vendor": "vendor",
    "date": "invoice_date",
    "due date": "due_date",
    "subtotal": "subtotal",
    "tax rate": "tax_rate",
    "tax": "tax_amount",
    "tax amount": "tax_amount",
    "shipping": "shipping",
    "total": "total",
    "currency": "currency",
    "payment terms": "payment_terms",
    "notes": "notes",
}
_CSV_ITEM_FIELDS = {
    "item": "name",
    "description": "name",
    "qty": "quantity",
    "quantity": "quantity",
    "unit price": "unit_price",
    "line total": "line_total",
    "amount": "line_total",
    "note": "note",
}


def _read_csv(text: str) -> RawInvoice:
    rows = [[cell.strip() for cell in row] for row in csv.reader(io.StringIO(text))]
    rows = [row for row in rows if any(row)]
    if not rows:
        raise InvoiceReadError("CSV contains no data")
    header = [cell.lower().replace("_", " ") for cell in rows[0]]
    if header == ["field", "value"]:
        return _read_field_value_csv(rows[1:])
    if not {"invoice number", "vendor"} <= set(header) or not set(header) & {"item", "description"}:
        raise InvoiceReadError(f"Unrecognized CSV columns: {', '.join(rows[0])}")
    return _read_table_csv(header, rows[1:])


def _read_field_value_csv(rows: list[list[str]]) -> RawInvoice:
    """One field per row. Each 'item' row starts a new line item."""
    raw = RawInvoice()
    for row in rows:
        key = row[0].lower().replace("_", " ")
        value = row[1] if len(row) > 1 else ""
        if key in _CSV_ITEM_FIELDS:
            attribute = _CSV_ITEM_FIELDS[key]
            if attribute == "name":
                raw.items.append(RawLineItem(name=value))
            elif raw.items and getattr(raw.items[-1], attribute) is None:
                setattr(raw.items[-1], attribute, value)
            else:
                raw.issues.append(Issue(field=key, message=f"{value!r} belongs to no item"))
        elif key in _CSV_FIELDS:
            _set(raw, _CSV_FIELDS[key], value)
        else:
            raw.issues.append(Issue(field="text", message=f"unrecognized row: {','.join(row)}"))
    return raw


def _read_table_csv(header: list[str], rows: list[list[str]]) -> RawInvoice:
    """One item per row, then 'Subtotal:' style rows with no item."""
    raw = RawInvoice()
    for row in rows:
        cells = dict(zip(header, row))
        item = {_CSV_ITEM_FIELDS[k]: v for k, v in cells.items() if k in _CSV_ITEM_FIELDS and v}
        if "name" in item:
            for key, value in cells.items():
                if key in _CSV_FIELDS:
                    _set(raw, _CSV_FIELDS[key], value)
            raw.items.append(RawLineItem(**item))
            continue
        filled = [cell for cell in row if cell]
        if len(filled) != 2 or not _read_labels(raw, f"{filled[0].rstrip(':')}: {filled[1]}"):
            raw.issues.append(Issue(field="text", message=f"unrecognized row: {','.join(row)}"))
    if any(issue.field == "invoice_number" for issue in raw.issues):
        raise InvoiceReadError("CSV contains more than one invoice number")
    return raw


# --- Plain text and PDF -----------------------------------------------------

# Order matters: "due date" must be tried before "date".
_LABELS = {
    "invoice_number": r"inv(?:oice)?\s*(?:number|num|no\.?|\#)?",
    "due_date": r"due(?:\s+(?:date|dt))?",
    "invoice_date": r"(?:invoice\s+)?(?:date|dt)",
    "vendor": r"vendor|vndr|supplier",
    "from": r"from",
    "ignore": r"(?:bill\s+)?to|subject|attn|items(?:\s+ordered)?|itms",
    "subtotal": r"sub[\s-]?total",
    "tax_amount": r"(?:sales\s+)?(?:tax|vat)\s*(?:\((?P<rate>[\d.]+\s*%)\))?",
    "shipping": r"shipping|freight",
    "total": r"(?:grand\s+|invoice\s+)?total(?:\s+(?:amount|due))?|amount(?:\s+due)?|amt",
    "payment_terms": r"(?:payment\s+|pymnt\s+)?terms",
    "currency": r"currency",
    "revision": r"revision",
    "notes": r"notes?",
}
# A label starts a line or follows a gap of two or more spaces.
_LABEL = re.compile(
    r"(?:^|(?<=\s\s))(?:"
    + "|".join(f"(?P<{name}>{pattern})" for name, pattern in _LABELS.items())
    + r")\s*:",
    re.IGNORECASE,
)

_AMOUNT = r"-?\s?[$€£]\s?-?[\dOo.,]*\d[\dOo.,]*|-?[\d,]+\.[\dOo]{2}"
_ITEM = re.compile(
    rf"""^[-*•]?\s*
    (?P<name>[A-Za-z][^:$€£]*?)\s+
    (?:qty:?\s*|x\s?)?(?P<quantity>-?[\dOo,]*\d[\dOo,]*(?:\.\d+)?)\s+
    (?:unit\ price:?\s*|@\s*)?(?P<unit_price>{_AMOUNT})
    (?:\s*(?:ea|each)\b\.?)?
    (?:\s+(?P<line_total>{_AMOUNT}))?
    (?:\s+(?P<note>[A-Za-z].*))?$""",
    re.IGNORECASE | re.VERBOSE,
)
_HAS_MONEY = re.compile(r"[$€£]\s*-?\d")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _read_labels(raw: RawInvoice, line: str) -> bool:
    """Read every 'Label: value' on a line. Returns whether any was found."""
    matches = list(_LABEL.finditer(line))
    for match, following in zip(matches, [*matches[1:], None]):
        value = line[match.end() : following.start() if following else None].strip()
        field = match.lastgroup if match.lastgroup != "rate" else "tax_amount"
        if field == "ignore":
            continue
        if field == "from":
            email = _EMAIL.search(value)
            _set(raw, "sender_email" if email else "vendor", email[0] if email else value)
            continue
        if field == "tax_amount" and match["rate"]:
            _set(raw, "tax_rate", match["rate"])
        _set(raw, field, value)
    return bool(matches)


def _read_text(text: str) -> RawInvoice:
    raw = RawInvoice()
    in_notes = False
    for line in (line.strip() for line in text.splitlines()):
        if not line:
            in_notes = False
        elif title := re.fullmatch(r"invoice\s*#\s*(\S+)", line, re.IGNORECASE):
            _set(raw, "invoice_number", title[1])
        elif _read_labels(raw, line):
            in_notes = [*_LABEL.finditer(line)][-1].lastgroup == "notes"
        elif in_notes:
            raw.notes = f"{raw.notes or ''} {line}".strip()
        elif item := _ITEM.match(line):
            raw.items.append(RawLineItem(**item.groupdict()))
        elif alias := re.fullmatch(r"\(formerly\s+(.+)\)", line, re.IGNORECASE):
            raw.vendor_alias = alias[1]
        elif _HAS_MONEY.search(line):
            raw.issues.append(Issue(field="text", message=f"unread line with money: {line!r}"))
    return raw


def _pdf_text(path: Path) -> str:
    """Rebuild visual rows from word positions, so table rows stay together."""
    try:
        with _PDF_LOCK, pymupdf.open(path) as document:
            if document.needs_pass:
                raise InvoiceReadError(f"{path.name} is password protected")
            pages = [_page_rows(page) for page in document]
    except (pymupdf.FileDataError, pymupdf.EmptyFileError) as error:
        raise InvoiceReadError(f"Invalid PDF: {error}") from error
    text = "\n".join(pages)
    if not text.strip():
        raise InvoiceReadError(f"{path.name} has no text layer; it is probably a scan and needs OCR")
    return text


def _page_rows(page) -> str:
    rows: list[list[tuple]] = []
    for word in sorted(page.get_text("words"), key=lambda w: ((w[1] + w[3]) / 2, w[0])):
        middle = (word[1] + word[3]) / 2
        if rows and abs(middle - (rows[-1][0][1] + rows[-1][0][3]) / 2) <= 3:
            rows[-1].append(word)
        else:
            rows.append([word])
    lines = []
    for row in rows:
        row.sort(key=lambda w: w[0])
        line = row[0][4]
        for left, right in zip(row, row[1:]):
            character_width = (left[2] - left[0]) / len(left[4])
            wide_gap = right[0] - left[2] > 1.2 * character_width
            line += ("  " if wide_gap else " ") + right[4]
        lines.append(line)
    return "\n".join(lines)


_READERS = {
    ".json": _read_json,
    ".xml": _read_xml,
    ".csv": _read_csv,
    ".txt": _read_text,
    ".pdf": _read_text,
}
SUPPORTED_TYPES = frozenset(_READERS)


def quick_look(path: Path) -> Invoice | None:
    """A first reading without AI, or None. The workflow reports any problem properly."""
    try:
        return read_invoice(path)
    except Exception:
        return None

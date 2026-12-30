"""Every provided file: what we read from it and what the rules decide."""

from decimal import Decimal

import pytest

from invoice_processor.database import fingerprint
from invoice_processor.readers import read_invoice
from invoice_processor.validation import validate

from .conftest import AS_OF, INVOICES

# file: (total, line count, outcome, codes that must cause a hold or rejection)
EXPECTED = {
    "invoice_1001.txt": ("5000", 2, "pass", set()),
    "invoice_1002.txt": ("15000", 1, "hold", {"exceeds_stock"}),
    "invoice_1003.txt": (
        "100000",
        1,
        "reject",
        {
            "unapproved_vendor",
            "out_of_stock",
            "no_reference_price",
            "missing_due_date",
            "suspected_fraud",
        },
    ),
    "invoice_1004.json": ("1890", 2, "pass", set()),
    "invoice_1004_revised.json": ("5940", 3, "pass", set()),
    "invoice_1005.json": ("15225", 3, "hold", {"exceeds_stock"}),
    "invoice_1006.csv": ("2750", 2, "pass", set()),
    "invoice_1007.csv": ("15525", 3, "hold", {"exceeds_stock", "math_error"}),
    "invoice_1008.txt": ("9900", 2, "hold", {"unknown_item", "unapproved_vendor"}),
    "invoice_1009.json": (
        "-250",
        2,
        "reject",
        {
            "missing_vendor",
            "missing_due_date",
            "non_positive_quantity",
            "non_positive_total",
            "math_error",
        },
    ),
    "invoice_1010.txt": ("7185", 4, "hold", {"price_too_high"}),
    "invoice_1011.pdf": ("3000", 2, "pass", set()),
    "invoice_1011.txt": ("3000", 2, "pass", set()),
    "invoice_1012.pdf": ("9975", 3, "pass", set()),
    "invoice_1012.txt": ("9975", 3, "pass", set()),
    "invoice_1013.json": ("22562.80", 8, "hold", {"exceeds_stock", "math_error"}),
    "invoice_1013.pdf": ("22562.80", 8, "hold", {"exceeds_stock", "math_error"}),
    "invoice_1014.xml": ("4125", 2, "hold", {"foreign_currency"}),
    "invoice_1015.csv": ("6500", 3, "pass", set()),
    "invoice_1016.json": ("3233", 3, "hold", {"unknown_item"}),
}


def test_every_provided_file_is_covered():
    assert {p.name for p in INVOICES.iterdir()} == set(EXPECTED)


@pytest.mark.parametrize("name", EXPECTED)
def test_sample_invoice(name, database):
    total, line_count, outcome, blocking = EXPECTED[name]
    invoice = read_invoice(INVOICES / name)
    assert invoice.total == Decimal(total)
    assert len(invoice.items) == line_count
    assert invoice.invoice_number == "INV-" + name[8:12]

    report = validate(invoice, database, as_of=AS_OF)
    found = {f.code for f in report.findings if f.severity in ("hold", "reject")}
    assert report.outcome == outcome
    assert found == blocking


@pytest.mark.parametrize(
    "first, second",
    [
        ("invoice_1011.txt", "invoice_1011.pdf"),
        ("invoice_1012.txt", "invoice_1012.pdf"),
        ("invoice_1013.json", "invoice_1013.pdf"),
    ],
)
def test_same_invoice_reads_the_same_in_both_formats(first, second):
    assert fingerprint(read_invoice(INVOICES / first)) == fingerprint(
        read_invoice(INVOICES / second)
    )


def messages(name, database):
    report = validate(read_invoice(INVOICES / name), database, as_of=AS_OF)
    return " | ".join(f.message for f in report.findings)


def test_1013_adds_up_repeated_items(database):
    text = messages("invoice_1013.json", database)
    for expected in ("22 WidgetA", "18 WidgetB", "9 GadgetX", "off by $50.00"):
        assert expected in text


def test_1007_reports_the_110_dollar_error(database):
    assert "off by -$110.00" in messages("invoice_1007.csv", database)


def test_1012_logs_both_letter_o_fixes():
    fixes = {c.field: c.value for c in read_invoice(INVOICES / "invoice_1012.txt").corrections}
    assert fixes == {"invoice_date": "2026-01-26", "line 2 (WidgetB) amount": "3500.00"}

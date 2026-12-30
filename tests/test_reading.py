"""Parsing details, bad files and the database setup."""

import sqlite3
from datetime import date
from decimal import Decimal

import pytest

from invoice_processor.database import Database
from invoice_processor.normalize import (
    fix_digits,
    normalize_invoice_number,
    parse_date,
    parse_number,
    parse_rate,
    split_item_name,
)
from invoice_processor.readers import InvoiceReadError, read_invoice


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("$1,234.50", "1234.50"),
        ("(250.00)", "-250.00"),
        ("-$250", "-250"),
        ("$-250", "-250"),
        ("1,000,000", "1000000"),
        ("x12", "12"),
        ("qty 5", "5"),
        ("$400.00 each", "400.00"),
        ("$750 ea", "750"),
        ("12 boxes of 5", None),
        ("3.750,00", None),
        ("1,00", None),
        ("abc", None),
        ("NaN", None),
        ("$", None),
    ],
)
def test_parse_number(raw, expected):
    assert parse_number(raw) == (None if expected is None else Decimal(expected))


@pytest.mark.parametrize(
    "raw",
    ["2026-01-28", "01/28/2026", "Jan 28 2026", "January 28, 2026", "28-Jan-2026"],
)
def test_parse_date_formats(raw):
    assert parse_date(raw) == date(2026, 1, 28)


@pytest.mark.parametrize("raw", ["yesterday", "2026-02-30", "28/01/2026"])
def test_parse_date_rejects_unusable_values(raw):
    assert parse_date(raw) is None


@pytest.mark.parametrize("raw", ["INV-1012", "INV 1012", "1012", "#inv-1012"])
def test_invoice_number_formats(raw):
    assert normalize_invoice_number(raw) == "INV-1012"


def test_other_small_parsers():
    assert parse_rate("6%") == parse_rate("0.06") == Decimal("0.06")
    assert split_item_name("WidgetA (rush order)") == ("WidgetA", "rush order")


def test_letter_o_repairs():
    assert fix_digits("$500.OO") == "$500.00"
    assert fix_digits("26-Jan-2O26") == "26-Jan-2026"
    assert fix_digits("28-Oct-2026") == "28-Oct-2026"


def write(tmp_path, name, content):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "name, content, message",
    [
        ("a.json", "{not json", "Invalid JSON"),
        ("a.json", "[]", "single invoice"),
        ("a.xml", "<invoice>", "Invalid XML"),
        ("a.xml", "<!DOCTYPE x><invoice/>", "DOCTYPE"),
        ("a.csv", "color,size\nred,2", "Unrecognized CSV"),
        ("a.csv", ",,\n", "no data"),
        ("a.csv", "Invoice Number,Vendor,Item\n1,V,A\n2,V,B", "more than one invoice"),
        ("a.txt", "  ", "no readable text"),
        ("a.pdf", "not a pdf", "Invalid PDF"),
        ("a.docx", "x", "Unsupported file type"),
    ],
)
def test_bad_files_give_a_clear_error(tmp_path, name, content, message):
    with pytest.raises(InvoiceReadError, match=message):
        read_invoice(write(tmp_path, name, content))


def test_missing_file():
    with pytest.raises(InvoiceReadError, match="File not found"):
        read_invoice("nope.txt")


def test_scanned_pdf_is_reported(tmp_path):
    import pymupdf

    with pymupdf.open() as document:
        document.new_page()
        document.save(tmp_path / "scan.pdf")
    with pytest.raises(InvoiceReadError, match="OCR"):
        read_invoice(tmp_path / "scan.pdf")


def test_unread_money_and_conflicting_totals_are_reported(tmp_path):
    text = "Vendor: V\nTotal: $100\nTotal: $900\nHandling surcharge $75 flat\n"
    issues = {i.field: i.message for i in read_invoice(write(tmp_path, "a.txt", text)).issues}
    assert "$900" in issues["total"]
    assert "$75" in issues["text"]


def test_initialize_is_repeatable_and_keeps_changed_stock(tmp_path):
    database = Database(tmp_path / "x.db")
    database.initialize()
    connection = sqlite3.connect(database.path)
    connection.execute("UPDATE inventory SET stock = 99 WHERE item = 'WidgetA'")
    connection.commit()
    connection.close()
    database.initialize()
    assert database.find_item("WidgetA").stock == 99


def test_works_with_a_database_made_from_the_readme_snippet(tmp_path):
    connection = sqlite3.connect(tmp_path / "x.db")
    connection.execute("CREATE TABLE inventory (item TEXT PRIMARY KEY, stock INTEGER)")
    connection.execute("INSERT INTO inventory VALUES ('WidgetA', 15)")
    connection.commit()
    connection.close()
    database = Database(tmp_path / "x.db")
    database.initialize()
    assert database.find_item("WidgetA").reference_price == Decimal("250.00")
    assert database.find_item("GadgetX").stock == 5

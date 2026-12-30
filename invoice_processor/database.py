"""Local SQLite store: inventory, reference prices and paid invoices."""

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .models import Invoice

# From the README.
SEED_STOCK = {"WidgetA": 15, "WidgetB": 10, "GadgetX": 5, "FakeItem": 0}

# Our assumption: the usual prices across the sample invoices.
# FakeItem has none on purpose.
SEED_PRICES = {"WidgetA": "250.00", "WidgetB": "500.00", "GadgetX": "750.00"}

# The inventory table matches the README exactly, so a database made with the
# README's own snippet also works. Prices live in a separate table.
SCHEMA = """
CREATE TABLE IF NOT EXISTS inventory (item TEXT PRIMARY KEY, stock INTEGER);
CREATE TABLE IF NOT EXISTS reference_prices (
    item TEXT PRIMARY KEY,
    unit_price TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paid_invoices (
    vendor_key TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    revision TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    total TEXT NOT NULL,
    paid_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (vendor_key, invoice_number)
);
"""


def match_key(text: str) -> str:
    """'Widget A', 'widget-a' and 'WidgetA' share a key; 'WidgetC' does not."""
    return re.sub(r"[\W_]+", "", text).lower()


def fingerprint(invoice: Invoice) -> str:
    """Identify the same bill regardless of file format or line order."""
    lines = sorted(
        (match_key(i.name), _plain(i.quantity), _plain(i.unit_price)) for i in invoice.items
    )
    return json.dumps(
        [
            match_key(invoice.vendor or ""),
            invoice.invoice_number,
            invoice.revision or "",
            invoice.currency,
            _plain(invoice.total),
            lines,
        ]
    )


def _plain(value: Decimal | None) -> str:
    """10, 10.0 and 10.00 must compare equal."""
    return "" if value is None else format(value.normalize(), "f")


@dataclass(frozen=True)
class StockItem:
    item: str
    stock: int
    reference_price: Decimal | None


@dataclass(frozen=True)
class PaidInvoice:
    vendor_key: str
    invoice_number: str
    revision: str
    fingerprint: str
    total: Decimal


class Database:
    def __init__(self, path: str | Path = "inventory.db"):
        self.path = str(path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path)
        try:
            with connection:  # commit on success, roll back on error
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        """Create and seed tables. Safe to repeat; never overwrites stock."""
        with self._connect() as db:
            db.executescript(SCHEMA)
            db.executemany(
                "INSERT INTO inventory VALUES (?, ?) ON CONFLICT(item) DO NOTHING",
                SEED_STOCK.items(),
            )
            db.executemany(
                "INSERT INTO reference_prices VALUES (?, ?) ON CONFLICT(item) DO NOTHING",
                SEED_PRICES.items(),
            )

    def find_item(self, name: str) -> StockItem | None:
        """Exact match apart from spacing, case and punctuation. No guessing."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT i.item, i.stock, p.unit_price FROM inventory i "
                "LEFT JOIN reference_prices p ON p.item = i.item"
            ).fetchall()
        for item, stock, price in rows:
            if match_key(item) == match_key(name):
                return StockItem(item, stock or 0, None if price is None else Decimal(price))
        return None

    def paid_with_number(self, invoice_number: str) -> list[PaidInvoice]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT vendor_key, invoice_number, revision, fingerprint, total "
                "FROM paid_invoices WHERE invoice_number = ?",
                (invoice_number,),
            ).fetchall()
        return [PaidInvoice(v, n, r, f, Decimal(t)) for v, n, r, f, t in rows]

    def record_paid(self, invoice: Invoice) -> None:
        """The primary key makes a second payment of the same bill an error."""
        if not (invoice.vendor and invoice.invoice_number and invoice.total is not None):
            raise ValueError("Cannot record a payment without vendor, number and total")
        with self._connect() as db:
            db.execute(
                "INSERT INTO paid_invoices "
                "(vendor_key, invoice_number, revision, fingerprint, total) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    match_key(invoice.vendor),
                    invoice.invoice_number,
                    invoice.revision or "",
                    fingerprint(invoice),
                    str(invoice.total),
                ),
            )

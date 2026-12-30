"""Local SQLite store: inventory, reference prices and payments."""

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
CREATE TABLE IF NOT EXISTS payments (
    vendor_key TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    revision TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    total TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('started', 'paid')),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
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
    confirmed: bool


class AlreadyPaidError(Exception):
    """A payment for this vendor and invoice number already exists."""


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
                "SELECT vendor_key, invoice_number, revision, fingerprint, total, status "
                "FROM payments WHERE invoice_number = ?",
                (invoice_number,),
            ).fetchall()
        return [PaidInvoice(v, n, r, f, Decimal(t), s == "paid") for v, n, r, f, t, s in rows]

    def start_payment(self, invoice: Invoice) -> None:
        """Claim the invoice before any money moves.

        The primary key lets only one claim succeed, so two runs at the same
        moment can't both pay.
        """
        if not (invoice.vendor and invoice.invoice_number and invoice.total is not None):
            raise ValueError("Cannot pay without a vendor, invoice number and total")
        try:
            with self._connect() as db:
                db.execute(
                    "INSERT INTO payments "
                    "(vendor_key, invoice_number, revision, fingerprint, total, status) "
                    "VALUES (?, ?, ?, ?, ?, 'started')",
                    (
                        match_key(invoice.vendor),
                        invoice.invoice_number,
                        invoice.revision or "",
                        fingerprint(invoice),
                        str(invoice.total),
                    ),
                )
        except sqlite3.IntegrityError as error:
            raise AlreadyPaidError(invoice.invoice_number) from error

    def confirm_payment(self, invoice: Invoice) -> None:
        self._finish_payment(
            "UPDATE payments SET status = 'paid', updated_at = CURRENT_TIMESTAMP", invoice
        )

    def cancel_payment(self, invoice: Invoice) -> None:
        """Release the claim. Only for a payment that definitely did not happen."""
        self._finish_payment("DELETE FROM payments", invoice)

    def total_paid(self) -> Decimal:
        with self._connect() as db:
            rows = db.execute("SELECT total FROM payments WHERE status = 'paid'").fetchall()
        return sum((Decimal(row[0]) for row in rows), Decimal())

    def clear_payments(self) -> None:
        """Forget every payment. For demos only."""
        with self._connect() as db:
            db.execute("DELETE FROM payments")

    def _finish_payment(self, action: str, invoice: Invoice) -> None:
        with self._connect() as db:
            db.execute(
                f"{action} WHERE vendor_key = ? AND invoice_number = ? AND status = 'started'",
                (match_key(invoice.vendor or ""), invoice.invoice_number),
            )

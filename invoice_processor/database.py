"""Local SQLite store: inventory, prices, approved vendors, payments and rejections."""

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from difflib import get_close_matches
from pathlib import Path

from .models import Invoice
from .normalize import standard_vendor

# From the README.
SEED_STOCK = {"WidgetA": 15, "WidgetB": 10, "GadgetX": 5, "FakeItem": 0}

# Our assumption: the usual prices across the sample invoices.
# FakeItem has none on purpose.
SEED_PRICES = {"WidgetA": "250.00", "WidgetB": "500.00", "GadgetX": "750.00"}

# Our assumption: Acme already knows the vendors in the samples, except the two
# that have never billed for anything Acme stocks (Fraudster LLC, NoProd Industries).
SEED_VENDORS = (
    "Widgets Inc.",
    "Gadgets Co.",
    "Precision Parts Ltd.",
    "Global Supply Chain Partners",
    "Acme Industrial Supplies",
    "MegaWidgets Corp",
    "Consolidated Materials Group",
    "Summit Manufacturing Co.",
    "QuickShip Distributers",
    "Atlas Industrial Supply",
    "TechParts International",
    "Reliable Components Inc.",
)

# The inventory table matches the README exactly, so a database made with the
# README's own snippet also works. Prices live in a separate table.
SCHEMA = """
CREATE TABLE IF NOT EXISTS inventory (item TEXT PRIMARY KEY, stock INTEGER);
CREATE TABLE IF NOT EXISTS reference_prices (
    item TEXT PRIMARY KEY,
    unit_price TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vendors (vendor_key TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rejections (
    fingerprint TEXT PRIMARY KEY,
    rejected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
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


def vendor_key(name: str | None) -> str:
    """How vendors are compared: 'Widgets, Inc.' and 'Widgets Incorporated' match."""
    return match_key(standard_vendor(name or ""))


def fingerprint(invoice: Invoice) -> str:
    """Identify the same bill regardless of file format or line order."""
    lines = sorted(
        (match_key(i.name), _plain(i.quantity), _plain(i.unit_price)) for i in invoice.items
    )
    return json.dumps(
        [
            vendor_key(invoice.vendor),
            invoice.invoice_number,
            invoice.revision or "",
            invoice.currency,
            _plain(invoice.total),
            lines,
        ]
    )


def same_contents(first: str, second: str) -> bool:
    """The same currency, total and items, whatever the vendor or number."""
    return json.loads(first)[3:] == json.loads(second)[3:]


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
    """This bill, or one just like it from the same vendor, already has a payment."""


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

            db.executemany(
                "INSERT INTO vendors VALUES (?, ?) ON CONFLICT(vendor_key) DO NOTHING",
                [(vendor_key(name), name) for name in SEED_VENDORS],
            )

    def add_vendor(self, name: str) -> None:
        with self._connect() as db:
            db.execute("INSERT OR REPLACE INTO vendors VALUES (?, ?)", (vendor_key(name), name))

    def is_approved_vendor(self, name: str) -> bool:
        with self._connect() as db:
            query = "SELECT 1 FROM vendors WHERE vendor_key = ?"
            return db.execute(query, (vendor_key(name),)).fetchone() is not None

    def similar_vendor(self, name: str) -> str | None:
        """An approved vendor with nearly the same name: a typo, or an imitation."""
        with self._connect() as db:
            known = dict(db.execute("SELECT vendor_key, name FROM vendors").fetchall())
        close = get_close_matches(vendor_key(name), known, n=1, cutoff=0.85)
        return known[close[0]] if close else None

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
        return [p for p in self.payments() if p.invoice_number == invoice_number]

    def payments(self) -> list[PaidInvoice]:
        with self._connect() as db:
            return _payments(db)

    def reject(self, invoice: Invoice) -> None:
        """Remember that a person turned this bill down."""
        with self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO rejections (fingerprint) VALUES (?)", (fingerprint(invoice),)
            )

    def rejections(self) -> list[str]:
        with self._connect() as db:
            return [row[0] for row in db.execute("SELECT fingerprint FROM rejections")]

    def start_payment(self, invoice: Invoice, allow_lookalike: bool = False) -> None:
        """Claim the invoice before any money moves.

        The primary key lets only one claim succeed, so two runs at the same
        moment can't both pay. The same bill under a new number is refused too,
        unless a person has looked at it and allowed it.
        """
        if not (invoice.vendor and invoice.invoice_number and invoice.total is not None):
            raise ValueError("Cannot pay without a vendor, invoice number and total")
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")  # nobody else can claim until we finish
                if not allow_lookalike:
                    for paid in _payments(db):
                        if paid.vendor_key == vendor_key(invoice.vendor) and same_contents(
                            paid.fingerprint, fingerprint(invoice)
                        ):
                            raise AlreadyPaidError(paid.invoice_number)
                db.execute(
                    "INSERT INTO payments "
                    "(vendor_key, invoice_number, revision, fingerprint, total, status) "
                    "VALUES (?, ?, ?, ?, ?, 'started')",
                    (
                        vendor_key(invoice.vendor),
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
        """Forget every payment and rejection. For demos only."""
        with self._connect() as db:
            db.execute("DELETE FROM payments")
            db.execute("DELETE FROM rejections")

    def _finish_payment(self, action: str, invoice: Invoice) -> None:
        with self._connect() as db:
            db.execute(
                f"{action} WHERE vendor_key = ? AND invoice_number = ? AND status = 'started'",
                (vendor_key(invoice.vendor), invoice.invoice_number),
            )


def _payments(db: sqlite3.Connection) -> list[PaidInvoice]:
    rows = db.execute(
        "SELECT vendor_key, invoice_number, revision, fingerprint, total, status FROM payments"
    )
    return [PaidInvoice(v, n, r, f, Decimal(t), s == "paid") for v, n, r, f, t, s in rows]

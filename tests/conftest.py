from datetime import date
from pathlib import Path

import pytest

from invoice_processor.database import Database

INVOICES = Path(__file__).parent.parent / "data" / "invoices"
AS_OF = date(2026, 2, 1)


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "test.db")
    db.initialize()
    for name in ("Test Vendor", "Someone Else"):
        db.add_vendor(name)
    return db

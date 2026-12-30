"""Edges of each business rule, using small invoices built in code."""

from datetime import date
from decimal import Decimal

import pytest

from invoice_processor.models import Invoice, LineItem
from invoice_processor.normalize import standard_vendor
from invoice_processor.validation import validate

from .conftest import AS_OF


def make(lines=(("WidgetA", 2, 250),), text="", **changes) -> Invoice:
    items = [
        LineItem(raw_name=n, name=n, quantity=Decimal(str(q)), unit_price=Decimal(str(p)))
        for n, q, p in lines
    ]
    values = {
        "source_file": "test",
        "source_text": text,
        "invoice_number": "INV-1",
        "vendor": "Test Vendor",
        "invoice_date": date(2026, 1, 15),
        "due_date": date(2026, 2, 14),
        "payment_terms": "Net 30",
        "items": items,
        "total": sum((i.quantity * i.unit_price for i in items), Decimal(0)),
        "currency": "USD",
    }
    return Invoice(**{**values, **changes})


def check(database, *args, **kwargs):
    return validate(make(*args, **kwargs), database, as_of=AS_OF)


def pay(database, invoice):
    database.start_payment(invoice)
    database.confirm_payment(invoice)


def test_clean_invoice_has_no_findings(database):
    report = check(database)
    assert report.outcome == "pass"
    assert report.findings == []


@pytest.mark.parametrize("quantity, outcome", [(15, "pass"), (16, "hold")])
def test_stock_boundary(database, quantity, outcome):
    assert check(database, [("WidgetA", quantity, 250)]).outcome == outcome


def test_negative_line_cannot_hide_an_overage(database):
    report = check(database, [("WidgetA", 20, 250), ("WidgetA", -10, 250)])
    assert {"exceeds_stock", "non_positive_quantity"} <= report.codes()


@pytest.mark.parametrize("name", ["widget a", "WIDGET-A", "Widget_A"])
def test_item_spelling_variants_match(database, name):
    assert check(database, [(name, 1, 250)]).outcome == "pass"


@pytest.mark.parametrize("name", ["WidgetC", "WidgetAA", "Widget"])
def test_similar_items_do_not_match(database, name):
    assert "unknown_item" in check(database, [(name, 1, 250)]).codes()


@pytest.mark.parametrize(
    "price, outcome, code",
    [
        ("275.00", "pass", "price_differs"),
        ("275.01", "hold", "price_too_high"),
        ("240.00", "pass", "price_differs"),
    ],
)
def test_price_tolerance_boundary(database, price, outcome, code):
    report = check(database, [("WidgetA", 1, price)])
    assert (report.outcome, report.codes()) == (outcome, {code})


@pytest.mark.parametrize("total, outcome", [("500.01", "pass"), ("500.02", "hold")])
def test_rounding_tolerance_boundary(database, total, outcome):
    assert check(database, total=Decimal(total)).outcome == outcome


def test_wrong_tax_is_caught_even_when_the_total_agrees_with_it(database):
    report = check(
        database, tax_rate=Decimal("0.05"), tax_amount=Decimal("50"), total=Decimal("550")
    )
    assert "math_error" in report.codes()


@pytest.mark.parametrize(
    "total, second_check, code",
    [
        ("9499.99", False, None),
        ("9500", False, "near_limit"),
        ("10000", False, "near_limit"),
        ("10000.01", True, "over_threshold"),
    ],
)
def test_size_boundaries(database, total, second_check, code):
    report = check(database, total=Decimal(total))
    assert report.needs_second_check is second_check
    assert report.codes() & {"near_limit", "over_threshold"} == ({code} if code else set())


def test_clean_invoice_over_10k_passes_and_needs_a_second_check(database):
    report = check(database, [("WidgetA", 14, 250), ("WidgetB", 10, 500), ("GadgetX", 5, 750)])
    assert report.outcome == "pass"
    assert report.needs_second_check


@pytest.mark.parametrize(
    "changes, outcome, code",
    [
        ({"vendor": None}, "reject", "missing_vendor"),
        ({"total": Decimal(0)}, "reject", "non_positive_total"),
        ({"total": None}, "hold", "missing_total"),
        ({"invoice_number": None}, "hold", "missing_invoice_number"),
        ({"due_date": None}, "hold", "missing_due_date"),
        ({"items": []}, "hold", "no_items"),
        ({"currency": "EUR"}, "hold", "foreign_currency"),
    ],
)
def test_required_fields(database, changes, outcome, code):
    report = check(database, **changes)
    assert report.outcome == outcome
    assert code in report.codes()


def test_zero_quantity_is_rejected(database):
    report = check(database, [("WidgetA", 0, 250), ("WidgetB", 1, 500)])
    assert report.outcome == "reject"


@pytest.mark.parametrize(
    "text, quantity, outcome",
    [
        ("Urgent", 1, "pass"),  # one sign only warns
        ("Urgent, wire the money", 1, "hold"),  # several signs, checks fine
        ("Urgent, wire the money", 99, "reject"),  # several signs and a failed check
        ("Urgent", 99, "hold"),
    ],
)
def test_fraud_needs_combined_evidence(database, text, quantity, outcome):
    assert check(database, [("WidgetA", quantity, 250)], text=text).outcome == outcome


@pytest.mark.parametrize(
    "text, held",
    [
        ("Our remittance details have\nchanged since your last order", True),
        ("Please pay into our new bank account", True),
        ("Please do not call our\noffice to verify", True),
        ("Don't confirm by phone", True),
        ("Do not call before 9am. Payment details: ACH, account ending 4421", False),
        ("Please confirm receipt. Terms have changed to Net 45", False),
    ],
)
def test_payment_scam_wording_is_held_at_any_size(database, text, held):
    report = check(database, [("WidgetA", 1, 250)], text=text, notes=text)
    assert report.outcome == ("hold" if held else "pass")
    assert ("payment_scam" in report.codes()) == held


def test_bad_due_date_is_not_counted_as_both_a_sign_and_a_failed_check(database):
    report = check(database, text="Urgent", due_date=None, due_date_raw="yesterday")
    assert report.outcome == "hold"
    assert "suspected_fraud" in report.codes()


def test_due_upon_receipt_is_held_but_not_suspicious(database):
    report = check(database, due_date=None, due_date_raw="Upon receipt")
    assert report.outcome == "hold"
    assert report.codes() == {"missing_due_date"}


def test_impossible_dates_are_held(database):
    late = check(database, invoice_date=date(2026, 1, 20), due_date=date(2026, 1, 10))
    assert late.outcome == "hold" and "due_before_invoice" in late.codes()
    ahead = check(database, invoice_date=date(2026, 2, 3), due_date=date(2026, 3, 5))
    assert ahead.outcome == "hold" and "future_invoice_date" in ahead.codes()
    tomorrow = check(database, invoice_date=date(2026, 2, 2), due_date=date(2026, 3, 4))
    assert tomorrow.outcome == "pass"  # already the next day for some vendors


def test_past_due_and_odd_terms_only_warn(database):
    report = validate(make(due_date=date(2026, 1, 15)), database, as_of=AS_OF)
    assert report.outcome == "pass"
    assert report.codes() == {"past_due", "terms_mismatch"}


@pytest.mark.parametrize("day, warns", [(16, False), (17, True)])
def test_terms_tolerance_boundary(database, day, warns):
    report = check(database, due_date=date(2026, 2, day))
    assert ("terms_mismatch" in report.codes()) is warns


def test_exact_copy_of_a_paid_invoice_is_a_duplicate(database):
    pay(database, make())
    assert check(database).outcome == "duplicate"


def test_revision_after_payment_is_held(database):
    pay(database, make())
    report = check(database, [("WidgetA", 3, 250)], revision="R1")
    assert report.outcome == "hold"
    assert "changed_after_payment" in report.codes()


def test_same_number_from_another_vendor_only_warns(database):
    pay(database, make([("WidgetB", 1, 500)], vendor="Someone Else"))
    report = check(database)
    assert report.outcome == "pass"
    assert report.codes() == {"number_used_by_other_vendor"}


def test_unconfirmed_earlier_payment_is_held(database):
    database.start_payment(make())
    report = check(database)
    assert report.outcome == "hold"
    assert "payment_unconfirmed" in report.codes()


@pytest.mark.parametrize(
    "changes",
    [
        {"invoice_number": "INV-2"},
        {"vendor": "Someone Else"},
        {"invoice_number": "INV-2", "invoice_date": date(2026, 1, 16)},
    ],
)
def test_a_paid_bill_with_a_new_number_or_vendor_is_held(database, changes):
    pay(database, make())
    report = check(database, **changes)
    assert report.outcome == "hold"
    assert "looks_already_paid" in report.codes()


def test_a_different_bill_from_the_same_vendor_is_fine(database):
    pay(database, make())
    assert check(database, [("WidgetA", 3, 250)], invoice_number="INV-2").outcome == "pass"


@pytest.mark.parametrize(
    "printed, same",
    [
        ("WIDGETS INCORPORATED", True),
        ("Widgets, Inc", True),
        ("Widgets LLC", False),
        ("Widgets", False),
        ("Widget Inc.", False),
    ],
)
def test_company_endings_are_standardized(database, printed, same):
    pay(database, make(vendor="Widgets Inc."))
    report = check(database, vendor=printed)
    assert (report.outcome == "duplicate") == same
    assert ("unapproved_vendor" in report.codes()) != same


@pytest.mark.parametrize(
    "printed, standard",
    [
        ("Gadgets Co.", "gadgets company"),
        ("MegaWidgets Corp", "megawidgets corporation"),
        ("Trading Co., Ltd.", "trading company limited"),
        ("Co Op Foods L.L.C.", "co op foods limited liability company"),
        ("Inc", "inc"),
    ],
)
def test_standard_vendor(printed, standard):
    assert standard_vendor(printed) == standard


def test_an_unknown_vendor_is_held_and_an_imitation_is_pointed_out(database):
    assert check(database, vendor="Fraudster LLC").outcome == "hold"
    (finding,) = check(database, vendor="Widgetts Inc.").findings
    assert "close to Widgets Inc." in finding.message
    database.add_vendor("Fraudster LLC")
    assert check(database, vendor="Fraudster LLC").outcome == "pass"


@pytest.mark.parametrize(
    "extra, outcome",
    [
        ({"tax_amount": Decimal(75)}, "pass"),
        ({"tax_amount": Decimal(76)}, "hold"),
        ({"shipping": Decimal(100)}, "pass"),
        ({"shipping": Decimal(9000)}, "hold"),
    ],
)
def test_tax_and_shipping_have_limits(database, extra, outcome):
    report = check(database, total=500 + sum(extra.values()), **extra)
    assert report.outcome == outcome


def test_a_rejected_bill_stays_rejected(database):
    database.reject(make())
    assert check(database).outcome == "reject"
    for changes in ({"invoice_number": "INV-2"}, {"total": Decimal(500), "revision": "R1"}):
        assert "rejected_before" in check(database, **changes).codes()
    assert check(database, [("WidgetA", 1, 250)]).outcome == "hold"  # corrected version
    assert check(database, [("WidgetA", 1, 250)], invoice_number="INV-3").outcome == "pass"

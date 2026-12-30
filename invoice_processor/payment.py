"""Pay an approved invoice exactly once, using the README's mock bank call."""

from collections.abc import Callable

from .database import AlreadyPaidError, Database
from .models import Decision, Invoice


class PaymentError(Exception):
    """The invoice was not confirmed as paid."""


def mock_payment(vendor, amount):
    print(f"Paid {amount} to {vendor}")
    return {"status": "success"}


def pay(
    invoice: Invoice,
    decision: Decision,
    database: Database,
    send: Callable = mock_payment,
    allow_lookalike: bool = False,
) -> None:
    if decision != Decision.APPROVE:
        raise PaymentError(f"Refused: the decision is {decision}, not approve")
    if invoice.currency != "USD":
        raise PaymentError(f"Refused: cannot pay in {invoice.currency}")
    try:
        database.start_payment(invoice, allow_lookalike)
    except AlreadyPaidError as error:
        raise PaymentError(f"{error} has already been claimed or paid for this bill") from error

    try:
        response = send(invoice.vendor, invoice.total)
    except Exception as error:
        # The money may or may not have moved. Keep the claim so a rerun is
        # held for a person instead of paying again.
        raise PaymentError(f"Payment result unknown, check with the bank: {error}") from error
    if response.get("status") != "success":
        database.cancel_payment(invoice)
        raise PaymentError(f"The bank declined the payment: {response}")
    database.confirm_payment(invoice)

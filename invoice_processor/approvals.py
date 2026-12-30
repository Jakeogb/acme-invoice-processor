"""Let a person settle an invoice that is on hold.

Only a VP or above may do this. There is no login yet, so the app assumes the
person using it is signed in as a VP. In production, signed_in_user would come
from Acme's own sign-in; the role check below would stay the same.
"""

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .database import Database, vendor_key
from .models import Decision, Event, Invoice
from .payment import PaymentError, mock_payment, pay
from .run_log import latest_with, saved_results, update_result, write_audit

APPROVER_ROLES = ("VP", "CFO", "CEO")
UNCONFIRMED = "An earlier payment was never confirmed. Check with the bank first"


@dataclass(frozen=True)
class User:
    name: str
    role: str

    @property
    def can_settle_holds(self) -> bool:
        return self.role in APPROVER_ROLES


DEMO_USER = User(name="Acme VP", role="VP")


class NotAllowedError(Exception):
    """This person's role is too low."""


class CannotSettleError(Exception):
    """The invoice can't be settled this way."""


class Approvals:
    def __init__(
        self,
        database: Database,
        log_dir: str | Path,
        signed_in_user: User = DEMO_USER,
        send_payment: Callable = mock_payment,
    ):
        self._database = database
        self._log_dir = Path(log_dir)
        self.user = signed_in_user
        self._send_payment = send_payment
        self._lock = threading.Lock()

    def cannot_pay(self, record: dict) -> str | None:
        """Why even a VP can't pay this one here, or None."""
        invoice = _invoice(record)
        if not (invoice and invoice.vendor and invoice.invoice_number and invoice.total):
            return "The vendor, invoice number or total is missing"
        if invoice.total <= 0:
            return "The total is not a payable amount"
        if invoice.currency != "USD":
            return f"Billed in {invoice.currency}, and payments are in USD"
        if paid := self._earlier_payment(invoice):
            if paid.confirmed:
                return f"{invoice.invoice_number} was already paid"
            return UNCONFIRMED
        return None

    def _earlier_payment(self, invoice: Invoice | None):
        if not (invoice and invoice.vendor and invoice.invoice_number):
            return None
        for paid in self._database.paid_with_number(invoice.invoice_number):
            if paid.vendor_key == vendor_key(invoice.vendor):
                return paid
        return None

    def waiting(self) -> list[dict]:
        """The latest check of each invoice that is still on hold."""
        return latest_with(saved_results(self._log_dir), Decision.HOLD)

    def settle(self, run_id: str, decision: Decision) -> dict:
        """Approve and pay, or reject. Returns the updated record."""
        if decision not in (Decision.APPROVE, Decision.REJECT):
            raise ValueError(f"Can't settle a hold as {decision}")
        if not self.user.can_settle_holds:
            raise NotAllowedError("Only a VP or above can do this")
        with self._lock:
            record = next((r for r in self.waiting() if r["run_id"] == run_id), None)
            if not record:
                raise CannotSettleError("This invoice is no longer on hold")
            approved = decision == Decision.APPROVE
            if approved and (problem := self.cannot_pay(record)):
                raise CannotSettleError(problem)
            # Rejecting says "not paid", which nobody knows until the bank answers.
            earlier = self._earlier_payment(_invoice(record))
            if earlier and not earlier.confirmed:
                raise CannotSettleError(UNCONFIRMED)

            who = f"{self.user.name} ({self.user.role})"
            verb = "Approved" if approved else "Rejected"
            # Logged first, so money never moves without a record of who said so.
            events = [
                Event(
                    stage="approval",
                    message=f"{verb} by {who}",
                    verdict="ok" if approved else "reject",
                )
            ]
            self._log(record, events[0])
            if approved:
                invoice = _invoice(record)
                try:
                    # A person has seen that it looks like another bill, and wants it paid.
                    pay(invoice, decision, self._database, self._send_payment, allow_lookalike=True)
                except PaymentError as error:
                    self._log(record, Event(stage="payment", message=str(error), verdict="hold"))
                    raise CannotSettleError(str(error)) from error
                message = f"Paid {invoice.total} to {invoice.vendor}"
                events.append(Event(stage="payment", message=message, verdict="ok"))
                self._log(record, events[1])
            elif record["invoice"]:
                self._database.reject(_invoice(record))  # so adding it again can't get it paid
            return update_result(
                self._log_dir,
                run_id,
                {
                    "decision": decision.value,
                    "paid": approved,
                    "settled_by": who,
                    "next_steps": [],
                    "events": record["events"] + [json.loads(e.model_dump_json()) for e in events],
                },
            )

    def _log(self, record: dict, event: Event) -> None:
        write_audit(self._log_dir, record["run_id"], record["source_file"], event)


def _invoice(record: dict) -> Invoice | None:
    """The saved invoice. Its text isn't kept in the result, and paying doesn't need it."""
    return record["invoice"] and Invoice.model_validate({**record["invoice"], "source_text": ""})

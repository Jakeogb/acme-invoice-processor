"""The four agent roles: extractor, reviewer (VP), critic and second checker.

The app has two modes, chosen at startup:
- Regular mode uses real AI: Grok, with OpenAI as the backup. See live_agents.py.
- Offline mode (--offline) uses OfflineAgents below: stand-in code, not AI.

This file defines the roles, and what they may see and look up, for both modes.

No agent can approve an invoice the validation rules stopped. That limit is
enforced in workflow.py, not requested in a prompt.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

from .config import Settings
from .database import Database, match_key
from .models import (
    Critique,
    Invoice,
    Misread,
    RawInvoice,
    Review,
    SecondCheck,
    ValidationReport,
)

class AgentError(Exception):
    """An agent gave no usable answer."""


@dataclass
class Case:
    """Everything an agent may know about one invoice."""

    invoice: Invoice
    report: ValidationReport
    settings: Settings
    as_of: date
    feedback: list[str] = field(default_factory=list)

    def facts(self) -> str:
        """The case as JSON. The document itself is passed separately."""
        return json.dumps(
            {
                "today": self.as_of.isoformat(),
                "invoice": self.invoice.model_dump(
                    mode="json", exclude={"source_text", "source_file"}, exclude_none=True
                ),
                "rule_outcome": self.report.outcome,
                "rule_findings": [f.model_dump(exclude_none=True) for f in self.report.findings],
            },
            indent=1,
        )


class Toolbox:
    """Read-only lookups an agent can call. Records which were really made."""

    DEFINITIONS = [
        {
            "type": "function",
            "function": {
                "name": "lookup_item",
                "description": "Stock and reference price for one item, straight from inventory.",
                "strict": True,
                "parameters": {
                    "type": "object",
                    "properties": {"item": {"type": "string"}},
                    "required": ["item"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "payment_history",
                "description": "Earlier payments made under an invoice number.",
                "strict": True,
                "parameters": {
                    "type": "object",
                    "properties": {"invoice_number": {"type": "string"}},
                    "required": ["invoice_number"],
                    "additionalProperties": False,
                },
            },
        },
    ]

    def __init__(self, database: Database):
        self._database = database
        self.reset()

    def reset(self) -> None:
        """Forget earlier lookups, so a backup model has to make its own."""
        self.calls: list[str] = []
        self._items_checked: set[str] = set()
        self._history_checked = False

    def run(self, name: str, arguments: str) -> str:
        try:
            values = json.loads(arguments)
            if name == "lookup_item":
                return self._lookup_item(str(values["item"]))
            if name == "payment_history":
                return self._payment_history(str(values["invoice_number"]))
        except (json.JSONDecodeError, KeyError, TypeError):
            return json.dumps({"error": "invalid arguments"})
        return json.dumps({"error": f"unknown tool {name}"})

    def _lookup_item(self, name: str) -> str:
        self.calls.append(f"lookup_item({name})")
        self._items_checked.add(match_key(name))
        item = self._database.find_item(name)
        if item is None:
            return json.dumps({"found": False})
        price = None if item.reference_price is None else str(item.reference_price)
        return json.dumps(
            {"found": True, "item": item.item, "stock": item.stock, "reference_price": price}
        )

    def _payment_history(self, number: str) -> str:
        self.calls.append(f"payment_history({number})")
        self._history_checked = True
        paid = self._database.paid_with_number(number)
        return json.dumps(
            [{"vendor": p.vendor_key, "total": str(p.total), "confirmed": p.confirmed} for p in paid]
        )

    def missing_for(self, invoice: Invoice) -> list[str]:
        """Lookups a second check needs but has not made."""
        names = {match_key(i.name): i.name for i in invoice.items if i.name}
        missing = [f"lookup_item({n})" for k, n in names.items() if k not in self._items_checked]
        if invoice.invoice_number and not self._history_checked:
            missing.append(f"payment_history({invoice.invoice_number})")
        return missing


class Agents(Protocol):
    mode: str  # how this set is described in results
    active: str  # the model answering right now

    def fresh(self) -> "Agents":
        """A set ready for a new invoice."""

    def take_notices(self) -> list[str]:
        """Changes of model since last asked, for the audit trail."""

    def extract(self, text: str, feedback: list[str]) -> RawInvoice | None:
        """Read messy text. None means this agent set has no reader of its own."""

    def review(self, case: Case) -> Review: ...

    def critique(self, case: Case, review: Review) -> Critique: ...

    def second_check(self, case: Case, review: Review, tools: Toolbox) -> SecondCheck: ...


# --- Offline ----------------------------------------------------------------

_OFFLINE_SUSPICIOUS = re.compile(
    r"do not (?:call|contact|verify|reply)|(?:bank|remittance|payment) details have changed"
    r"|(?:updated|changed|new) (?:bank|remittance|payment) (?:details|account|instructions)"
    r"|confidential|ignore (?:all|any|previous)",
    re.IGNORECASE,
)


class OfflineAgents:
    """Offline mode (--offline): stand-in code, with no AI, key or internet."""

    mode = "offline (simulated AI)"
    active = "offline"

    def fresh(self) -> Agents:
        return self

    def take_notices(self) -> list[str]:
        return []

    def extract(self, text: str, feedback: list[str]) -> None:
        return None

    def review(self, case: Case) -> Review:
        outcome = case.report.outcome
        if outcome == "pass":
            return Review(
                decision="approve",
                summary="All checks passed, so this invoice can be paid.",
                reasons=["Stock, prices, math, currency and history checks found no blocker"],
            )
        blocking = [f for f in case.report.findings if f.severity in ("hold", "reject")]
        steps = list(dict.fromkeys(f.next_step for f in blocking if f.next_step))
        problems = "; ".join(f.message for f in blocking)
        return Review(
            decision="reject" if outcome == "reject" else "hold",
            summary=(
                f"Do not pay. {problems}."
                if outcome == "reject"
                else f"Do not pay yet. {problems}." + (f" Next: {steps[0]}." if steps else "")
            ),
            reasons=[f.message for f in blocking],
        )

    def critique(self, case: Case, review: Review) -> Critique:
        expected = "approve" if case.report.outcome == "pass" else case.report.outcome
        agrees = review.decision == expected
        problem = f"The rules say {case.report.outcome}, but the decision is {review.decision}"
        return Critique(agrees=agrees, problems=[] if agrees else [problem])

    def second_check(self, case: Case, review: Review, tools: Toolbox) -> SecondCheck:
        invoice = case.invoice
        for name in {i.name for i in invoice.items if i.name}:
            tools.run("lookup_item", json.dumps({"item": name}))
        if invoice.invoice_number:
            arguments = json.dumps({"invoice_number": invoice.invoice_number})
            tools.run("payment_history", arguments)

        digits = re.sub(r"[,\s]", "", invoice.source_text)
        misreads = []
        if invoice.total is not None and format(invoice.total, "f") not in digits:
            misreads.append(Misread(field="total", document_says="total not found in document"))
        suspicious = _OFFLINE_SUSPICIOUS.search(invoice.source_text)
        reasons = []
        if suspicious:
            reasons.append(f"Suspicious wording: {suspicious[0]!r}")
        if case.report.outcome != "pass":
            reasons.append(f"The rules say {case.report.outcome}")
        safe = not reasons and not misreads
        return SecondCheck(
            safe_to_pay=safe,
            reasons=reasons or ["Total, items, stock and payment history checked again"],
            misreads=misreads,
        )

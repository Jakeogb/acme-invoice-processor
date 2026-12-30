"""The whole process, with scripted agents standing in for Grok."""

from decimal import Decimal

import pytest

from invoice_processor.agents import AgentError, OfflineAgents
from invoice_processor.config import Settings
from invoice_processor.models import (
    Critique,
    Misread,
    RawInvoice,
    RawLineItem,
    Review,
    SecondCheck,
)
from invoice_processor.workflow import InvoiceWorkflow

from .conftest import AS_OF, INVOICES

EXTRA = INVOICES.parent / "extra_invoices"
CLEAN = INVOICES / "invoice_1001.txt"
CLEAN_LARGE = EXTRA / "invoice_2001.txt"

APPROVE = Review(decision="approve", summary="Fine", reasons=["Checks passed"])
HOLD = Review(decision="hold", summary="Odd", reasons=["Something is off"])
AGREE = Critique(agrees=True, problems=[])
DISAGREE = Critique(agrees=False, problems=["You missed the note"])
SAFE = SecondCheck(safe_to_pay=True, reasons=["Matches"], misreads=[])
UNSAFE = SecondCheck(safe_to_pay=False, reasons=["Bank details changed"], misreads=[])
MISREAD = SecondCheck(
    safe_to_pay=False,
    reasons=["Total differs"],
    misreads=[Misread(field="total", document_says="$1")],
)


class ScriptedAgents(OfflineAgents):
    """Gives prepared answers in order, repeating the last. Errors are raised."""

    mode = "scripted"

    def __init__(self, reviews=(APPROVE,), critiques=(AGREE,), checks=(SAFE,), readings=(None,)):
        self.script = {
            "extract": list(readings),
            "review": list(reviews),
            "critique": list(critiques),
            "second_check": list(checks),
        }
        self.calls = []
        self.cases = []
        self.feedback = []

    def _next(self, role):
        self.calls.append(role)
        answers = self.script[role]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def extract(self, text, feedback):
        self.feedback.append(list(feedback))
        return self._next("extract")

    def review(self, case):
        self.cases.append(case)
        return self._next("review")

    def critique(self, case, review):
        return self._next("critique")

    def second_check(self, case, review, tools):
        return self._next("second_check")


class Bank:
    def __init__(self, response=None, error=None):
        self.paid = []
        self.response = response or {"status": "success"}
        self.error = error

    def __call__(self, vendor, amount):
        self.paid.append((vendor, amount))
        if self.error:
            raise self.error
        return self.response


def run(database, agents, path=CLEAN, bank=None, **settings):
    bank = bank or Bank()
    workflow = InvoiceWorkflow(
        database, agents, Settings(**settings), as_of=AS_OF, send_payment=bank
    )
    return workflow.process(path), bank


# --- Offline mode, start to finish ---

OFFLINE = {
    "approve": ["1001.txt", "1004.json", "1006.csv", "1011.txt", "1012.txt", "1015.csv"],
    "hold": [
        "1002.txt",
        "1005.json",
        "1007.csv",
        "1008.txt",
        "1010.txt",
        "1013.json",
        "1014.xml",
        "1016.json",
    ],
    "reject": ["1003.txt", "1009.json"],
}


@pytest.mark.parametrize(
    "name, decision", [(name, decision) for decision, names in OFFLINE.items() for name in names]
)
def test_offline_decisions(database, name, decision):
    result, bank = run(database, OfflineAgents(), INVOICES / f"invoice_{name}")
    assert result.decision == decision
    assert result.paid == (decision == "approve") == bool(bank.paid)
    assert result.reasons


def test_offline_large_invoices(database):
    clean, bank = run(database, OfflineAgents(), CLEAN_LARGE)
    assert (clean.decision, bank.paid) == (
        "approve",
        [("Summit Manufacturing Co.", Decimal("12250.00"))],
    )
    suspicious, bank = run(database, OfflineAgents(), EXTRA / "invoice_2002.txt")
    assert (suspicious.report.outcome, suspicious.decision, bank.paid) == ("hold", "hold", [])
    assert not suspicious.second_check.safe_to_pay


# --- The agents can only make the outcome stricter ---


@pytest.mark.parametrize("name", ["1002.txt", "1003.txt", "1009.json", "1013.pdf"])
def test_agents_cannot_approve_what_the_rules_stopped(database, name):
    result, bank = run(database, ScriptedAgents(), INVOICES / f"invoice_{name}")
    assert result.decision == result.report.outcome != "approve"
    assert bank.paid == []


def test_agent_rejection_of_a_clean_invoice_becomes_a_hold(database):
    reject = Review(decision="reject", summary="No", reasons=["Looks wrong"])
    result, bank = run(database, ScriptedAgents(reviews=[reject]))
    assert (result.decision, bank.paid) == ("hold", [])


# --- The critique loop ---


def test_reviewer_reconsiders_once_with_the_criticism(database):
    agents = ScriptedAgents(reviews=[HOLD, APPROVE], critiques=[DISAGREE, AGREE])
    result, _ = run(database, agents)
    assert result.decision == "approve"
    assert agents.calls == ["extract", "review", "critique", "review", "critique"]
    assert agents.cases[1].feedback == ["You missed the note"]


def test_lasting_disagreement_is_held_not_looped(database):
    agents = ScriptedAgents(critiques=[DISAGREE])
    result, bank = run(database, agents)
    assert (result.decision, bank.paid) == ("hold", [])
    assert agents.calls.count("review") == 2


# --- The second check over $10K ---


def test_small_invoice_skips_the_second_check(database):
    agents = ScriptedAgents()
    run(database, agents)
    assert "second_check" not in agents.calls


def test_large_invoice_needs_the_second_check_to_pass(database):
    result, bank = run(database, ScriptedAgents(checks=[UNSAFE]), CLEAN_LARGE)
    assert (result.decision, bank.paid) == ("hold", [])
    result, bank = run(database, ScriptedAgents(), CLEAN_LARGE)
    assert result.decision == "approve"


def test_misread_sends_the_invoice_back_once_with_feedback(database):
    agents = ScriptedAgents(checks=[MISREAD, SAFE])
    result, _ = run(database, agents, CLEAN_LARGE)
    assert result.decision == "approve"
    assert agents.calls == ["extract", "review", "critique", "second_check"] * 2
    assert agents.feedback[1] == ["total: the document says $1"]


@pytest.mark.parametrize(
    "field, says, calls", [("invoice_number", "2001", 1), ("total", "$12,250.00", 1), ("total", "$1", 2)]
)
def test_formatting_differences_are_not_misreads(database, field, says, calls):
    check = SecondCheck(
        safe_to_pay=True, reasons=["ok"], misreads=[Misread(field=field, document_says=says)]
    )
    agents = ScriptedAgents(checks=[check])
    result, _ = run(database, agents, CLEAN_LARGE)
    assert agents.calls.count("second_check") == calls
    assert result.decision == ("approve" if calls == 1 else "hold")


def test_repeated_misread_is_held(database):
    agents = ScriptedAgents(checks=[MISREAD])
    result, bank = run(database, agents, CLEAN_LARGE)
    assert (result.decision, bank.paid) == ("hold", [])
    assert agents.calls.count("second_check") == 2


def test_human_signoff_setting(database):
    result, bank = run(
        database, ScriptedAgents(), CLEAN_LARGE, human_signoff_over_threshold=True
    )
    assert (result.decision, bank.paid) == ("hold", [])


# --- Failures never lead to payment ---


@pytest.mark.parametrize("role", ["reviews", "critiques", "checks"])
def test_agent_failure_is_held(database, role):
    agents = ScriptedAgents(**{role: [AgentError("timeout")]})
    result, bank = run(database, agents, CLEAN_LARGE)
    assert (result.decision, bank.paid) == ("hold", [])


def test_unreadable_file_is_held(database, tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{oops")
    result, _ = run(database, OfflineAgents(), path)
    assert result.decision == "hold"
    assert "Invalid JSON" in result.reasons[0]


def test_missing_file_is_an_error(database):
    with pytest.raises(FileNotFoundError):
        run(database, OfflineAgents(), "nope.txt")


# --- Payment ---


def test_same_invoice_is_paid_once_across_formats(database):
    first, bank = run(database, OfflineAgents(), INVOICES / "invoice_1011.txt")
    again, bank = run(database, OfflineAgents(), INVOICES / "invoice_1011.pdf", bank)
    assert (first.decision, again.decision) == ("approve", "duplicate")
    assert len(bank.paid) == 1


def test_1004_revision_after_payment_is_held_but_alone_is_paid(database, tmp_path):
    from invoice_processor.database import Database

    run(database, OfflineAgents(), INVOICES / "invoice_1004.json")
    late, _ = run(database, OfflineAgents(), INVOICES / "invoice_1004_revised.json")
    assert late.decision == "hold"

    fresh = Database(tmp_path / "fresh.db")
    fresh.initialize()
    alone, bank = run(fresh, OfflineAgents(), INVOICES / "invoice_1004_revised.json")
    assert (alone.decision, bank.paid[0][1]) == ("approve", Decimal("5940.00"))


def test_declined_payment_can_be_tried_again(database):
    declined, _ = run(database, OfflineAgents(), bank=Bank(response={"status": "failed"}))
    assert (declined.decision, declined.paid) == ("hold", False)
    retried, _ = run(database, OfflineAgents())
    assert retried.paid


def test_unknown_payment_result_is_never_retried_automatically(database):
    unknown, _ = run(database, OfflineAgents(), bank=Bank(error=TimeoutError("no reply")))
    assert (unknown.decision, unknown.paid) == ("hold", False)
    again, bank = run(database, OfflineAgents())
    assert (again.decision, bank.paid) == ("hold", [])


# --- Two independent readings ---


def reading(**changes):
    values = {
        "invoice_number": "INV-1001",
        "vendor": "Widgets Inc.",
        "invoice_date": "2026-01-15",
        "due_date": "2026-02-01",
        "total": "$5,000.00",
        "currency": "$",
        "items": [
            RawLineItem(name="WidgetA", quantity="10", unit_price="$250.00"),
            RawLineItem(name="WidgetB", quantity="5", unit_price="$500.00"),
        ],
    }
    return RawInvoice(**{**values, **changes})


def test_agreeing_readings_pass(database):
    result, _ = run(database, ScriptedAgents(readings=[reading()]))
    assert result.decision == "approve"


def test_ai_gets_a_second_look_at_a_disagreement(database):
    agents = ScriptedAgents(readings=[reading(total="$500.00"), reading()])
    result, _ = run(database, agents)
    assert result.decision == "approve"
    assert agents.feedback[1] == ["total: read as 5000.00 and as 500.00"]


def test_lasting_disagreement_between_readings_is_held(database):
    result, bank = run(database, ScriptedAgents(readings=[reading(total="$500.00")]))
    assert (result.decision, bank.paid) == ("hold", [])


def write(tmp_path, body):
    path = tmp_path / "messy.txt"
    path.write_text("Vendor: Widgets Inc.\nInvoice Number: INV-1001\n" + body)
    return path


MESSY = "We billed ten (10) WidgetA at 250 dollars.\nDate: 2026-01-15\nDue Date: 2026-02-01\n"
MESSY_ITEM = [RawLineItem(name="WidgetA", quantity="10", unit_price="250")]


def test_ai_fills_in_what_the_rules_cannot_read(database, tmp_path):
    path = write(tmp_path, MESSY + "Total: $2,500.00\n")
    agents = ScriptedAgents(readings=[reading(items=MESSY_ITEM, total="$2,500.00")])
    result, _ = run(database, agents, path)
    assert result.decision == "approve"
    assert run(database, OfflineAgents(), path)[0].paid is False


def test_invented_values_are_held(database, tmp_path):
    path = write(tmp_path, MESSY + "Total: $2,500.00\n")
    invented = [RawLineItem(name="WidgetA", quantity="5", unit_price="500")]
    result, bank = run(
        database, ScriptedAgents(readings=[reading(items=invented, total="$2,500.00")]), path
    )
    assert (result.decision, bank.paid) == ("hold", [])
    assert "not in the document" in " ".join(result.reasons)


def test_money_the_ai_ignored_is_not_forgotten(database, tmp_path):
    path = write(tmp_path, MESSY + "Total: $2,500.00\nBalance now owed is $9,000.00\n")
    agents = ScriptedAgents(readings=[reading(items=MESSY_ITEM, total="$2,500.00")])
    result, _ = run(database, agents, path)
    assert result.decision == "hold"
    assert "$9,000.00" in " ".join(result.reasons)

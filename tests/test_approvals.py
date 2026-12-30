"""Settling invoices on hold: who may, what can be paid, and what is recorded."""

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from invoice_processor.agents import OfflineAgents
from invoice_processor.approvals import Approvals, CannotSettleError, NotAllowedError, User
from invoice_processor.models import Decision
from invoice_processor.run_log import process_and_log, saved_results
from invoice_processor.workflow import InvoiceWorkflow

from .conftest import AS_OF, INVOICES

APPROVE, REJECT = Decision.APPROVE, Decision.REJECT


@pytest.fixture
def held(database, tmp_path):
    """Process files, then return the last one's id."""

    def go(*names):
        workflow = InvoiceWorkflow(database, OfflineAgents(), as_of=AS_OF)
        for name in names:
            _, path = process_and_log(workflow, INVOICES / name, tmp_path)
        return path.name.split("_")[0]

    return go


@pytest.fixture
def desk(database, tmp_path):
    def go(role="VP", reply=None):
        sent = []

        def bank(vendor, amount):
            sent.append((vendor, str(amount)))
            if isinstance(reply, Exception):
                raise reply
            return reply or {"status": "success"}

        return Approvals(database, tmp_path, User("Test", role), bank), sent

    return go


def test_approving_pays_once_and_records_who(database, held, desk, tmp_path):
    run_id = held("invoice_1002.txt")
    approvals, sent = desk()
    approvals.settle(run_id, APPROVE)
    assert sent == [("Gadgets Co.", "15000.00")]
    (record,) = saved_results(tmp_path)
    assert (record["decision"], record["paid"]) == ("approve", True)
    assert record["settled_by"] == "Test (VP)"
    assert record["reasons"] == ["Bills for 20 GadgetX; inventory shows 5"]
    log = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text("utf-8").splitlines()]
    assert [e["message"] for e in log[-2:]] == [
        "Approved by Test (VP)",
        "Paid 15000.00 to Gadgets Co.",
    ]

    for decision in (APPROVE, REJECT):
        with pytest.raises(CannotSettleError):
            approvals.settle(run_id, decision)
    held("invoice_1002.txt")
    assert saved_results(tmp_path)[0]["decision"] == "duplicate"
    assert len(sent) == 1


def test_rejecting_pays_nothing(database, held, desk, tmp_path):
    approvals, sent = desk()
    approvals.settle(held("invoice_1002.txt"), REJECT)
    assert (saved_results(tmp_path)[0]["decision"], sent) == ("reject", [])
    assert database.total_paid() == 0


@pytest.mark.parametrize("role, allowed", [("VP", True), ("CFO", True), ("Manager", False), ("", False)])
def test_only_a_vp_or_above_can_settle(held, desk, role, allowed):
    run_id = held("invoice_1002.txt")
    approvals, sent = desk(role)
    if allowed:
        approvals.settle(run_id, APPROVE)
    else:
        for decision in (APPROVE, REJECT):
            with pytest.raises(NotAllowedError):
                approvals.settle(run_id, decision)
    assert bool(sent) == allowed


@pytest.mark.parametrize(
    "names, why",
    [
        (["invoice_1014.xml"], "EUR"),
        (["invoice_1004.json", "invoice_1004_revised.json"], "already paid"),
    ],
)
def test_some_holds_can_only_be_rejected(held, desk, names, why):
    run_id = held(*names)
    approvals, sent = desk()
    with pytest.raises(CannotSettleError, match=why):
        approvals.settle(run_id, APPROVE)
    assert sent == []
    approvals.settle(run_id, REJECT)


@pytest.mark.parametrize("name", ["invoice_1001.txt", "invoice_1003.txt"])
def test_paid_and_rejected_invoices_cannot_be_settled(held, desk, name):
    approvals, sent = desk()
    with pytest.raises(CannotSettleError):
        approvals.settle(held(name), APPROVE)
    assert sent == []


def test_an_unclear_bank_answer_is_never_retried(held, desk, tmp_path):
    run_id = held("invoice_1002.txt")
    approvals, sent = desk(reply=TimeoutError("no answer"))
    with pytest.raises(CannotSettleError, match="check with the bank"):
        approvals.settle(run_id, APPROVE)
    for decision in (APPROVE, REJECT):
        with pytest.raises(CannotSettleError, match="never confirmed"):
            approvals.settle(run_id, decision)
    assert len(sent) == 1
    assert saved_results(tmp_path)[0]["decision"] == "hold"


def test_a_declined_payment_can_be_tried_again(held, desk):
    run_id = held("invoice_1002.txt")
    with pytest.raises(CannotSettleError, match="declined"):
        desk(reply={"status": "declined"})[0].settle(run_id, APPROVE)
    approvals, sent = desk()
    approvals.settle(run_id, APPROVE)
    assert len(sent) == 1


def test_two_clicks_at_once_pay_once(held, desk):
    run_id = held("invoice_1002.txt")
    approvals, sent = desk()
    outcomes = []

    def click():
        try:
            approvals.settle(run_id, APPROVE)
            outcomes.append("paid")
        except CannotSettleError:
            outcomes.append("refused")

    threads = [threading.Thread(target=click) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert (outcomes.count("paid"), len(sent)) == (1, 1)


def renumbered(tmp_path, number, name="invoice_1001.txt"):
    path = tmp_path / f"{number}.txt"
    path.write_text((INVOICES / name).read_text("utf-8").replace("INV-1001", number), "utf-8")
    return path


def test_the_same_bill_under_new_numbers_at_once_is_paid_once(database, tmp_path):
    workflow = InvoiceWorkflow(database, OfflineAgents(), as_of=AS_OF)
    paths = [renumbered(tmp_path, f"INV-90{i}") for i in range(8)]
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(workflow.process, paths))
    assert sorted(r.decision for r in results) == ["approve"] + ["hold"] * 7
    assert database.total_paid() == 5000


def test_a_vp_can_pay_a_repeat_order(database, held, desk, tmp_path):
    held("invoice_1001.txt")
    run_id = held(renumbered(tmp_path, "INV-1101"))
    approvals, sent = desk()
    approvals.settle(run_id, APPROVE)
    assert sent == [("Widgets Inc.", "5000.00")]


def test_adding_a_rejected_invoice_again_does_not_get_it_paid(database, held, desk, tmp_path):
    approvals, _ = desk()
    approvals.settle(held("invoice_1002.txt"), REJECT)
    with sqlite3.connect(database.path) as db:
        db.execute("UPDATE inventory SET stock = 100")
    held("invoice_1002.txt")
    assert saved_results(tmp_path)[0]["decision"] == "reject"
    assert database.total_paid() == 0

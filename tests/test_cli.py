"""The command the README asks for, and the logs it leaves behind."""

import json
import subprocess
import sys
import threading
import time

import pytest

from invoice_processor import cli
from invoice_processor.agents import OfflineAgents
from invoice_processor.config import DEFAULT_SETTINGS

from .conftest import INVOICES

ROOT = INVOICES.parent.parent


@pytest.fixture
def run(tmp_path, capsys):
    def go(path, *extra, offline=True):
        arguments = [
            f"--invoice_path={path}",
            f"--db={tmp_path / 'test.db'}",
            f"--log_dir={tmp_path / 'logs'}",
            "--as_of=2026-02-01",
            *(["--offline"] if offline else []),
            *extra,
        ]
        code = cli.main(arguments)
        output = capsys.readouterr()
        return code, output.out, output.err

    return go


def test_the_readme_command_works(tmp_path):
    command = [
        sys.executable,
        "main.py",
        "--invoice_path=data/invoices/invoice_1001.txt",
        "--offline",
        f"--db={tmp_path / 'test.db'}",
        f"--log_dir={tmp_path / 'logs'}",
    ]
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "offline (simulated AI)" in done.stdout
    assert "Paid 5000.00 to Widgets Inc." in done.stdout
    assert "Decision: APPROVED and paid" in done.stdout


def test_a_held_invoice_says_why_and_what_to_do(run):
    code, out, _ = run(INVOICES / "invoice_1002.txt")
    assert code == 0
    assert "Decision: ON HOLD" in out
    assert "Bills for 20 GadgetX; inventory shows 5" in out
    assert "Check receiving records and the purchase order" in out


def test_logs_are_structured_and_complete(run, tmp_path):
    run(INVOICES / "invoice_1001.txt")
    lines = (tmp_path / "logs" / "audit.jsonl").read_text("utf-8").splitlines()
    steps = [json.loads(line) for line in lines]
    assert [s["stage"] for s in steps] == [
        "start",
        "intake",
        "validation",
        "review",
        "critique",
        "decision",
        "payment",
    ]
    assert len({s["run_id"] for s in steps}) == 1
    assert steps[3]["model"] == "offline"

    (saved,) = (tmp_path / "logs" / "results").iterdir()
    result = json.loads(saved.read_text("utf-8"))
    assert (result["decision"], result["paid"]) == ("approve", True)
    assert result["invoice"]["total"] == "5000.00"
    assert "source_text" not in result["invoice"]


def test_json_output_is_only_json(run):
    _, out, err = run(INVOICES / "invoice_1001.txt", "--json")
    assert json.loads(out)[0]["decision"] == "approve"
    assert "Paid 5000.00" in err


def test_a_folder_is_processed_with_a_summary(run):
    code, out, _ = run(INVOICES)
    assert code == 0
    assert "APPROVED: 6" in out and "REJECTED: 2" in out
    # The PDF twins of 1011 and 1012 are read first; the text copies are skipped.
    assert "DUPLICATE, SKIPPED: 2" in out
    # Ten files: eight invoices, the second copy of 1013 and the late 1004 revision.
    assert "ON HOLD: 10" in out
    assert "Total paid: 29,115.00 USD" in out


def test_several_invoices_wait_for_the_ai_at_the_same_time(run, monkeypatch):
    original, lock = OfflineAgents.review, threading.Lock()
    now = most = 0

    def slow(self, case):
        nonlocal now, most
        with lock:
            now += 1
            most = max(most, now)
        time.sleep(0.1)
        with lock:
            now -= 1
        return original(self, case)

    monkeypatch.setattr(OfflineAgents, "review", slow)
    code, out, _ = run(INVOICES)
    assert (code, most) == (0, DEFAULT_SETTINGS.invoices_at_once)
    assert "Total paid: 29,115.00 USD" in out and "DUPLICATE, SKIPPED: 2" in out


def test_running_twice_does_not_pay_twice_unless_reset(run):
    path = INVOICES / "invoice_1001.txt"
    run(path)
    assert "DUPLICATE, SKIPPED" in run(path)[1]
    assert "APPROVED and paid" in run(path, "--reset_payments")[1]


def test_bad_input_is_a_clear_error(run, monkeypatch):
    code, _, err = run("nope.txt")
    assert (code, "No invoice found" in err) == (2, True)

    monkeypatch.setattr(cli, "load_dotenv", lambda _: None)
    monkeypatch.setenv("XAI_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    code, _, err = run(INVOICES / "invoice_1001.txt", offline=False)
    assert (code, "--offline" in err) == (2, True)


def test_a_crash_is_logged_and_does_not_stop_the_rest(run, tmp_path, monkeypatch):
    original = cli.InvoiceWorkflow.process

    def flaky(self, path, on_event=None):
        if path.name == "invoice_1001.txt":
            raise RuntimeError("boom")
        return original(self, path, on_event)

    monkeypatch.setattr(cli.InvoiceWorkflow, "process", flaky)
    code, out, err = run(INVOICES)
    assert code == 1
    assert "invoice_1001.txt: failed unexpectedly" in err
    assert "invoice_1016.json" in out
    assert "boom" in (tmp_path / "logs" / "audit.jsonl").read_text("utf-8")


def test_an_unwritable_log_stops_the_run_before_payment(run, tmp_path, capsys):
    (tmp_path / "logs").write_text("a file, not a folder")
    code, out, _ = run(INVOICES / "invoice_1001.txt")
    assert code == 1
    assert "Paid" not in out

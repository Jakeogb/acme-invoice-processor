"""The local web page's server."""

import io
import json
import threading

import pytest

from invoice_processor import web
from invoice_processor.agents import OfflineAgents
from invoice_processor.models import Event

from .conftest import AS_OF, INVOICES

PAGE = {"X-Invoice-Page": "1"}


@pytest.fixture
def make(tmp_path):
    def go(live=None):
        app = web.create_app(tmp_path / "test.db", tmp_path / "logs", AS_OF, live)
        return app.test_client()

    return go


@pytest.fixture
def client(make):
    return make()


def process(client, **form):
    form = {"ai": "simulated", **form}
    response = client.post("/api/process", data=form, headers=PAGE)
    if response.status_code != 200:
        return response.status_code, response.json["error"]
    return 200, [json.loads(line) for line in response.text.splitlines()]


def result_of(client, messages):
    return client.get(f"/api/results/{messages[-1]['run_id']}").json


def test_the_page_and_its_files_load(client):
    page = client.get("/")
    assert b"Acme invoice desk" in page.data
    assert "default-src 'self'" in page.headers["Content-Security-Policy"]
    for name in ("app.js", "style.css", "icon.svg"):
        assert client.get(f"/static/{name}").status_code == 200


def test_a_sample_shows_each_step_then_the_result(client):
    _, messages = process(client, sample="invoices/invoice_1001.txt")
    stages = [m["event"]["stage"] for m in messages[:-1]]
    assert stages == ["intake", "validation", "review", "critique", "decision", "payment"]
    assert "Widgets Inc." in messages[-1]["document"]
    result = result_of(client, messages)
    assert (result["decision"], result["paid"]) == ("approve", True)
    state = client.get("/api/state").json
    assert state["total_paid"] == "5000.00"
    assert [r["invoice_number"] for r in state["history"]] == ["INV-1001"]


def test_every_sample_can_be_processed(client):
    samples = client.get("/api/state").json["samples"]
    assert [(title, len(names)) for title, names in samples] == [
        ("Provided invoices", 20),
        ("Our test invoices", 2),
    ]
    for sample in sum((names for _, names in samples), []):
        status, messages = process(client, sample=sample)
        assert status == 200 and "run_id" in messages[-1]
    waiting = [r["invoice_number"] for r in client.get("/api/state").json["on_hold"]]
    # INV-1013 came twice but is one bill. INV-1004's revision came after payment.
    held = [1002, 1004, 1005, 1007, 1008, 1010, 1013, 1014, 1016, 2002]
    assert sorted(waiting) == [f"INV-{n}" for n in held]


def test_a_held_invoice_says_what_to_do(client):
    _, messages = process(client, sample="invoices/invoice_1002.txt")
    assert "receiving records" in result_of(client, messages)["next_steps"][0]


def test_an_upload_is_processed(client):
    content = (INVOICES / "invoice_1011.pdf").read_bytes()
    _, messages = process(client, file=(io.BytesIO(content), "../../my bill.PDF"))
    result = result_of(client, messages)
    assert (result["source_file"], result["decision"]) == ("my_bill.pdf", "approve")


@pytest.mark.parametrize(
    "form, message",
    [
        ({"file": (io.BytesIO(b"x"), "virus.exe")}, "file types"),
        ({"sample": "../README.md"}, "Choose an invoice"),
        ({}, "Choose an invoice"),
        ({"sample": "invoices/invoice_1001.txt", "ai": "real"}, "No AI key"),
    ],
)
def test_bad_requests_are_explained(client, form, message):
    status, error = process(client, **form)
    assert status == 400 and message in error


def test_too_large_an_upload_is_refused(client):
    big = io.BytesIO(b"x" * (web.MAX_UPLOAD_BYTES + 1))
    assert process(client, file=(big, "big.txt"))[0] == 413


def test_an_unreadable_upload_is_held(client):
    _, messages = process(client, file=(io.BytesIO(b"not a pdf"), "broken.pdf"))
    assert result_of(client, messages)["decision"] == "hold"
    assert client.get("/api/state").json["on_hold"][0]["source_file"] == "broken.pdf"


def test_real_ai_is_only_used_when_chosen(make):
    class Real(OfflineAgents):
        mode = "live (test)"

    client = make(Real())
    sample = "invoices/invoice_1002.txt"
    assert result_of(client, process(client, sample=sample, ai="real")[1])["mode"] == "live (test)"
    assert "simulated" in result_of(client, process(client, sample=sample)[1])["mode"]


def test_a_crash_is_reported_and_the_next_invoice_still_runs(client, monkeypatch):
    sample = "invoices/invoice_1001.txt"
    with monkeypatch.context() as patch:
        patch.setattr(web, "process_and_log", lambda *a: 1 / 0)
        assert "went wrong" in process(client, sample=sample)[1][-1]["error"]
    assert "run_id" in process(client, sample=sample)[1][-1]


def test_one_invoice_at_a_time(client, monkeypatch):
    started, finish = threading.Event(), threading.Event()

    def slow(workflow, file, folder, on_event):
        on_event(Event(stage="intake", message="Reading"))
        started.set()
        finish.wait(10)
        raise RuntimeError("done waiting")

    monkeypatch.setattr(web, "process_and_log", slow)
    sample = {"sample": "invoices/invoice_1001.txt", "ai": "simulated"}
    first = client.post("/api/process", data=sample, headers=PAGE)
    assert started.wait(10)
    assert process(client, **sample)[0] == 409
    assert client.post("/api/reset", headers=PAGE).status_code == 409
    finish.set()
    assert "went wrong" in first.text


def test_starting_over_allows_paying_again_and_keeps_the_old_results(client, tmp_path):
    sample = "invoices/invoice_1001.txt"
    process(client, sample=sample)
    assert result_of(client, process(client, sample=sample)[1])["decision"] == "duplicate"
    assert client.post("/api/reset", headers=PAGE).status_code == 200
    state = client.get("/api/state").json
    assert (state["history"], state["total_paid"]) == ([], "0")
    assert result_of(client, process(client, sample=sample)[1])["paid"]
    (archive,) = (tmp_path / "logs").glob("results-until-*")
    assert len(list(archive.iterdir())) == 2


def test_other_websites_are_refused(client):
    sample = {"sample": "invoices/invoice_1001.txt", "ai": "simulated"}
    assert client.post("/api/process", data=sample).status_code == 403
    assert client.post("/api/reset").status_code == 403
    assert client.get("/api/state", headers={"Host": "evil.example"}).status_code == 403

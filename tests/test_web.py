"""The local web page's server."""

import io
import re
import threading
import time

import pytest

from invoice_processor import desk as desk_module
from invoice_processor import web
from invoice_processor.agents import OfflineAgents

from .conftest import AS_OF, INVOICES

PAGE = {"X-Invoice-Page": "1"}


@pytest.fixture
def make(tmp_path):
    def go(live=None, inbox=None):
        app = web.create_app(tmp_path / "test.db", tmp_path / "logs", AS_OF, live, inbox)
        return app.test_client()

    return go


@pytest.fixture
def client(make):
    return make()


def job_of(client, job_id):
    return next(j for j in client.get("/api/activity").json["jobs"] if j["id"] == job_id)


def finish(client):
    """Wait until nothing is waiting or being checked."""
    for _ in range(1000):
        jobs = client.get("/api/activity").json["jobs"]
        if all(j["status"] in ("done", "failed") for j in jobs):
            return jobs
        time.sleep(0.01)
    raise AssertionError("The queue never finished")


def process(client, **form):
    response = client.post("/api/process", data=form, headers=PAGE)
    if response.status_code != 200:
        return response.status_code, response.json["error"]
    finish(client)
    return 200, job_of(client, response.json["job"])


def result_of(client, job):
    return client.get(f"/api/results/{job['run_id']}").json


def test_the_page_and_its_files_load(client):
    page = client.get("/")
    assert b"Acme invoices" in page.data
    assert "default-src 'self'" in page.headers["Content-Security-Policy"]
    for name in ("app.js", "style.css", "icon.svg", "logo.svg"):
        assert client.get(f"/static/{name}").status_code == 200


def test_every_tutorial_step_has_its_picture(client):
    script = client.get("/static/app.js").text
    pictures = re.findall(r'picture: "(\w+)"', script)
    assert len(pictures) == 5
    for name in pictures:
        assert client.get(f"/static/tutorial/{name}.png").data.startswith(b"\x89PNG")


def test_a_sample_shows_each_step_then_the_result(client):
    _, job = process(client, sample="invoices/invoice_1001.txt")
    stages = [e["stage"] for e in job["events"]]
    assert stages == ["intake", "validation", "review", "critique", "decision", "payment"]
    assert {e["verdict"] for e in job["events"] if e["stage"] != "decision"} == {"ok"}
    assert job["invoice"]["vendor"] == "Widgets Inc." and "source_text" not in job["invoice"]
    result = result_of(client, job)
    assert (result["decision"], result["paid"]) == ("approve", True)
    state = client.get("/api/state").json
    assert state["total_paid"] == "5000.00"
    assert [r["invoice_number"] for r in state["history"]] == ["INV-1001"]
    assert [r["invoice_number"] for r in state["paid"]] == ["INV-1001"]


def test_every_sample_can_be_queued_at_once(client):
    samples = client.get("/api/state").json["samples"]
    assert [(title, len(found)) for title, found in samples] == [
        ("Provided invoices", 20),
        ("Our test invoices", 2),
    ]
    for sample in [s for _, found in samples for s in found]:
        response = client.post("/api/process", data={"sample": sample["name"]}, headers=PAGE)
        assert response.status_code == 200
    assert {j["status"] for j in finish(client)} == {"done"}
    state = client.get("/api/state").json

    def numbers(group):
        return sorted(r["invoice_number"] for r in state[group])

    # INV-1013 came twice but is one bill. INV-1004's revision came after payment.
    held = [1002, 1004, 1005, 1007, 1008, 1010, 1013, 1014, 1016, 2002]
    assert numbers("on_hold") == [f"INV-{n}" for n in held]
    assert numbers("rejected") == ["INV-1003", "INV-1009"]
    paid = [1001, 1004, 1006, 1011, 1012, 1015, 2001]
    assert numbers("paid") == [f"INV-{n}" for n in paid]


@pytest.mark.parametrize(
    "sample, marks",
    [
        ("invoices/invoice_1001.txt", set()),
        ("invoices/invoice_1002.txt", {"item 0"}),
        ("invoices/invoice_1003.txt", {"item 0", "due_date", "payment_terms", "notes"}),
        ("invoices/invoice_1009.json", {"vendor", "item 0", "total", "due_date", "subtotal"}),
        ("invoices/invoice_1010.txt", {"item 3"}),
        ("invoices/invoice_1014.xml", {"total"}),
        ("extra_invoices/invoice_2002.txt", {"notes"}),
    ],
)
def test_the_problem_is_marked_on_the_invoice(client, sample, marks):
    assert set(result_of(client, process(client, sample=sample)[1])["marks"]) == marks


def test_a_held_invoice_says_what_to_do(client):
    _, job = process(client, sample="invoices/invoice_1002.txt")
    assert "receiving records" in result_of(client, job)["next_steps"][0]
    _, job = process(client, sample="extra_invoices/invoice_2002.txt")
    assert "already on file" in result_of(client, job)["next_steps"][0]


def test_an_upload_is_processed_and_its_copy_deleted(client, monkeypatch, tmp_path):
    folder = tmp_path / "upload"
    folder.mkdir()
    monkeypatch.setattr(web.tempfile, "mkdtemp", lambda: str(folder))
    content = (INVOICES / "invoice_1011.pdf").read_bytes()
    _, job = process(client, file=(io.BytesIO(content), "../../my bill.PDF"))
    result = result_of(client, job)
    assert (result["source_file"], result["decision"]) == ("my_bill.pdf", "approve")
    assert not folder.exists()


@pytest.mark.parametrize(
    "form, message",
    [
        ({"file": (io.BytesIO(b"x"), "virus.exe")}, "file types"),
        ({"sample": "../README.md"}, "Choose an invoice"),
        ({}, "Choose an invoice"),
    ],
)
def test_bad_requests_are_explained(client, form, message):
    status, error = process(client, **form)
    assert status == 400 and message in error


def test_too_large_an_upload_is_refused(client):
    big = io.BytesIO(b"x" * (web.MAX_UPLOAD_BYTES + 1))
    assert process(client, file=(big, "big.txt"))[0] == 413


def test_an_unreadable_upload_is_held(client):
    _, job = process(client, file=(io.BytesIO(b"not a pdf"), "broken.pdf"))
    result = result_of(client, job)
    assert result["decision"] == "hold" and "could not be read" in result["next_steps"][0]
    assert client.get("/api/state").json["on_hold"][0]["source_file"] == "broken.pdf"


def test_the_ai_choice_applies_to_later_invoices(make):
    class Real(OfflineAgents):
        mode = "live (test)"

    client = make(Real())
    sample = "invoices/invoice_1002.txt"
    assert result_of(client, process(client, sample=sample)[1])["mode"] == "live (test)"
    client.post("/api/ai", data={"ai": "simulated"}, headers=PAGE)
    assert "simulated" in result_of(client, process(client, sample=sample)[1])["mode"]


def test_real_ai_needs_a_key(client):
    response = client.post("/api/ai", data={"ai": "real"}, headers=PAGE)
    assert response.status_code == 400 and "No AI key" in response.json["error"]
    assert client.get("/api/activity").json["real_ai"] is False


def test_a_crash_is_reported_and_the_next_invoice_still_runs(client, monkeypatch):
    sample = "invoices/invoice_1001.txt"
    with monkeypatch.context() as patch:
        patch.setattr(desk_module, "process_and_log", lambda *a: 1 / 0)
        assert process(client, sample=sample)[1]["status"] == "failed"
    assert process(client, sample=sample)[1]["status"] == "done"


def test_invoices_wait_their_turn(client, monkeypatch):
    started, release = threading.Event(), threading.Event()
    real = desk_module.process_and_log

    def slow(*arguments):
        started.set()
        release.wait(10)
        return real(*arguments)

    monkeypatch.setattr(desk_module, "process_and_log", slow)
    for name in ("1001", "1006"):
        sample = next(p for p in INVOICES.glob(f"invoice_{name}.*")).name
        client.post("/api/process", data={"sample": f"invoices/{sample}"}, headers=PAGE)
    assert started.wait(10)
    jobs = client.get("/api/activity").json["jobs"]
    assert [j["status"] for j in jobs] == ["checking", "waiting"]
    assert client.post("/api/reset", headers=PAGE).status_code == 409
    release.set()
    assert {j["status"] for j in finish(client)} == {"done"}


def test_the_inbox_folder_is_checked_on_its_own(make, tmp_path):
    inbox = tmp_path / "inbox"
    client = make(inbox=inbox)
    desk = client.application.extensions["desk"]
    desk.scan()  # creates the folder
    content = (INVOICES / "invoice_1001.txt").read_bytes()
    (inbox / "bill.txt").write_bytes(content[:50])
    (inbox / "photo.png").write_bytes(b"x")
    desk.scan()
    (inbox / "bill.txt").write_bytes(content)  # still being copied
    desk.scan()
    assert client.get("/api/activity").json["jobs"] == []
    desk.scan()
    (job,) = finish(client)
    assert (job["origin"], result_of(client, job)["paid"]) == ("inbox", True)
    assert client.get("/api/activity").json["unsupported"] == ["photo.png"]
    assert not (inbox / "bill.txt").exists()

    # The same bill again is skipped, and doesn't replace the first file.
    (inbox / "bill.txt").write_bytes(content)
    desk.scan()
    desk.scan()
    assert result_of(client, finish(client)[0])["decision"] == "duplicate"
    assert len(list((inbox / "checked").iterdir())) == 2


def test_an_inbox_file_that_cannot_be_moved_is_not_processed_twice(make, tmp_path, monkeypatch):
    inbox = tmp_path / "inbox"
    client = make(inbox=inbox)
    desk = client.application.extensions["desk"]
    desk.scan()
    (inbox / "bill.txt").write_bytes((INVOICES / "invoice_1001.txt").read_bytes())

    def refuse(*arguments):
        raise PermissionError("open in another program")

    monkeypatch.setattr(desk_module.shutil, "move", refuse)
    for _ in range(4):
        desk.scan()
        finish(client)
    assert len(client.get("/api/activity").json["jobs"]) == 1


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
    sample = {"sample": "invoices/invoice_1001.txt"}
    assert client.post("/api/process", data=sample).status_code == 403
    assert client.post("/api/ai", data={"ai": "simulated"}).status_code == 403
    assert client.post("/api/reset").status_code == 403
    assert client.get("/api/state", headers={"Host": "evil.example"}).status_code == 403

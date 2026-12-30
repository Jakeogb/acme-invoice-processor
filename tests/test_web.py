"""The local web page's server."""

import io
import threading
import time
from dataclasses import replace

import pytest

from invoice_processor import desk as desk_module
from invoice_processor import web
from invoice_processor.approvals import User
from invoice_processor.config import DEFAULT_SETTINGS

from .conftest import AS_OF, INVOICES

PAGE = {"X-Invoice-Page": "1"}
EXTRA = INVOICES.parent / "extra_invoices"


def bill(name):
    """An upload of one of the files in data/."""
    folder = INVOICES if (INVOICES / name).exists() else EXTRA
    return {"file": (io.BytesIO((folder / name).read_bytes()), name)}


@pytest.fixture
def make(tmp_path):
    def go(agents=None, inbox=None):
        app = web.create_app(tmp_path / "test.db", tmp_path / "logs", AS_OF, agents, inbox)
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
    assert b"Acme Invoice Processor" in page.data
    assert "default-src 'self'" in page.headers["Content-Security-Policy"]
    for name in ("app.js", "tour.js", "style.css", "icon.svg", "logo.svg"):
        assert client.get(f"/static/{name}").status_code == 200


def test_an_invoice_shows_each_step_then_the_result(client):
    _, job = process(client, **bill("invoice_1001.txt"))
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


def test_every_invoice_can_be_queued_at_once(client):
    paths = sorted([*INVOICES.glob("*.*"), *EXTRA.glob("*.txt")])
    assert len(paths) == 22
    for path in paths:
        response = client.post("/api/process", data=bill(path.name), headers=PAGE)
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
    "name, marks",
    [
        ("invoice_1001.txt", set()),
        ("invoice_1002.txt", {"item 0"}),
        ("invoice_1003.txt", {"vendor", "item 0", "due_date", "payment_terms", "notes"}),
        ("invoice_1009.json", {"vendor", "item 0", "total", "due_date", "subtotal"}),
        ("invoice_1010.txt", {"item 3"}),
        ("invoice_1014.xml", {"total"}),
        ("invoice_2002.txt", {"notes"}),
    ],
)
def test_the_problem_is_marked_on_the_invoice(client, name, marks):
    assert set(result_of(client, process(client, **bill(name))[1])["marks"]) == marks


def test_a_held_invoice_says_what_to_do(client):
    _, job = process(client, **bill("invoice_1002.txt"))
    assert "receiving records" in result_of(client, job)["next_steps"][0]
    _, job = process(client, **bill("invoice_2002.txt"))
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


def test_a_crash_is_reported_and_the_next_invoice_still_runs(client, monkeypatch):
    name = "invoice_1001.txt"
    with monkeypatch.context() as patch:
        patch.setattr(desk_module, "process_and_log", lambda *a: 1 / 0)
        assert process(client, **bill(name))[1]["status"] == "failed"
    assert process(client, **bill(name))[1]["status"] == "done"


def test_several_are_checked_at_once_but_copies_wait(client, monkeypatch):
    five = replace(DEFAULT_SETTINGS, invoices_at_once=5)
    monkeypatch.setattr(desk_module, "DEFAULT_SETTINGS", five)
    release = threading.Event()
    real = desk_module.process_and_log

    def slow(*arguments):
        release.wait(10)
        return real(*arguments)

    monkeypatch.setattr(desk_module, "process_and_log", slow)
    names = ["1011.pdf", "1011.txt", "1001.txt", "1002.txt", "1003.txt", "1008.txt", "1010.txt"]
    for name in names:
        client.post("/api/process", data=bill(f"invoice_{name}"), headers=PAGE)

    def files(status):
        jobs = client.get("/api/activity").json["jobs"]
        return [j["source_file"] for j in jobs if j["status"] == status]

    for _ in range(500):
        if len(files("checking")) == 5:
            break
        time.sleep(0.01)
    # The second copy of 1011 lets others past. Five run at once, so 1010 waits too.
    assert files("waiting") == ["invoice_1011.txt", "invoice_1010.txt"]
    release.set()
    assert {j["status"] for j in finish(client)} == {"done"}
    decisions = {r["source_file"]: r["decision"] for r in client.get("/api/state").json["history"]}
    assert (decisions["invoice_1011.pdf"], decisions["invoice_1011.txt"]) == (
        "approve",
        "duplicate",
    )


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
    name = "invoice_1001.txt"
    process(client, **bill(name))
    assert result_of(client, process(client, **bill(name))[1])["decision"] == "duplicate"
    skipped = client.get("/api/state").json["skipped"]
    assert [r["source_file"] for r in skipped] == [name]
    client.application.extensions["desk"].reset()
    state = client.get("/api/state").json
    assert (state["history"], state["total_paid"]) == ([], "0")
    assert result_of(client, process(client, **bill(name))[1])["paid"]
    (archive,) = (tmp_path / "logs").glob("results-until-*")
    assert len(list(archive.iterdir())) == 2


def test_other_websites_are_refused(client):
    assert client.post("/api/process", data=bill("invoice_1001.txt")).status_code == 403
    assert client.get("/api/state", headers={"Host": "evil.example"}).status_code == 403


def test_the_log_records_which_ai_was_used(client):
    _, job = process(client, **bill("invoice_1001.txt"))
    assert "simulated" in result_of(client, job)["mode"]


def test_the_app_does_not_start_without_a_key_unless_asked_to_simulate(monkeypatch, capsys):
    monkeypatch.setattr(web, "load_dotenv", lambda path: None)
    for name in ("XAI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert web.main([]) == 2
    assert "--offline" in capsys.readouterr().err


def test_a_held_invoice_added_again_is_waiting_once(client):
    for _ in range(2):
        process(client, **bill("invoice_1002.txt"))
    state = client.get("/api/state").json
    assert len(state["on_hold"]) == 1
    settle = [client.get(f"/api/results/{r['run_id']}").json["can_settle"] for r in state["history"]]
    assert settle == [True, False]
    assert [r["replaced"] for r in state["history"]] == [False, True]


@pytest.mark.parametrize(
    "name, kind", [("invoice_1002.txt", "text/plain"), ("invoice_1011.pdf", "application/pdf")]
)
def test_the_original_file_can_be_opened(client, name, kind):
    _, job = process(client, **bill(name))
    assert result_of(client, job)["original"]
    reply = client.get(f"/api/originals/{job['run_id']}")
    assert (reply.mimetype, reply.data) == (kind, (INVOICES / name).read_bytes())
    assert client.get("/api/originals/..%2F..%2F.env").status_code == 404


def test_markup_in_an_invoice_is_never_served_as_a_page(client):
    form = {"file": (io.BytesIO(b"<invoice><script>1</script></invoice>"), "x.xml")}
    _, job = process(client, **form)
    assert client.get(f"/api/originals/{job['run_id']}").mimetype == "text/plain"


def test_a_hold_can_be_approved_from_the_page(client):
    _, job = process(client, **bill("invoice_1002.txt"))
    assert result_of(client, job)["can_settle"]
    url = f"/api/results/{job['run_id']}/approve"
    assert client.post(url).status_code == 403  # not from the page
    assert client.post(url, headers=PAGE).status_code == 200
    assert client.post(url, headers=PAGE).status_code == 409
    state = client.get("/api/state").json
    assert (state["on_hold"], state["total_paid"]) == ([], "15000.00")
    assert state["paid"][0]["settled_by"] == "Acme VP (VP)"


def test_below_vp_there_are_no_buttons_and_no_way_around(tmp_path):
    clerk = User("Sam", "Clerk")
    app = web.create_app(tmp_path / "t.db", tmp_path / "logs", AS_OF, signed_in_user=clerk)
    client = app.test_client()
    _, job = process(client, **bill("invoice_1002.txt"))
    assert not result_of(client, job)["can_settle"]
    url = f"/api/results/{job['run_id']}/approve"
    assert client.post(url, headers=PAGE).status_code == 403
    assert client.get("/api/state").json["total_paid"] == "0"

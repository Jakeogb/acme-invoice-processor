"""OpenAI as the backup, and when it takes over."""

import json

import httpx2 as httpx
import openai
import pytest

from invoice_processor.agents import AgentError, Case, OfflineAgents, Toolbox
from invoice_processor.config import DEFAULT_SETTINGS
from invoice_processor.live_agents import (
    BackupAgents,
    GrokAgents,
    MissingKeyError,
    OpenAIAgents,
    _explain,
    create_agents,
)
from invoice_processor.models import Review
from invoice_processor.readers import read_invoice
from invoice_processor.validation import validate
from invoice_processor.workflow import InvoiceWorkflow

from .conftest import AS_OF, INVOICES
from .test_workflow import CLEAN, CLEAN_LARGE, HOLD, ScriptedAgents

APPROVE = {"decision": "approve", "summary": "Fine", "reasons": ["Checks passed"]}
SAFE = {"safe_to_pay": True, "reasons": ["Matches"], "misreads": []}


@pytest.fixture
def case(database):
    invoice = read_invoice(INVOICES / "invoice_1001.txt")
    return Case(invoice, validate(invoice, database, as_of=AS_OF), DEFAULT_SETTINGS, AS_OF)


def backup(*answers):
    """OpenAI's real library, talking to a fake server that gives these answers."""
    requests = []
    queue = list(answers)

    def handle(request):
        requests.append(json.loads(request.content))
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, httpx.Response):
            return answer
        status, output = answer
        body = {
            "id": "resp_1",
            "object": "response",
            "created_at": 0,
            "model": "gpt-6-luna",
            "status": status,
            "output": output,
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
        }
        return httpx.Response(200, json=body)

    http = httpx.Client(transport=httpx.MockTransport(handle))
    client = openai.OpenAI(api_key="test", http_client=http, max_retries=0)
    return OpenAIAgents("test", client=client), requests


def message(content):
    return {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [content],
    }


def says(data):
    text = {"type": "output_text", "text": json.dumps(data), "annotations": []}
    return "completed", [message(text)]


def calls(*tools):
    return "completed", [
        {
            "type": "function_call",
            "id": f"fc_{i}",
            "call_id": f"call_{i}",
            "name": name,
            "arguments": json.dumps(arguments),
            "status": "completed",
        }
        for i, (name, arguments) in enumerate(tools)
    ]


def failure(status, code="bad"):
    return httpx.Response(status, json={"error": {"message": "no", "type": "x", "code": code}})


REFUSAL = "completed", [message({"type": "refusal", "refusal": "I can't help"})]
LOOKUPS = calls(
    ("lookup_item", {"item": "WidgetA"}),
    ("lookup_item", {"item": "WidgetB"}),
    ("payment_history", {"invoice_number": "INV-1001"}),
)


# --- Talking to OpenAI ---


def test_openai_request_and_answer(case):
    agents, requests = backup(says(APPROVE))
    assert agents.review(case) == Review(**APPROVE)
    sent = requests[0]
    assert sent["model"] == "gpt-6-luna"
    assert sent["reasoning"]["effort"] == "low"
    assert sent["store"] is False
    assert sent["text"]["format"]["type"] == "json_schema"
    assert "You are the VP" in sent["instructions"]
    assert "tools" not in sent


def test_openai_makes_lookups_before_its_second_check_counts(database, case):
    agents, requests = backup(says(SAFE), LOOKUPS, says(SAFE))
    assert agents.second_check(case, Review(**APPROVE), Toolbox(database)).safe_to_pay
    assert requests[0]["reasoning"]["effort"] == "medium"
    assert "Make these lookups first" in requests[1]["input"][-1]["content"]
    results = [i for i in requests[2]["input"] if i.get("type") == "function_call_output"]
    assert [r["call_id"] for r in results] == ["call_0", "call_1", "call_2"]
    assert json.loads(results[0]["output"])["stock"] == 15
    assert "parsed" not in json.dumps(requests[2]["input"])


@pytest.mark.parametrize(
    "answer, problem",
    [
        (REFUSAL, "no structured answer"),
        (("incomplete", []), "incomplete"),
        (says({"decision": "maybe"}), "required format"),
        (failure(401), "rejected the API key"),
        (failure(429, "insufficient_quota"), "out of credits"),
        (failure(429), "limiting requests"),
        (failure(500), "error 500"),
    ],
)
def test_unusable_openai_answers_become_agent_errors(case, answer, problem):
    agents, _ = backup(answer)
    with pytest.raises(AgentError, match=problem):
        agents.review(case)


def test_a_bad_grok_key_is_named_as_such():
    body = {"error": "Incorrect API key provided. You can obtain one from the console."}
    error = openai.BadRequestError(
        "Error code: 400 - " + body["error"],
        response=httpx.Response(400, request=httpx.Request("POST", "https://api.x.ai")),
        body=body,
    )
    assert _explain("xAI", error) == "xAI rejected the API key"


# --- Taking over ---


def scripted(name, **script):
    agents = ScriptedAgents(**script)
    agents.active = name
    return agents


def run(database, *choices, path=CLEAN):
    paid = []

    def bank(vendor, amount):
        paid.append(amount)
        return {"status": "success"}

    workflow = InvoiceWorkflow(
        database, BackupAgents(list(choices)), as_of=AS_OF, send_payment=bank
    )
    return workflow.process(path), paid


DOWN = AgentError("out of credits")


def test_backup_finishes_the_invoice_and_the_log_says_so(database):
    first = scripted("grok", critiques=[DOWN])
    second = scripted("openai")
    result, paid = run(database, first, second)
    assert result.decision == "approve" and paid
    assert first.calls == ["extract", "review", "critique"]
    assert second.calls == ["critique"]
    assert [(e.stage, e.model) for e in result.events if e.stage in ("review", "critique")] == [
        ("review", "grok"),
        ("critique", "openai"),
    ]
    switch = next(e.message for e in result.events if e.stage == "backup")
    assert switch == "grok unavailable (out of credits); openai takes over"


def test_backup_is_not_asked_when_the_first_model_says_hold(database):
    second = scripted("openai")
    result, paid = run(database, scripted("grok", reviews=[HOLD]), second)
    assert (result.decision, paid, second.calls) == ("hold", [], [])


def test_both_models_down_is_a_hold(database):
    down = {"reviews": [DOWN], "readings": [DOWN]}
    result, paid = run(database, scripted("grok", **down), scripted("openai", **down))
    assert (result.decision, paid) == ("hold", [])
    assert "grok: out of credits; openai: out of credits" in result.reasons[0]


def test_each_invoice_starts_with_the_first_model(database):
    first, second = scripted("grok", reviews=[DOWN]), scripted("openai")
    workflow = InvoiceWorkflow(database, BackupAgents([first, second]), as_of=AS_OF)
    workflow.process(CLEAN)
    workflow.process(INVOICES / "invoice_1006.csv")
    assert first.calls.count("review") == 2


def test_backup_must_make_its_own_lookups(database, case):
    class LooksThenFails(ScriptedAgents):
        def second_check(self, case, review, tools):
            for item in case.invoice.items:
                tools.run("lookup_item", json.dumps({"item": item.name}))
            raise DOWN

    seen = []

    class Second(ScriptedAgents):
        def second_check(self, case, review, tools):
            seen.append(list(tools.calls))
            return super().second_check(case, review, tools)

    run(database, LooksThenFails(), Second(), path=CLEAN_LARGE)
    assert seen == [[]]


# --- Choosing models from the keys available ---


@pytest.mark.parametrize(
    "keys, expected",
    [
        ({"XAI_API_KEY": "x"}, GrokAgents),
        ({"OPENAI_API_KEY": "a"}, OpenAIAgents),
        ({"XAI_API_KEY": "x", "OPENAI_API_KEY": "a"}, BackupAgents),
    ],
)
def test_agents_follow_the_keys(monkeypatch, keys, expected):
    for name in ("XAI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(name, keys.get(name, ""))
    agents = create_agents()
    assert type(agents) is expected
    if expected is BackupAgents:
        assert agents.active.startswith("grok")


def test_no_key_never_falls_back_to_offline(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", " ")
    with pytest.raises(MissingKeyError, match="--offline"):
        create_agents()
    assert isinstance(create_agents(offline=True), OfflineAgents)

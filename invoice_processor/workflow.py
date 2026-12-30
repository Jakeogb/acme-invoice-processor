"""The end-to-end process as a LangGraph graph.

    intake -> validate -> review <-> critique -> second check -> decide -> pay
      ^                                              |
      +----------- re-read once if misread ----------+

The second check runs only for invoices over the threshold.
"""

import operator
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

from . import payment
from .agents import AgentError, Agents, Case, Toolbox
from .config import DEFAULT_SETTINGS, Settings
from .database import Database
from .intake import can_reread, take_in
from .models import (
    Critique,
    Decision,
    Event,
    Invoice,
    Misread,
    Outcome,
    Result,
    Review,
    SecondCheck,
    ValidationReport,
)
from .normalize import normalize_invoice_number, parse_date, parse_number
from .readers import InvoiceReadError
from .validation import validate


class State(TypedDict, total=False):
    path: str
    agents: Agents
    read_error: str
    invoice: Invoice
    report: ValidationReport
    review: Review | None
    critique: Critique | None
    second_check: SecondCheck | None
    agent_error: str
    revisions: int  # how often the reviewer has reconsidered
    rereads: int  # how often the document has been read again
    reread_next: bool  # the second check asked for a new reading
    reread_feedback: list[str]
    stopped_before: bool  # the rules stopped it before a re-read
    decision: Decision
    reasons: list[str]
    paid: bool
    events: Annotated[list[Event], operator.add]


_VERDICTS = {"pass": "ok", "approve": "ok", "duplicate": "hold"}


def _event(stage: str, message: str, verdict: str | None = None) -> dict:
    return {"events": [Event(stage=stage, message=message, verdict=verdict)]}


def _said(agents: Agents, stage: str, *messages: str, verdict: str = "ok") -> dict:
    """Events from an agent, after any note that the model changed."""
    changes = [Event(stage="backup", message=n) for n in agents.take_notices()]
    said = [
        Event(stage=stage, message=m, model=agents.active, verdict=verdict) for m in messages
    ]
    return {"events": changes + said}


def _same_value(misread: Misread, invoice: Invoice) -> bool:
    """True if a reported misread is only a formatting difference."""
    says = misread.document_says.strip()
    field = misread.field.strip().lower().replace(" ", "_")
    if field == "invoice_number":
        return normalize_invoice_number(says) == invoice.invoice_number
    if field in ("due_date", "invoice_date"):
        value = getattr(invoice, field)
        return value is not None and parse_date(says) == value
    if field in ("total", "subtotal", "tax_amount", "shipping"):
        value = getattr(invoice, field)
        return value is not None and parse_number(says) == value
    return False


class InvoiceWorkflow:
    def __init__(
        self,
        database: Database,
        agents: Agents,
        settings: Settings = DEFAULT_SETTINGS,
        as_of: date | None = None,
        send_payment=payment.mock_payment,
    ):
        self._database = database
        self._agents = agents
        self._settings = settings
        self._as_of = as_of or date.today()
        self._send_payment = send_payment
        self._graph = self._build()

    def process(self, path: str | Path, on_event: Callable[[Event], None] | None = None) -> Result:
        """Take one invoice from file to decision, and payment if approved.

        on_event is called as each step finishes, so progress can be shown and
        logged while the invoice is still being worked on.
        """
        if not Path(path).is_file():
            raise FileNotFoundError(f"Invoice not found: {path}")
        start: State = {
            "path": str(path),
            "agents": self._agents.fresh(),
            "revisions": 0,
            "rereads": 0,
            "events": [],
        }
        state, reported = start, 0
        for state in self._graph.stream(start, stream_mode="values"):
            for event in state["events"][reported:]:
                if on_event:
                    on_event(event)
            reported = len(state["events"])
        return Result(
            source_file=Path(path).name,
            mode=self._agents.mode,
            decision=state["decision"],
            reasons=state["reasons"],
            paid=state.get("paid", False),
            invoice=state.get("invoice"),
            report=state.get("report"),
            review=state.get("review"),
            critique=state.get("critique"),
            second_check=state.get("second_check"),
            events=state["events"],
        )

    def _build(self):
        graph = StateGraph(State)
        graph.add_node("intake", self._intake)
        graph.add_node("validate", self._validate)
        graph.add_node("do_review", self._review)
        graph.add_node("do_critique", self._critique)
        graph.add_node("do_second_check", self._second_check)
        graph.add_node("decide", self._decide)
        graph.add_node("pay", self._pay)

        graph.add_edge(START, "intake")
        graph.add_conditional_edges("intake", self._after_intake, ["validate", "decide"])
        graph.add_conditional_edges("validate", self._after_validate, ["do_review", "decide"])
        graph.add_conditional_edges("do_review", self._after_review, ["do_critique", "decide"])
        graph.add_conditional_edges(
            "do_critique", self._after_critique, ["do_review", "do_second_check", "decide"]
        )
        graph.add_conditional_edges(
            "do_second_check", self._after_second_check, ["intake", "decide"]
        )
        graph.add_conditional_edges("decide", self._after_decide, ["pay", END])
        graph.add_edge("pay", END)
        return graph.compile()

    # --- Steps ---

    def _intake(self, state: State) -> dict:
        try:
            invoice, notes = take_in(state["path"], state["agents"], state.get("reread_feedback"))
        except InvoiceReadError as error:
            return {"read_error": str(error), **_event("intake", f"Could not read: {error}", "hold")}
        if can_reread(state["path"]):
            events = _said(state["agents"], "intake", *notes)
        else:
            events = {"events": [Event(stage="intake", message=n, verdict="ok") for n in notes]}
        return {"invoice": invoice, "read_error": "", **events}

    def _validate(self, state: State) -> dict:
        report = validate(state["invoice"], self._database, self._settings, self._as_of)
        found = ", ".join(sorted(report.codes())) or "nothing to report"
        # A fresh reading starts a fresh review.
        return {
            "report": report,
            "review": None,
            "critique": None,
            "second_check": None,
            "revisions": 0,
            **_event(
                "validation",
                f"Rules say {report.outcome}: {found}",
                _VERDICTS.get(report.outcome, report.outcome),
            ),
        }

    def _case(self, state: State) -> Case:
        critique = state.get("critique")
        return Case(
            invoice=state["invoice"],
            report=state["report"],
            settings=self._settings,
            as_of=self._as_of,
            feedback=critique.problems if critique and not critique.agrees else [],
        )

    def _review(self, state: State) -> dict:
        reconsidering = state.get("critique") is not None
        try:
            review = state["agents"].review(self._case(state))
        except AgentError as error:
            return self._agent_failed(state, "review", error)
        return {
            "review": review,
            "revisions": state["revisions"] + int(reconsidering),
            **_said(
                state["agents"],
                "review",
                f"VP agent says {review.decision}: {review.summary}",
                verdict=_VERDICTS.get(review.decision, review.decision),
            ),
        }

    def _critique(self, state: State) -> dict:
        case = self._case(state)
        case.feedback = []
        try:
            critique = state["agents"].critique(case, state["review"])
        except AgentError as error:
            return self._agent_failed(state, "critique", error)
        verdict = "Critic agrees" if critique.agrees else "Critic disagrees: "
        message = verdict + ("" if critique.agrees else "; ".join(critique.problems))
        said = _said(
            state["agents"], "critique", message, verdict="ok" if critique.agrees else "hold"
        )
        return {"critique": critique, **said}

    def _second_check(self, state: State) -> dict:
        tools = Toolbox(self._database)
        try:
            check = state["agents"].second_check(self._case(state), state["review"], tools)
        except AgentError as error:
            return self._agent_failed(state, "second check", error)
        real = [m for m in check.misreads if not _same_value(m, state["invoice"])]
        check = check.model_copy(update={"misreads": real})
        verdict = "safe to pay" if check.safe_to_pay else "not safe to pay"
        details = "; ".join(check.reasons)
        stopped = "reject" if state["report"].outcome == Outcome.REJECT else "hold"
        update = {
            "second_check": check,
            **_said(
                state["agents"],
                "second check",
                f"Looked up: {', '.join(tools.calls)}",
                f"Found it {verdict}: {details}",
                verdict="ok" if check.safe_to_pay else stopped,
            ),
        }
        if check.misreads:
            misreads = [f"{m.field}: the document says {m.document_says}" for m in check.misreads]
            update["reread_feedback"] = misreads
            update["events"].append(
                Event(stage="second check", message="Possible misreads: " + "; ".join(misreads))
            )
        reread = bool(check.misreads) and state["rereads"] < 1 and can_reread(state["path"])
        update["reread_next"] = reread
        if reread:
            update["rereads"] = state["rereads"] + 1
            update["stopped_before"] = state["report"].outcome != Outcome.PASS
        return update

    def _agent_failed(self, state: State, stage: str, error: AgentError) -> dict:
        changes = [Event(stage="backup", message=n) for n in state["agents"].take_notices()]
        failure = Event(stage=stage, message=f"AI unavailable: {error}", verdict="hold")
        return {"agent_error": f"{stage}: {error}", "events": [*changes, failure]}

    def _decide(self, state: State) -> dict:
        decision, reasons = self._decision(state)
        return {
            "decision": decision,
            "reasons": reasons,
            **_event("decision", f"{decision}: {'; '.join(reasons)}"),
        }

    def _decision(self, state: State) -> tuple[Decision, list[str]]:
        """The rules have the last word. The agents can only make it stricter."""
        if state.get("read_error"):
            return Decision.HOLD, [state["read_error"]]
        report = state["report"]
        if report.outcome == Outcome.DUPLICATE:
            messages = [f.message for f in report.findings if f.code == "duplicate"]
            return Decision.DUPLICATE, messages
        if report.outcome != Outcome.PASS:
            blocking = [f.message for f in report.findings if f.severity in ("hold", "reject")]
            return Decision(report.outcome), blocking

        # From here the rules passed. Anything short of full agreement is a hold.
        if state.get("stopped_before"):
            return Decision.HOLD, ["The rules stopped this invoice until it was read again"]
        if state.get("agent_error"):
            return Decision.HOLD, [f"AI review incomplete ({state['agent_error']})"]
        review, critique = state["review"], state["critique"]
        if review.decision != "approve":
            return Decision.HOLD, review.reasons
        if not critique.agrees:
            return Decision.HOLD, critique.problems
        if report.needs_second_check:
            check = state["second_check"]
            if not check.safe_to_pay or check.misreads:
                misreads = [f"{m.field}: document says {m.document_says}" for m in check.misreads]
                return Decision.HOLD, check.reasons + misreads
            if self._settings.human_signoff_over_threshold:
                return Decision.HOLD, ["Passed every check; policy requires a person to sign off"]
        return Decision.APPROVE, review.reasons

    def _pay(self, state: State) -> dict:
        invoice = state["invoice"]
        try:
            payment.pay(invoice, state["decision"], self._database, self._send_payment)
        except payment.PaymentError as error:
            return {
                "decision": Decision.HOLD,
                "reasons": [str(error)],
                **_event("payment", f"Not paid: {error}", "hold"),
            }
        return {"paid": True, **_event("payment", f"Paid {invoice.total} to {invoice.vendor}", "ok")}

    # --- Routes ---

    def _after_intake(self, state: State) -> str:
        return "decide" if state.get("read_error") else "validate"

    def _after_validate(self, state: State) -> str:
        return "decide" if state["report"].outcome == Outcome.DUPLICATE else "do_review"

    def _after_review(self, state: State) -> str:
        return "decide" if state.get("agent_error") else "do_critique"

    def _after_critique(self, state: State) -> str:
        if state.get("agent_error"):
            return "decide"
        if not state["critique"].agrees and state["revisions"] < 1:
            return "do_review"
        return "do_second_check" if state["report"].needs_second_check else "decide"

    def _after_second_check(self, state: State) -> str:
        if state.get("agent_error"):
            return "decide"
        return "intake" if state["reread_next"] else "decide"

    def _after_decide(self, state: State) -> str:
        return "pay" if state["decision"] == Decision.APPROVE else END

"""What staff see of a synthetic test conversation (CP-04E; cp04-api-and-tool-contracts.md §2).

Projections only. A tester's reply is turned into exactly the tool call an agent would make and
goes through the same dispatcher; nothing here decides anything about a conversation. The
standard (Test tier) views use the survey's own titles and plain labels: no state id, alias
shown for reading, hash or status code for display. The advanced views show canonical ids to
authorised staff and never a verification answer, the value on file or a match detail beyond the
safe result (owner decision Q4-13).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from callbacksurvey.core.crypto import canonical
from callbacksurvey.modules.conversation import answers
from callbacksurvey.modules.conversation import engine as engines

NOTICE = "Test conversation. No recording or transcript evidence exists in a simulation."
END_LABELS = {
    "COMPLETED": "Completed",
    "CONSENT_REFUSED": "Customer did not agree to continue",
    "NOT_AVAILABLE": "Not a good time",
    "WRONG_NUMBER": "Wrong number",
    "CALLBACK_REQUESTED": "Asked to be called back",
    "CUSTOMER_REFUSED": "Customer declined to continue",
    "OPT_OUT": "Asked not to be called again",
    "HUMAN_HANDOFF": "Human assistance requested",
    "IDENTITY_FAILED": "Could not verify",
    "ESSENTIAL_QUESTION_DECLINED": "An essential question was declined",
    "QUESTION_DECLINED_HANDOFF": "Human assistance requested",
    "ROUTED_TO_ENDING": "Ended by an answer",
    "MANDATORY_OUTSTANDING": "Not completed: a mandatory question has no answer",
    "MANDATORY_UNRESOLVED": "Not completed: a mandatory question could not be decided",
    "UNSUPPORTED_LANGUAGE": "Language not supported",
    "INACTIVITY": "No response",
    "MAX_DURATION": "Time limit reached",
    "INTERRUPTED": "Interrupted",
    "TECHNICAL_FAILURE": "Technical problem",
    "TEST_ENDED": "Ended by the tester",
}
STATUS_LABELS = {"ANSWERED": "Answered", "DECLINED": "Declined", "UNCLEAR": "Unclear"}
MATCH_LABELS = {"MATCHED": "matched", "MISMATCHED": "did not match", "NOT_COMPARED": "not checked"}
VERIFICATION_LABELS = {
    "NOT_REQUIRED": "Not required",
    "NOT_EVALUATED": "Not yet verified",
    "PASSED": "Verified",
    "FAILED": "Could not verify",
}
REASON_LABELS = {
    "STEP_NOT_APPLICABLE": "Does not apply to this customer",
    "MODULE_NOT_APPLICABLE": "The section does not apply to this customer",
    "ROUTED_PAST": "Skipped because of an earlier answer",
}
CAUSE_LABELS = {
    "INFORMATION_MISSING": "A customer detail needed to decide this was not provided",
    "DEPENDS_ON_ANSWERS": "It depends on an answer that was not given",
    "MISSING_VALUE_NO_FALLBACK": "Its wording needs a customer detail that was not provided",
}
REQUEST_LABELS = {
    "callback": "Asked to be called back. Nothing was booked or promised",
    "opt_out": "Asked not to be called again",
    "handoff": "Human assistance requested. No transfer took place",
}
# EVENT replies a tester may send, and what an agent or the channel would do for each.
TOOL_EVENTS: dict[str, tuple[str, dict[str, Any]]] = {
    "WRONG_NUMBER": ("report_conversation_event", {"event": "WRONG_NUMBER"}),
    "NOT_AVAILABLE": ("report_conversation_event", {"event": "NOT_AVAILABLE"}),
    "REFUSAL": ("report_conversation_event", {"event": "CUSTOMER_REFUSED"}),
    "UNSUPPORTED_LANGUAGE": ("report_conversation_event", {"event": "UNSUPPORTED_LANGUAGE"}),
    "CALLBACK_REQUEST": ("request_callback", {}),
    "OPT_OUT": ("record_opt_out", {}),
    "HUMAN_HANDOFF": ("request_human_handoff", {"reason": "CUSTOMER_REQUEST"}),
}
CHANNEL_REPLIES = ("SILENCE", "TIME_LIMIT", "DISCONNECT")
_YES = {"yes", "y", "yeah", "yep", "yes please", "correct", "that is right", "ok", "okay", "sure"}
_NO = {"no", "n", "nope", "no thanks", "no thank you", "not really"}
_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")


# ----------------------------------------------------------------------------- typed replies


def interpret(expected: dict[str, Any], text: str) -> tuple[bool, Any]:
    """A typed reply as a proposed answer: (understood, value). Deterministic and deliberately
    narrow: yes/no words, an option's value, label or alias, a number. Anything else is unclear.
    No model is involved, and the engine still validates whatever is proposed."""
    said = " ".join(text.strip().lower().split()).rstrip(".!")
    kind = expected.get("type")
    if not said:
        return False, None
    if kind == "FREE_TEXT":
        return True, text.strip()
    if kind == "YES_NO":
        if said in _YES:
            return True, True
        return (True, False) if said in _NO else (False, None)
    if kind == "NUMBER":
        if not _NUMBER.match(said):
            return False, None
        return True, (float(said) if "." in said else int(said))
    options = expected.get("options") or []

    def match(word: str) -> str | None:
        for o in options:
            names = {
                str(o["value"]).lower(),
                *(str(v).lower() for v in (o.get("label") or {}).values()),
                *(str(a).lower() for a in o.get("aliases") or []),
            }
            if word in names:
                return str(o["value"])
        return None

    if kind in ("SINGLE_CHOICE", "CONSENT"):
        found = match(said)
        return (True, found) if found else (False, None)
    if kind == "MULTI_SELECT":
        picked = [match(part.strip()) for part in re.split(r",|;| and ", said) if part.strip()]
        if picked and all(picked):
            return True, picked
    return False, None


def _call_id(token: str, reply: dict[str, Any]) -> str:
    """One call id per (turn, reply): sending the same reply again replays it; a different
    reply to the same turn is a different call and is judged against the current turn."""
    return f"turn-{token}-{hashlib.sha256(canonical(reply)).hexdigest()[:16]}"


def call_id_for(token: str, reply: dict[str, Any]) -> str:
    return _call_id(token, reply)


def action_for(
    engine: engines.Engine, directive: dict[str, Any], reply: dict[str, Any], token: str
) -> tuple[str, dict[str, Any] | None, str | None]:
    """(kind, action, reason): `("TOOL", call, None)`, `("CHANNEL", {"event": ...}, None)`, or
    `("NOT_ACCEPTED", None, reason)` when the reply cannot be an answer to this question (it is
    then not sent to the engine at all, exactly as a careful agent would not send it)."""
    kind = str(reply.get("kind"))
    call_id = _call_id(token, reply)

    def tool(name: str, **args: Any) -> tuple[str, dict[str, Any], None]:
        return "TOOL", {"tool": name, "call_id": call_id, "turn_token": token, "args": args}, None

    if kind == "EVENT":
        event = str(reply.get("event"))
        if event in CHANNEL_REPLIES:
            return "CHANNEL", {"event": event}, None
        name, args = TOOL_EVENTS[event]
        if event == "CALLBACK_REQUEST" and reply.get("preferred_time_text"):
            args = {**args, "preferred_time_text": str(reply["preferred_time_text"])[:200]}
        return tool(name, **args)
    question = directive.get("question")
    if question is None:
        return "NOT_ACCEPTED", None, "There is no question to answer"
    state_id = str(directive["state_id"])
    expected = question["expected_response"]
    if kind == "CORRECTION":
        earlier = engine.states.get(str(engine.by_alias.get(str(reply.get("ref")))))
        if earlier is None or earlier["type"] != "question":
            return "NOT_ACCEPTED", None, "That answer cannot be changed"
        _checked, problem = answers.validate(earlier["expected_response"], reply.get("value"))
        if problem is not None:
            return "NOT_ACCEPTED", None, "That answer does not fit the question"
        return tool(
            "submit_answer",
            state_id=str(reply.get("ref")),
            status="ANSWERED",
            value=reply.get("value"),
            correction=True,
        )
    if kind == "DECLINE":
        if "DECLINED" not in expected.get("statuses", []):
            return "NOT_ACCEPTED", None, "This question cannot be declined"
        return tool("submit_answer", state_id=state_id, status="DECLINED")
    if kind == "UNCLEAR":
        return tool("request_clarification", state_id=state_id, reason="UNCLEAR")
    if kind == "TEXT":
        understood, value = interpret(expected, str(reply.get("text") or ""))
        if not understood:
            return tool("request_clarification", state_id=state_id, reason="UNCLEAR")
        reply = {"kind": "ANSWER", "value": value}
    if kind == "CONFIRM":
        return "NOT_ACCEPTED", None, "Nothing is waiting to be confirmed"
    _value, error = answers.validate(expected, reply.get("value"))
    if error is not None:
        return "NOT_ACCEPTED", None, "That answer does not fit this question"
    return tool("submit_answer", state_id=state_id, status="ANSWERED", value=reply.get("value"))


OUTCOME_LABELS = {
    "ANSWER_RECORDED": "Answer recorded",
    "ANSWER_REVISED": "Answer changed. The conversation continues from what now applies",
    "CLARIFY": "The assistant asks again",
    "CLARIFICATION_LIMIT_REACHED": "Recorded as unclear. The conversation moves on",
    "CONFIRMATION_REQUIRED": "The assistant asks the customer to confirm",
    "VERIFICATION_RETRY": "Did not match. The assistant asks again",
    "ENDED": "The conversation has ended",
}
ERROR_LABELS = {
    "INVALID_ANSWER": "That answer does not fit this question",
    "CORRECTION_NOT_PERMITTED": "That answer cannot be changed",
    "TOOL_NOT_PERMITTED": "That is not possible at this point of the conversation",
    "WRONG_STATE": "The conversation is at a different question",
    "STALE_STATE": "The conversation has moved on",
    "RUN_ENDED": "The conversation has already ended",
}


def happened(result: dict[str, Any]) -> dict[str, Any]:
    """What a reply did, in words."""
    if result["result"] == "REJECTED":
        label = ERROR_LABELS.get(str(result.get("error_code")), "The reply was not accepted")
        return {"accepted": False, "reason": label}
    return {
        "accepted": True,
        "label": OUTCOME_LABELS.get(str(result.get("outcome")), "Received"),
        "repeated": result["result"] == "REPLAYED",
    }


# ----------------------------------------------------------------------------- the conversation


def _label(expected: dict[str, Any], value: Any) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    options = {str(o["value"]): str(o["label"].get("en", "")) for o in expected.get("options", [])}
    if isinstance(value, list):
        return ", ".join(options.get(str(v), str(v)) for v in value)
    return options.get(str(value), str(value))


def _number(value: Any) -> int | float | None:
    try:
        return int(str(value))
    except ValueError:
        try:
            return float(str(value))
        except ValueError:
            return None


def reply_options(directive: dict[str, Any]) -> dict[str, Any] | None:
    question = directive.get("question")
    if question is None or directive.get("ended"):
        return None
    e = question["expected_response"]
    kind = str(e["type"])
    out: dict[str, Any]
    if e.get("options"):
        out = {
            "kind": "MULTI_CHOICE" if kind == "MULTI_SELECT" else "CHOICE",
            "choices": [
                {"value": str(o["value"]), "label": str(o["label"].get("en", ""))}
                for o in e["options"]
            ],
        }
    elif kind == "YES_NO":
        out = {"kind": "YES_NO"}
    elif kind == "NUMBER":
        out = {
            "kind": "NUMBER",
            "minimum": _number(e.get("minimum")),
            "maximum": _number(e.get("maximum")),
            "whole_number": str(e.get("number_kind", "")).upper() == "INTEGER",
        }
    else:
        out = {"kind": "TEXT", "max_length": e.get("max_length")}
    out["can_decline"] = "DECLINED" in e.get("statuses", [])
    out["checked_privately"] = bool(question.get("checked_privately"))
    other = ["UNCLEAR", "WRONG_NUMBER", "CALLBACK_REQUEST", "OPT_OUT", "HUMAN_HANDOFF", "REFUSAL"]
    if directive["phase"] == "OPENING":
        other.insert(1, "NOT_AVAILABLE")
    out["other_replies"] = [*other, "UNSUPPORTED_LANGUAGE", *CHANNEL_REPLIES]
    return out


def _ending(ended: dict[str, Any] | None, declined: int = 0) -> dict[str, Any] | None:
    if ended is None:
        return None
    completed = ended["end_reason"] == "COMPLETED"
    label = END_LABELS.get(str(ended["end_reason"]), "Ended")
    detail = "Test conversation completed" if completed else "This is not a completed survey"
    if completed and declined:
        plural = "question" if declined == 1 else "questions"
        label = f"Completed · {declined} mandatory {plural} declined"
    return {"label": label, "completed": completed, "detail_label": detail}


def _section_titles(engine: engines.Engine) -> dict[str, str]:
    return {s["alias"]: str(s["title"]) for s in engine.snap["source"]["sections"]}


def answered(engine: engines.Engine, state: dict[str, Any], values: dict[str, Any]) -> list[Any]:
    """Earlier answers the tester may correct, named by title. `ref` is opaque to the page."""
    out = []
    for q in engine.questions:
        key = q["id"].removeprefix("step:")
        if state["answer_status"].get(key) != "ANSWERED":
            continue
        private = "comparison" in q.get("validation", {})
        if private or q["stage"] == "IDENTITY":
            continue  # a verification answer is never shown and never corrected
        out.append(
            {
                "ref": q["alias"],
                "question": q["title"],
                "answer_label": _label(q["expected_response"], values["answers"].get(key)),
            }
        )
    return out


def turn(
    run_id: Any,
    engine: engines.Engine,
    state: dict[str, Any],
    values: dict[str, Any],
    directive: dict[str, Any],
    *,
    survey: dict[str, Any],
    happened: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The conversation as it is now, for the person testing it."""
    ended = state["ended"]
    out: dict[str, Any] = {
        "test_id": str(run_id),
        "survey": survey,
        "simulation": {"kind": "TEXT_SIMULATION", "notice": NOTICE},
        "progress": {
            "status": "ENDED" if ended else "IN_PROGRESS",
            "phase": directive["phase"],
            "awaiting": directive["awaiting"],
        },
        "assistant_turns": [
            {"text": s["text"], **({"exact": True} if s["mode"] == "EXACT" else {})}
            for s in directive.get("say", [])
        ],
        "turn_token": engines.turn_token(state),
    }
    question = directive.get("question")
    if question is not None and not ended:
        out["current_question"] = {
            "title": question["title"],
            "mandatory": bool(question["mandatory"]),
            "clarifications_left": int(question["clarifications_left"]),
        }
        if "verification_attempt" in question:
            out["current_question"]["verification_attempt"] = question["verification_attempt"]
    options = reply_options(directive)
    if options is not None:
        out["reply_options"] = options
    out["answered"] = answered(engine, state, values)
    ending = _ending(ended)
    if ending is not None:
        out["how_it_ended"] = ending
    if happened is not None:
        out["last_reply"] = happened
    return out


# ----------------------------------------------------------------------------- summary


def summary(engine: engines.Engine, state: dict[str, Any], values: dict[str, Any]) -> Any:
    """Business-readable summary: titles and labels. No identifier, hash, state id, alias or
    code. A verification answer is only ever "Checked privately" with the safe result."""
    raw = engine.summary(state, values)
    titles = _section_titles(engine)
    by_key = {q["id"].removeprefix("step:"): q for q in engine.questions}
    by_id = {q["id"]: q for q in engine.questions}

    def place(key: str) -> dict[str, Any]:
        q = by_key[key]
        return {
            "section": titles.get(str(q.get("section")), ""),
            "question": q["title"],
            "mandatory": bool(q.get("mandatory")),
        }

    asked = []
    for item in raw["questions_asked"]:
        q = by_key[item["question"]]
        row = place(item["question"])
        status = STATUS_LABELS[item["status"]]
        if item.get("checked_privately"):
            row["answer_label"] = "Checked privately"
            if item["status"] == "ANSWERED":
                status += " · " + MATCH_LABELS.get(str(item.get("result")), "not checked")
        elif item["status"] == "ANSWERED":
            row["answer_label"] = _label(q["expected_response"], item.get("answer"))
        row["status_label"] = status
        if item["revisions"] > 1 and not item.get("checked_privately"):
            row["changed_label"] = "Changed by the customer during the conversation"
        asked.append(row)
    not_needed = [
        {**place(i["question"]), "reason_label": REASON_LABELS.get(i["reason"], "Not needed")}
        for i in raw["not_needed"]
    ]
    undecided = []
    for i in raw["could_not_be_decided"]:
        row = (
            place(i["question"])
            if "question" in i
            else {"section": titles.get(str(i.get("section")), i["title"]), "question": None}
        )
        row["reason_label"] = CAUSE_LABELS.get(str(i.get("cause")), "It could not be decided")
        undecided.append(row)

    def named(ids: list[str]) -> list[dict[str, Any]]:
        return [place(by_id[x]["id"].removeprefix("step:")) for x in ids if x in by_id]

    declined = named(raw["mandatory_declined"])
    verification = raw["verification"]
    evidence_needed = len(state["evidence"])
    return {
        "survey": {
            "title": engine.snap["source"]["survey"]["title"],
            "version_no": engine.snap["source"]["survey"]["version_no"],
        },
        "simulation": True,
        "ended": raw["ended"],
        "how_it_ended": _ending(raw["how_it_ended"], len(declined)),
        "verification": {
            "label": VERIFICATION_LABELS[verification["status"]],
            "attempts_used": verification["attempts_used"],
            "attempts_allowed": verification["attempts_allowed"],
        },
        "questions_asked": asked,
        "not_needed": not_needed,
        "could_not_be_decided": undecided,
        "mandatory_outstanding": named(raw["mandatory_outstanding"]),
        "mandatory_declined": declined,
        "evidence": {
            "label": "Not available in a test conversation"
            if evidence_needed
            else "Not required for the questions asked",
            "questions_requiring_evidence": evidence_needed,
        },
        "requests": [REQUEST_LABELS.get(k, k) for k in raw["requests"]],
    }


def path(engine: engines.Engine, state: dict[str, Any]) -> dict[str, Any]:
    """Which questions this test has passed, by title, so the conversation flow can mark the
    path taken."""
    asked, skipped = [], []
    for q in engine.questions:
        key = q["id"].removeprefix("step:")
        known = state["applicability"].get(q["id"])
        if state["answer_status"].get(key) in engines.ANSWERED_STATUSES:
            asked.append(q["title"])
        elif known and (known["result"] != "APPLIES" or known["reason"] == "ROUTED_PAST"):
            skipped.append(q["title"])
    current = None
    if state["ended"] is None and state["position"] in engine.states:
        current = engine.states[state["position"]]["title"]
    return {"asked": asked, "not_asked": skipped, "current": current}


# ----------------------------------------------------------------------------- advanced views


def trace(engine: engines.Engine, events: list[Any]) -> list[dict[str, Any]]:
    """The ordered events of a run for authorised technical staff: canonical state ids with
    their aliases, transition kinds, tool names, call ids, results and codes, and the hash and
    size of each context delivered. No answer value and no verification detail."""

    def named(state_id: str | None) -> dict[str, Any] | None:
        if not state_id:
            return None
        return {"id": state_id, "alias": engine.alias.get(state_id)}

    out = []
    for e in events:
        details = {
            k: v
            for k, v in (e.details or {}).items()
            if k not in ("service_level",) and not isinstance(v, (dict, list))
        }
        out.append(
            {
                "seq": e.seq,
                "event_type": e.event_type,
                "occurred_at": e.occurred_at,
                "actor_kind": e.actor_kind,
                "state_from": named(e.state_from),
                "state_to": named(e.state_to),
                "state_version_after": e.state_version_after,
                "tool_name": e.tool_name,
                "call_id": e.call_id,
                "result": e.result,
                "result_code": e.result_code,
                "details": details,
            }
        )
    return out


def responses(engine: engines.Engine, revisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every revision of every response (technical view). A verification answer is never
    included: only that one was given."""
    by_key = {q["id"].removeprefix("step:"): q for q in engine.questions}
    out = []
    for r in revisions:
        q = by_key.get(r["question_key"], {})
        private = "comparison" in q.get("validation", {}) or q.get("stage") == "IDENTITY"
        item = {
            "question_key": r["question_key"],
            "state_alias": q.get("alias"),
            "title": q.get("title"),
            "revision_no": r["revision_no"],
            "answer_status": r["answer_status"],
            "applicability": r["applicability"],
            "applicability_cause": r["applicability_cause"],
            "revision_reason": r["revision_reason"],
            "evidence_status": r["evidence_status"],
            "checked_privately": private,
        }
        if not private and r["answer"] is not None:
            item["value"] = r["answer"].get("value")
        out.append(item)
    return out

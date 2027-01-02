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
from callbacksurvey.modules.conditions.engine import ABSENT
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
# Endings that mean the test itself did not run to a conversational ending.
TECHNICAL_ENDINGS = ("TECHNICAL_FAILURE", "INTERRUPTED")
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
    if kind == "ON_FILE":
        # A verification question in a test: the simulated customer gives the answer on file,
        # or a different one. The value is read here, on the server, and is never returned, so
        # a tester can pass or fail verification without knowing or seeing it (Q4-13).
        current = engine.states.get(str(engine.by_alias.get(state_id))) or {}
        comparison = current.get("validation", {}).get("comparison")
        if comparison is None:
            return (
                "NOT_ACCEPTED",
                None,
                "This question is not checked against the customer record",
            )
        on_file = engine.facts.lookup(str(comparison["reference_fact"]))
        if on_file is ABSENT or on_file is None:
            return "NOT_ACCEPTED", None, "Nothing is on file for this customer to check against"
        if reply.get("value") is True:
            given: Any = on_file
        elif isinstance(on_file, bool):
            given = not on_file
        elif expected.get("type") == "FREE_TEXT":
            given = "A different answer (synthetic)"
        else:
            return "NOT_ACCEPTED", None, "Choose a different answer yourself for this question"
        return tool("submit_answer", state_id=state_id, status="ANSWERED", value=given)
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


def answer_control(e: dict[str, Any]) -> dict[str, Any]:
    """The control that fits a question's answer type: what to offer, never what is right."""
    kind = str(e["type"])
    if e.get("options"):
        return {
            "kind": "MULTI_CHOICE" if kind == "MULTI_SELECT" else "CHOICE",
            "choices": [
                {"value": str(o["value"]), "label": str(o["label"].get("en", ""))}
                for o in e["options"]
            ],
        }
    if kind == "YES_NO":
        return {"kind": "YES_NO"}
    if kind == "NUMBER":
        return {
            "kind": "NUMBER",
            "minimum": _number(e.get("minimum")),
            "maximum": _number(e.get("maximum")),
            "whole_number": str(e.get("number_kind", "")).upper() == "INTEGER",
        }
    return {"kind": "TEXT", "max_length": e.get("max_length")}


def reply_options(directive: dict[str, Any]) -> dict[str, Any] | None:
    question = directive.get("question")
    if question is None or directive.get("ended"):
        return None
    e = question["expected_response"]
    out = answer_control(e)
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
                # The control that fits the question, so a changed answer is picked, not typed.
                "control": answer_control(q["expected_response"]),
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
            "steps": progress_steps(engine, state),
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


def summary(
    engine: engines.Engine,
    state: dict[str, Any],
    values: dict[str, Any],
    revisions: list[dict[str, Any]] | None = None,
) -> Any:
    """Business-readable summary: titles and labels. No identifier, hash, state id, alias or
    code for display. A verification answer is only ever "Checked privately" with the safe
    result.

    Every question of the survey is in exactly one of: asked (answered, declined or unclear),
    not applicable, applicability unresolved, or not reached. `counts` states each of them
    once; a section whose applicability is unresolved is counted as a section, and the
    questions inside it are counted apart from questions unresolved on their own, so nothing
    is counted twice. With `revisions`, a changed answer also lists its earlier answers."""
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

    earlier: dict[str, list[Any]] = {}
    corrected: set[str] = set()
    for r in revisions or []:
        if r["answer_status"] == "ANSWERED" and r["answer"] is not None:
            earlier.setdefault(str(r["question_key"]), []).append(r["answer"].get("value"))
        if r["revision_reason"] == "CUSTOMER_CORRECTION":
            corrected.add(str(r["question_key"]))

    asked = []
    placed: set[str] = set()
    for item in raw["questions_asked"]:
        q = by_key[item["question"]]
        placed.add(item["question"])
        row = place(item["question"])
        status = STATUS_LABELS[item["status"]]
        if item.get("checked_privately"):
            row["answer_label"] = "Checked privately"
            if item["status"] == "ANSWERED":
                status += " · " + MATCH_LABELS.get(str(item.get("result")), "not checked")
        elif item["status"] == "ANSWERED":
            row["answer_label"] = _label(q["expected_response"], item.get("answer"))
        row["status"] = item["status"]
        row["status_label"] = status
        # Changed by the customer: a correction, not every new revision. A question that was
        # first recorded as not applicable and was asked after a correction elsewhere has two
        # revisions and was never changed by anyone. Without the revisions, the count is all
        # there is to go by.
        changed = item["question"] in corrected if revisions is not None else item["revisions"] > 1
        if changed and not item.get("checked_privately"):
            row["changed_label"] = "Changed by the customer during the conversation"
            # The answers given before the current one, oldest first. Never for a question
            # that is checked privately.
            before = [
                _label(q["expected_response"], v) for v in earlier.get(item["question"], [])[:-1]
            ]
            if before:
                row["earlier_answer_labels"] = before
        asked.append(row)
    not_needed = []
    for i in raw["not_needed"]:
        placed.add(i["question"])
        not_needed.append(
            {**place(i["question"]), "reason_label": REASON_LABELS.get(i["reason"], "Not needed")}
        )
    unresolved_sections = {
        str(i.get("section"))
        for i in raw["could_not_be_decided"]
        if "question" not in i and i.get("section") is not None
    }
    undecided = []
    inside: dict[str, int] = {}
    for i in raw["could_not_be_decided"]:
        if "question" in i:
            placed.add(i["question"])
            row = place(i["question"])
            section = str(by_key[i["question"]].get("section"))
            # Part of a section that is itself unresolved: listed, never counted again.
            row["within_unresolved_section"] = section in unresolved_sections
            if row["within_unresolved_section"]:
                inside[section] = inside.get(section, 0) + 1
        else:
            row = {"section": titles.get(str(i.get("section")), i["title"]), "question": None}
        row["reason_label"] = CAUSE_LABELS.get(str(i.get("cause")), "It could not be decided")
        undecided.append(row)
    for row, i in zip(undecided, raw["could_not_be_decided"], strict=True):
        if row["question"] is None:
            row["questions_inside"] = inside.get(str(i.get("section")), 0)
    # Never evaluated: the conversation has not reached them (or ended before it did). Nothing
    # is claimed about whether they would have applied.
    not_reached = [
        place(q["id"].removeprefix("step:"))
        for q in engine.questions
        if q["id"].removeprefix("step:") not in placed
    ]

    def named(ids: list[str]) -> list[dict[str, Any]]:
        return [place(by_id[x]["id"].removeprefix("step:")) for x in ids if x in by_id]

    declined = named(raw["mandatory_declined"])
    outstanding = named(raw["mandatory_outstanding"])
    verification = raw["verification"]
    evidence_needed = len(state["evidence"])
    ended = state["ended"]
    statuses = [row["status"] for row in asked]
    return {
        "survey": {
            "title": engine.snap["source"]["survey"]["title"],
            "version_no": engine.snap["source"]["survey"]["version_no"],
        },
        "simulation": True,
        "ended": raw["ended"],
        "how_it_ended": _ending(raw["how_it_ended"], len(declined)),
        # Four different things, never merged: whether the test ran, whether the conversation
        # completed, whether the customer was verified, and (never in a test) evaluation.
        "result": {
            "test_ran": ended is None or ended["end_reason"] not in TECHNICAL_ENDINGS,
            "conversation_completed": ended is not None and ended["end_reason"] == "COMPLETED",
            "verification": verification["status"],
            "evaluation": "NOT_PERFORMED_IN_A_TEST",
        },
        "verification": {
            "status": verification["status"],
            "label": VERIFICATION_LABELS[verification["status"]],
            "attempts_used": verification["attempts_used"],
            "attempts_allowed": verification["attempts_allowed"],
        },
        "counts": {
            "questions_in_survey": len(engine.questions),
            "asked": len(asked),
            "answered": statuses.count("ANSWERED"),
            "declined": statuses.count("DECLINED"),
            "unclear": statuses.count("UNCLEAR"),
            "changed": sum(1 for row in asked if "changed_label" in row),
            "mandatory_outstanding": len(outstanding),
            "mandatory_declined": len(declined),
            "not_applicable": len(not_needed),
            "unresolved_sections": len(unresolved_sections),
            "unresolved_questions_in_those_sections": sum(inside.values()),
            "unresolved_questions": sum(
                1 for row in undecided if row["question"] and not row["within_unresolved_section"]
            ),
            "not_reached": len(not_reached),
        },
        "sections": progress_steps(engine, state),
        "questions_asked": asked,
        "not_needed": not_needed,
        "could_not_be_decided": undecided,
        "not_reached": not_reached,
        "mandatory_outstanding": outstanding,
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
    """Which questions this test has passed, so the conversation flow can mark the path taken.

    The `*_refs` members name each question and section by its opaque, version-scoped alias
    (the same `ref` the flow carries), so two questions with the same title are never confused.
    The title lists are kept for readers of the earlier contract; the page does not use them."""
    asked, skipped, undecided = [], [], []
    asked_refs, skipped_refs, undecided_refs = [], [], []
    for q in engine.questions:
        key = q["id"].removeprefix("step:")
        known = state["applicability"].get(q["id"])
        section = state["applicability"].get(f"section:{q.get('section')}")
        if state["answer_status"].get(key) in engines.ANSWERED_STATUSES:
            asked.append(q["title"])
            asked_refs.append(q["alias"])
        elif "UNRESOLVED" in ((known or {}).get("result"), (section or {}).get("result")):
            undecided.append(q["title"])  # never merged with "not needed" (R4-1)
            undecided_refs.append(q["alias"])
        elif known and (known["result"] != "APPLIES" or known["reason"] == "ROUTED_PAST"):
            skipped.append(q["title"])
            skipped_refs.append(q["alias"])
    current = current_ref = None
    if state["ended"] is None and state["position"] in engine.states:
        at = engine.states[state["position"]]
        current = at["title"]
        if at["type"] == "question":
            current_ref = at["alias"]
    return {
        "asked": asked,
        "not_asked": skipped,
        "could_not_be_decided": undecided,
        "current": current,
        "asked_refs": asked_refs,
        "not_asked_refs": skipped_refs,
        "could_not_be_decided_refs": undecided_refs,
        "current_ref": current_ref,
        "sections": [
            {"ref": s["ref"], "status": s["status"]}
            for s in progress_steps(engine, state)
            if "ref" in s
        ],
    }


# ----------------------------------------------------------------------------- the story so far

OPENING_GROUP, CLOSING_GROUP = "Greeting and introduction", "Closing"
ENDING_GROUP = "How the conversation ended"
CHANNEL_LABELS = {
    "SILENCE": "No response from the customer",
    "TIME_LIMIT": "The time limit was reached",
    "DISCONNECT": "The call was cut off",
    "END_TEST": "The tester ended the test",
    "TECHNICAL_FAILURE": "A technical problem stopped the conversation",
}
SAID_LABELS = {
    "request_callback": "Asks to be called back",
    "record_opt_out": "Asks not to be called again",
    "request_human_handoff": "Asks for a person",
    "WRONG_NUMBER": "Wrong number",
    "NOT_AVAILABLE": "Not a good time",
    "CUSTOMER_REFUSED": "Does not want to continue",
    "UNSUPPORTED_LANGUAGE": "Speaks a language that is not supported",
}


def groups(engine: engines.Engine) -> list[dict[str, Any]]:
    """The parts of the conversation in order, in the survey's own words: the greeting, each
    section by its title (the verification check belongs to the verification section) and the
    closing. Structure only; the same for every customer."""
    titles = _section_titles(engine)
    out: list[dict[str, Any]] = []
    for s in engine.snap["states"]:
        if s["stage"] == "GLOBAL":
            continue
        if s.get("section"):
            key, title = f"section:{s['section']}", titles.get(str(s["section"]), str(s["title"]))
        elif s["stage"] == "IDENTITY" and out:
            key, title = out[-1]["key"], out[-1]["title"]
        else:
            title = CLOSING_GROUP if s["stage"] == "CONCLUSION" else OPENING_GROUP
            key = title
        if not out or out[-1]["key"] != key:
            out.append({"key": key, "title": title, "members": []})
        out[-1]["members"].append(s["id"])
    return out


def _group_titles(engine: engines.Engine) -> dict[str, str]:
    return {m: str(g["title"]) for g in groups(engine) for m in g["members"]}


def progress_steps(engine: engines.Engine, state: dict[str, Any]) -> list[dict[str, Any]]:
    """Where the conversation is, part by part, for the person testing it. Statuses: DONE,
    CURRENT, UPCOMING, NOT_NEEDED, COULD_NOT_BE_DECIDED, NOT_REACHED (the conversation ended
    before this part) and ENDED_HERE (the conversation ended inside this part, with questions
    of it never reached).

    A part that is a section of the survey carries its opaque `ref` and says, in counts, what
    happened to its questions: answered, declined, unclear, not applicable, unresolved, still
    to ask. The counts are of this part's own questions as the conversation stands; there is
    no total across the survey and no percentage, because what applies can still change."""
    ended = state["ended"] is not None
    position = None if ended else state["position"]
    at = engine.order.get(str(position), -1)
    identity = state["gates"]["identity"]
    mandatory_open = set(engine.outstanding(state)["not_answered"])
    out = []
    for g in groups(engine):
        members = g["members"]
        known = state["applicability"].get(g["key"]) or {}
        questions = [m for m in members if engine.states[m]["type"] == "question"]
        tally = {"answered": 0, "declined": 0, "unclear": 0, "not_applicable": 0, "unresolved": 0}
        for m in questions:
            status = state["answer_status"].get(m.removeprefix("step:"))
            applies = state["applicability"].get(m) or {}
            if status in engines.ANSWERED_STATUSES:
                tally[str(status).lower()] += 1
            elif "UNRESOLVED" in (applies.get("result"), known.get("result")):
                tally["unresolved"] += 1
            elif applies and (
                applies["result"] != "APPLIES" or applies.get("reason") == "ROUTED_PAST"
            ):
                tally["not_applicable"] += 1
        responded = tally["answered"] + tally["declined"] + tally["unclear"]
        to_ask = len(questions) - sum(tally.values())
        touched = responded > 0 or any(m in state["delivered"] for m in members)
        if known.get("result") == "UNRESOLVED":
            status = "COULD_NOT_BE_DECIDED"
        elif known.get("result") == "DOES_NOT_APPLY":
            status = "NOT_NEEDED"
        elif position in members:
            status = "CURRENT"
        elif ended and touched and to_ask > 0:
            status = "ENDED_HERE"
        elif touched or (not ended and engine.order[members[-1]] < at):
            status = "DONE"
        else:
            status = "NOT_REACHED" if ended else "UPCOMING"
        item: dict[str, Any] = {"title": g["title"], "status": status}
        if str(g["key"]).startswith("section:"):
            item["ref"] = str(g["key"]).removeprefix("section:")
        if engine.gate is not None and engine.gate["id"] in members and status != "UPCOMING":
            if identity in ("PASSED", "FAILED"):
                item["detail"] = VERIFICATION_LABELS[identity]
                # Said apart from the part being finished: a finished verification part is
                # not a verified customer.
                item["verification"] = identity
        elif questions and status in ("DONE", "CURRENT", "ENDED_HERE"):
            words = [f"{tally['answered']} answered"]
            words += [f"{tally[k]} {k}" for k in ("declined", "unclear") if tally[k]]
            if tally["not_applicable"]:
                words.append(f"{tally['not_applicable']} not applicable")
            if tally["unresolved"]:
                words.append(f"{tally['unresolved']} could not be determined")
            if to_ask and status != "DONE":
                words.append(f"{to_ask} {'not reached' if ended else 'still to ask'}")
            item["detail"] = " · ".join(words)
        if questions:
            item["questions"] = {
                "total": len(questions),
                **tally,
                "to_ask": to_ask,
                "mandatory_to_answer": sum(1 for m in questions if m in mandatory_open),
            }
        out.append(item)
    return out


def _customer_said(engine: engines.Engine, action: dict[str, Any]) -> dict[str, Any]:
    """What the simulated customer did, in words. A verification answer is never repeated."""
    if "channel_event" in action:
        label = CHANNEL_LABELS.get(str(action["channel_event"]), "The conversation stopped")
        return {"who": "EVENT", "text": label}
    tool, args = str(action.get("tool")), action.get("args") or {}
    if tool == "request_clarification":
        return {"who": "CUSTOMER", "text": "Answer is unclear", "kind": "UNCLEAR"}
    if tool != "submit_answer":
        key = str(args.get("event")) if tool == "report_conversation_event" else tool
        return {"who": "CUSTOMER", "text": SAID_LABELS.get(key, "Something else"), "kind": "EVENT"}
    target = engine.states.get(str(engine.by_alias.get(str(args.get("state_id"))))) or {}
    private = "comparison" in target.get("validation", {}) or target.get("stage") == "IDENTITY"
    if args.get("status") == "DECLINED":
        return {"who": "CUSTOMER", "text": "Declines to answer", "kind": "DECLINE"}
    if private:
        return {"who": "CUSTOMER", "text": "Checked privately", "checked_privately": True}
    said = _label(target.get("expected_response", {}), args.get("value"))
    if args.get("correction"):
        return {
            "who": "CUSTOMER",
            "text": said,
            "kind": "CORRECTION",
            "question": target.get("title"),
        }
    return {"who": "CUSTOMER", "text": said, "kind": "ANSWER"}


def transcript(engine: engines.Engine, actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The conversation so far, rebuilt by the engine from the recorded actions of the run (the
    same replay that proves a run can be recovered). Nothing is remembered by the page: after a
    reload this is what it shows. Each entry names the part of the conversation it belongs to."""
    titles = _group_titles(engine)
    out: list[dict[str, Any]] = []

    def assistant(directive: dict[str, Any], fallback: str) -> str:
        group = fallback
        for s in directive.get("say", []):
            state = engine.states[engine.by_alias[s["state_id"]]]
            group = titles.get(state["id"], ENDING_GROUP)
            entry = {"who": "ASSISTANT", "text": s["text"], "group": group}
            if s["mode"] == "EXACT":
                entry["exact"] = True
            if state["type"] == "question":
                entry["question"] = state["title"]
            out.append(entry)
        return group

    begun = engine.start()
    state, values = begun.state, begun.values
    group = assistant(begun.directive, OPENING_GROUP)
    for action in actions:
        result = engine.apply(state, values, action)
        state, values = result.state, result.values
        if result.result != "ACCEPTED" or result.outcome == "STATE":
            continue
        entry = _customer_said(engine, action)
        entry["group"] = group
        note = OUTCOME_LABELS.get(str(result.outcome))
        if result.outcome in (
            "CLARIFICATION_LIMIT_REACHED",
            "VERIFICATION_RETRY",
            "ANSWER_REVISED",
        ):
            entry["note"] = note
        out.append(entry)
        group = assistant(result.directive, group)
    return out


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

"""Survey preview (configuration-authoring.md §5.6): a static walk of the conversation for a
synthetic sample customer and sample answers.

It shows what would be said and asked, in order, with customer fields filled in, and lists what
is skipped and why. It is computed on request, stored nowhere and calls no model. Fields that are
never shared with the assistant are shown as a marker, never as their value.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from callbacksurvey.modules.conditions import engine
from callbacksurvey.modules.conditions.engine import ABSENT, FactType
from callbacksurvey.modules.configuration import facts as program_facts
from callbacksurvey.modules.surveys import linter
from callbacksurvey.modules.surveys.graph import step_id
from callbacksurvey.modules.surveys.model import (
    TERMINALS,
    TOKEN,
    TOKEN_BODY,
    Section,
    answer_type,
    as_dict,
)

PRIVATE_MARKER = "[checked privately]"
STATUS_KEYS = ("DECLINED", "UNCLEAR")


@dataclass
class Walk:
    turns: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    ended_at: str = "CONCLUSION"
    awaiting: str | None = None
    mandatory_not_asked: list[str] = field(default_factory=list)


# What the customer may do at any point, the standard handler that answers it, and where the
# conversation then ends (state-machines.md §2). None of these completes the survey.
CUSTOMER_EVENTS: dict[str, tuple[str | None, str]] = {
    "NOT_AVAILABLE": (None, "NOT_AVAILABLE"),
    "CONSENT_REFUSED": ("refusal", "END_REFUSED"),
    "WRONG_NUMBER": ("wrong_number", "WRONG_PERSON"),
    "CALLBACK_REQUEST": ("callback_request", "CALLBACK_REQUESTED"),
    "REFUSAL": ("refusal", "END_REFUSED"),
    "OPT_OUT": ("opt_out", "OPTED_OUT"),
    "HUMAN_HANDOFF": ("human_handoff", "HANDOFF"),
}
OPENING_EVENTS = ("NOT_AVAILABLE", "CONSENT_REFUSED")
DISPOSITIONS = {
    "CONCLUSION": "COMPLETED",
    "END_UNVERIFIABLE": "IDENTITY_UNVERIFIED",
    "END_REFUSED": "REFUSED",
    "OPTED_OUT": "REFUSED",
    "HANDOFF": "INCOMPLETE",
    "WRONG_PERSON": "WRONG_PERSON",
    "CALLBACK_REQUESTED": "CALLBACK_REQUESTED",
    "NOT_AVAILABLE": "INCOMPLETE",
}


def completion(ended_at: str) -> tuple[str, str | None]:
    """(COMPLETED | ENDED_EARLY | IN_PROGRESS, conversation disposition). Only a walk that
    reaches the closing is a completed survey; every other ending is an incomplete one."""
    if ended_at == "AWAITING_ANSWER":
        return "IN_PROGRESS", None
    return ("COMPLETED" if ended_at == "CONCLUSION" else "ENDED_EARLY"), DISPOSITIONS.get(ended_at)


def answer_errors(sections: list[Section], sample_answers: dict[str, Any]) -> list[dict[str, str]]:
    """422 details for sample answers that name no question or have the wrong type (no values)."""
    known: dict[str, dict[str, Any]] = {}
    for sec in sections:
        for step in sec.steps:
            if step.get("type") != "STATEMENT":
                known[sec.qualified(str(step.get("key")))] = step
    out = []
    for key, value in sample_answers.items():
        pointer = "/sample_answers/" + str(key).replace("~", "~0").replace("/", "~1")
        found = known.get(str(key))
        if found is None:
            out.append({"pointer": pointer, "code": "unknown_question"})
        elif not _answer_ok(found, value):
            out.append({"pointer": pointer, "code": "type"})
    return out


def _answer_ok(step: dict[str, Any], value: Any) -> bool:
    if isinstance(value, dict):
        return set(value) == {"status"} and value["status"] in STATUS_KEYS
    t = step.get("type")
    options = {o.get("value") for o in step.get("options", []) or [] if isinstance(o, dict)}
    if t == "YES_NO":
        return isinstance(value, bool)
    if t == "SINGLE_CHOICE":
        return isinstance(value, str) and value in options
    if t == "MULTI_SELECT":
        return isinstance(value, list) and all(isinstance(v, str) and v in options for v in value)
    if t == "NUMBER":
        if isinstance(value, bool):
            return False
        if step.get("number_kind") == "INTEGER":
            return isinstance(value, int)
        return _number(value) is not None
    return isinstance(value, str) and len(value) <= int(step.get("max_length") or 2000)


def _number(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | str):
        return None
    try:
        return Decimal(value)
    except (InvalidOperation, ValueError):
        return None


def _format(value: Any, t: FactType, formatter: str | None) -> str:
    if formatter in ("date_long", "date_short") and isinstance(value, str):
        try:
            d = (
                date.fromisoformat(value)
                if t.kind == "date"
                else datetime.fromisoformat(value.replace("Z", "+00:00")).date()
            )
        except ValueError:
            return value
        return (
            f"{d.day} {d:%B} {d.year}"
            if formatter == "date_long"
            else f"{d.day:02d}/{d.month:02d}/{d.year}"
        )
    if formatter == "amount":
        number = _number(value)
        return f"{number:,.2f}" if number is not None else str(value)
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _matches(expected: dict[str, Any], answer: Any, on_file: Any) -> str:
    """Server-side comparison of a sample answer with the value on file (never revealed)."""
    if on_file is ABSENT or on_file is None or isinstance(answer, dict) or answer is None:
        return "NOT_COMPARED"
    match = expected.get("match")
    if match == "CASE_INSENSITIVE":
        return (
            "MATCHED"
            if str(answer).strip().casefold() == str(on_file).strip().casefold()
            else "MISMATCHED"
        )
    if match == "NUMERIC_TOLERANCE":
        a, b, tol = _number(answer), _number(on_file), _number(expected.get("tolerance") or "0")
        if a is None or b is None or tol is None:
            return "NOT_COMPARED"
        return "MATCHED" if abs(a - b) <= tol else "MISMATCHED"
    return "MATCHED" if str(answer).strip() == str(on_file).strip() else "MISMATCHED"


def walk(
    *,
    sections: list[Section],
    profile: dict[str, Any],
    overrides: dict[str, Any],
    program: linter.Program,
    exposure: dict[str, str],
    fallbacks: dict[str, Any],
    variables: dict[str, Any],
    sample_answers: dict[str, Any],
    identity_gate: str | None,
    language: str,
    customer_event: str | None = None,
    customer_event_at: str | None = None,
    identity_failed_attempts: int = 0,
) -> Walk:
    out = Walk()
    registry: dict[str, FactType] = dict(program.registry)
    inputs = program_facts.lookup_in(variables)
    derived = program_facts.evaluate_derived(program.program_document, registry, inputs)
    ctx = linter.Context(program=program, exposure=exposure, fallbacks=fallbacks)
    expected_facts = linter._expected_facts(sections)
    state: dict[str, Any] = {"gate:disclosure": "PASSED"}
    answers_table = linter.Answers.of(sections)
    for name, (_s, _i, t, has_expected) in answers_table.table.items():
        registry[f"answer:{name}"] = t
        registry[f"answer_status:{name}"] = FactType("enum", optional=False)
        state[f"answer_status:{name}"] = "NOT_ASKED"
        if has_expected:
            registry[f"answer_match:{name}"] = FactType("enum", optional=False)
            state[f"answer_match:{name}"] = "NOT_COMPARED"
    for gate_name in ("gate:disclosure", "gate:identity", "gate:completion"):
        registry[gate_name] = FactType("enum", optional=False)
    state.setdefault("gate:identity", "NOT_EVALUATED")
    state["gate:completion"] = "NOT_EVALUATED"
    concerns = False

    def lookup(fact: str) -> Any:
        if fact.startswith("input:"):
            return inputs(fact)
        if fact.startswith("derived:"):
            return derived.get(fact[len("derived:") :], ABSENT)
        return state.get(fact, ABSENT)

    def holds(condition: Any, sec: Section) -> str:
        if not condition:
            return engine.TRUE
        return engine.evaluate(linter.qualified_condition(condition, sec), registry, lookup)

    def render(text: Any) -> str | None:
        """Wording with customer fields filled in; None when a needed value is missing."""
        if not isinstance(text, dict):
            return ""
        raw = text.get(language) or next(iter(text.values()), "")
        missing = False

        def fill(match: Any) -> str:
            nonlocal missing
            parsed = TOKEN_BODY.match(match.group(1))
            if not parsed:
                return ""
            fact, formatter = parsed.group(1), parsed.group(2)
            if linter.exposure_of(fact, ctx, expected_facts) == "BACKEND_ONLY":
                return PRIVATE_MARKER
            value = inputs(fact)
            t = registry.get(fact)
            if value is ABSENT or value is None or t is None:
                fallback = fallbacks.get(fact)
                if isinstance(fallback, dict) and fallback:
                    return str(fallback.get(language) or next(iter(fallback.values())))
                missing = True
                return ""
            return _format(value, t, formatter)

        rendered = TOKEN.sub(fill, str(raw))
        return None if missing else rendered

    def say(node: str, stage: str, text: Any, **extra: Any) -> bool:
        rendered = render(text)
        if rendered is None:
            return False
        out.turns.append(
            {
                "node_id": node,
                "frame_stage": stage,
                "section_alias": extra.get("section_alias"),
                "step_key": extra.get("step_key"),
                "step_type": extra.get("step_type"),
                "wording_mode": extra.get("wording_mode"),
                "text": rendered[:4000],
                "route_taken": extra.get("route_taken"),
                **({"sample_answer_used": extra["answer"]} if "answer" in extra else {}),
            }
        )
        return True

    opening = as_dict(profile.get("opening"))
    disclosures = as_dict(profile.get("disclosures"))
    say("frame:opening", "OPENING", overrides.get("greeting") or opening.get("greeting"))
    say("frame:opening", "OPENING", overrides.get("purpose") or opening.get("purpose"))
    say("frame:disclosure", "OPENING", disclosures.get("ai_disclosure"))
    say("frame:disclosure", "OPENING", disclosures.get("recording_disclosure"))
    say("gate:disclosure", "OPENING", disclosures.get("consent_check"))
    ended: str | None = None

    def handle(event: str) -> str:
        """The customer does something other than answer: the standard handler replies and the
        conversation ends there. Nothing further is asked of them."""
        handler, ending = CUSTOMER_EVENTS[event]
        config = as_dict(as_dict(profile.get("handlers")).get(handler)) if handler else {}
        message = opening.get("not_available") if handler is None else config.get("message")
        say(f"handler:{handler or 'not_available'}", "HANDLER", message)
        if config.get("capture_preferred_time"):
            say(f"handler:{handler}", "HANDLER", config.get("capture_prompt"))
        return ending

    if customer_event == "CONSENT_REFUSED":
        state["gate:disclosure"] = "FAILED"
        ended = handle(customer_event)
    else:
        say("gate:disclosure", "OPENING", opening.get("availability_check"))
        if customer_event is not None and (
            customer_event in OPENING_EVENTS or customer_event_at is None
        ):
            ended = handle(customer_event)

    jump_section: int | None = None  # a route sent the conversation to this section
    for sec in sections:
        stage = {"OPENING": "OPENING", "IDENTITY": "IDENTITY", "CONCLUSION": "CONCLUSION"}.get(
            sec.kind, "BODY"
        )
        if ended is not None:
            out.skipped.append(
                {"section_alias": sec.alias or None, "step_key": None, "reason": "AFTER_END"}
            )
            continue
        if jump_section is not None and sec.index < jump_section:
            out.skipped.append(
                {"section_alias": sec.alias or None, "step_key": None, "reason": "ROUTED_PAST"}
            )
            _not_asked(sec, state, "NOT_ASKED")
            continue
        jump_section = None
        applies = [holds(sec.definition.get("applicable_if"), sec), holds(sec.extra_condition, sec)]
        if engine.FALSE in applies or engine.UNKNOWN in applies:
            reason = "MODULE_NOT_APPLICABLE" if engine.FALSE in applies else "CONDITION_UNKNOWN"
            out.skipped.append(
                {"section_alias": sec.alias or None, "step_key": None, "reason": reason}
            )
            _not_asked(sec, state, "NOT_APPLICABLE")
            continue
        steps = sec.steps
        keys = [str(s.get("key")) for s in steps]
        if sec.kind == "IDENTITY" and identity_failed_attempts > 0:
            # Verification attempts that do not succeed stay inside this one stage: the same
            # questions are asked again, up to the limit the verification rule sets. Nothing
            # else is repeated, and reaching the limit ends the conversation as the rule says.
            gate = as_dict(sec.definition.get("gate"))
            configured = gate.get("max_attempts")
            limit = configured if isinstance(configured, int) else 1
            for attempt in range(1, identity_failed_attempts + 1):
                for step in steps:
                    if step.get("type") == "STATEMENT":
                        continue
                    if holds(step.get("applicable_if"), sec) != engine.TRUE:
                        continue
                    node = step_id(sec, str(step.get("key")))
                    say(
                        node,
                        stage,
                        step.get("prompt"),
                        section_alias=sec.alias or None,
                        step_key=str(step.get("key")),
                        step_type=step.get("type"),
                        wording_mode=step.get("wording_mode"),
                        route_taken=f"{node}>{node}:RETRY#{attempt}"[:200],
                    )
                if attempt >= limit:
                    state["gate:identity"] = "FAILED"
                    ended = str(gate.get("on_fail") or "END_UNVERIFIABLE")
                    break
            if ended is not None:
                continue
        i = 0
        leave = False
        while i < len(steps) and ended is None and not leave:
            step = steps[i]
            key = keys[i]
            name = sec.qualified(key)
            node = step_id(sec, key)
            skip = {"section_alias": sec.alias or None, "step_key": key}
            applies_here = holds(step.get("applicable_if"), sec)
            if applies_here != engine.TRUE:
                reason = (
                    "STEP_NOT_APPLICABLE" if applies_here == engine.FALSE else "CONDITION_UNKNOWN"
                )
                out.skipped.append({**skip, "reason": reason})
                state[f"answer_status:{name}"] = "NOT_APPLICABLE"
                i += 1
                continue
            common = {
                "section_alias": sec.alias or None,
                "step_key": key,
                "step_type": step.get("type"),
                "wording_mode": step.get("wording_mode"),
            }
            if step.get("type") == "STATEMENT":
                if not say(node, stage, step.get("prompt"), **common):
                    out.skipped.append({**skip, "reason": "MISSING_VALUE_NO_FALLBACK"})
                i += 1
                continue
            if render(step.get("prompt")) is None:
                out.skipped.append({**skip, "reason": "MISSING_VALUE_NO_FALLBACK"})
                state[f"answer_status:{name}"] = "NOT_APPLICABLE"
                i += 1
                continue
            if customer_event is not None and customer_event_at == name:
                say(node, stage, step.get("prompt"), **common)
                ended = handle(customer_event)
                break
            if name not in sample_answers:
                say(node, stage, step.get("prompt"), **common)
                out.ended_at, out.awaiting = "AWAITING_ANSWER", name
                ended = "AWAITING_ANSWER"
                break
            answer = sample_answers[name]
            status = answer.get("status") if isinstance(answer, dict) else "ANSWERED"
            state[f"answer_status:{name}"] = status
            if status == "ANSWERED":
                state[f"answer:{name}"] = answer
                concerns = concerns or _flagged(step, answer)
            expected = step.get("expected")
            if isinstance(expected, dict):
                state[f"answer_match:{name}"] = _matches(
                    expected,
                    answer if status == "ANSWERED" else None,
                    inputs(str(expected.get("fact"))),
                )
            taken: str | None = None
            target: Any = None
            if status == "DECLINED" and step.get("on_decline") in TERMINALS:
                ended = str(step["on_decline"])
                taken = f"{node}>end:{ended}:DECLINE"
            else:
                routes, _base = sec.routes(i)
                for order, route in enumerate(routes):
                    if holds(route.get("when"), sec) == engine.TRUE:
                        target, taken = route.get("go_to"), f"#{order}"
                        break
            say(node, stage, step.get("prompt"), **common, answer=answer, route_taken=None)
            turn = out.turns[-1]
            if ended is not None:
                turn["route_taken"] = taken
                break
            if isinstance(target, dict):
                nxt, end, jump = _follow(target, sections, sec, keys)
                edge_to = f"end:{end}" if end else (nxt or "")
                turn["route_taken"] = f"{node}>{edge_to}:ROUTE{taken}"[:200]
                if end is not None:
                    ended = end
                    break
                if jump is not None:
                    for later in range(i + 1, len(steps)):
                        out.skipped.append(
                            {
                                "section_alias": sec.alias or None,
                                "step_key": keys[later],
                                "reason": "ROUTED_PAST",
                            }
                        )
                    jump_section = jump
                    leave = True
                    continue
                if nxt is not None and nxt.startswith("step:"):
                    dest = keys.index(nxt.split(".")[-1] if sec.alias else nxt[5:])
                    for later in range(i + 1, dest):
                        out.skipped.append(
                            {
                                "section_alias": sec.alias or None,
                                "step_key": keys[later],
                                "reason": "ROUTED_PAST",
                            }
                        )
                    i = dest
                    continue
            i += 1
        if ended is None and sec.kind == "IDENTITY":
            gate = as_dict(sec.definition.get("gate"))
            result = identity_gate or (
                "PASSED" if holds(gate.get("pass_when"), sec) == engine.TRUE else "FAILED"
            )
            state["gate:identity"] = result
            if result != "PASSED":
                ended = str(gate.get("on_fail") or "END_UNVERIFIABLE")
    if ended is None:
        state["gate:completion"] = "PASSED"
        conclusion = as_dict(profile.get("conclusion"))
        closing = overrides.get("closing") or (
            conclusion.get("closing_with_concerns") if concerns else conclusion.get("closing")
        )
        say("frame:closing", "CONCLUSION", closing)
        out.ended_at = "CONCLUSION"
    elif ended != "AWAITING_ANSWER":
        out.ended_at = ended
        # What the early ending left unasked. The survey is not complete, and is never shown
        # as if it were.
        for sec in sections:
            section_applies = (
                holds(sec.definition.get("applicable_if"), sec),
                holds(sec.extra_condition, sec),
            )
            if engine.FALSE in section_applies:
                continue  # the section would not have applied to this customer anyway
            for step in sec.steps:
                name = sec.qualified(str(step.get("key")))
                if (
                    step.get("required") is True
                    and answer_type(step) is not None
                    and state.get(f"answer_status:{name}") == "NOT_ASKED"
                    and holds(step.get("applicable_if"), sec) != engine.FALSE
                ):
                    out.mandatory_not_asked.append(name)
    return out


def _not_asked(sec: Section, state: dict[str, Any], status: str) -> None:
    for step in sec.steps:
        if answer_type(step) is not None:
            state[f"answer_status:{sec.qualified(str(step.get('key')))}"] = status


def _flagged(step: dict[str, Any], answer: Any) -> bool:
    """True when the sample answer is one the author marked as a concern or red flag."""
    bad = ("CONCERN", "RED_FLAG")
    if step.get("type") == "YES_NO":
        return step.get("yes_candidate_flag" if answer is True else "no_candidate_flag") in bad
    chosen = answer if isinstance(answer, list) else [answer]
    return any(
        isinstance(o, dict) and o.get("value") in chosen and o.get("candidate_flag") in bad
        for o in step.get("options", []) or []
    )


def _follow(
    go_to: dict[str, Any], sections: list[Section], sec: Section, keys: list[str]
) -> tuple[str | None, str | None, int | None]:
    """(next step node in this section, ending, section index to continue at)."""
    if "step" in go_to and str(go_to["step"]) in keys:
        return step_id(sec, str(go_to["step"])), None, None
    if "section" in go_to:
        found = next((s for s in sections if s.alias == go_to["section"]), None)
        return None, None, found.index if found and found.index > sec.index else sec.index + 1
    special = go_to.get("special")
    if special in TERMINALS:
        return None, str(special), None
    if special == "CONCLUSION":
        found = next((s for s in sections if s.kind == "CONCLUSION" and s.index > sec.index), None)
        return None, None, found.index if found else len(sections)
    return None, None, sec.index + 1


INTAKE_FACTS = ("input:", "derived:", "case:")


def expected_sections(
    sections: list[Section], program: linter.Program, lookup: engine.Lookup
) -> list[dict[str, Any]]:
    """Which sections of a survey are expected to apply to a customer, judged only from what is
    known when the case arrives. A section whose condition also needs an answer given during
    the conversation is reported as such, never guessed. Codes and titles only; no value."""
    registry = program.registry
    out: list[dict[str, Any]] = []
    for sec in sections:
        conditions = [
            linter.qualified_condition(c, sec)
            for c in (sec.definition.get("applicable_if"), sec.extra_condition)
            if c
        ]
        if not conditions:
            applicability = "ALWAYS"
        else:
            results = [engine.evaluate(c, registry, lookup) for c in conditions]
            needs_answers = any(
                not fact.startswith(INTAKE_FACTS) for c in conditions for fact in engine.facts(c)
            )
            if engine.FALSE in results:
                applicability = "DOES_NOT_APPLY"
            elif engine.UNKNOWN not in results:
                applicability = "APPLIES"
            else:
                applicability = "DEPENDS_ON_ANSWERS" if needs_answers else "INFORMATION_MISSING"
        out.append(
            {
                "alias": sec.alias,
                "title": sec.title[:120],
                "kind": sec.kind,
                "module_code": sec.module_code,
                "applicability": applicability,
            }
        )
    return out[:100]

"""Deterministic Conversation Execution Engine (conversation-execution.md §4-§7).

The backend owns the conversation. Given the compiled workflow snapshot, the customer's facts
and what has been accepted so far, this module decides the current question, whether a proposed
answer is accepted, which questions apply, what comes next, verification, completion and the
ending. Pure functions over plain data: no database, clock, model or network. Conditions are
evaluated only by the existing three-valued engine; unknown is never treated as false.

Two plain dictionaries describe a run:
- `state`: codes and identifiers only (statuses, gates, counters, applicability, the ending);
- `values`: customer content (accepted answers, candidate flags, text the customer gave).
The service stores the first in clear and the second encrypted.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from callbacksurvey.modules.conditions import engine as conditions
from callbacksurvey.modules.conditions.engine import ABSENT, FactType
from callbacksurvey.modules.configuration import facts as program_facts
from callbacksurvey.modules.conversation import answers, tools
from callbacksurvey.modules.surveys.model import TOKEN, TOKEN_BODY
from callbacksurvey.modules.surveys.shared import format_value, matches

TRUE, FALSE, UNKNOWN = conditions.TRUE, conditions.FALSE, conditions.UNKNOWN
MAX_REJECTED = 5
ANSWERED_STATUSES = ("ANSWERED", "DECLINED", "UNCLEAR")
PHASES = {"OPENING": "OPENING", "IDENTITY": "VERIFICATION", "BODY": "BODY", "CONCLUSION": "CLOSING"}
# end reason -> (run status, conversation disposition). cp04-data-model.md §5, as decided by the
# owner on 2 Jan 2027. None: depends on how the ending was reached (see `_finish`).
REASONS: dict[str, tuple[str | None, str | None]] = {
    "COMPLETED": ("COMPLETE", "COMPLETED"),
    "CONSENT_REFUSED": ("UNVERIFIABLE", "REFUSED"),
    "NOT_AVAILABLE": ("INCOMPLETE", "INCOMPLETE"),
    "WRONG_NUMBER": ("INCOMPLETE", "WRONG_PERSON"),
    "CALLBACK_REQUESTED": ("INCOMPLETE", "CALLBACK_REQUESTED"),
    "CUSTOMER_REFUSED": ("INCOMPLETE", "REFUSED"),
    "OPT_OUT": ("INCOMPLETE", "REFUSED"),
    "HUMAN_HANDOFF": ("INCOMPLETE", "INCOMPLETE"),
    "IDENTITY_FAILED": ("UNVERIFIABLE", "IDENTITY_UNVERIFIED"),
    "ESSENTIAL_QUESTION_DECLINED": ("UNVERIFIABLE", None),
    "QUESTION_DECLINED_HANDOFF": ("INCOMPLETE", "INCOMPLETE"),
    "ROUTED_TO_ENDING": (None, None),
    "MANDATORY_OUTSTANDING": ("INCOMPLETE", "INCOMPLETE"),
    "MANDATORY_UNRESOLVED": ("INCOMPLETE", "INCOMPLETE"),
    "UNSUPPORTED_LANGUAGE": ("INCOMPLETE", "UNSUPPORTED_LANGUAGE"),
    "INACTIVITY": ("INCOMPLETE", "UNRESPONSIVE"),
    "MAX_DURATION": ("INCOMPLETE", "INCOMPLETE"),
    "INTERRUPTED": ("INCOMPLETE", "INCOMPLETE"),
    "TECHNICAL_FAILURE": ("INCOMPLETE", "INCOMPLETE"),
    "TEST_ENDED": ("INCOMPLETE", "INCOMPLETE"),
}
# what the customer or the channel can do at any point -> (handler, end reason, follow-up)
EVENTS: dict[str, tuple[str | None, str, str | None]] = {
    "WRONG_NUMBER": ("wrong_number", "WRONG_NUMBER", None),
    "NOT_AVAILABLE": ("not_available", "NOT_AVAILABLE", None),
    "CUSTOMER_REFUSED": ("refusal", "CUSTOMER_REFUSED", None),
    "UNSUPPORTED_LANGUAGE": ("unsupported_language", "UNSUPPORTED_LANGUAGE", "handoff"),
    "CALLBACK_REQUESTED": ("callback_request", "CALLBACK_REQUESTED", "callback"),
    "OPT_OUT": ("opt_out", "OPT_OUT", "opt_out"),
    "HUMAN_HANDOFF": ("human_handoff", "HUMAN_HANDOFF", "handoff"),
    "SILENCE": ("inactivity", "INACTIVITY", None),
    "TIME_LIMIT": ("max_duration", "MAX_DURATION", None),
    "DISCONNECT": (None, "INTERRUPTED", None),
    "END_TEST": (None, "TEST_ENDED", None),
    "TECHNICAL_FAILURE": (None, "TECHNICAL_FAILURE", None),
}
CHANNEL_EVENTS = ("SILENCE", "TIME_LIMIT", "DISCONNECT", "END_TEST", "TECHNICAL_FAILURE")


class EngineError(RuntimeError):
    """The snapshot or the run state is not what the engine can safely continue on."""


@dataclass
class Facts:
    """What is known about the customer: the pinned program version's fields and calculated
    fields. `lookup` returns ABSENT for a field that has no value."""

    registry: dict[str, FactType]
    lookup: conditions.Lookup


def facts_for(input_schema: Any, program_document: Any, variables: Any) -> Facts:
    """The customer's fields and calculated fields under the pinned program version. A
    calculated field left unresolved has no value, so a condition on it is unknown."""
    registry = program_facts.program_registry(input_schema, program_document)
    inputs = program_facts.lookup_in(variables)
    derived = program_facts.evaluate_derived_detail(program_document, registry, inputs)
    return Facts(registry=registry, lookup=program_facts.with_derived(inputs, derived))


@dataclass
class Outcome:
    result: str  # ACCEPTED | REJECTED
    state: dict[str, Any]
    values: dict[str, Any]
    directive: dict[str, Any]
    outcome: str | None = None
    error_code: str | None = None
    errors: list[dict[str, str]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    revisions: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Work:
    state: dict[str, Any]
    values: dict[str, Any]
    events: list[dict[str, Any]] = field(default_factory=list)
    revisions: list[dict[str, Any]] = field(default_factory=list)
    say: list[dict[str, Any]] = field(default_factory=list)
    quiet: bool = False  # a recomputation: hops are not reported one by one


def turn_token(state: dict[str, Any]) -> str:
    return f"t-{int(state['state_version']):04d}"


class Engine:
    def __init__(self, snapshot: dict[str, Any], facts: Facts) -> None:
        self.snap = snapshot
        self.facts = facts
        self.states: dict[str, dict[str, Any]] = {s["id"]: s for s in snapshot["states"]}
        self.order = {s["id"]: i for i, s in enumerate(snapshot["states"])}
        self.alias = {s["id"]: s["alias"] for s in snapshot["states"]}
        self.by_alias = {s["alias"]: s["id"] for s in snapshot["states"]}
        if len(self.by_alias) != len(self.states):
            raise EngineError("state aliases are not unique")
        self.language = str(snapshot["agent"]["language"]["default"])
        self.questions = [s for s in snapshot["states"] if s["type"] == "question"]
        self.gate = next((s for s in snapshot["states"] if s["type"] == "verification_gate"), None)
        self.registry: dict[str, FactType] = dict(facts.registry)
        for q in self.questions:
            key = self._key(q["id"])
            t = answers.fact_type(q["expected_response"])
            if t is not None:
                self.registry[f"answer:{key}"] = t
            self.registry[f"answer_status:{key}"] = FactType("enum", optional=False)
            self.registry[f"answer_match:{key}"] = FactType("enum", optional=False)
        for name in ("disclosure", "identity", "completion"):
            self.registry[f"gate:{name}"] = FactType("enum", optional=False)
        self.fields = {f["fact"]: f for f in snapshot.get("fields", [])}

    # ------------------------------------------------------------------ small helpers

    @staticmethod
    def _key(state_id: str) -> str:
        return state_id.removeprefix("step:")

    def _target(self, state: dict[str, Any], kind: str) -> str | None:
        return next((t["to"] for t in state["transitions"] if t["kind"] == kind), None)

    def _following(self, state: dict[str, Any]) -> str:
        """Where the conversation continues when a step is passed over."""
        for kind in ("APPLICABILITY_SKIP", "CLARIFICATION_LIMIT", "DEFAULT"):
            to = self._target(state, kind)
            if to is not None:
                return to
        raise EngineError("a state has nowhere to continue")

    def _lookup(self, w: _Work) -> conditions.Lookup:
        st, values = w.state, w.values

        def get(fact: str) -> Any:
            if fact.startswith("answer:"):
                return values["answers"].get(fact[7:], ABSENT)
            if fact.startswith("answer_status:"):
                return st["answer_status"].get(fact[14:], ABSENT)
            if fact.startswith("answer_match:"):
                return st["answer_match"].get(fact[13:], ABSENT)
            if fact.startswith("gate:"):
                return st["gates"].get(fact[5:], ABSENT)
            return self.facts.lookup(fact)

        return get

    def _holds(self, w: _Work, condition: Any) -> str:
        if not condition:
            return TRUE
        return conditions.evaluate(condition, self.registry, self._lookup(w))

    def _cause(self, w: _Work, condition: Any) -> str:
        """Why a condition is unknown: customer information is missing, or it reads an answer
        that was not given."""
        lookup = self._lookup(w)
        missing = [f for f in conditions.facts(condition) if lookup(f) is ABSENT]
        if any(f.startswith(("input:", "derived:", "case:")) for f in missing):
            return "INFORMATION_MISSING"
        return "DEPENDS_ON_ANSWERS"

    def _verified(self, st: dict[str, Any]) -> bool:
        return self.gate is None or st["gates"]["identity"] == "PASSED"

    def _render(self, w: _Work, wording: dict[str, Any]) -> str | None:
        """Approved wording with permitted customer fields filled in. None when a field the
        wording needs has no value and no fallback. A field is used only at its sharing level."""
        text = wording["text"].get(self.language) or next(iter(wording["text"].values()), "")
        slots = {s["token"]: s for s in wording.get("slots", [])}
        missing = False

        def fill(match: Any) -> str:
            nonlocal missing
            slot = slots.get(match.group(1))
            parsed = TOKEN_BODY.match(match.group(1))
            if slot is None or parsed is None:
                raise EngineError("wording refers to a field the snapshot does not describe")
            exposure = slot["exposure"]
            if exposure == "BACKEND_ONLY" or (
                exposure == "POST_VERIFICATION" and not self._verified(w.state)
            ):
                raise EngineError("wording would share a protected field too early")
            value = self.facts.lookup(slot["fact"])
            t = self.facts.registry.get(slot["fact"])
            if value is ABSENT or value is None or t is None:
                fallback = slot.get("fallback")
                if isinstance(fallback, dict) and fallback:
                    return str(fallback.get(self.language) or next(iter(fallback.values())))
                missing = True
                return ""
            return format_value(value, t, parsed.group(2))

        rendered = TOKEN.sub(fill, str(text))
        return None if missing else rendered[:4000]

    def _say(self, w: _Work, state: dict[str, Any], wording: dict[str, Any]) -> bool:
        text = self._render(w, wording)
        if text is None:
            return False
        w.say.append(
            {
                "state_id": state["alias"],
                "purpose": wording["purpose"],
                "mode": wording["mode"],
                "text": text,
            }
        )
        return True

    def _event(self, w: _Work, kind: str, **details: Any) -> None:
        protected = details.pop("protected", None)
        w.events.append({"type": kind, "details": details, "protected": protected})

    def _hop(self, w: _Work, source: str, target: str, kind: str) -> None:
        if not w.quiet:
            self._event(
                w, "STATE_TRANSITIONED", state_from=source, state_to=target, transition=kind
            )

    # ------------------------------------------------------------------ applicability

    def _record(
        self, w: _Work, state: dict[str, Any], result: str, reason: str, cause: str | None = None
    ) -> None:
        sid = state["id"]
        now: dict[str, Any] = {"result": result, "reason": reason}
        if cause:
            now["cause"] = cause
        before = w.state["recorded"].get(sid)  # what was last reported, across recomputations
        w.state["recorded"][sid] = now
        w.state["applicability"][sid] = now
        if result == "APPLIES" and reason != "ROUTED_PAST":
            return
        if state["type"] != "question":
            if before != now:
                self._event(w, "STEP_SKIPPED", state=sid, reason=reason, result=result)
            return
        key = self._key(sid)
        status = w.state["answer_status"].get(key, "NOT_ASKED")
        if status in ANSWERED_STATUSES:
            # It was answered and is no longer on the customer's path. The answer stays in the
            # history and is used by no condition from here on.
            w.values["answers"].pop(key, None)
            w.values["flags"].pop(key, None)
            w.state["answer_match"].pop(key, None)
            self._revision(
                w, state, "NOT_APPLICABLE", "NO_LONGER_APPLICABLE", applicability=now, value=None
            )
            self._event(w, "STEP_SKIPPED", state=sid, reason=reason, result=result)
        elif before != now:
            self._event(w, "STEP_SKIPPED", state=sid, reason=reason, result=result)
            if reason != "ROUTED_PAST":
                self._revision(
                    w,
                    state,
                    "NOT_APPLICABLE",
                    "APPLICABILITY_RECORDED",
                    applicability=now,
                    value=None,
                )
            if result == "UNRESOLVED":
                self._event(w, "APPLICABILITY_UNRESOLVED", state=sid, cause=cause or "")
        # As the accepted CP-03 preview does: a question passed over by a route stays "not
        # asked"; one that does not apply, or whose condition is unknown, is "not applicable".
        w.state["answer_status"][key] = "NOT_ASKED" if reason == "ROUTED_PAST" else "NOT_APPLICABLE"

    def _revision(
        self,
        w: _Work,
        state: dict[str, Any],
        status: str,
        reason: str,
        *,
        applicability: dict[str, Any],
        value: dict[str, Any] | None,
    ) -> None:
        key = self._key(state["id"])
        number = int(w.state["revisions"].get(key, 0)) + 1
        w.state["revisions"][key] = number
        evidence = "NOT_REQUIRED"
        if status == "ANSWERED" and state.get("validation", {}).get("evidence_required"):
            # A text simulation has no recording or transcript: never recorded as satisfied.
            evidence = "NOT_AVAILABLE_IN_SIMULATION"
            w.state["evidence"][key] = evidence
        w.revisions.append(
            {
                "question_key": key,
                "state_id": state["id"],
                "revision_no": number,
                "answer_status": status,
                "answer_type": state["expected_response"]["type"],
                "revision_reason": reason,
                "supersedes_revision_no": number - 1 if number > 1 else None,
                "applicability": applicability["result"],
                "applicability_cause": applicability.get("cause"),
                "evidence_status": evidence,
                "answer": value,
            }
        )

    def _section_members(self, alias: str) -> list[dict[str, Any]]:
        return [
            s
            for s in self.snap["states"]
            if s.get("section") == alias and s["type"] in ("question", "message")
        ]

    def _passed_over(self, w: _Work, source: str, target: str) -> None:
        """A route jumped forward: what lies between is not on this customer's path."""
        if self.states[target]["type"] in ("terminal", "handler"):
            return
        lo, hi = self.order[source], self.order[target]
        for s in self.snap["states"][lo + 1 : hi]:
            if s["type"] not in ("question", "message") or "section" not in s:
                continue
            section = self.states.get(f"section:{s.get('section')}")
            results = [
                self._holds(w, section.get("applicable_if")) if section else TRUE,
                self._holds(w, s.get("applicable_if")),
            ]
            if FALSE in results:
                self._record(w, s, "DOES_NOT_APPLY", "ROUTED_PAST")
            elif UNKNOWN in results:
                unknown = section["applicable_if"] if section and results[0] == UNKNOWN else None
                cause = self._cause(w, unknown or s.get("applicable_if"))
                self._record(w, s, "UNRESOLVED", "ROUTED_PAST", cause)
            else:
                self._record(w, s, "APPLIES", "ROUTED_PAST")

    # ------------------------------------------------------------------ completion

    def outstanding(self, st: dict[str, Any], w: _Work | None = None) -> dict[str, list[str]]:
        """Mandatory questions that are not covered: not answered (or unclear), or whose
        applicability could not be decided. A declined mandatory question that the approved
        configuration lets continue is covered, and is listed separately."""
        work = w or _Work(st, {"answers": {}, "flags": {}, "text": {}})
        not_answered: list[str] = []
        unresolved: list[str] = []
        declined: list[str] = []
        for q in self.questions:
            if not q.get("mandatory"):
                continue
            status = st["answer_status"].get(self._key(q["id"]), "NOT_ASKED")
            if status == "ANSWERED":
                continue
            if status == "DECLINED":
                declined.append(q["id"])
                continue
            if status == "UNCLEAR":
                not_answered.append(q["id"])
                continue
            known = st["applicability"].get(q["id"])
            if known is None:
                # Never reached. As the preview lists it: it counts unless it definitively
                # does not apply.
                section = self.states.get(f"section:{q.get('section')}")
                results = [
                    self._holds(work, section.get("applicable_if")) if section else TRUE,
                    self._holds(work, q.get("applicable_if")),
                ]
                if FALSE not in results:
                    not_answered.append(q["id"])
            elif known["result"] == "UNRESOLVED":
                unresolved.append(q["id"])
            elif known["result"] == "APPLIES":
                not_answered.append(q["id"])
        return {"not_answered": not_answered, "unresolved": unresolved, "declined": declined}

    # ------------------------------------------------------------------ the walk

    def _finish(self, w: _Work, terminal: str | None, reason: str, **extra: Any) -> None:
        st = w.state
        run_status, disposition = REASONS[reason]
        ending = self.states[terminal]["ending"] if terminal else None
        if reason == "ROUTED_TO_ENDING" and ending is not None:
            run_status = "UNVERIFIABLE" if ending["outcome"] == "END_UNVERIFIABLE" else "INCOMPLETE"
            disposition = "REFUSED" if ending["outcome"] == "END_REFUSED" else "INCOMPLETE"
        if reason == "ESSENTIAL_QUESTION_DECLINED":
            # Verification status is independent: only a declined verification question leaves
            # the customer unverified.
            disposition = (
                "IDENTITY_UNVERIFIED" if extra.get("stage") == "IDENTITY" else "INCOMPLETE"
            )
        pending = self.outstanding(st, w)
        st["ended"] = {
            "run_status": run_status,
            "conversation_disposition": disposition,
            "end_reason": reason,
            "at": terminal,
        }
        if extra.get("failure_code"):
            st["ended"]["failure_code"] = extra["failure_code"]
        st["status"] = run_status
        st["position"] = terminal
        st["outstanding"] = pending
        st["pending_confirmation"] = None
        self._event(
            w,
            "RUN_ENDED",
            run_status=run_status,
            conversation_disposition=disposition,
            end_reason=reason,
            state=terminal or "",
            mandatory_outstanding=len(pending["not_answered"]) + len(pending["unresolved"]),
            mandatory_declined=len(pending["declined"]),
        )

    def _walk(self, w: _Work, start: str, reason: str | None = None) -> None:
        """Follow the transitions from `start` with what has been accepted, until a question
        has no accepted answer, the consent question is open, or the conversation has ended.
        Passing again through states already handled changes nothing."""
        st = w.state
        cur = start
        stage: str | None = None
        for _ in range(len(self.states) * 4 + 8):
            s = self.states[cur]
            kind = s["type"]
            if kind == "terminal":
                self._finish(w, cur, reason or "ROUTED_TO_ENDING", stage=stage)
                return
            if kind == "handler":
                for wording in s.get("wording", []):
                    if wording["purpose"] == "message":
                        self._say(w, s, wording)
                nxt = self._target(s, "HANDLER")
                if nxt is None:
                    raise EngineError("a handler has no ending")
                self._hop(w, cur, nxt, "HANDLER")
                cur = nxt
                continue
            if kind == "message":
                nxt = self._message(w, s)
                if s["id"] == "frame:closing":
                    reason = "COMPLETED"
                self._hop(w, cur, nxt, "DEFAULT")
                cur = nxt
                continue
            if kind == "section_entry":
                result = self._holds(w, s.get("applicable_if"))
                if result == TRUE:
                    self._record(w, s, "APPLIES", "APPLIES")
                    nxt = self._target(s, "DEFAULT") or self._following(s)
                    self._hop(w, cur, nxt, "DEFAULT")
                else:
                    cause = self._cause(w, s["applicable_if"]) if result == UNKNOWN else None
                    outcome = "DOES_NOT_APPLY" if result == FALSE else "UNRESOLVED"
                    why = "MODULE_NOT_APPLICABLE" if result == FALSE else "CONDITION_UNKNOWN"
                    self._record(w, s, outcome, why, cause)
                    for member in self._section_members(str(s.get("section"))):
                        self._record(w, member, outcome, why, cause)
                    nxt = self._following(s)
                    self._hop(w, cur, nxt, "APPLICABILITY_SKIP")
                cur = nxt
                continue
            if kind == "consent_gate":
                gate = st["gates"]["disclosure"]
                if gate == "NOT_EVALUATED":
                    st["position"] = cur
                    return
                if gate == "PASSED":
                    nxt = self._target(s, "GATE_PASS") or self._following(s)
                    self._hop(w, cur, nxt, "GATE_PASS")
                    cur = nxt
                    continue
                cur, reason = "handler:refusal", "CONSENT_REFUSED"
                continue
            if kind == "verification_gate":
                cur, reason = self._verification(w, s, reason)
                continue
            if kind == "completion_gate":
                pending = self.outstanding(st, w)
                if not pending["not_answered"] and not pending["unresolved"]:
                    st["gates"]["completion"] = "PASSED"
                    self._event(w, "GATE_EVALUATED", gate="completion", result="PASSED")
                    nxt = self._target(s, "GATE_PASS") or self._following(s)
                    self._hop(w, cur, nxt, "GATE_PASS")
                    cur = nxt
                    continue
                st["gates"]["completion"] = "FAILED"
                self._event(w, "GATE_EVALUATED", gate="completion", result="FAILED")
                failed = self._target(s, "GATE_FAIL")
                why = "MANDATORY_OUTSTANDING" if pending["not_answered"] else "MANDATORY_UNRESOLVED"
                self._finish(w, failed, why)
                return
            # a question
            stage = s["stage"]
            result = self._holds(w, s.get("applicable_if"))
            if result != TRUE:
                cause = self._cause(w, s["applicable_if"]) if result == UNKNOWN else None
                self._record(
                    w,
                    s,
                    "DOES_NOT_APPLY" if result == FALSE else "UNRESOLVED",
                    "STEP_NOT_APPLICABLE" if result == FALSE else "CONDITION_UNKNOWN",
                    cause,
                )
                nxt = self._following(s)
                self._hop(w, cur, nxt, "APPLICABILITY_SKIP")
                cur = nxt
                continue
            if any(self._render(w, x) is None for x in s.get("wording", [])):
                self._record(
                    w, s, "UNRESOLVED", "MISSING_VALUE_NO_FALLBACK", "MISSING_VALUE_NO_FALLBACK"
                )
                nxt = self._following(s)
                self._hop(w, cur, nxt, "APPLICABILITY_SKIP")
                cur = nxt
                continue
            self._record(w, s, "APPLIES", "APPLIES")
            status = st["answer_status"].get(self._key(cur), "NOT_ASKED")
            if status == "ANSWERED":
                nxt, edge = None, "DEFAULT"
                for t in sorted(
                    (t for t in s["transitions"] if t["kind"] == "ROUTE"),
                    key=lambda t: int(t.get("order", 0)),
                ):
                    if self._holds(w, t.get("when")) == TRUE:  # UNKNOWN is not taken
                        nxt, edge = t["to"], "ROUTE"
                        self._passed_over(w, cur, nxt)
                        break
                nxt = nxt or self._target(s, "DEFAULT") or self._following(s)
                if self.states[nxt]["type"] == "terminal" and edge == "ROUTE":
                    reason = "ROUTED_TO_ENDING"
                elif nxt == "handler:not_available" and edge == "ROUTE":
                    reason = "NOT_AVAILABLE"  # Q4-6: unavailability is not a refusal
                self._hop(w, cur, nxt, edge)
                cur = nxt
                continue
            if status == "DECLINED":
                nxt = self._target(s, "DECLINE") or self._following(s)
                if nxt == "end:END_UNVERIFIABLE" and s.get("on_decline") == "END_UNVERIFIABLE":
                    reason = "ESSENTIAL_QUESTION_DECLINED"
                elif s.get("on_decline") == "HANDOFF":
                    nxt, reason = "handler:human_handoff", "QUESTION_DECLINED_HANDOFF"
                    st["follow_up"]["handoff"] = "QUESTION_DECLINED"
                self._hop(w, cur, nxt, "DECLINE")
                cur = nxt
                continue
            if status == "UNCLEAR":
                nxt = self._target(s, "CLARIFICATION_LIMIT") or self._following(s)
                self._hop(w, cur, nxt, "CLARIFICATION_LIMIT")
                cur = nxt
                continue
            st["position"] = cur
            return
        raise EngineError("the workflow did not come to rest")

    def _message(self, w: _Work, s: dict[str, Any]) -> str:
        st = w.state
        nxt = self._target(s, "DEFAULT") or self._following(s)
        if s.get("applicable_if"):
            result = self._holds(w, s["applicable_if"])
            if result != TRUE:
                cause = self._cause(w, s["applicable_if"]) if result == UNKNOWN else None
                self._record(
                    w,
                    s,
                    "DOES_NOT_APPLY" if result == FALSE else "UNRESOLVED",
                    "STEP_NOT_APPLICABLE" if result == FALSE else "CONDITION_UNKNOWN",
                    cause,
                )
                return nxt
        if s["id"] in st["delivered"]:
            return nxt  # said once; a correction never repeats it
        wordings = list(s.get("wording", []))
        if s["id"] == "frame:closing":
            concerns = any(f in ("CONCERN", "RED_FLAG") for f in w.values["flags"].values())
            purpose = "closing_with_concerns" if concerns else "closing"
            wordings = [x for x in wordings if x["purpose"] == purpose] or wordings[:1]
        if any(self._render(w, x) is None for x in wordings):
            self._record(
                w, s, "UNRESOLVED", "MISSING_VALUE_NO_FALLBACK", "MISSING_VALUE_NO_FALLBACK"
            )
            return nxt
        for wording in wordings:
            self._say(w, s, wording)
        st["delivered"].append(s["id"])
        if "section" in s:
            self._record(w, s, "APPLIES", "APPLIES")
        self._event(w, "MESSAGE_DELIVERED", state=s["id"])
        return nxt

    def _verification(
        self, w: _Work, s: dict[str, Any], reason: str | None
    ) -> tuple[str, str | None]:
        st = w.state
        gate = st["gates"]["identity"]
        passed = self._target(s, "GATE_PASS") or self._following(s)
        failed = self._target(s, "GATE_FAIL")
        if failed is None:
            raise EngineError("the verification gate has no failure ending")
        if gate == "PASSED":
            self._hop(w, s["id"], passed, "GATE_PASS")
            return passed, reason
        if gate == "FAILED":
            return failed, "IDENTITY_FAILED"
        st["verification_attempts"] += 1
        attempt, limit = st["verification_attempts"], int(s["gate"].get("max_attempts", 1))
        when = next((t.get("when") for t in s["transitions"] if t["kind"] == "GATE_PASS"), None)
        if self._holds(w, when) == TRUE:
            st["gates"]["identity"] = "PASSED"
            self._event(w, "GATE_EVALUATED", gate="identity", result="PASSED", attempt=attempt)
            released = sorted(
                f["fact"] for f in self.fields.values() if f["exposure"] == "POST_VERIFICATION"
            )
            if released:
                self._event(w, "FIELDS_RELEASED", fields=released)
            self._hop(w, s["id"], passed, "GATE_PASS")
            return passed, reason
        if attempt < limit:
            # Another try: the verification questions are asked again inside the one
            # verification stage. Nothing else is repeated. Earlier answers stay in the history.
            self._event(w, "GATE_EVALUATED", gate="identity", result="RETRY", attempt=attempt)
            retry = list(s["gate"].get("retry_states", []))
            for sid in retry:
                key = self._key(sid)
                st["answer_status"][key] = "NOT_ASKED"
                st["answer_match"].pop(key, None)
                st["clarifications"].pop(sid, None)
                w.values["answers"].pop(key, None)
            st["verification_retry"] = True
            return retry[0], reason
        st["gates"]["identity"] = "FAILED"
        self._event(w, "GATE_EVALUATED", gate="identity", result="FAILED", attempt=attempt)
        for wording in s.get("wording", []):
            if wording["purpose"] == "verification_failed":
                self._say(w, s, wording)  # a placeholder that discloses nothing
        st["follow_up"].update({"handoff": "IDENTITY_FAILED"} if failed == "end:HANDOFF" else {})
        return failed, "IDENTITY_FAILED"

    # ------------------------------------------------------------------ directive

    def directive(
        self, st: dict[str, Any], values: dict[str, Any], say: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """The backend's instruction for the next turn. States are named by opaque alias."""
        w = _Work(st, values)
        pending = st.get("outstanding") or self.outstanding(st, w)
        listed = [self.alias[x] for x in pending["not_answered"] + pending["unresolved"]]
        if st["ended"] is not None:
            at = st["ended"].get("at")
            ended = {
                k: st["ended"][k] for k in ("run_status", "conversation_disposition", "end_reason")
            }
            return {
                "state_id": self.alias[at] if at else self.alias[self.snap["entry_state"]],
                "state_type": "terminal",
                "phase": "ENDED",
                "awaiting": "NOTHING",
                "say": list(say or []),
                "permitted_tools": [],
                "outstanding_mandatory": listed,
                "ended": ended,
            }
        s = self.states[st["position"]]
        out: dict[str, Any] = {
            "state_id": s["alias"],
            "state_type": s["type"],
            "phase": PHASES.get(s["stage"], "BODY"),
            "awaiting": "CONFIRMATION" if st["pending_confirmation"] else "CUSTOMER_RESPONSE",
            "say": list(say or []),
        }
        if say is None:  # a fresh turn or a re-read: the current wording
            for wording in s.get("wording", []):
                self._say(w, s, wording)
            out["say"] = w.say
        question: dict[str, Any] = {
            "title": s["title"],
            "mandatory": bool(s.get("mandatory", s["type"] == "consent_gate")),
            "expected_response": s["expected_response"],
            "clarifications_left": max(
                0, int(s["clarification"]["max"]) - int(st["clarifications"].get(s["id"], 0))
            ),
        }
        if s.get("instructions"):
            question["instructions"] = s["instructions"]
        if s.get("examples"):
            question["examples"] = s["examples"]
        if "comparison" in s.get("validation", {}):
            question["checked_privately"] = True
        if self.gate is not None and s["id"] in self.gate["gate"].get("retry_states", []):
            question["verification_attempt"] = {
                "number": int(st["verification_attempts"]) + 1,
                "of": int(self.gate["gate"].get("max_attempts", 1)),
            }
        if st["pending_confirmation"]:
            question["pending_confirmation"] = True
        out["question"] = question
        out["permitted_tools"] = list(s["permitted_tools"])
        out["outstanding_mandatory"] = listed
        return out

    # ------------------------------------------------------------------ start and apply

    def start(self) -> Outcome:
        st: dict[str, Any] = {
            "status": "IN_PROGRESS",
            "state_version": 0,
            "position": self.snap["entry_state"],
            "answer_status": {self._key(q["id"]): "NOT_ASKED" for q in self.questions},
            "answer_match": {},
            "gates": {
                "disclosure": "NOT_EVALUATED",
                "identity": "NOT_EVALUATED",
                "completion": "NOT_EVALUATED",
            },
            "applicability": {},
            "recorded": {},
            "clarifications": {},
            "verification_attempts": 0,
            "verification_retry": False,
            "rejected": 0,
            "delivered": [],
            "revisions": {},
            "evidence": {},
            "pending_confirmation": None,
            "follow_up": {},
            "outstanding": None,
            "ended": None,
        }
        w = _Work(st, {"answers": {}, "flags": {}, "text": {}})
        self._event(w, "RUN_STARTED", state=self.snap["entry_state"])
        self._walk(w, self.snap["entry_state"])
        return self._accepted(w, "STATE", fresh=True)

    def verification_status(self, st: dict[str, Any]) -> str:
        return "NOT_REQUIRED" if self.gate is None else str(st["gates"]["identity"])

    def _accepted(self, w: _Work, outcome: str, *, fresh: bool = False) -> Outcome:
        st = w.state
        if not fresh:
            st["state_version"] += 1
        st["rejected"] = 0
        say = w.say
        if st["ended"] is None:
            s = self.states[st["position"]]
            if outcome not in ("CLARIFY", "CONFIRMATION_REQUIRED"):
                for wording in s.get("wording", []):
                    self._say(w, s, wording)
        return Outcome(
            "ACCEPTED",
            st,
            w.values,
            self.directive(st, w.values, say),
            outcome=outcome,
            events=w.events,
            revisions=w.revisions,
        )

    def _rejected(
        self,
        st: dict[str, Any],
        values: dict[str, Any],
        code: str,
        errors: list[dict[str, str]] | None = None,
    ) -> Outcome:
        """Nothing about the conversation changes. Only the count of rejected actions does; too
        many in one state end the run as a technical failure, never as completed."""
        state = copy.deepcopy(st)
        w = _Work(state, copy.deepcopy(values))
        if state["ended"] is None:
            state["rejected"] += 1
            if state["rejected"] > MAX_REJECTED:
                self._event(w, "TECHNICAL_FAILURE", failure_code="AGENT_PROTOCOL_ERRORS")
                self._finish(w, None, "TECHNICAL_FAILURE", failure_code="AGENT_PROTOCOL_ERRORS")
                state["state_version"] += 1
                return Outcome(
                    "REJECTED",
                    state,
                    w.values,
                    self.directive(state, w.values, []),
                    error_code="TOO_MANY_REJECTED_CALLS",
                    events=w.events,
                )
        return Outcome(
            "REJECTED",
            state,
            w.values,
            self.directive(state, w.values),
            error_code=code,
            errors=errors or [],
        )

    def apply(self, st: dict[str, Any], values: dict[str, Any], action: dict[str, Any]) -> Outcome:
        """One proposed action. Accepted: the new state, the events and revisions to record and
        the next directive. Rejected: nothing changes."""
        if "channel_event" in action:
            return self._channel(st, values, action)
        tool, args = str(action.get("tool")), action.get("args")
        errors = tools.check(tool, action.get("call_id"), action.get("turn_token"), args)
        if tool == "get_conversation_state" and not errors:
            return Outcome("ACCEPTED", st, values, self.directive(st, values), outcome="STATE")
        if st["ended"] is not None:
            return self._rejected(st, values, "RUN_ENDED")
        if errors:
            return self._rejected(st, values, "VALIDATION_FAILED", errors)
        assert isinstance(args, dict)  # noqa: S101 - established by tools.check
        if action.get("turn_token") != turn_token(st):
            return self._rejected(st, values, "STALE_STATE")
        current = self.states[st["position"]]
        if tool == "request_completion":
            # The engine finishes by itself when the closing is delivered. A request before
            # that is always premature: it is refused and the directive lists what is missing.
            return self._rejected(st, values, "COMPLETION_REQUIREMENTS_OUTSTANDING")
        if tool not in current["permitted_tools"]:
            return self._rejected(st, values, "TOOL_NOT_PERMITTED")
        w = _Work(copy.deepcopy(st), copy.deepcopy(values))
        if tool == "submit_answer":
            return self._submit(w, st, values, current, args)
        if tool == "request_clarification":
            return self._clarify(w, st, values, current, args)
        if tool == "request_callback":
            text = args.get("preferred_time_text")
            if isinstance(text, str) and text.strip():
                w.values["text"]["callback_preferred_time"] = text.strip()[:200]
            return self._customer_event(w, "CALLBACK_REQUESTED", "REQUESTED")
        if tool == "record_opt_out":
            return self._customer_event(w, "OPT_OUT", "REQUESTED")
        if tool == "request_human_handoff":
            return self._customer_event(w, "HUMAN_HANDOFF", str(args["reason"]))
        event = str(args["event"])
        if event == "NOT_AVAILABLE" and current["stage"] != "OPENING":
            return self._rejected(st, values, "TOOL_NOT_PERMITTED")
        return self._customer_event(w, event, "REPORTED")

    def _customer_event(self, w: _Work, event: str, detail: str, **extra: Any) -> Outcome:
        handler, reason, follow_up = EVENTS[event]
        self._event(w, "CUSTOMER_EVENT_REPORTED", event=event)
        if follow_up:
            w.state["follow_up"][follow_up] = detail
            self._event(w, "FOLLOW_UP_REQUESTED", request=follow_up, detail=detail)
        if handler is None:
            self._finish(w, None, reason, **extra)
        else:
            self._walk(w, f"handler:{handler}", reason)
        return self._accepted(w, "ENDED")

    def _channel(
        self, st: dict[str, Any], values: dict[str, Any], action: dict[str, Any]
    ) -> Outcome:
        event = str(action.get("channel_event"))
        if event not in CHANNEL_EVENTS:
            return self._rejected(st, values, "VALIDATION_FAILED")
        if st["ended"] is not None:
            return self._rejected(st, values, "RUN_ENDED")
        w = _Work(copy.deepcopy(st), copy.deepcopy(values))
        extra = {}
        if event == "TECHNICAL_FAILURE":
            extra["failure_code"] = str(action.get("failure_code") or "UNSPECIFIED")[:40]
            self._event(w, "TECHNICAL_FAILURE", failure_code=extra["failure_code"])
        return self._customer_event(w, event, "CHANNEL", **extra)

    def _clarify(
        self,
        w: _Work,
        st: dict[str, Any],
        values: dict[str, Any],
        current: dict[str, Any],
        args: dict[str, Any],
    ) -> Outcome:
        if self.by_alias.get(str(args["state_id"])) != current["id"]:
            return self._rejected(st, values, "WRONG_STATE")
        reason = str(args["reason"])
        handling = self.snap["agent"]["response_handling"]
        if reason == "FILLER":  # never an answer, and it uses no clarification (BEH-009)
            filler = handling.get("filler_response")
            if filler:
                self._say(w, current, {"purpose": "filler", "mode": "PARAPHRASE", "text": filler})
            self._event(w, "CLARIFICATION_REQUESTED", state=current["id"], reason=reason, used=0)
            return self._accepted(w, "CLARIFY")
        used = int(w.state["clarifications"].get(current["id"], 0)) + 1
        w.state["clarifications"][current["id"]] = used
        if used <= int(current["clarification"]["max"]):
            wording = current["clarification"].get("wording") or handling.get("unclear_response")
            if wording:
                self._say(
                    w, current, {"purpose": "clarification", "mode": "PARAPHRASE", "text": wording}
                )
            self._event(w, "CLARIFICATION_REQUESTED", state=current["id"], reason=reason, used=used)
            return self._accepted(w, "CLARIFY")
        self._event(w, "CLARIFICATION_LIMIT_REACHED", state=current["id"])
        w.state["pending_confirmation"] = None
        if current["type"] == "consent_gate":
            # No clear agreement to continue is not agreement.
            w.state["gates"]["disclosure"] = "FAILED"
            self._event(w, "GATE_EVALUATED", gate="disclosure", result="FAILED")
        else:
            w.state["answer_status"][self._key(current["id"])] = "UNCLEAR"
            self._revision(
                w,
                current,
                "UNCLEAR",
                "INITIAL",
                applicability={"result": "APPLIES"},
                value=None,
            )
        self._walk(w, current["id"])
        return self._accepted(
            w, "ENDED" if w.state["ended"] is not None else "CLARIFICATION_LIMIT_REACHED"
        )

    def _submit(
        self,
        w: _Work,
        st: dict[str, Any],
        values: dict[str, Any],
        current: dict[str, Any],
        args: dict[str, Any],
    ) -> Outcome:
        target_id = self.by_alias.get(str(args["state_id"]))
        correction = args.get("correction") is True
        if target_id is None:
            return self._rejected(st, values, "WRONG_STATE")
        target = self.states[target_id]
        key = self._key(target_id)
        if correction:
            if (
                target["type"] != "question"
                or target["stage"] == "IDENTITY"
                or st["answer_status"].get(key) not in ANSWERED_STATUSES
            ):
                return self._rejected(st, values, "CORRECTION_NOT_PERMITTED")
        elif target_id != current["id"]:
            return self._rejected(st, values, "WRONG_STATE")
        status = str(args["status"])
        expected = target["expected_response"]
        value: Any = None
        if status == "DECLINED":
            if "value" in args or "DECLINED" not in expected["statuses"]:
                return self._rejected(
                    st, values, "INVALID_ANSWER", [{"pointer": "/status", "code": "enum"}]
                )
        else:
            if "value" not in args:
                return self._rejected(
                    st, values, "INVALID_ANSWER", [{"pointer": "/value", "code": "required"}]
                )
            value, code = answers.validate(expected, args["value"])
            if code is not None:
                return self._rejected(
                    st, values, "INVALID_ANSWER", [{"pointer": "/value", "code": code}]
                )
        if target["type"] == "consent_gate":
            return self._consent(w, target, value)
        confirm = target.get("confirmation", {}).get("low_confidence") is True
        if (
            status == "ANSWERED"
            and confirm
            and args.get("confidence") == "LOW"
            and args.get("customer_confirmed") is not True
        ):
            # Nothing is recorded until the customer confirms (BEH-013).
            w.state["pending_confirmation"] = target_id
            self._event(w, "CONFIRMATION_REQUESTED", state=target_id)
            return self._accepted(w, "CONFIRMATION_REQUIRED")
        w.state["pending_confirmation"] = None
        reason = "INITIAL"
        if correction:
            reason = "CUSTOMER_CORRECTION"
        elif args.get("confidence") == "LOW":
            reason = "CONFIRMED_AFTER_LOW_CONFIDENCE"
        w.state["answer_status"][key] = status
        document: dict[str, Any] | None = None
        w.values["answers"].pop(key, None)
        w.values["flags"].pop(key, None)
        w.state["answer_match"].pop(key, None)
        if status == "ANSWERED":
            w.values["answers"][key] = value
            document = {
                "value": value,
                "confidence": str(args.get("confidence") or "HIGH"),
                "customer_confirmed": args.get("customer_confirmed") is True,
                "evidence_refs": list(args.get("evidence_refs") or []),
            }
            comparison = target.get("validation", {}).get("comparison")
            if comparison:
                # Compared in the server only. The value on file is never returned anywhere.
                result = matches(comparison, value, self.facts.lookup(comparison["reference_fact"]))
                w.state["answer_match"][key] = result
                document["match_result"] = result
            flag = self._flag(target, value)
            if flag:
                w.values["flags"][key] = flag
                document["candidate_flag"] = flag
        self._revision(
            w, target, status, reason, applicability={"result": "APPLIES"}, value=document
        )
        self._event(
            w,
            "ANSWER_REVISED" if correction else "ANSWER_RECORDED",
            state=target_id,
            answer_status=status,
            revision_no=int(w.state["revisions"][key]),
        )
        if correction:
            return self._recompute(w)
        retry_before = w.state["verification_attempts"]
        self._walk(w, current["id"])
        if w.state["ended"] is not None:
            return self._accepted(w, "ENDED")
        retried = w.state["verification_attempts"] > retry_before and (
            w.state["gates"]["identity"] == "NOT_EVALUATED"
        )
        return self._accepted(w, "VERIFICATION_RETRY" if retried else "ANSWER_RECORDED")

    def _consent(self, w: _Work, gate: dict[str, Any], value: Any) -> Outcome:
        if value == "NOT_AVAILABLE":
            return self._customer_event(w, "NOT_AVAILABLE", "REPORTED")
        w.state["gates"]["disclosure"] = "PASSED" if value == "AGREED" else "FAILED"
        self._event(w, "GATE_EVALUATED", gate="disclosure", result=w.state["gates"]["disclosure"])
        self._walk(w, gate["id"])
        return self._accepted(w, "ENDED" if w.state["ended"] is not None else "ANSWER_RECORDED")

    @staticmethod
    def _flag(state: dict[str, Any], value: Any) -> str | None:
        """The authored candidate flag of this answer value. A candidate only (ADR-009)."""
        flags = state.get("candidate_flags") or {}
        if isinstance(value, bool):
            return flags.get("true" if value else "false")
        chosen = value if isinstance(value, list) else [value]
        found = [flags[str(v)] for v in chosen if str(v) in flags]
        for level in ("RED_FLAG", "CONCERN", "OK"):
            if level in found:
                return level
        return None

    def _recompute(self, w: _Work) -> Outcome:
        """After a correction: conditions and routes are evaluated again from the opening with
        the answers now in force. Newly applicable questions are asked; answers that no longer
        apply are kept and marked; nothing already said is said again."""
        st = w.state
        before = copy.deepcopy(st["applicability"])
        position = st["position"]
        for q in self.questions:
            key = self._key(q["id"])
            if st["answer_status"].get(key) == "NOT_APPLICABLE":
                st["answer_status"][key] = "NOT_ASKED"
        st["applicability"] = {}
        w.quiet = True
        self._walk(w, self.snap["entry_state"])
        w.quiet = False
        after = st["applicability"]
        newly = sorted(
            sid
            for sid, a in after.items()
            if a["result"] == "APPLIES"
            and a["reason"] == "APPLIES"
            and before.get(sid, {}).get("result") != "APPLIES"
            and self.states[sid]["type"] == "question"
        )
        gone = sorted(
            sid
            for sid, a in after.items()
            if a["result"] != "APPLIES"
            and before.get(sid, {}).get("result") == "APPLIES"
            and self.states[sid]["type"] == "question"
        )
        self._event(
            w,
            "POSITION_RECOMPUTED",
            state_from=position,
            state_to=st["position"] or "",
            newly_applicable=newly,
            no_longer_applicable=gone,
        )
        return self._accepted(w, "ENDED" if st["ended"] is not None else "ANSWER_REVISED")

    # ------------------------------------------------------------------ summary

    def summary(self, st: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
        """What the conversation covered, for people. Verification answers are never included:
        only the safe result."""
        asked, not_needed, undecided = [], [], []
        for q in self.questions:
            key = self._key(q["id"])
            status = st["answer_status"].get(key, "NOT_ASKED")
            known = st["applicability"].get(q["id"])
            item: dict[str, Any] = {
                "question": key,
                "title": q["title"],
                "mandatory": bool(q.get("mandatory")),
                "revisions": int(st["revisions"].get(key, 0)),
            }
            if status in ANSWERED_STATUSES:
                private = "comparison" in q.get("validation", {})
                item["status"] = status
                if private:
                    item["checked_privately"] = True
                    item["result"] = st["answer_match"].get(key)
                elif status == "ANSWERED":
                    item["answer"] = values["answers"].get(key)
                if key in st["evidence"]:
                    item["evidence"] = st["evidence"][key]
                asked.append(item)
            elif known and known["result"] == "UNRESOLVED":
                undecided.append({**item, "cause": known.get("cause"), "reason": known["reason"]})
            elif known and known["result"] == "DOES_NOT_APPLY":
                not_needed.append({**item, "reason": known["reason"]})
            elif known and known["reason"] == "ROUTED_PAST":
                not_needed.append({**item, "reason": "ROUTED_PAST"})
        for s in self.snap["states"]:
            known = st["applicability"].get(s["id"])
            if s["type"] == "section_entry" and known and known["result"] == "UNRESOLVED":
                undecided.append(
                    {
                        "section": s.get("section"),
                        "title": s["title"],
                        "cause": known.get("cause"),
                        "reason": known["reason"],
                    }
                )
        pending = st.get("outstanding") or self.outstanding(st, _Work(st, values))
        attempts = int(self.gate["gate"].get("max_attempts", 1)) if self.gate else 0
        return {
            "simulation": True,
            "ended": st["ended"] is not None,
            "how_it_ended": st["ended"],
            "verification": {
                "status": self.verification_status(st),
                "attempts_used": int(st["verification_attempts"]),
                "attempts_allowed": attempts,
            },
            "questions_asked": asked,
            "not_needed": not_needed,
            "could_not_be_decided": undecided,
            "mandatory_outstanding": pending["not_answered"] + pending["unresolved"],
            "mandatory_unresolved": pending["unresolved"],
            "mandatory_declined": pending["declined"],
            "evidence": ("NOT_AVAILABLE_IN_SIMULATION" if st["evidence"] else "NOT_REQUIRED"),
            "requests": dict(st["follow_up"]),
        }

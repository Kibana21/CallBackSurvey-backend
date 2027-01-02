"""CP-04 API request DTOs (cp04-api-and-tool-contracts.md §2; contract 0.5.0). Strict: unknown
members are rejected. Delivery mode, budget and fallback are technical run settings of the
`advanced` member only; no survey, module, style or program document has such a member."""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints, model_validator

from callbacksurvey.api.schemas import Strict

DeliveryMode = Literal["STEP_BY_STEP", "FULL_WORKFLOW", "HYBRID"]
TurnToken = Annotated[str, StringConstraints(pattern=r"^t-[0-9]{4,9}$")]
Alias = Annotated[str, StringConstraints(pattern=r"^s[0-9]{3}$")]
ReplyKind = Literal[
    "ANSWER", "TEXT", "DECLINE", "UNCLEAR", "EVENT", "CONFIRM", "CORRECTION", "ON_FILE"
]
ReplyEvent = Literal[
    "WRONG_NUMBER",
    "NOT_AVAILABLE",
    "CALLBACK_REQUEST",
    "OPT_OUT",
    "HUMAN_HANDOFF",
    "REFUSAL",
    "UNSUPPORTED_LANGUAGE",
    "SILENCE",
    "TIME_LIMIT",
    "DISCONNECT",
]
AnswerValue = (
    bool
    | int
    | float
    | Annotated[str, StringConstraints(max_length=4000)]
    | Annotated[list[Annotated[str, StringConstraints(max_length=64)]], Field(max_length=20)]
)


class TestCustomer(Strict):
    """A synthetic customer: the record itself, one saved as a survey-selection example, or the
    customer of an earlier test of the caller's own (so a test can be repeated without entering
    anything again)."""

    variables: dict[str, Any] | None = None
    saved_example_id: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None
    same_as_test_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def exactly_one(self) -> TestCustomer:
        given = [self.variables, self.saved_example_id, self.same_as_test_id]
        if sum(1 for g in given if g is not None) != 1:
            raise ValueError("give exactly one of variables, saved_example_id, same_as_test_id")
        return self


class AdvancedTestSettings(Strict):
    delivery_mode: DeliveryMode = "STEP_BY_STEP"
    context_budget_tokens: Annotated[int, Field(ge=1, le=10_000_000)] | None = None
    fallback_to_step_by_step: bool = False


class ConversationTestStart(Strict):
    survey_version_id: uuid.UUID
    customer: TestCustomer
    client_request_id: uuid.UUID | None = None
    program_version_id: uuid.UUID | None = None
    advanced: AdvancedTestSettings | None = None


class Reply(Strict):
    kind: ReplyKind
    value: AnswerValue | None = None
    text: Annotated[str, StringConstraints(max_length=4000)] | None = None
    event: ReplyEvent | None = None
    preferred_time_text: Annotated[str, StringConstraints(max_length=200)] | None = None
    ref: Alias | None = None

    @model_validator(mode="after")
    def members_fit_kind(self) -> Reply:
        needs = {
            "ANSWER": "value",
            "TEXT": "text",
            "EVENT": "event",
            "CONFIRM": "value",
            "ON_FILE": "value",
        }
        member = needs.get(self.kind)
        if member is not None and getattr(self, member) is None:
            raise ValueError(f"{member} is required for this kind of reply")
        if self.kind == "ON_FILE" and not isinstance(self.value, bool):
            raise ValueError("value must be true (the answer on file) or false (another answer)")
        if self.kind == "CORRECTION" and (self.ref is None or self.value is None):
            raise ValueError("ref and value are required for a correction")
        return self


class CustomerTurn(Strict):
    turn_token: TurnToken
    reply: Reply


class TestToolCall(Strict):
    """One tool call exactly as an agent would send it, including deliberately wrong ones. Its
    shape is judged by the dispatcher, not here."""

    tool: Annotated[str, StringConstraints(max_length=64)]
    call_id: Annotated[str, StringConstraints(max_length=200)]
    turn_token: Annotated[str, StringConstraints(max_length=64)] | None = None
    args: dict[str, Any] = Field(default_factory=dict)


class EndTest(Strict):
    """Ending a test takes no member."""

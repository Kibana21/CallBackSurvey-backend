"""In-memory view of a survey (or of one library module) that the checks, the graph compiler and
the preview all work from (configuration-authoring.md §3, §5).

A survey is an ordered list of sections. A section is an inline module or a reference to an exact
library module version whose content has been looked up ("resolved"). Nothing here touches the
database, and nothing here knows any particular program.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from callbacksurvey.modules.conditions.engine import FactType

PLATFORM_LANGUAGES = ("en",)  # the platform allow-list until the language decision (OD-005)
KEY = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
LANG = re.compile(r"^[a-z]{2}$")
TOKEN = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)
TOKEN_BODY = re.compile(r"^(input:(?:/[a-z][a-z0-9_]{0,63}){1,4})(?:\|([a-z_]{1,24}))?$")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
FORMATTERS: dict[str, frozenset[str]] = {
    "date_long": frozenset({"date", "date-time"}),
    "date_short": frozenset({"date", "date-time"}),
    "amount": frozenset({"decimal", "integer"}),
    "spell_out": frozenset({"string", "enum", "integer"}),
}
ANSWER_STATUSES = ("ANSWERED", "DECLINED", "UNCLEAR", "NOT_APPLICABLE", "NOT_ASKED")
MATCH_RESULTS = ("MATCHED", "MISMATCHED", "NOT_COMPARED")
GATE_RESULTS = ("PASSED", "FAILED", "NOT_EVALUATED")
TERMINALS = ("END_UNVERIFIABLE", "END_REFUSED", "HANDOFF")
# Standard handlers and the fixed result each one ends with (state-machines.md §2). Authors
# configure wording only; they cannot remove a handler or change where it ends.
HANDLERS: tuple[tuple[str, str, str], ...] = (
    ("wrong_number", "Wrong number", "WRONG_PERSON"),
    ("callback_request", "Callback request", "CALLBACK_REQUESTED"),
    ("refusal", "Refusal", "END_REFUSED"),
    ("opt_out", "Opt-out from future calls", "END_REFUSED"),
    ("human_handoff", "Request for a person", "HANDOFF"),
    ("unsupported_language", "Unsupported language", "UNSUPPORTED_LANGUAGE"),
    ("inactivity", "No response", "UNRESPONSIVE"),
    ("max_duration", "Maximum duration reached", "TIMEOUT"),
)
# Conversation dispositions of state-machines.md §2 for the same handlers (AC-F004-059).
# Owner decision of 2 Jan 2027 (CP-04 Q4-3, confirmed 2 Jan 2027 with the Milestone 1
# authorisation): a request for a person and the time limit both end as INCOMPLETE. A handover
# never indicates failed verification. The separate end reasons are kept by the engine.
HANDLER_DISPOSITIONS = {
    "wrong_number": "WRONG_PERSON",
    "callback_request": "CALLBACK_REQUESTED",
    "refusal": "REFUSED",
    "opt_out": "REFUSED",
    "human_handoff": "INCOMPLETE",
    "unsupported_language": "UNSUPPORTED_LANGUAGE",
    "inactivity": "UNRESPONSIVE",
    "max_duration": "INCOMPLETE",
}


def as_dict(value: Any) -> dict[str, Any]:
    """The value when it is an object, otherwise an empty one (drafts may be incomplete)."""
    return value if isinstance(value, dict) else {}


def esc(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


@dataclass
class Section:
    index: int
    alias: str
    definition: dict[str, Any]  # module-definition.v1 content (inline, or the pinned version's)
    pointer: str  # the section in the survey document ("" for a module checked on its own)
    content_pointer: str | None  # where its content can be pointed at; None for a library pin
    module_code: str | None = None
    version_no: int | None = None
    module_version_id: Any = None
    content_hash: str | None = None
    extra_condition: Any = None  # the survey's own "when to include this section"
    route_overrides: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    route_override_pointers: dict[str, str] = field(default_factory=dict)

    @property
    def kind(self) -> str:
        return str(self.definition.get("kind", "STANDARD"))

    @property
    def title(self) -> str:
        return str(self.definition.get("title") or self.alias)

    @property
    def steps(self) -> list[dict[str, Any]]:
        raw = self.definition.get("steps")
        return [s for s in raw if isinstance(s, dict)] if isinstance(raw, list) else []

    def step_pointer(self, i: int, suffix: str = "") -> str:
        """Pointer of a step (or of something inside it). A pinned library module is content the
        survey does not hold, so everything inside it points at the section."""
        if self.content_pointer is None:
            return self.pointer
        return f"{self.content_pointer}/steps/{i}{suffix}"

    def routes(self, i: int) -> tuple[list[dict[str, Any]], str]:
        """The routes that apply to step `i` and where they are written."""
        step = self.steps[i]
        key = str(step.get("key"))
        if key in self.route_overrides:
            return self.route_overrides[key], self.route_override_pointers[key]
        raw = step.get("routes")
        routes = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
        return routes, self.step_pointer(i, "/routes")

    def qualified(self, key: str) -> str:
        return f"{self.alias}.{key}" if self.alias else key


def answer_type(step: dict[str, Any]) -> FactType | None:
    """The type of a question's answer as conditions see it; None for a statement."""
    t = step.get("type")
    title = step.get("title") if isinstance(step.get("title"), str) else None
    options = step.get("options")
    values = tuple(
        str(o.get("value"))
        for o in (options if isinstance(options, list) else [])
        if isinstance(o, dict)
    )
    if t == "YES_NO":
        return FactType("boolean", label=title)
    if t == "SINGLE_CHOICE":
        return FactType("enum", enum=values, label=title)
    if t == "MULTI_SELECT":
        return FactType("array", item=FactType("enum", enum=values, optional=False), label=title)
    if t == "NUMBER":
        return FactType(
            "decimal" if step.get("number_kind") == "DECIMAL" else "integer", label=title
        )
    if t == "FREE_TEXT":
        return FactType("string", label=title)
    return None


def inline_section(index: int, raw: dict[str, Any]) -> Section:
    inline = raw.get("inline")
    return Section(
        index=index,
        alias=str(raw.get("alias", "")),
        definition=inline if isinstance(inline, dict) else {},
        pointer=f"/sections/{index}",
        content_pointer=f"/sections/{index}/inline",
    )


def module_section(definition: dict[str, Any]) -> Section:
    """A library module checked on its own: one section, answers referred to by their own key."""
    return Section(index=0, alias="", definition=definition, pointer="", content_pointer="")


def spoken_texts(node: Any, pointer: str = "") -> list[tuple[str, dict[str, str]]]:
    """Every language -> text object in a document, with its pointer."""
    out: list[tuple[str, dict[str, str]]] = []
    if isinstance(node, dict):
        if (
            node
            and all(isinstance(k, str) and LANG.match(k) for k in node)
            and all(isinstance(v, str) for v in node.values())
        ):
            out.append((pointer, node))
            return out
        for key, child in node.items():
            out += spoken_texts(child, f"{pointer}/{esc(str(key))}")
    elif isinstance(node, list):
        for i, child in enumerate(node):
            out += spoken_texts(child, f"{pointer}/{i}")
    return out


def tokens(text: str) -> list[tuple[str, str | None, str | None]]:
    """(raw body, fact, formatter) for each `{{...}}` in a text; fact is None when malformed."""
    out: list[tuple[str, str | None, str | None]] = []
    for m in TOKEN.finditer(text):
        body = m.group(1)
        parsed = TOKEN_BODY.match(body)
        out.append((body, parsed.group(1), parsed.group(2)) if parsed else (body, None, None))
    return out


def unbalanced(text: str) -> bool:
    return "{{" in TOKEN.sub("", text) or "}}" in TOKEN.sub("", text)

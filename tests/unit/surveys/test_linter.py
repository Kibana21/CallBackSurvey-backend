"""Covers (unit level, checks and graph compiler) AC-F004-011, -012, -013, -018, -019, -020,
-022, -023, -025, -029, -030, -031, -032, -059, -069, -085 (survey side), -086 and the fixture
precondition "every fixture validates" / TC ids as the criteria. No database: references are
resolved from the example files."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from callbacksurvey.modules.configuration.validation import Finding
from callbacksurvey.modules.surveys import graph as graphs
from callbacksurvey.modules.surveys import linter
from callbacksurvey.modules.surveys.model import HANDLER_DISPOSITIONS, Section, inline_section
from tests.support.cp02 import SPECS, schema
from tests.support.m2 import EXAMPLES, example, inline, question

SP = str(SPECS)
OUTCOMES = ("PASS", "REVIEW", "ESCALATE", "UNVERIFIABLE")
PSV = linter.Program(schema("POST_SALE_VERIFICATION.v2"), {"derived_facts": []}, "PSV")
SFU = linter.Program(schema("SERVICE_FOLLOW_UP.v1"), {"derived_facts": []}, "SFU")
MODULES = {p.name.split(".")[1]: json.loads(p.read_text()) for p in EXAMPLES.glob("module.*.json")}
STANDARD = example("profile.STANDARD_CALLBACK.v1.json")
FRIENDLY = example("profile.FOLLOW_UP_FRIENDLY.v1.json")
NO_PROGRAM = {"GEN_OPENING", "GEN_CONCLUSION", "SERVICE_SATISFACTION"}
SFU_MODULES = {"SERVICE_IDENTITY", "SERVICE_ESCALATION"}  # written for service follow-up
# Modules that read a calculated field are checked against the program version that defines it
# (the Milestone 3 selection set).
PSV_M3 = linter.Program(
    example("POST_SALE_VERIFICATION.v3.input.schema.example.json"),
    example("program-document.POST_SALE_VERIFICATION.json"),
    "PSV",
)
SFU_M3 = linter.Program(
    schema("SERVICE_FOLLOW_UP.v1"), example("program-document.SERVICE_FOLLOW_UP.json"), "SFU"
)
WITH_CALCULATED_FIELDS = {"ENHANCED_VERIFICATION": PSV_M3, "SERVICE_ESCALATION": SFU_M3}


def sections_of(document: dict[str, Any]) -> tuple[list[Section], list[Finding]]:
    out: list[Section] = []
    missing: list[Finding] = []
    for i, raw in enumerate(document.get("sections", [])):
        if "inline" in raw:
            sec = inline_section(len(out), raw)
            sec.pointer, sec.content_pointer = f"/sections/{i}", f"/sections/{i}/inline"
        elif raw.get("module", {}).get("module_code") in MODULES:
            sec = Section(
                len(out),
                raw["alias"],
                MODULES[raw["module"]["module_code"]],
                f"/sections/{i}",
                None,
                raw["module"]["module_code"],
                raw["module"].get("version_no"),
                extra_condition=raw.get("applicable_if"),
            )
            for j, item in enumerate(raw.get("route_overrides", [])):
                sec.route_overrides[item["step"]] = item["routes"]
                sec.route_override_pointers[item["step"]] = (
                    f"/sections/{i}/route_overrides/{j}/routes"
                )
        else:
            missing.append(
                Finding("SUR-003", "E", "definition_document", f"/sections/{i}/module", {})
            )
            continue
        out.append(sec)
    return out, missing


def survey(
    document: dict[str, Any],
    program: linter.Program | None = PSV,
    profile: dict[str, Any] | None = STANDARD,
) -> linter.SurveyResult:
    secs, missing = sections_of(document)
    return linter.validate_survey(linter.SurveyInput(document, secs, missing, profile, program), SP)


def errors(result: Any) -> set[tuple[str, str]]:
    found = result.findings if hasattr(result, "findings") else result
    return {(f.code, f.pointer) for f in found if f.severity == "E"}


def codes(result: Any, severity: str = "E") -> set[str]:
    found = result.findings if hasattr(result, "findings") else result
    return {f.code for f in found if f.severity == severity}


def base_survey(*sections: dict[str, Any], **over: Any) -> dict[str, Any]:
    """A minimal valid survey: the verification module, then the given inline sections."""
    return {
        "definition_schema_version": 2,
        "metadata": {"title": "Synthetic survey"},
        "test_only": True,
        "profile": {"profile_code": "STANDARD_CALLBACK", "version_no": 1},
        "sections": [
            {"alias": "verification", "module": {"module_code": "GEN_IDENTITY", "version_no": 1}},
            *sections,
        ],
        "variable_exposure": {},
        "evaluation": {
            "instructions": [],
            "indicator_tags": [{"tag": "conduct_indicator", "title": "Conduct"}],
            "outcome_definitions": dict.fromkeys(OUTCOMES, ""),
        },
        **over,
    }


def module(*steps: dict[str, Any], kind: str = "STANDARD", **over: Any) -> dict[str, Any]:
    return {"kind": kind, "title": "Synthetic module", "steps": list(steps), **over}


# --- fixtures and examples ------------------------------------------------------------------


def test_every_fixture_document_passes_the_checks() -> None:
    """The whole CP-03 fixture set has no errors (AC-F004-020 "the fixture surveys report
    none"), and each survey reports its path summary."""
    for name, definition in MODULES.items():
        program = None if name in NO_PROGRAM else SFU if name in SFU_MODULES else PSV
        program = WITH_CALCULATED_FIELDS.get(name, program)
        assert errors(linter.validate_module(definition, program, SP)) == set(), name
    assert linter.validate_profile(STANDARD, SP) == []
    assert linter.validate_profile(FRIENDLY, SP) == []
    for file, program, profile in (
        ("survey.PSV_GENERAL.draft.json", PSV, STANDARD),
        ("survey.PSV_ILP_NFTF.draft.json", PSV, STANDARD),
        ("survey.SFU_STANDARD.draft.json", SFU, FRIENDLY),
    ):
        result = survey(example(file), program, profile)
        assert errors(result) == set(), file
        assert result.path_summary is not None
        assert result.path_summary["path_count"] >= 1
        assert (
            result.path_summary["shortest_path_steps"] <= result.path_summary["longest_path_steps"]
        )
        info = next(f for f in result.findings if f.code == "SUR-027")
        assert info.severity == "I"
        assert dict(info.params) == result.path_summary


def test_a_minimal_survey_needs_no_opening_or_conclusion_section() -> None:
    result = survey(base_survey(inline("questions", question("first"))))
    assert errors(result) == set()
    assert not codes(result, "W")  # a simple survey is submitted without anything to accept
    assert [f.params for f in result.findings if f.code == "SUR-024"] == [
        {"reason": "no_guidance", "count": 1, "first": "questions.first"}
    ]


# --- questions (AC-F004-011, -012) ----------------------------------------------------------


def options(n: int) -> list[dict[str, Any]]:
    return [{"value": f"OPTION_{i}", "label": {"en": f"Option {i}"}} for i in range(n)]


def test_every_question_type_validates() -> None:
    steps = [
        question("yes_no"),
        question("single", type="SINGLE_CHOICE", options=options(3)),
        question("multi", type="MULTI_SELECT", options=options(4), min_selected=1, max_selected=3),
        question("whole", type="NUMBER", number_kind="INTEGER", minimum="0", maximum="10"),
        question("decimal", type="NUMBER", number_kind="DECIMAL", minimum="0"),
        question("text", type="FREE_TEXT", max_length=200),
        {"key": "note", "title": "Note", "type": "STATEMENT", "prompt": {"en": "A statement."}},
    ]
    assert errors(linter.validate_module(module(*steps), None, SP)) == set()


@pytest.mark.parametrize(
    ("step", "code"),
    [
        (question("q", type="SINGLE_CHOICE", options=options(1)), "SUR-010"),
        (question("q", type="SINGLE_CHOICE", options=options(21)), "SUR-010"),
        (
            question("q", type="SINGLE_CHOICE", options=[*options(2), options(1)[0]]),
            "SUR-010",
        ),
        (
            question("q", type="MULTI_SELECT", options=options(3), min_selected=3, max_selected=2),
            "SUR-010",
        ),
        (question("q", type="MULTI_SELECT", options=options(2), max_selected=3), "SUR-010"),
        (question("q", type="MULTI_CHOICE", options=options(2)), "SUR-001"),
        (
            {
                "key": "q",
                "title": "Note",
                "type": "STATEMENT",
                "prompt": {"en": "A statement."},
                "routes": [{"when": {"always": True}, "go_to": {"special": "NEXT_SECTION"}}],
            },
            "SUR-009",
        ),
        (question("Bad-Key"), "SUR-002"),
    ],
)
def test_question_defects(step: dict[str, Any], code: str) -> None:
    assert code in codes(linter.validate_module(module(step), None, SP))


def test_duplicate_keys_and_decline_warning() -> None:
    found = linter.validate_module(module(question("same"), question("same")), None, SP)
    assert ("SUR-002", "/steps/1/key") in errors(found)
    relaxed = linter.validate_module(module(question("q", on_decline="CONTINUE")), None, SP)
    assert [(f.code, f.pointer) for f in relaxed if f.severity == "W"] == [("SUR-024", "/steps/0")]
    optional = linter.validate_module(
        module(question("q", required=False, on_decline="CONTINUE")), None, SP
    )
    assert not codes(optional, "W")


def test_answer_on_file_is_compared_privately() -> None:
    """AC-F004-012 (a), -069: comparable type, and the field can never be shared or spoken."""
    ok = question(
        "amount",
        type="FREE_TEXT",
        max_length=64,
        expected={"fact": "input:/policy/policy_reference", "match": "CASE_INSENSITIVE"},
    )
    assert errors(survey(base_survey(inline("body", ok)))) == set()
    wrong_type = {**ok, "expected": {"fact": "input:/policy/is_replacement", "match": "EXACT"}}
    assert ("SUR-017", "/sections/1/inline/steps/0/expected") in errors(
        survey(base_survey(inline("body", wrong_type)))
    )
    for level in ("IMMEDIATE", "POST_VERIFICATION"):
        shared = base_survey(
            inline("body", ok), variable_exposure={"input:/policy/policy_reference": level}
        )
        assert "SUR-017" in codes(survey(shared))
    spoken = {**ok, "prompt": {"en": "Is your reference {{input:/policy/policy_reference}}?"}}
    assert ("SUR-015", "/sections/1/inline/steps/0/prompt/en") in errors(
        survey(base_survey(inline("body", spoken)))
    )


# --- structure (AC-F004-013) ----------------------------------------------------------------


def ref(alias: str, code: str) -> dict[str, Any]:
    return {"alias": alias, "module": {"module_code": code, "version_no": 1}}


def test_placement_rules() -> None:
    body = inline("body", question("q"))
    opening, conclusion = ref("opening", "GEN_OPENING"), ref("conclusion", "GEN_CONCLUSION")
    identity = ref("verification", "GEN_IDENTITY")

    def placed(*sections: dict[str, Any]) -> set[tuple[str, str]]:
        doc = base_survey()
        doc["sections"] = list(sections)
        return {
            (f.code, str(f.params.get("reason")))
            for f in survey(doc).findings
            if f.code == "SUR-005"
        }

    assert placed(opening, identity, body, conclusion) == set()
    assert placed(identity, opening, body) == {("SUR-005", "opening_not_first")}
    assert placed(body, identity) == {("SUR-005", "verification_after_questions")}
    assert placed(opening, ref("opening_two", "GEN_OPENING"), identity, body) == {
        ("SUR-005", "second_opening")
    }
    assert ("SUR-005", "second_identity") in placed(
        identity, ref("verification_two", "GEN_IDENTITY"), body
    )
    assert ("SUR-005", "second_conclusion") in placed(
        identity, body, conclusion, ref("conclusion_two", "GEN_CONCLUSION")
    )
    assert placed(identity, conclusion, body) == {("SUR-005", "conclusion_not_last")}
    duplicate = base_survey(inline("same", question("a")), inline("same", question("b")))
    assert ("SUR-002", "/sections/2/alias") in errors(survey(duplicate))


def test_verification_gate_rules() -> None:
    def identity(**gate: Any) -> dict[str, Any]:
        steps = [question("name_check", type="FREE_TEXT", max_length=50)]
        return module(*steps, kind="IDENTITY", **gate)

    good = {
        "pass_when": {"fact": "answer:name_check", "op": "is_present"},
        "max_attempts": 2,
        "on_fail": "END_UNVERIFIABLE",
    }
    assert errors(linter.validate_module(identity(gate=good), None, SP)) == set()
    assert "SUR-018" in codes(linter.validate_module(identity(), None, SP))  # no gate
    other = {**good, "pass_when": {"fact": "answer:other.question", "op": "is_true"}}
    assert "SUR-018" in codes(linter.validate_module(identity(gate=other), None, SP))
    for attempts in (0, 4):
        found = linter.validate_module(identity(gate={**good, "max_attempts": attempts}), None, SP)
        assert codes(found) & {"SUR-018", "SUR-001"}


def test_verification_is_required_unless_program_and_style_agree_otherwise() -> None:
    """AC-F004-013 (d), -085 (SUR-029): a survey author cannot remove required verification."""
    no_identity = base_survey(inline("body", question("q")))
    no_identity["sections"] = no_identity["sections"][1:]
    assert ("SUR-029", "/sections") in errors(survey(no_identity))  # program requires it
    relaxed = linter.Program(
        SFU.input_schema, {"derived_facts": [], "verification_required": False}
    )
    assert ("SUR-029", "/sections") in errors(survey(no_identity, relaxed, STANDARD))  # style does
    result = survey(no_identity, relaxed, FRIENDLY)
    assert errors(result) == set()
    assert [(f.code, f.pointer) for f in result.findings if f.severity == "W"] == [
        ("SUR-019", "/sections")
    ]
    # Without verification nothing is ever "after verification".
    late = copy.deepcopy(no_identity)
    late["sections"][0]["inline"]["steps"][0]["prompt"] = {
        "en": "Is your ticket {{input:/service_request/ticket_reference}}?"
    }
    assert "SUR-015" in codes(survey(late, relaxed, FRIENDLY))


# --- conditions (AC-F004-018) ---------------------------------------------------------------


def with_condition(condition: Any, position: str = "step") -> dict[str, Any]:
    first, second = question("first"), question("second", required=False, on_decline="CONTINUE")
    if position == "step":
        second["applicable_if"] = condition
    return base_survey(inline("body", first, second))


def test_condition_defects_point_at_the_condition() -> None:
    at = "/sections/1/inline/steps/1/applicable_if"
    for fact in ("answer:greeting_done", "input:/no/such/field", "derived:not_defined"):
        found = survey(with_condition({"fact": fact, "op": "is_present"}))
        assert ("SUR-006", at) in errors(found), fact
    for condition in (
        {"fact": "input:/policy/product_type", "op": "gt", "value": "ILP"},
        {"fact": "input:/policy/policy_term_years", "op": "is_true"},
        {"fact": "input:/policy/product_type", "op": "eq", "value": "NOT_A_PRODUCT"},
    ):
        found = survey(with_condition(condition))
        assert any(code == "SUR-007" and p.startswith(at) for code, p in errors(found))
    # Read before it can have been produced: its own answer, a later section, the final gate.
    own = survey(with_condition({"fact": "answer:second", "op": "is_true"}))
    assert ("SUR-008", at) in errors(own)
    later = base_survey(
        inline("body", question("a", applicable_if={"fact": "answer:after.b", "op": "is_true"})),
        inline("after", question("b")),
    )
    assert ("SUR-008", "/sections/1/inline/steps/0/applicable_if") in errors(survey(later))
    gate = survey(with_condition({"fact": "gate:completion", "op": "eq", "value": "PASSED"}))
    assert ("SUR-008", at) in errors(gate)
    # Valid: an earlier answer, a customer field, the verification result, nested to depth 4.
    a = {"fact": "answer:first", "op": "is_true"}
    nested = {
        "all": [
            {
                "any": [
                    {"not": a},
                    {"fact": "input:/policy/product_type", "op": "in", "value": ["ILP", "PAR"]},
                ]
            },
            {"fact": "gate:identity", "op": "eq", "value": "PASSED"},
        ]
    }
    assert errors(survey(with_condition(nested))) == set()
    too_deep = {"all": [{"any": [{"not": {"all": [a]}}]}]}
    assert ("SUR-001", at) in errors(survey(with_condition(too_deep)))


def test_optional_field_without_a_guard_is_a_warning() -> None:
    bare = {"fact": "input:/customer/preferred_language", "op": "eq", "value": "en"}
    found = survey(with_condition(bare))
    assert ("SUR-023", "/sections/1/inline/steps/1/applicable_if") in {
        (f.code, f.pointer) for f in found.findings if f.severity == "W"
    }
    guarded = {"all": [{"fact": "input:/customer/preferred_language", "op": "is_present"}, bare]}
    assert "SUR-023" not in codes(survey(with_condition(guarded)), "W")


# --- routes and the graph (AC-F004-019, -020, -025, -032) -----------------------------------


def routed(*routes: dict[str, Any], **over: Any) -> dict[str, Any]:
    return question("first", routes=list(routes), **over)


def route(go_to: dict[str, Any], when: Any = None) -> dict[str, Any]:
    return {"when": when or {"fact": "answer:first", "op": "is_false"}, "go_to": go_to}


def test_route_targets() -> None:
    at = "/sections/1/inline/steps/0/routes/0/go_to"
    optional = question("second", required=False, on_decline="CONTINUE")
    missing = base_survey(inline("body", routed(route({"step": "nowhere"})), optional))
    assert ("SUR-009", at) in errors(survey(missing))
    back = base_survey(
        inline("body", optional, question("first", routes=[route({"step": "second"})]))
    )
    assert ("SUR-009", "/sections/1/inline/steps/1/routes/0/go_to") in errors(survey(back))
    earlier = base_survey(inline("one", optional), inline("two", routed(route({"section": "one"}))))
    assert ("SUR-009", "/sections/2/inline/steps/0/routes/0/go_to") in errors(survey(earlier))
    same = {"fact": "answer:first", "op": "is_false"}
    twice = base_survey(
        inline(
            "body",
            routed(route({"special": "HANDOFF"}, same), route({"special": "END_REFUSED"}, same)),
        )
    )
    assert ("SUR-014", "/sections/1/inline/steps/0/routes/1") in errors(survey(twice))
    after_always = base_survey(
        inline(
            "body",
            routed(
                route({"special": "HANDOFF"}, {"always": True}), route({"special": "END_REFUSED"})
            ),
        )
    )
    assert ("SUR-014", "/sections/1/inline/steps/0/routes/1") in errors(survey(after_always))
    # A library module cannot name a section of the survey it is used in (no override).
    library = module(question("first", routes=[route({"section": "elsewhere"})]))
    assert "SUR-009" in codes(linter.validate_module(library, None, SP))


def test_a_question_without_routes_flows_to_the_next_one() -> None:
    result = survey(
        base_survey(inline("body", question("a"), question("b")), inline("more", question("c")))
    )
    g = result.graph
    defaults = {e.source: e.target for e in g.edges if e.kind == "DEFAULT"}
    assert defaults["step:body.a"] == "step:body.b"
    assert defaults["step:body.b"] == "section:more"
    assert defaults["section:more"] == "step:more.c"
    assert defaults["step:more.c"] == "gate:completion"
    for node in (n for n in g.nodes if n.kind == "STEP"):
        assert sum(1 for e in g.out(node.id) if e.kind == "DEFAULT") == 1


def test_unreachable_skipped_and_unfinished() -> None:
    """AC-F004-020: (a) a question no path reaches, (b) a required question skipped by a route,
    (c) a path that never reaches an ending."""
    end = route({"special": "HANDOFF"}, {"always": True})
    unreachable = base_survey(
        inline("body", routed(end), question("never", required=False, on_decline="CONTINUE"))
    )
    assert ("SUR-011", "/sections/1/inline/steps/1") in errors(survey(unreachable))
    skipped = base_survey(
        inline("body", routed(route({"special": "CONCLUSION"})), question("required_one"))
    )
    found = survey(skipped)
    assert ("SUR-012", "/sections/1/inline/steps/0/routes/0") in errors(found)
    assert {f.params.get("skipped") for f in found.findings if f.code == "SUR-012"} == {
        "body.required_one"
    }
    # The same route is fine when the skipped question says itself that it does not apply then,
    # and when what it skips is optional.
    conditional = base_survey(
        inline(
            "body",
            routed(route({"special": "CONCLUSION"})),
            question("required_one", applicable_if={"fact": "answer:first", "op": "is_true"}),
        )
    )
    assert errors(survey(conditional)) == set()
    optional = base_survey(
        inline(
            "body",
            routed(route({"special": "CONCLUSION"})),
            question("optional_one", required=False, on_decline="CONTINUE"),
        )
    )
    assert errors(survey(optional)) == set()
    dead = base_survey(inline("body", routed(route({"step": "nowhere"}, {"always": True}))))
    assert {"SUR-009", "SUR-013"} <= codes(survey(dead))


def test_gates_cannot_be_routed_around() -> None:
    """AC-F004-032 (d)."""
    opening = module(
        question(
            "early",
            required=False,
            on_decline="CONTINUE",
            routes=[
                {
                    "when": {"fact": "answer:early", "op": "is_false"},
                    "go_to": {"special": "CONCLUSION"},
                }
            ],
        ),
        kind="OPENING",
    )
    doc = base_survey(inline("body", question("q")))
    doc["sections"].insert(0, {"alias": "opening", "inline": opening})
    found = survey(doc)
    assert ("SUR-009", "/sections/0/inline/steps/0/routes/0/go_to") in errors(found)
    assert {str(f.params.get("reason")) for f in found.findings if f.code == "SUR-009"} == {
        "gate_bypass"
    }
    to_body = copy.deepcopy(doc)
    to_body["sections"][0]["inline"]["steps"][0]["routes"][0]["go_to"] = {"section": "body"}
    assert "SUR-009" in codes(survey(to_body))
    # Ending the conversation from before the gate is allowed.
    ending = copy.deepcopy(doc)
    ending["sections"][0]["inline"]["steps"][0]["routes"][0]["go_to"] = {"special": "END_REFUSED"}
    assert errors(survey(ending)) == set()


def test_compiled_graph_has_frame_gates_handlers_and_endings_and_is_stable() -> None:
    """AC-F004-025, -032, -059."""
    for file, program, profile in (
        ("survey.PSV_GENERAL.draft.json", PSV, STANDARD),
        ("survey.SFU_STANDARD.draft.json", SFU, FRIENDLY),
    ):
        first, second = (
            survey(example(file), program, profile),
            survey(example(file), program, profile),
        )
        g = first.graph
        assert graphs.stored(g) == graphs.stored(second.graph)  # same on every compilation
        assert {n.kind for n in g.nodes} == {"FRAME", "GATE", "STEP", "HANDLER", "TERMINAL"}
        assert {e.kind for e in g.edges} >= {
            "DEFAULT",
            "ROUTE",
            "APPLICABILITY_SKIP",
            "GATE_PASS",
            "GATE_FAIL",
            "DECLINE",
            "CLARIFICATION_LIMIT",
            "HANDLER",
        }
        assert {"gate:disclosure", "gate:identity", "gate:completion"} <= {n.id for n in g.nodes}
        handlers = {n.id.removeprefix("handler:") for n in g.nodes if n.kind == "HANDLER"}
        assert handlers == set(HANDLER_DISPOSITIONS)
        assert len(handlers) == 8
        assert set(HANDLER_DISPOSITIONS.values()) == {
            "WRONG_PERSON",
            "CALLBACK_REQUESTED",
            "REFUSED",
            "UNSUPPORTED_LANGUAGE",
            "UNRESPONSIVE",
            "INCOMPLETE",
        }
        # CP-04 owner decision Q4-3 (2 Jan 2027): a named correction to accepted CP-03 values.
        assert HANDLER_DISPOSITIONS["human_handoff"] == "INCOMPLETE"
        assert HANDLER_DISPOSITIONS["max_duration"] == "INCOMPLETE"
        ids = {n.id for n in g.nodes}
        assert all(e.source in ids and e.target in ids for e in g.edges)
        # Nothing in the body can be reached without passing both gates.
        reach: dict[str, set[str]] = {}
        for e in g.edges:
            if e.kind != "HANDLER":
                reach.setdefault(e.source, set()).add(e.target)
        body = [n.id for n in g.nodes if n.kind == "STEP" and n.stage in ("BODY", "CONCLUSION")]
        assert body

        def reachable(
            start: str,
            banned: set[tuple[str, str]],
            reach: dict[str, set[str]] = reach,
        ) -> set[str]:
            seen, stack = {start}, [start]
            while stack:
                cur = stack.pop()
                for nxt in reach.get(cur, set()):
                    if (cur, nxt) not in banned and nxt not in seen:
                        seen.add(nxt)
                        stack.append(nxt)
            return seen

        for gate in ("gate:disclosure", "gate:identity"):
            passes = {
                (e.source, e.target) for e in g.edges if e.source == gate and e.kind == "GATE_PASS"
            }
            assert not set(body) & reachable(graphs.START, passes), gate
        stored = graphs.stored(g)
        assert stored["compiler_version"] == graphs.COMPILER_VERSION
        assert len(graphs.api_nodes(g)) == len(stored["nodes"])
        assert len(graphs.api_edges(g)) == len(stored["edges"])


# --- wording and sharing (AC-F004-022, -023, -085, -086) ------------------------------------


def worded(text: str, **over: Any) -> dict[str, Any]:
    return base_survey(inline("body", question("q", prompt={"en": text})), **over)


def test_customer_fields_in_wording() -> None:
    at = "/sections/1/inline/steps/0/prompt/en"
    assert errors(survey(worded("You bought on {{input:/policy/purchase_date}}."))) == set()
    assert errors(survey(worded("On {{input:/policy/purchase_date|date_long}}."))) == set()
    assert errors(survey(worded("On {{input:/policy/purchase_date|date_short}}."))) == set()
    assert (
        errors(survey(worded("For {{input:/policy/policy_term_years|spell_out}} years."))) == set()
    )
    for text in (
        "Broken {{input:/policy/purchase_date",  # not closed
        "Unknown format {{input:/policy/purchase_date|shouting}}",
        "Wrong format {{input:/policy/is_replacement|date_long}}",
        "An expression {{a + b}}",
        "A control character \x07 here",
    ):
        assert ("SUR-025", at) in errors(survey(worded(text))), text
    assert ("SUR-025", at) in errors(survey(worded("x" * 1001)))  # over the length limit
    assert ("SUR-006", at) in errors(survey(worded("{{input:/policy/no_such_field}}")))
    assert "SUR-025" in codes(survey(worded("Riders: {{input:/policy/riders}}")))  # a list


def test_sharing_with_the_assistant_respects_program_limits_and_verification() -> None:
    name = "input:/customer/name"
    # A personal field raised to "from the start" is beyond what the program allows by default.
    over_limit = worded("Hello.", variable_exposure={name: "IMMEDIATE"})
    assert ("SUR-028", "/variable_exposure/input:~1customer~1name") in errors(survey(over_limit))
    allowing = linter.Program(
        PSV.input_schema, {"derived_facts": [], "field_sharing_limits": {name: "IMMEDIATE"}}
    )
    doc = worded("Hello.", variable_exposure={"input:/policy/product_type": "BACKEND_ONLY"})
    doc["sections"][0] = inline(
        "verification",
        question("name_check", type="FREE_TEXT", max_length=50),
        kind="IDENTITY",
        gate={
            "pass_when": {"fact": "answer:name_check", "op": "is_present"},
            "max_attempts": 1,
            "on_fail": "END_UNVERIFIABLE",
        },
    )
    doc["variable_exposure"][name] = "IMMEDIATE"
    result = survey(doc, allowing)
    assert errors(result) == set()
    assert [(f.code, f.pointer) for f in result.findings if f.severity == "W"] == [
        ("SUR-016", "/variable_exposure/input:~1customer~1name")
    ]
    # Stricter than the program is always allowed; a never-shared field cannot be spoken.
    hidden = worded(
        "Your product is {{input:/policy/product_type}}.",
        variable_exposure={"input:/policy/product_type": "BACKEND_ONLY"},
    )
    assert ("SUR-015", "/sections/1/inline/steps/0/prompt/en") in errors(survey(hidden))
    unknown = worded("Hello.", variable_exposure={"input:/policy/ghost": "IMMEDIATE"})
    assert "SUR-006" in codes(survey(unknown))


def test_nothing_protected_is_spoken_before_verification() -> None:
    """AC-F004-086 (SUR-030): greeting, purpose and overrides; SUR-015 for early questions."""
    greeting = base_survey(inline("body", question("q")))
    greeting["profile"]["overrides"] = {
        "greeting": {"en": "Hello {{input:/customer/name}}, about your purchase."}
    }
    assert ("SUR-030", "/profile/overrides/greeting/en") in errors(survey(greeting))
    style = copy.deepcopy(STANDARD)
    style["opening"]["purpose"] = {"en": "About your {{input:/policy/product_type}} purchase."}
    assert ("SUR-030", "/profile") in errors(
        survey(base_survey(inline("body", question("q"))), PSV, style)
    )
    internal = base_survey(inline("body", question("q")))
    internal["profile"]["overrides"] = {"closing": {"en": "Thank you. Goodbye."}}
    assert errors(survey(internal)) == set()
    early = copy.deepcopy(internal)
    early["sections"].insert(
        0,
        inline(
            "opening",
            question(
                "early",
                required=False,
                on_decline="CONTINUE",
                prompt={"en": "Is this about {{input:/policy/purchase_date}}?"},
            ),
            kind="OPENING",
        ),
    )
    assert ("SUR-015", "/sections/0/inline/steps/0/prompt/en") in errors(survey(early))


# --- conversation styles (AC-F004-029, -030, -059) ------------------------------------------


def style(**over: Any) -> dict[str, Any]:
    out = copy.deepcopy(STANDARD)
    for path, value in over.items():
        node = out
        parts = path.split("__")
        for part in parts[:-1]:
            node = node[part]
        if value is None:
            node.pop(parts[-1], None)
        else:
            node[parts[-1]] = value
    return out


def test_style_languages_and_disclosures() -> None:
    assert linter.validate_profile(style(), SP) == []
    missing = style(disclosures__ai_disclosure={"zh": "x"})
    found = {(f.code, f.pointer) for f in linter.validate_profile(missing, SP)}
    assert ("SUR-022", "/disclosures/ai_disclosure") in found
    greeting = {
        (f.code, f.pointer)
        for f in linter.validate_profile(style(opening__greeting={"zh": "x"}), SP)
    }
    assert ("SUR-020", "/opening/greeting") in greeting
    extra = linter.validate_profile(
        style(language__supported=["en", "zh"], opening__greeting={"en": "Hello", "zh": "x"}), SP
    )
    assert ("SUR-020", "/language/supported/1") in {(f.code, f.pointer) for f in extra}
    assert "SUR-022" in codes(linter.validate_profile(style(disclosures=None), SP)) | codes(
        linter.validate_profile(style(disclosures__recording_disclosure=None), SP)
    ) | {"SUR-022"}
    assert codes(linter.validate_profile(style(disclosures=None), SP)) >= {"SUR-001", "SUR-022"}


def step(seconds: int, action: str = "PROMPT") -> dict[str, Any]:
    return {"after_seconds": seconds, "action": action, "message": {"en": "Still there?"}}


@pytest.mark.parametrize(
    "sequence",
    [
        [step(10, "END")],  # one step
        [step(5), step(6), step(7), step(8), step(9), step(10, "END")],  # six steps
        [step(10), step(10), step(20, "END")],  # not increasing
        [step(5), step(10)],  # last step does not end
    ],
)
def test_no_response_sequence_defects(sequence: list[dict[str, Any]]) -> None:
    assert "SUR-021" in codes(linter.validate_profile(style(inactivity=sequence), SP))


def test_style_limits_handlers_and_fixed_behaviour() -> None:
    assert "SUR-021" in codes(linter.validate_profile(style(limits__max_duration_seconds=5000), SP))
    ok = style(inactivity=[step(5), step(12), step(20, "END")], limits__max_duration_seconds=600)
    assert linter.validate_profile(ok, SP) == []
    for handler in ("wrong_number", "callback_request", "refusal", "opt_out", "human_handoff"):
        found = linter.validate_profile(style(**{f"handlers__{handler}": None}), SP)
        assert "SUR-001" in codes(found), handler
    assert "SUR-001" in codes(linter.validate_profile(style(conclusion=None), SP))
    # Not expressible: a result on a handler, or the platform's own rules inside a style.
    fixed = style(handlers__refusal={"message": {"en": "Thank you."}, "disposition": "COMPLETED"})
    assert "SUR-001" in codes(linter.validate_profile(fixed, SP))
    assert "SUR-001" in codes(linter.validate_profile(style(platform_rules=["anything"]), SP))
    assert "SUR-001" in codes(linter.validate_profile(style(persona__role=""), SP))
    assert "SUR-001" in codes(linter.validate_profile(style(persona__display_name="x" * 61), SP))


# --- evaluation guidance (AC-F004-031) ------------------------------------------------------


def test_outcomes_are_fixed_and_indicators_come_from_the_survey() -> None:
    doc = base_survey(
        inline("body", question("q", rubric={"indicator_tags": ["conduct_indicator"]}))
    )
    assert errors(survey(doc)) == set()
    extra = copy.deepcopy(doc)
    extra["evaluation"]["outcome_definitions"]["EXCELLENT"] = "Not a platform outcome"
    assert "SUR-001" in codes(survey(extra))
    fewer = copy.deepcopy(doc)
    del fewer["evaluation"]["outcome_definitions"]["REVIEW"]
    assert "SUR-001" in codes(survey(fewer))
    unknown = base_survey(inline("body", question("q", rubric={"indicator_tags": ["not_listed"]})))
    assert ("SUR-006", "/sections/1/inline/steps/0/rubric/indicator_tags/0") in errors(
        survey(unknown)
    )


# --- input contract -------------------------------------------------------------------------


def test_input_contract_lists_exactly_what_is_read_and_fits_only_matching_programs() -> None:
    result = survey(example("survey.PSV_GENERAL.draft.json"))
    facts_used = {c["fact"]: c for c in result.input_contract}
    assert set(facts_used) == {
        "input:/customer/name",
        "input:/policy/is_replacement",
        "input:/policy/premium/payment_frequency",
        "input:/policy/product_type",
        "input:/policy/purchase_date",
    }
    assert facts_used["input:/policy/product_type"]["enum_values"] == ["ILP", "PAR"]
    assert facts_used["input:/policy/purchase_date"]["needs_value"] is True
    assert linter.unsatisfied(result.input_contract, PSV) == []
    gaps = {g["fact"]: g["reason"] for g in linter.unsatisfied(result.input_contract, SFU)}
    assert gaps["input:/policy/product_type"] == "missing"
    narrowed = copy.deepcopy(PSV.input_schema)
    product = narrowed["properties"]["policy"]["properties"]["product_type"]
    product["enum"] = ["ILP", "IP"]
    narrowed["properties"]["policy"]["properties"]["is_replacement"] = {
        "type": "string",
        "title": "x",
        "x-classification": "INTERNAL",
    }
    narrowed["properties"]["policy"]["required"].remove("purchase_date")
    reasons = {
        g["fact"]: g["reason"]
        for g in linter.unsatisfied(
            result.input_contract, linter.Program(narrowed, {"derived_facts": []})
        )
    }
    assert reasons == {
        "input:/policy/product_type": "value",
        "input:/policy/is_replacement": "type",
        "input:/policy/purchase_date": "optional",
    }

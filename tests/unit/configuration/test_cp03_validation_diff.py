"""Covers (unit level) AC-F004-002, -003, -005, -028 (program and rule documents), AC-F004-085
(program side) and AC-F005-043 (ASN-015): the validation pipeline and the difference service.
Calculated fields (PRG-006, PRG-011) are covered in test_cp03_m2_conditions.py; rule conditions
are Milestone 3 and must block."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from callbacksurvey.modules.configuration import validation as lint
from callbacksurvey.modules.configuration.diff import diff_documents
from tests.support.cp02 import SPECS, schema

SPECS_PATH = str(SPECS)
V2 = schema("POST_SALE_VERIFICATION.v2")
SFU = schema("SERVICE_FOLLOW_UP.v1")
DOC: dict[str, Any] = {"derived_facts": []}


def run(
    input_schema: Any, document: Any = DOC, *, published: Any = None, test_only: bool = True
) -> list[lint.Finding]:
    return lint.validate_program(
        input_schema=input_schema,
        program_document=document,
        test_only=test_only,
        published_schema=published,
        specs_path=SPECS_PATH,
    )


def codes(findings: list[lint.Finding], severity: str = "E") -> set[tuple[str, str]]:
    return {(f.code, f.pointer) for f in findings if f.severity == severity}


def test_seeded_schemas_and_every_supported_construct_validate() -> None:
    for s in (V2, SFU, schema("POST_SALE_VERIFICATION.v1")):
        assert run(s) == []
    rich = copy.deepcopy(SFU)
    rich["properties"]["amount"] = {
        "type": "string",
        "title": "Amount",
        "pattern": "^[0-9]{1,9}(\\.[0-9]{1,2})?$",
        "maxLength": 12,
        "x-classification": "CONFIDENTIAL",
        "x-value-type": "decimal",
    }
    rich["properties"]["visit_date"] = {
        "type": "string",
        "title": "Visit date",
        "format": "date",
        "x-classification": "INTERNAL",
    }
    rich["properties"]["is_returning"] = {
        "type": "boolean",
        "title": "Returning customer",
        "x-classification": "INTERNAL",
    }
    assert run(rich) == []
    assert {leaf.data_pointer for leaf in lint.leaves(rich)} >= {
        "/amount",
        "/follow_up/topics/*",
        "/customer/display_name",
    }


def _defects() -> list[tuple[str, dict[str, Any], str, str]]:
    out = []

    def variant(label: str, code: str, pointer: str, edit: Any) -> None:
        s = copy.deepcopy(SFU)
        edit(s["properties"])
        out.append((label, s, code, pointer))

    leaf = {"type": "string", "title": "X", "maxLength": 5, "x-classification": "INTERNAL"}
    variant(
        "remote ref",
        "PRG-001",
        "/properties/x",
        lambda p: p.update(x={"$ref": "https://e.invalid/x"}),
    )
    variant(
        "number type", "PRG-001", "/properties/x", lambda p: p.update(x={**leaf, "type": "number"})
    )
    variant(
        "array without maxItems",
        "PRG-001",
        "/properties/x",
        lambda p: p.update(x={"type": "array", "title": "X", "items": leaf}),
    )
    variant(
        "no title",
        "PRG-002",
        "/properties/x",
        lambda p: p.update(x={k: v for k, v in leaf.items() if k != "title"}),
    )
    variant(
        "no classification",
        "PRG-002",
        "/properties/x",
        lambda p: p.update(x={k: v for k, v in leaf.items() if k != "x-classification"}),
    )
    variant(
        "sensitive",
        "PRG-003",
        "/properties/x/x-classification",
        lambda p: p.update(x={**leaf, "x-classification": "SENSITIVE_PII"}),
    )
    variant(
        "length order",
        "PRG-004",
        "/properties/x/minLength",
        lambda p: p.update(x={**leaf, "minLength": 9}),
    )
    variant(
        "duplicate enum",
        "PRG-004",
        "/properties/x/enum",
        lambda p: p.update(x={**leaf, "enum": ["A", "A"]}),
    )
    variant(
        "bad pattern",
        "PRG-004",
        "/properties/x/pattern",
        lambda p: p.update(x={**leaf, "pattern": "([a-z"}),
    )
    variant(
        "decimal on integer",
        "PRG-005",
        "/properties/x/x-value-type",
        lambda p: p.update(
            x={
                "type": "integer",
                "title": "X",
                "x-classification": "INTERNAL",
                "x-value-type": "decimal",
            }
        ),
    )
    variant(
        "decimal pattern admits letters",
        "PRG-005",
        "/properties/x/x-value-type",
        lambda p: p.update(x={**leaf, "pattern": "^[a-z0-9.]+$", "x-value-type": "decimal"}),
    )
    return out


@pytest.mark.parametrize(
    ("label", "defective", "code", "pointer"),
    _defects(),
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_program_schema_defects(
    label: str, defective: dict[str, Any], code: str, pointer: str
) -> None:
    found = codes(run(defective))
    assert any(c == code and p.startswith(pointer) for c, p in found), (label, found)


def test_required_names_a_missing_field_and_test_only_is_mandatory() -> None:
    s = copy.deepcopy(SFU)
    s["required"] = [*s["required"], "nope"]
    assert ("PRG-004", f"/required/{len(s['required']) - 1}") in codes(run(s))
    assert ("PRG-012", "") in codes(run(SFU, test_only=False))


def test_compatibility_report() -> None:
    new = copy.deepcopy(SFU)
    del new["properties"]["campaign_code"]
    new["required"].remove("campaign_code")
    request = new["properties"]["service_request"]
    request["properties"]["category"]["enum"] = ["BILLING"]
    request["properties"]["channel"]["x-classification"] = "INTERNAL"
    request["required"].append("channel")
    found = run(new, published=SFU)
    assert not codes(found)
    changes = {(f.code, f.params.get("change")) for f in found}
    assert changes == {
        ("PRG-007", "field_removed"),
        ("PRG-007", "enum_narrowed"),
        ("PRG-007", "optional_to_required"),
        ("PRG-008", None),
    }
    # Adding an optional field, or widening an enum, is compatible.
    wider = copy.deepcopy(SFU)
    wider["properties"]["service_request"]["properties"]["category"]["enum"].append("OTHER")
    wider["properties"]["note_code"] = {
        "type": "string",
        "title": "Note code",
        "maxLength": 8,
        "x-classification": "INTERNAL",
    }
    assert run(wider, published=SFU) == []


def test_program_document_limits_and_calculated_fields() -> None:
    ok = {
        "derived_facts": [],
        "verification_required": False,
        "field_sharing_limits": {"input:/campaign_code": "IMMEDIATE"},
    }
    assert run(SFU, ok) == []
    assert ("PRG-001", "/verification_required") in codes(
        run(SFU, {**ok, "verification_required": "no"})
    )
    assert ("PRG-001", "/field_sharing_limits/input:~1campaign_code") in codes(
        run(SFU, {**ok, "field_sharing_limits": {"input:/campaign_code": "EVERYONE"}})
    )
    assert ("PRG-004", "/field_sharing_limits/input:~1unknown") in codes(
        run(SFU, {**ok, "field_sharing_limits": {"input:/unknown": "IMMEDIATE"}})
    )
    assert ("PRG-001", "") in codes(run(SFU, {}))  # derived_facts is required
    assert ("PRG-001", "") in codes(run(SFU, {**ok, "test_only": False}))  # no writable flag
    fact = {
        "name": "risk_tier",
        "title": "Risk tier",
        "values": ["LOW", "HIGH"],
        "rows": [],
        "default": "LOW",
        "x-classification": "CONFIDENTIAL",
    }
    # Calculated fields are supported from Milestone 2 (details: test_cp03_m2_conditions.py).
    assert run(SFU, {"derived_facts": [fact]}) == []
    assert ("PRG-006", "/derived_facts/0/default") in codes(
        run(SFU, {"derived_facts": [{**fact, "default": "MEDIUM"}]})
    )


def rules(
    document: Any, executable: frozenset[str] = frozenset(), version: int = 1
) -> list[lint.Finding]:
    return lint.validate_rule_set(
        lint.RuleSetInput(
            rule_document=document,
            rule_schema_version=version,
            executable_survey_codes=executable,
            specs_path=SPECS_PATH,
        )
    )


def test_version_1_rule_documents() -> None:
    doc = {"allowed_survey_codes": ["A_SURVEY", "B_SURVEY"], "default_survey_code": "A_SURVEY"}
    assert rules(doc, frozenset({"A_SURVEY", "B_SURVEY"})) == []
    # A selectable survey without a live executable version warns; it never blocks (F-12).
    found = rules(doc, frozenset({"A_SURVEY"}))
    assert [(f.code, f.severity, f.pointer) for f in found] == [
        ("ASN-015", "W", "/allowed_survey_codes/1")
    ]
    assert found[0].params == {"survey_code": "B_SURVEY", "state": "not_live"}
    placeholder = lint.validate_rule_set(
        lint.RuleSetInput(
            rule_document=doc,
            rule_schema_version=1,
            executable_survey_codes=frozenset({"A_SURVEY"}),
            placeholder_survey_codes=frozenset({"B_SURVEY"}),
            specs_path=SPECS_PATH,
        )
    )
    assert placeholder[0].params == {"survey_code": "B_SURVEY", "state": "placeholder"}
    assert codes(rules({**doc, "default_survey_code": "C_SURVEY"})) == {
        ("ASN-004", "/default_survey_code")
    }
    assert [f.code for f in rules({"allowed_survey_codes": [], "default_survey_code": None})] == [
        "ASN-008"
    ]
    assert codes(rules({"allowed_survey_codes": "A"})) >= {("ASN-001", "/allowed_survey_codes")}
    # A version-2 document (rules and conditions, Milestone 3) is checked against its own
    # schema: one that leaves out a required part is refused (details: test_m3_rules.py).
    v2 = {"allowed_survey_codes": [], "rules": [], "default": {"action": "PENDING"}}
    assert codes(rules(v2)) == {("ASN-001", "")}


def test_report_and_acknowledgement() -> None:
    found = rules({"allowed_survey_codes": ["A_SURVEY"], "default_survey_code": None})
    report = lint.report(found, frozenset({("ASN-015", "/allowed_survey_codes/0")}))
    assert (report["error_count"], report["warning_count"], report["submittable"]) == (0, 2, True)
    assert [f["acknowledged"] for f in report["findings"]] == [True, False]
    left = lint.unacknowledged(found, frozenset({("ASN-015", "/allowed_survey_codes/0")}))
    assert [f.code for f in left] == ["ASN-008"]


def test_difference_service() -> None:
    after = copy.deepcopy(SFU)
    after["properties"]["contact_window"] = {
        "type": "string",
        "title": "Contact window",
        "maxLength": 9,
        "x-classification": "INTERNAL",
    }
    after["properties"]["campaign_code"]["maxLength"] = 40
    del after["properties"]["follow_up"]["properties"]["previous_score"]
    entries, summary, truncated, digest = diff_documents(
        {"input_schema": SFU, "program_document": DOC},
        {"input_schema": after, "program_document": DOC},
    )
    assert summary == {"added": 1, "changed": 1, "removed": 1}
    assert truncated is False
    by_pointer = {e["pointer"]: e for e in entries}
    assert by_pointer["/properties/contact_window"]["change"] == "ADDED"
    assert by_pointer["/properties/contact_window"]["label"] == "Contact window"
    changed = by_pointer["/properties/campaign_code/maxLength"]
    assert (changed["before"], changed["after"]) == (32, 40)
    assert by_pointer["/properties/follow_up/properties/previous_score"]["change"] == "REMOVED"
    # Mirror image in the other direction; identical documents have no entries; stable hash.
    _e, reverse, _t, _h = diff_documents(
        {"input_schema": after, "program_document": DOC},
        {"input_schema": SFU, "program_document": DOC},
    )
    assert reverse == {"added": 1, "changed": 1, "removed": 1}
    same = diff_documents({"rule_document": DOC}, {"rule_document": DOC})
    assert same[0] == []
    assert same[1] == {"added": 0, "changed": 0, "removed": 0}
    assert (
        digest
        == diff_documents(
            {"input_schema": SFU, "program_document": DOC},
            {"input_schema": after, "program_document": DOC},
        )[3]
    )
    first, _s, _t, _h = diff_documents(None, {"rule_document": {"allowed_survey_codes": []}})
    assert [(e["pointer"], e["change"]) for e in first] == [("/allowed_survey_codes", "ADDED")]

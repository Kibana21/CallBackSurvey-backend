"""Covers AC-F002-005, -024, -025, -026 (unit level) / TC-F002-005, -024, -025:
supported-subset meta-schema, validator pointers/codes, masking, no network access."""

from __future__ import annotations

import copy
import socket
from typing import Any

import pytest

from callbacksurvey.modules.configuration.schema import (
    ConfigSchemaInvalidError,
    classification_map,
    context_fields,
    masked_projection,
    summary_fields,
    validate_program_schema,
    validate_rule_document,
    validate_variables,
)
from tests.support.cp02 import SPECS, follow_up, insurance, schema

V1 = schema("POST_SALE_VERIFICATION.v1")
SFU = schema("SERVICE_FOLLOW_UP.v1")


def _mutations() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    n = copy.deepcopy(V1)
    del n["properties"]["selected_client"]["x-classification"]
    out["unclassified leaf"] = n
    n = copy.deepcopy(V1)
    n["properties"]["selected_client"]["x-classification"] = "SECRET"
    out["unknown classification"] = n
    n = copy.deepcopy(V1)
    n["properties"]["x"] = {"$ref": "https://example.invalid/x.json"}
    out["remote ref"] = n
    n = copy.deepcopy(V1)
    n["properties"]["x"] = {"type": "number", "title": "X", "x-classification": "INTERNAL"}
    out["number"] = n
    n = copy.deepcopy(V1)
    n["properties"]["x"] = {"type": "string", "title": "X", "x-classification": "INTERNAL"}
    out["unbounded string"] = n
    n = copy.deepcopy(V1)
    n["properties"]["x"] = {
        "type": "array",
        "title": "X",
        "items": {"type": "boolean", "title": "I", "x-classification": "INTERNAL"},
    }
    out["array without maxItems"] = n
    n = copy.deepcopy(V1)
    n["properties"]["policy"]["properties"]["premium"]["properties"]["deep"] = {
        "type": "object",
        "title": "D",
        "additionalProperties": False,
        "properties": {"b": {"type": "boolean", "title": "B", "x-classification": "INTERNAL"}},
    }
    out["fourth nesting level"] = n
    n = copy.deepcopy(V1)
    n["properties"]["x"] = {"oneOf": [{"type": "string"}]}
    out["composition"] = n
    n = copy.deepcopy(V1)
    n["additionalProperties"] = True
    out["open object"] = n
    n = copy.deepcopy(V1)
    n["properties"]["dob"] = {
        "type": "string",
        "title": "DOB",
        "format": "date",
        "x-classification": "SENSITIVE_PII",
    }
    out["sensitive pii in CP-02"] = n
    return out


@pytest.mark.parametrize("label", sorted(_mutations()))
def test_unsupported_schemas_refused(label: str) -> None:
    with pytest.raises(ConfigSchemaInvalidError):
        validate_program_schema(_mutations()[label], str(SPECS))


def test_seeded_schemas_accepted() -> None:
    for name in ("POST_SALE_VERIFICATION.v1", "POST_SALE_VERIFICATION.v2", "SERVICE_FOLLOW_UP.v1"):
        validate_program_schema(schema(name), str(SPECS))


def test_rule_document_validation() -> None:
    validate_rule_document(
        {"allowed_survey_codes": ["A"], "default_survey_code": "A"}, 1, str(SPECS)
    )
    with pytest.raises(ConfigSchemaInvalidError):
        validate_rule_document(
            {"allowed_survey_codes": ["A"], "default_survey_code": "B"}, 1, str(SPECS)
        )
    with pytest.raises(ConfigSchemaInvalidError):
        validate_rule_document({"allowed_survey_codes": []}, 1, str(SPECS))
    with pytest.raises(ConfigSchemaInvalidError):
        validate_rule_document(
            {"allowed_survey_codes": [], "default_survey_code": None}, 9, str(SPECS)
        )


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda v: v.pop("selected_client"), ("/variables/selected_client", "required")),
        (lambda v: v["customer"].pop("name"), ("/variables/customer/name", "required")),
        (lambda v: v["customer"].update(name=""), ("/variables/customer/name", "min_length")),
        (
            lambda v: v["customer"].update(name="x" * 101),
            ("/variables/customer/name", "max_length"),
        ),
        (
            lambda v: v["policy"].update(policy_term_years=0),
            ("/variables/policy/policy_term_years", "minimum"),
        ),
        (
            lambda v: v["policy"].update(policy_term_years=20.5),
            ("/variables/policy/policy_term_years", "type"),
        ),
        (
            lambda v: v["policy"].update(is_replacement="no"),
            ("/variables/policy/is_replacement", "type"),
        ),
        (
            lambda v: v["policy"]["premium"].update(amount="8.000"),
            ("/variables/policy/premium/amount", "pattern"),
        ),
        (
            lambda v: v["policy"]["premium"].update(currency="USD"),
            ("/variables/policy/premium/currency", "enum"),
        ),
        (
            lambda v: v["policy"].update(purchase_date="2026-13-01"),
            ("/variables/policy/purchase_date", "format"),
        ),
        (
            lambda v: v["policy"].update(purchase_date="01/12/2026"),
            ("/variables/policy/purchase_date", "format"),
        ),
        (lambda v: v["customer"].update(email="a"), ("/variables/customer/email", "unknown_field")),
        (lambda v: v.update(x=1), ("/variables/x", "unknown_field")),
    ],
)
def test_validator_pointers_and_codes(mutate: Any, expected: tuple[str, str]) -> None:
    variables = insurance()["variables"]
    mutate(variables)
    errors = validate_variables(V1, variables)
    assert {"pointer": expected[0], "code": expected[1]} in errors
    assert all(set(e) == {"pointer", "code"} for e in errors)


def test_valid_documents_and_no_coercion() -> None:
    assert validate_variables(V1, insurance()["variables"]) == []
    assert validate_variables(SFU, follow_up()["variables"]) == []
    v = insurance()["variables"]
    v["policy"]["premium"]["amount"] = 800  # numbers are never coerced into decimal strings
    assert {"pointer": "/variables/policy/premium/amount", "code": "type"} in validate_variables(
        V1, v
    )


def test_validation_never_opens_a_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a: Any, **_k: Any) -> None:
        raise AssertionError("network access attempted during validation")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    validate_variables(V1, insurance()["variables"])
    with pytest.raises(ConfigSchemaInvalidError):
        validate_program_schema(_mutations()["remote ref"], str(SPECS))


def test_masked_projection_holds_only_internal_values() -> None:
    """AC-F002-026 (unit): non-INTERNAL leaves are masked; INTERNAL kept."""
    ins = masked_projection(V1, insurance()["variables"])
    assert "Synthetic Test Customer" not in str(ins)
    assert ins["policy"]["premium"]["amount"] == {"masked": True}
    sfu = masked_projection(SFU, follow_up()["variables"])
    assert sfu["campaign_code"] == "SYN_DEC_FOLLOWUP"
    assert sfu["follow_up"]["topics"] == {"masked": True}
    fields = summary_fields(SFU, sfu)
    clear = [f for f in fields if not f["masked"]]
    assert [f["pointer"] for f in clear] == ["/campaign_code"]
    assert all("value" not in f for f in fields if f["masked"])


def test_classification_map_and_context_fields() -> None:
    cmap = classification_map(schema("POST_SALE_VERIFICATION.v2"))
    assert cmap["/customer/name"] == "PII"
    assert cmap["/policy/riders/*/rider_code"] == "CONFIDENTIAL"
    v2_doc = insurance()["variables"]
    v2_doc["policy"]["riders"] = [{"rider_code": "R1"}, {"rider_code": "R2", "sum_assured": "1.00"}]
    fields = context_fields(schema("POST_SALE_VERIFICATION.v2"), v2_doc)
    pointers = [f["pointer"] for f in fields]
    assert "/policy/riders/1/sum_assured" in pointers
    assert all(not isinstance(f["value"], dict | list) for f in fields)

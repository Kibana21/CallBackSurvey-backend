"""Program input schema handling (ADR-017; 04-contracts/program-schemas/).

- Schemas must satisfy the closed supported subset (program-input.meta.schema.json, read from the
  configured specs path; never copied into this repository).
- Validation of `variables`: JSON Schema 2020-12, no remote retrieval (empty registry), no
  coercion, no defaults, format checks for `date` and `date-time` only. Errors are JSON Pointers
  with codes, never values.
- Masked projection and labelled fields are derived from the schema's `x-classification`.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import rfc8785
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError
from referencing import Registry

CLASS_ORDER = {"INTERNAL": 0, "CONFIDENTIAL": 1, "PII": 2, "SENSITIVE_PII": 3}
MASKED: dict[str, bool] = {"masked": True}
META_SCHEMA_RELATIVE = "04-contracts/program-schemas/program-input.meta.schema.json"
RULE_SCHEMA_RELATIVE = "04-contracts/program-schemas/assignment-rule-document.v{n}.schema.json"
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_TIME = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})$", re.IGNORECASE
)
CODES = {
    "type": "type",
    "enum": "enum",
    "pattern": "pattern",
    "format": "format",
    "minLength": "min_length",
    "maxLength": "max_length",
    "minimum": "minimum",
    "maximum": "maximum",
    "minItems": "min_items",
    "maxItems": "max_items",
    "uniqueItems": "unique_items",
    "minProperties": "min_properties",
    "maxProperties": "max_properties",
}


class ConfigSchemaInvalidError(ValueError):
    """CONFIG_SCHEMA_INVALID: a configuration document is outside its schema (AC-F002-024)."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"CONFIG_SCHEMA_INVALID: {reason}")
        self.reason = reason


def sha256_jcs(value: Any) -> str:
    return hashlib.sha256(rfc8785.dumps(value)).hexdigest()


def _format_checker() -> FormatChecker:
    checker = FormatChecker(formats=())

    def _is_date(value: object) -> bool:
        if not isinstance(value, str):
            return True
        if not _DATE.fullmatch(value):
            return False
        try:
            date.fromisoformat(value)
        except ValueError:
            return False
        return True

    def _is_date_time(value: object) -> bool:
        if not isinstance(value, str):
            return True
        if not _DATE_TIME.fullmatch(value):
            return False
        try:
            datetime.fromisoformat(value.replace("z", "Z").replace("Z", "+00:00"))
        except ValueError:
            return False
        return True

    checker.checks("date")(_is_date)
    checker.checks("date-time")(_is_date_time)
    return checker


FORMAT_CHECKER = _format_checker()
EMPTY_REGISTRY: Registry[Any] = Registry()  # nothing resolvable; nothing is ever retrieved


@lru_cache(maxsize=8)
def _load_json(path: str) -> dict[str, Any]:
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict):
        raise ConfigSchemaInvalidError("schema file is not an object")
    return data


def meta_schema(specs_path: str) -> dict[str, Any]:
    return _load_json(str(Path(specs_path) / META_SCHEMA_RELATIVE))


def rule_schema(specs_path: str, version: int) -> dict[str, Any]:
    return _load_json(str(Path(specs_path) / RULE_SCHEMA_RELATIVE.format(n=version)))


def ordered_schema(schema: Any, field_order: Any) -> Any:
    """The schema with every `properties` object in the author's order.

    PostgreSQL JSONB does not keep property order, so the order business users choose is stored
    explicitly in `program_document.field_order` (group data pointer -> field names; the root
    group is the empty pointer) and applied here whenever a schema is served. Fields that the
    list does not name follow in stored order; names it lists that do not exist are ignored.
    Technical field names, hashes and validation are unaffected (RFC 8785 sorts keys).
    """
    if not isinstance(field_order, dict) or not field_order:
        return schema

    def walk(node: Any, pointer: str) -> Any:
        if not isinstance(node, dict):
            return node
        t = node.get("type")
        if t == "array":
            return {**node, "items": walk(node.get("items"), f"{pointer}/*")}
        props = node.get("properties")
        if t != "object" or not isinstance(props, dict):
            return node
        wanted = field_order.get(pointer)
        names = [n for n in wanted if n in props] if isinstance(wanted, list) else []
        names += [n for n in props if n not in names]
        return {**node, "properties": {n: walk(props[n], f"{pointer}/{n}") for n in names}}

    return walk(schema, "")


def _leaves(
    schema: dict[str, Any], prefix: str = ""
) -> list[tuple[str, dict[str, Any], str | None]]:
    """(pointer, node, array_kind) for every leaf. array_kind marks array members."""
    out: list[tuple[str, dict[str, Any], str | None]] = []
    t = schema.get("type")
    if t == "object":
        for key, node in schema["properties"].items():
            out += _leaves(node, f"{prefix}/{key}")
    elif t == "array":
        items = schema["items"]
        if items.get("type") == "object":
            for key, node in items["properties"].items():
                out.append((f"{prefix}/*/{key}", node, "object"))
        else:
            out.append((f"{prefix}/*", items, "scalar"))
    else:
        out.append((prefix, schema, None))
    return out


def classification_map(schema: dict[str, Any]) -> dict[str, str]:
    """Pointer (with `*` for array members) -> classification."""
    return {p: str(node["x-classification"]) for p, node, _ in _leaves(schema)}


def validate_program_schema(
    schema: dict[str, Any], specs_path: str, *, allow_sensitive: bool = False
) -> None:
    """Refuse schemas outside the supported subset, and SENSITIVE_PII in CP-02 (register rule 3)."""
    meta = meta_schema(specs_path)
    errors = list(Draft202012Validator(meta, registry=EMPTY_REGISTRY).iter_errors(schema))
    if errors:
        raise ConfigSchemaInvalidError("schema outside the supported subset")
    Draft202012Validator.check_schema(schema)
    if not allow_sensitive and "SENSITIVE_PII" in classification_map(schema).values():
        raise ConfigSchemaInvalidError("SENSITIVE_PII fields are not permitted in CP-02")


def validate_rule_document(document: dict[str, Any], version: int, specs_path: str) -> None:
    try:
        schema = rule_schema(specs_path, version)
    except FileNotFoundError:
        raise ConfigSchemaInvalidError("unsupported rule schema version") from None
    if list(Draft202012Validator(schema, registry=EMPTY_REGISTRY).iter_errors(document)):
        raise ConfigSchemaInvalidError("rule document outside its schema")
    default = document.get("default_survey_code")
    if default is not None and default not in document["allowed_survey_codes"]:
        raise ConfigSchemaInvalidError("default survey is not in the allow-list")


def _escape(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _pointer(base: str, path: Any) -> str:
    return base + "".join("/" + _escape(str(p)) for p in path)


def _error_items(err: ValidationError, base: str) -> list[dict[str, str]]:
    if err.validator == "required":
        missing = [
            k
            for k in err.validator_value
            if isinstance(err.instance, dict) and k not in err.instance
        ]
        return [
            {"pointer": _pointer(base, [*err.absolute_path, k]), "code": "required"}
            for k in missing
        ]
    if err.validator == "additionalProperties":
        allowed = set(err.schema.get("properties", {}))
        extra = (
            [k for k in err.instance if k not in allowed] if isinstance(err.instance, dict) else []
        )
        return [
            {"pointer": _pointer(base, [*err.absolute_path, k]), "code": "unknown_field"}
            for k in extra
        ]
    return [
        {
            "pointer": _pointer(base, err.absolute_path),
            "code": CODES.get(str(err.validator), "invalid"),
        }
    ]


def validate_variables(
    schema: dict[str, Any], variables: Any, base: str = "/variables"
) -> list[dict[str, str]]:
    validator = Draft202012Validator(schema, registry=EMPTY_REGISTRY, format_checker=FORMAT_CHECKER)
    items: list[dict[str, str]] = []
    for err in sorted(
        validator.iter_errors(variables), key=lambda e: list(map(str, e.absolute_path))
    ):
        items += _error_items(err, base)
    seen: set[tuple[str, str]] = set()
    unique = []
    for it in items:
        key = (it["pointer"], it["code"])
        if key not in seen:
            seen.add(key)
            unique.append(it)
    return unique[:100]


def _max_class(classes: list[str]) -> str:
    return max(classes, key=lambda c: CLASS_ORDER[c]) if classes else "INTERNAL"


def masked_projection(schema: dict[str, Any], document: Any) -> Any:
    """Structure-preserving projection: INTERNAL leaves in clear, everything else masked."""
    t = schema.get("type")
    if t == "object" and isinstance(document, dict):
        props = schema["properties"]
        return {k: masked_projection(props[k], v) for k, v in document.items() if k in props}
    if t == "array":
        classes = [str(n["x-classification"]) for _, n, _ in _leaves(schema)]
        return document if _max_class(classes) == "INTERNAL" else dict(MASKED)
    return document if schema.get("x-classification") == "INTERNAL" else dict(MASKED)


def summary_fields(schema: dict[str, Any], masked: Any, prefix: str = "") -> list[dict[str, Any]]:
    """Labelled fields for `ContextSummary`, from the stored masked projection (no decryption)."""
    out: list[dict[str, Any]] = []
    t = schema.get("type")
    if t == "object" and isinstance(masked, dict):
        for key, node in schema["properties"].items():
            if key in masked:
                out += summary_fields(node, masked[key], f"{prefix}/{key}")
        return out
    if t == "array":
        cls = _max_class([str(n["x-classification"]) for _, n, _ in _leaves(schema)])
    else:
        cls = str(schema["x-classification"])
    if isinstance(masked, dict) and masked == MASKED and cls != "INTERNAL":
        out.append(
            {"pointer": prefix, "label": schema["title"], "classification": cls, "masked": True}
        )
    else:
        out.append(
            {
                "pointer": prefix,
                "label": schema["title"],
                "classification": cls,
                "masked": False,
                "value": masked,
            }
        )
    return out


def context_fields(schema: dict[str, Any], document: Any, prefix: str = "") -> list[dict[str, Any]]:
    """Labelled leaf values for `CaseContext` (authorised, audited reads only)."""
    out: list[dict[str, Any]] = []
    t = schema.get("type")
    if t == "object" and isinstance(document, dict):
        for key, node in schema["properties"].items():
            if key in document:
                out += context_fields(node, document[key], f"{prefix}/{key}")
    elif t == "array" and isinstance(document, list):
        for i, item in enumerate(document):
            out += context_fields(schema["items"], item, f"{prefix}/{i}")
    else:
        out.append(
            {
                "pointer": prefix,
                "label": schema["title"],
                "classification": schema["x-classification"],
                "value": document,
            }
        )
    return out

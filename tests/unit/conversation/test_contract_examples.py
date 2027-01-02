"""The examples kept beside the contract (`04-contracts/examples/cp04/`) are real output and
valid (CP-04 Milestone 2 closure item M2-F8; AC-F006-002, 040 for the example documents).

The hand-written examples of the planning package were replaced by generated ones. This test is
the contract validation that used to be a one-off script: every file named in the manifest is
validated against its schema, every tool-call example against the tool's input schema, the
result envelope and the directive definition, and every file must equal what the compiler, the
context builder and the engine produce now (`make examples-cp04` regenerates them)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import jsonschema
from referencing import Registry, Resource

from tests.support import cp04

EXAMPLES = cp04.CONTRACTS / "examples" / "cp04"
SCHEMAS = cp04.CONTRACTS / "conversation-schemas"
MANIFEST = json.loads((EXAMPLES / "manifest.json").read_text())


def _generated() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[3] / "scripts" / "generate_cp04_m2_examples.py"
    spec = importlib.util.spec_from_file_location("generate_cp04_examples", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    items: dict[str, Any] = module.contract_examples()
    return items


def _validator(schema: dict[str, Any], root: dict[str, Any] | None = None) -> Any:
    """A validator that can follow the references between the contract's own schemas."""
    condition = cp04.load(cp04.CONTRACTS / "survey-schemas" / "condition.v1.schema.json")
    resources = [(condition["$id"], Resource.from_contents(condition))]
    if root is not None:
        resources.append((root["$id"], Resource.from_contents(root)))
        schema = {"$schema": root.get("$schema"), "$ref": root["$id"] + schema["$ref"]}
    return jsonschema.Draft202012Validator(
        schema,
        registry=Registry().with_resources(resources),
        format_checker=jsonschema.FormatChecker(),
    )


def test_every_contract_example_is_generated_and_valid() -> None:
    generated = _generated()
    listed = {entry["file"] for entry in MANIFEST}
    on_disk = {p.name for p in EXAMPLES.iterdir()} - {"manifest.json"}
    assert listed | {"prompt-examples.SFU_STANDARD.md"} == on_disk == set(generated)
    context_schema = json.loads((SCHEMAS / "conversation-context.v1.schema.json").read_text())
    tools = json.loads((SCHEMAS / "conversation-tools.v1.json").read_text())
    checked = 0
    for entry in MANIFEST:
        text = (EXAMPLES / entry["file"]).read_text()
        document = json.loads(text)
        # As generated: nobody edited it, and it is what the code produces today.
        assert document == json.loads(json.dumps(generated[entry["file"]])), entry["file"]
        if entry["file"] == "tool-calls.example.json":
            continue
        schema = json.loads((cp04.CONTRACTS / entry["schema"]).read_text())
        _validator(schema).validate(document)
        checked += 1
    assert checked == 8
    by_name = {t["name"]: t for t in tools["tools"]}
    directive = {"$ref": "#/$defs/directive"}
    calls = json.loads((EXAMPLES / "tool-calls.example.json").read_text())["examples"]
    assert len(calls) >= 7
    for call in calls:
        jsonschema.Draft202012Validator(by_name[call["tool"]]["input_schema"]).validate(
            call["request"]
        )
        jsonschema.Draft202012Validator(tools["result_schema"]).validate(call["response"])
        _validator(directive, context_schema).validate(call["response"]["directive"])
    results = {(c["response"]["result"], c["response"].get("error_code")) for c in calls}
    assert ("ACCEPTED", None) in results
    assert {
        "STALE_STATE",
        "WRONG_STATE",
        "INVALID_ANSWER",
        "COMPLETION_REQUIREMENTS_OUTSTANDING",
        "RUN_ENDED",
    } <= {code for _result, code in results}
    prompt = (EXAMPLES / "prompt-examples.SFU_STANDARD.md").read_text()
    assert prompt == generated["prompt-examples.SFU_STANDARD.md"]


def test_no_example_holds_a_customer_value_before_verification_or_a_canonical_id() -> None:
    """The generated examples obey the same rules the contexts are tested for."""
    for name in (
        "context.step-by-step.session-start.example.json",
        "context.full-workflow.session-start.example.json",
        "context.hybrid.session-start.example.json",
    ):
        text = (EXAMPLES / name).read_text()
        for value in ("Nur Aisyah", "SR-204518", "step:", "section:", "gate:"):
            assert value not in text, (name, value)
    canonical = (EXAMPLES / "workflow-snapshot.SFU_STANDARD.example.json").read_text()
    assert "Nur Aisyah" not in canonical  # configuration only: no customer value
    assert "SR-204518" not in canonical

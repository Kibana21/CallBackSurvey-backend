"""Covers AC-F006-020..026, 062 (the part that needs no database) and 063 (canonical side):
TC-F006-020..026. The Conversation Snapshot Compiler on every synthetic survey fixture, read
from the specs exactly as the fixture loader publishes them."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from callbacksurvey.modules.conversation import snapshot as snapshots
from callbacksurvey.modules.surveys import graph as graphs
from tests.support import cp04

SURVEYS = sorted(cp04.SURVEYS)
DERIVED = {"handler:not_available", "end:NOT_AVAILABLE"}
SCHEMAS = cp04.CONTRACTS / "conversation-schemas"
BACKEND = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def validator() -> Draft202012Validator:
    schema = cp04.load(SCHEMAS / "workflow-snapshot.v1.schema.json")
    condition = cp04.load(cp04.CONTRACTS / "survey-schemas" / "condition.v1.schema.json")
    registry = Registry().with_resources(
        [(s["$id"], Resource.from_contents(s)) for s in (schema, condition)]
    )
    return Draft202012Validator(schema, registry=registry)


@pytest.mark.parametrize("code", SURVEYS)
def test_every_fixture_compiles_to_a_valid_snapshot(
    code: str, validator: Draft202012Validator
) -> None:
    snap = cp04.compiled(code).snapshot
    assert [e.message for e in validator.iter_errors(snap)] == []
    assert snap["compiler_version"] == "cp04-snapshot-2"
    assert snap["graph_compiler_version"] == graphs.COMPILER_VERSION
    assert snap["test_only"] is True
    assert snap["integrity"]["snapshot_hash"] == snapshots.snapshot_hash(snap)


@pytest.mark.parametrize("code", SURVEYS)
def test_snapshot_equals_the_compiled_graph_of_the_pinned_sections(code: str) -> None:
    """States, order, transitions and mandatory flags are the frozen graph's; the only
    addition is the documented derived pair for "not a good time" (gap GAP-2)."""
    c = cp04.compiled(code)
    g = graphs.compile_graph(c.sections)
    ids = [s["id"] for s in c.snapshot["states"]]
    assert [i for i in ids if i not in DERIVED] == [n.id for n in g.nodes]
    assert set(ids) - {n.id for n in g.nodes} == DERIVED
    edges = {(e.source, e.target, e.kind) for e in g.edges}
    transitions = {
        (s["id"], t["to"], t["kind"]) for s in c.snapshot["states"] for t in s["transitions"]
    }
    # Q4-6: the opening route that ends the conversation goes to "not a good time", not to a
    # refusal. That one rewrite and the derived pair are the only differences from the graph.
    assert transitions - edges == {
        ("handler:not_available", "end:NOT_AVAILABLE", "HANDLER"),
        ("step:opening.good_time", "handler:not_available", "ROUTE"),
    }
    assert edges - transitions == {("step:opening.good_time", "end:END_REFUSED", "ROUTE")}
    assert {n.id for n in g.nodes if n.mandatory} == {
        s["id"] for s in c.snapshot["states"] if s.get("mandatory")
    }
    assert c.snapshot["evaluation_context"]["required_responses"] == [
        s["id"] for s in c.snapshot["states"] if s.get("mandatory")
    ]
    # every section of the survey is there with the module version it pins
    assert [s["alias"] for s in c.snapshot["source"]["sections"]] == [s.alias for s in c.sections]
    for src, sec in zip(c.snapshot["source"]["sections"], c.sections, strict=True):
        assert src.get("module_code") == sec.module_code
        assert src.get("version_no") == sec.version_no
    # every route condition is the authored one, with answers written in full
    for e in g.edges:
        if e.kind == "ROUTE":
            state = next(s for s in c.snapshot["states"] if s["id"] == e.source)
            route = next(
                t for t in state["transitions"] if t["kind"] == "ROUTE" and t["order"] == e.order
            )
            assert json.dumps(route["when"]).count('"fact"') == json.dumps(e.when).count('"fact"')


@pytest.mark.parametrize("code", SURVEYS)
def test_graph_integrity(code: str) -> None:
    snap = cp04.compiled(code).snapshot
    states = {s["id"]: s for s in snap["states"]}
    assert len(states) == len(snap["states"])
    assert [s["alias"] for s in snap["states"]] == [f"s{i:03d}" for i in range(1, len(states) + 1)]
    assert all(t["to"] in states for s in snap["states"] for t in s["transitions"])
    roots = [snap["entry_state"]]
    for g in snap["global_behaviour"]:
        roots += [g[k] for k in ("handler_state", "ends_at") if k in g]
    assert all(r in states for r in roots)
    seen, stack = set(roots), list(roots)
    while stack:
        for t in states[stack.pop()]["transitions"]:
            if t["to"] not in seen:
                seen.add(t["to"])
                stack.append(t["to"])
    assert set(states) - seen == set()  # nothing unreachable
    order = {sid: i for i, sid in enumerate(states)}
    flow = ("DEFAULT", "ROUTE", "APPLICABILITY_SKIP", "GATE_PASS", "DECLINE", "CLARIFICATION_LIMIT")
    for s in snap["states"]:  # forward only: no cycle; repetition is a bounded counter
        for t in s["transitions"]:
            if t["kind"] in flow and not states[t["to"]]["terminal"]:
                assert order[t["to"]] > order[s["id"]], (s["id"], t["to"])
    assert all(s["transitions"] for s in snap["states"] if not s["terminal"])
    assert all(
        not s["transitions"] and not s["permitted_tools"] for s in snap["states"] if s["terminal"]
    )
    for s in snap["states"]:
        if s["type"] == "question":
            assert 0 <= s["clarification"]["max"] <= 3
        if s["type"] == "verification_gate":
            assert 1 <= s["gate"]["max_attempts"] <= 3
    kinds = [s["id"] for s in snap["states"]]
    assert kinds.count("frame:opening") == kinds.count("frame:disclosure") == 1
    assert kinds.count("frame:closing") == kinds.count("gate:completion") == 1
    assert sum(1 for s in snap["states"] if s["type"] == "verification_gate") <= 1
    assert [s["id"] for s in snap["states"] if "request_completion" in s["permitted_tools"]] == [
        "frame:closing"
    ]
    assert set(snap["tools"]["names"]) == set(snapshots.TOOLS)


def test_compilation_is_deterministic_across_processes() -> None:
    code = "PSV_ILP_NFTF"
    here = cp04.compiled(code).snapshot
    assert snapshots.snapshot_hash(here) == snapshots.snapshot_hash(cp04.compiled(code).snapshot)
    script = (
        "import json;from tests.support import cp04;"
        f"s=cp04.compiled('{code}').snapshot;"
        "from callbacksurvey.core.crypto import canonical;"
        "import hashlib;print(hashlib.sha256(canonical(s)).hexdigest())"
    )
    other = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        cwd=BACKEND,
    )
    import hashlib

    from callbacksurvey.core.crypto import canonical

    assert other.stdout.strip() == hashlib.sha256(canonical(here)).hexdigest()
    changed = copy.deepcopy(here)
    changed["states"][0]["title"] += "."
    assert snapshots.snapshot_hash(changed) != here["integrity"]["snapshot_hash"]
    shuffled = {k: here[k] for k in reversed(list(here))}
    assert snapshots.snapshot_hash(shuffled) == here["integrity"]["snapshot_hash"]


def _ids(snap: dict[str, Any]) -> set[str]:
    return {s["id"] for s in snap["states"]}


def test_state_ids_are_stable_when_wording_order_or_other_sections_change() -> None:
    name, program = cp04.SURVEYS["SFU_STANDARD"]
    base = cp04.load(cp04.EXAMPLES / name)
    original = cp04.compile_document("SFU_STANDARD", base, program).snapshot
    edited = copy.deepcopy(base)
    steps = edited["sections"][3]["inline"]["steps"]
    steps[1]["prompt"]["en"] = "Do you know what happens next?"
    edited["sections"].insert(
        4,
        {
            "alias": "extra",
            "inline": {
                "kind": "STANDARD",
                "title": "One more thing",
                "steps": [
                    {
                        "key": "anything",
                        "title": "Anything",
                        "type": "YES_NO",
                        "prompt": {"en": "Was anything missing?"},
                        "wording_mode": "PARAPHRASE",
                        "required": False,
                        "clarification": {"max": 1},
                        "on_decline": "CONTINUE",
                    }
                ],
            },
        },
    )
    after = cp04.compile_document("SFU_STANDARD", edited, program).snapshot
    assert _ids(original) <= _ids(after)
    assert _ids(after) - _ids(original) == {"section:extra", "step:extra.anything"}
    assert after["integrity"]["snapshot_hash"] != original["integrity"]["snapshot_hash"]


def test_a_module_used_twice_gives_two_sections_with_distinct_ids() -> None:
    name, program = cp04.SURVEYS["SFU_STANDARD"]
    doc = cp04.load(cp04.EXAMPLES / name)
    doc["sections"].insert(
        3,
        {
            "alias": "service_again",
            "module": {"module_code": "SERVICE_SATISFACTION", "version_no": 1},
        },
    )
    snap = cp04.compile_document("SFU_STANDARD", doc, program).snapshot
    ids = _ids(snap)
    assert {"step:service.issue_resolved", "step:service_again.issue_resolved"} <= ids
    second = next(s for s in snap["states"] if s["id"] == "step:service_again.what_could_improve")
    assert "answer:service_again.issue_resolved" in json.dumps(second["applicable_if"])


@pytest.mark.parametrize("code", SURVEYS)
def test_expected_responses_are_the_authored_shapes_and_nothing_more(code: str) -> None:
    c = cp04.compiled(code)
    by_id = {s["id"]: s for s in c.snapshot["states"]}
    for sec in c.sections:
        for step in sec.steps:
            state = by_id[graphs.step_id(sec, step["key"])]
            if step["type"] == "STATEMENT":
                assert state["type"] == "message"
                continue
            expected = state["expected_response"]
            assert expected["type"] == step["type"]
            assert [o["value"] for o in expected.get("options", [])] == [
                o["value"] for o in step.get("options", [])
            ]
            for key in ("min_selected", "max_selected", "number_kind", "max_length"):
                assert expected.get(key) == step.get(key)
            assert state["mandatory"] is (step.get("required") is True)
            assert state["on_decline"] == step["on_decline"]
            assert ("comparison" in state.get("validation", {})) == ("expected" in step)
            # a shape, never a preference: no flag, rubric or "right answer" in the shape
            text = json.dumps(expected)
            assert "flag" not in text
            assert "rubric" not in text
            assert "satisfactory" not in text


@pytest.mark.parametrize("code", SURVEYS)
def test_snapshot_holds_configuration_only(code: str) -> None:
    """No customer value, no credential-shaped string; protected fields are never in wording
    that can be reached before verification; a field compared privately is never in wording."""
    snap = cp04.compiled(code).snapshot
    text = json.dumps(snap)
    for customer in (cp04.CU_A, cp04.CU_B, cp04.CU_C, cp04.CU_D):
        for value in ("Tan Mei Ling", "Lim Wei Jie", "SR-204518", "SYN-POL-9001", "60000.00"):
            assert value not in text, (value, customer is cp04.CU_A)
    assert "BEGIN " not in text
    assert "postgresql" not in text
    assert "APP_DATABASE" not in text
    backend_only = {f["fact"] for f in snap["fields"] if f["exposure"] == "BACKEND_ONLY"}
    for s in snap["states"]:
        for w in s.get("wording", []):
            for slot in w.get("slots", []):
                assert slot["fact"] not in backend_only
                if s["visibility"] == "ALWAYS":
                    assert slot["exposure"] == "IMMEDIATE"
    if any(s["type"] == "verification_gate" for s in snap["states"]):
        body = [s for s in snap["states"] if s["stage"] in ("BODY", "CONCLUSION")]
        assert body
        assert all(s["visibility"] == "AFTER_VERIFICATION" for s in body)


def test_compiler_refuses_what_it_cannot_compile_completely() -> None:
    c = cp04.compiled("SFU_STANDARD")
    args: dict[str, Any] = {
        "profile": c.profile,
        "program": c.program,
        "survey": snapshots.SurveySource("X_Y", "SG", 1, cp04._uuid("x"), "0" * 64, "t", True),
        "program_source": snapshots.ProgramSource("P_Q", "SG", 1, cp04._uuid("p"), "0" * 64, True),
        "profile_source": snapshots.ProfileSource("S_T", 1, "0" * 64),
    }
    with pytest.raises(snapshots.SnapshotError):
        snapshots.compile_workflow(document=c.document, sections=[], **args)
    frozen = {**c.document, "graph": {"compiler_version": "cp03-graph-1", "nodes": [], "edges": []}}
    with pytest.raises(snapshots.SnapshotError):  # frozen graph and frozen sections disagree
        snapshots.compile_workflow(document=frozen, sections=c.sections, **args)
    matching = {**c.document, "graph": graphs.stored(graphs.compile_graph(c.sections))}
    ok = snapshots.compile_workflow(document=matching, sections=c.sections, **args)
    assert len(ok["states"]) == len(c.snapshot["states"])
    bad = copy.deepcopy(c.sections)
    bad[2].definition["steps"][3]["routes"][0]["go_to"] = {"step": "issue_resolved"}  # backwards
    with pytest.raises(snapshots.SnapshotError):
        snapshots.compile_workflow(document=c.document, sections=bad, **args)

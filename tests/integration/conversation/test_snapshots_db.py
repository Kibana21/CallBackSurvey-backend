"""Covers AC-F006-062 / TC-F006-062 (owner refinement R4-6) and the stored-snapshot part of
AC-F006-020, 023 and 025: real workflow snapshots compiled and stored for every published
synthetic survey fixture, with every live program version that fits it, and compared with the
frozen survey definition. The hand-written example in the specs is not used as evidence here."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from callbacksurvey.core.clock import FakeClock
from callbacksurvey.core.db import Database
from callbacksurvey.modules.configuration.models import Survey, SurveyVersion
from callbacksurvey.modules.conversation import service
from callbacksurvey.modules.conversation import snapshot as snapshots
from callbacksurvey.modules.conversation.models import ConversationWorkflowSnapshot
from callbacksurvey.modules.surveys import graph as graphs
from callbacksurvey.modules.surveys import service as surveys
from tests.support import cp04, m2, m3

pytestmark = pytest.mark.db
DERIVED = {"handler:not_available", "end:NOT_AVAILABLE"}


def _validator() -> Draft202012Validator:
    schema = cp04.load(cp04.CONTRACTS / "conversation-schemas" / "workflow-snapshot.v1.schema.json")
    condition = cp04.load(cp04.CONTRACTS / "survey-schemas" / "condition.v1.schema.json")
    registry = Registry().with_resources(
        [(s["$id"], Resource.from_contents(s)) for s in (schema, condition)]
    )
    return Draft202012Validator(schema, registry=registry)


async def test_a_snapshot_is_compiled_and_stored_for_every_published_fixture(
    api: httpx.AsyncClient, database: Database, clock: FakeClock, capsys: Any
) -> None:
    await m3.world(api, database)
    settings = api.app.state.settings  # type: ignore[attr-defined]
    validator = _validator()
    rows: list[dict[str, Any]] = []
    async with database.unit_of_work() as s:
        ctx = await cp04.run_context(database, settings, s, clock.now())
        for code in sorted(cp04.SURVEYS):
            sv, pv = await cp04.live_versions(s, code)
            assert sv.state == "ACTIVE"
            assert isinstance(sv.definition_document, dict)
            stored = await service.get_or_create_snapshot(
                s, ctx.organisation_id, sv, pv, clock.now()
            )
            snap = stored.document
            assert [e.message for e in validator.iter_errors(snap)] == [], code
            assert (
                stored.snapshot_hash
                == snapshots.snapshot_hash(snap)
                == snap["integrity"]["snapshot_hash"]
            )
            assert (stored.source_state, stored.test_only) == ("FROZEN", True)
            assert stored.definition_hash == sv.definition_hash
            # --- compared with the frozen definition: its graph, its sections, its pins ---------
            frozen = sv.definition_document
            graph = frozen["graph"]
            ids = [x["id"] for x in snap["states"]]
            assert [i for i in ids if i not in DERIVED] == [n["id"] for n in graph["nodes"]], code
            edges = {(e["from"], e["to"], e["kind"]) for e in graph["edges"]}
            transitions = {
                (x["id"], t["to"], t["kind"]) for x in snap["states"] for t in x["transitions"]
            }
            assert transitions - edges == {
                ("handler:not_available", "end:NOT_AVAILABLE", "HANDLER"),
                ("step:opening.good_time", "handler:not_available", "ROUTE"),  # Q4-6
            }
            assert edges - transitions == {("step:opening.good_time", "end:END_REFUSED", "ROUTE")}
            assert {n["id"] for n in graph["nodes"] if n.get("mandatory")} == {
                x["id"] for x in snap["states"] if x.get("mandatory")
            }
            assert snap["graph_compiler_version"] == graph["compiler_version"]
            survey = await s.get(Survey, sv.survey_id)
            assert survey is not None
            resolved = await surveys.resolve(
                s, ctx.organisation_id, survey.market_code, frozen, frozen=True
            )
            assert graphs.stored(graphs.compile_graph(resolved.sections)) == graph
            pinned = [
                (sec.alias, sec.module_code, sec.version_no, sec.content_hash)
                for sec in resolved.sections
            ]
            assert [
                (x["alias"], x.get("module_code"), x.get("version_no"), x.get("content_hash"))
                for x in snap["source"]["sections"]
            ] == pinned
            by_id = {x["id"]: x for x in snap["states"]}
            for sec in resolved.sections:  # every question of every pinned module, as authored
                for step in sec.steps:
                    state = by_id[graphs.step_id(sec, str(step["key"]))]
                    assert state["wording"][0]["text"] == step["prompt"]
                    if step["type"] != "STATEMENT":
                        assert state["expected_response"]["type"] == step["type"]
            assert snap["source"]["survey"]["version_id"] == str(sv.id)
            assert snap["source"]["program"]["version_id"] == str(pv.id)
            # the published fixture and the fixture files in the specs compile to the same workflow
            from_files = cp04.compiled(code).snapshot
            assert [x["id"] for x in from_files["states"]] == ids
            # asking again returns the same stored row; nothing is recompiled into a second one
            again = await service.get_or_create_snapshot(
                s, ctx.organisation_id, sv, pv, clock.now()
            )
            assert again.id == stored.id
            rows.append(
                {
                    "survey": code,
                    "version": sv.version_no,
                    "program": snap["source"]["program"]["code"],
                    "states": len(snap["states"]),
                    "questions": sum(1 for x in snap["states"] if x["type"] == "question"),
                    "mandatory": sum(1 for x in snap["states"] if x.get("mandatory")),
                    "transitions": sum(len(x["transitions"]) for x in snap["states"]),
                    "bytes": len(json.dumps(snap, separators=(",", ":"))),
                    "hash": stored.snapshot_hash[:12],
                }
            )
        count = await s.scalar(select(text("count(*)")).select_from(ConversationWorkflowSnapshot))
        assert count == len(cp04.SURVEYS)
        # the seeded CP-02 placeholder survey has no questions and cannot be run
        placeholder = (
            await s.execute(
                select(SurveyVersion).where(SurveyVersion.definition_document.is_(None)).limit(1)
            )
        ).scalar_one_or_none()
        if placeholder is not None:
            _sv, any_pv = await cp04.live_versions(s, "PSV_GENERAL")
            with pytest.raises(Exception) as refused:
                await service.get_or_create_snapshot(
                    s, ctx.organisation_id, placeholder, any_pv, clock.now()
                )
            assert getattr(refused.value, "code", "") == "SURVEY_NOT_TESTABLE"
    largest = max(rows, key=lambda r: r["states"])
    assert largest["survey"] == "PSV_ILP_NFTF"
    assert largest["questions"] == 19
    with capsys.disabled():
        print("\nCP-04 M1 compiled snapshots (published synthetic fixtures, test schema)")
        for r in rows:
            print("  " + " | ".join(f"{k}={v}" for k, v in r.items()))


async def test_a_stored_snapshot_can_never_be_changed_and_survives_new_versions(
    api: httpx.AsyncClient, database: Database, clock: FakeClock
) -> None:
    """AC-F006-007, 025: immutable by trigger; publishing a newer survey version leaves the
    snapshot of the pinned version, and any new run on that version, exactly as they were."""
    await m3.world(api, database)
    settings = api.app.state.settings  # type: ignore[attr-defined]
    async with database.unit_of_work() as s:
        ctx = await cp04.run_context(database, settings, s, clock.now())
        sv, pv = await cp04.live_versions(s, "SFU_STANDARD")
        first = await service.get_or_create_snapshot(s, ctx.organisation_id, sv, pv, clock.now())
        old_id, old_hash, old_version = first.id, first.snapshot_hash, sv.id
    for statement in (
        "UPDATE conversation_workflow_snapshots SET state_count = 0",
        "DELETE FROM conversation_workflow_snapshots",
        "TRUNCATE conversation_workflow_snapshots CASCADE",
    ):
        async with database.session() as s:
            with pytest.raises(DBAPIError, match="APPEND_ONLY"):
                await s.execute(text(statement))
    # publish version n+1 of the same survey (reworded question) through the ordinary lifecycle
    draft = await m2.new_draft(api, "survey", "SFU_STANDARD")
    document = m2.clone(
        (await m2.get_version(api, "survey", draft["version_id"]))["definition_document"]
    )
    document["sections"][3]["inline"]["steps"][1]["prompt"]["en"] = "Do you know what happens next?"
    saved = await m2.save(api, "survey", draft, document)
    await m2.release(api, "survey", {**draft, **saved})
    async with database.unit_of_work() as s:
        ctx = await cp04.run_context(database, settings, s, clock.now())
        new_sv, pv = await cp04.live_versions(s, "SFU_STANDARD")
        assert new_sv.id != old_version
        assert new_sv.version_no > 1
        kept = await s.get(ConversationWorkflowSnapshot, old_id)
        assert kept is not None
        assert kept.snapshot_hash == old_hash
        assert snapshots.snapshot_hash(kept.document) == old_hash
        pinned = await s.get(SurveyVersion, old_version)
        assert pinned is not None
        assert pinned.state == "SUPERSEDED"
        # a run pinned to the superseded version still executes exactly that version
        loaded, _ = await service.start_test_run(ctx, old_version, pv.id, cp04.CU_C)
        assert loaded.run.snapshot_id == old_id
        assert loaded.run.snapshot_hash == old_hash
        assert loaded.run.survey_version_id == old_version
        newer = await service.get_or_create_snapshot(
            s, ctx.organisation_id, new_sv, pv, clock.now()
        )
        assert newer.id != old_id
        assert newer.snapshot_hash != old_hash
        assert [x["id"] for x in newer.document["states"]] == [
            x["id"] for x in kept.document["states"]
        ]

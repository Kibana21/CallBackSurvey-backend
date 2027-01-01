"""Covers the owner's Milestone 2 closure corrections at API level: a corrected fixture is
published as a new version through the lifecycle (published versions are never edited); a draft
in the way is never removed silently; unused shells leave everyday lists without being deleted;
and the opening of both synthetic conversation styles says nothing about the customer's matter
before verification (refinement F-6)."""

from __future__ import annotations

import copy
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from callbacksurvey.modules.organisation.service import get_by_code
from callbacksurvey.modules.surveys.synthetic_seed import (
    SeedRefusedError,
    load_manifest,
    seed_cp03,
)
from tests.support import cp03, m2, m3
from tests.support.cp02 import staff
from tests.support.cp03 import MKR_A, check
from tests.support.m2 import SURVEYS, SV

pytestmark = pytest.mark.db


async def _seed(
    api: httpx.AsyncClient, database: Database, manifest: dict[str, Any], **kw: Any
) -> dict[str, int]:
    settings = api.app.state.settings  # type: ignore[attr-defined]
    async with database.session() as s:
        org = await get_by_code(s, settings.organisation_code)
    assert org is not None
    return await seed_cp03(database, settings, org, manifest, **kw)


async def test_a_corrected_fixture_becomes_a_new_version_and_surveys_follow(
    api: httpx.AsyncClient, database: Database
) -> None:
    await cp03.world(api, database)
    # A database loaded before the correction: the same fixtures at revision 1.
    old = copy.deepcopy(load_manifest())
    for key in ("profiles", "modules", "surveys"):
        for item in old[key]:
            item.pop("revision", None)
    first = await _seed(api, database, old)
    assert (first["profiles"], first["surveys"], first["revised"]) == (2, 3, 0)
    async with database.session() as s:
        before = (
            await s.execute(
                text(
                    "SELECT v.id::text, v.content_hash, md5(v.definition_document::text) "
                    "FROM conversation_profile_versions v ORDER BY v.id"
                )
            )
        ).all()
    # The corrected manifest: styles and the surveys that pin them go out again as version 2.
    second = await _seed(api, database, load_manifest())
    # Two styles, the verification module whose wording was corrected, and three surveys.
    assert second["revised"] == 6
    assert second["profiles"] == 0
    assert second["surveys"] == 0
    assert not any((await _seed(api, database, load_manifest())).values())  # and only once
    async with database.session() as s:
        states = (
            await s.execute(
                text(
                    "SELECT p.profile_code, v.version_no, v.state "
                    "FROM conversation_profile_versions v "
                    "JOIN conversation_profiles p ON p.id = v.profile_id ORDER BY 1, 2"
                )
            )
        ).all()
        after = (
            await s.execute(
                text(
                    "SELECT v.id::text, v.content_hash, md5(v.definition_document::text) "
                    "FROM conversation_profile_versions v WHERE v.version_no = 1 ORDER BY v.id"
                )
            )
        ).all()
    assert [tuple(r) for r in states] == [
        ("FOLLOW_UP_FRIENDLY", 1, "SUPERSEDED"),
        ("FOLLOW_UP_FRIENDLY", 2, "ACTIVE"),
        ("STANDARD_CALLBACK", 1, "SUPERSEDED"),
        ("STANDARD_CALLBACK", 2, "ACTIVE"),
    ]
    assert after == before  # version 1 is untouched: nothing published was edited
    for code in ("PSV_GENERAL", "PSV_ILP_NFTF", "SFU_STANDARD"):
        survey = await m2.by_code(api, "survey", code)
        assert survey["active_version"]["version_no"] == 2
        live = await m2.get_version(api, "survey", survey["active_version"]["version_id"])
        assert live["definition_document"]["profile"]["version_no"] == 2
        history = await api.get(f"{SV}/{live['version_id']}/lifecycle-events", headers=staff(MKR_A))
        commands = [e["command"] for e in history.json()["items"]]
        assert commands[:2] == ["CREATE", "FREEZE"]
        assert commands[-1] == "PUBLISH"
    # Reviews exist for every corrected version: the ordinary approval path was used.
    async with database.session() as s:
        reviewed = await s.scalar(
            text(
                "SELECT count(*) FROM configuration_reviews r JOIN conversation_profile_versions v "
                "ON v.id = r.version_id WHERE v.version_no = 2 AND r.decision = 'APPROVED'"
            )
        )
    assert reviewed == 2


async def test_the_opening_says_nothing_about_the_matter_before_verification(
    api: httpx.AsyncClient, database: Database
) -> None:
    await m3.world(api, database)
    banned = ("purchase", "policy", "service request", "request", "ticket", "premium")
    for code, program, scenario in (
        ("PSV_GENERAL", m3.PSV, "ordinary-sale"),
        ("PSV_DETAILED", m3.PSV, "high-risk"),
        ("SFU_STANDARD", m3.SFU, "priority"),
        ("SFU_PRIORITY", m3.SFU, "priority"),
    ):
        survey = await m2.by_code(api, "survey", code)
        pv = (await cp03.program_by_code(api, program))["active_version"]["version_id"]
        r = await api.post(
            f"{SV}/{survey['active_version']['version_id']}/preview",
            headers=staff(m3.OPS),
            json={
                "program_version_id": pv,
                "language": "en",
                "sample_variables": m3.customer(program, scenario),
                "sample_answers": {"opening.good_time": True},
            },
        )
        body = check(r, "previewSurvey")
        assert body["completion"] == "IN_PROGRESS"
        assert body["awaiting_step_key"].startswith("verification.")
        spoken = " ".join(t["text"] for t in body["turns"]).lower()
        for word in banned:
            assert word not in spoken, (code, word)


async def test_a_draft_in_the_way_is_never_removed_silently(
    api: httpx.AsyncClient, database: Database
) -> None:
    await m2.world(api, database)
    draft = await cp03.draft_from_live(api, "SERVICE_FOLLOW_UP")  # someone's work in progress
    with pytest.raises(SeedRefusedError, match="draft in progress"):
        await _seed(api, database, load_manifest(), selection=True)
    async with database.session() as s:
        state = await s.scalar(
            text("SELECT state FROM program_versions WHERE id = :i"), {"i": draft["version_id"]}
        )
    assert state == "DRAFT"
    counts = await _seed(api, database, load_manifest(), selection=True, replace_drafts=True)
    assert counts["drafts_set_aside"] == 1
    assert counts["rule_sets"] == 2
    async with database.session() as s:
        row = (
            await s.execute(
                text(
                    "SELECT v.state, (SELECT count(*) FROM configuration_lifecycle_events e "
                    "WHERE e.version_id = v.id AND e.command = 'DISCARD') "
                    "FROM program_versions v WHERE v.id = :i"
                ),
                {"i": draft["version_id"]},
            )
        ).one()
    assert tuple(row) == ("ARCHIVED", 1)  # set aside with the ordinary command, still in history


async def test_unused_shells_leave_everyday_lists_but_are_not_deleted(
    api: httpx.AsyncClient, database: Database
) -> None:
    await m2.world(api, database)
    draft = await m2.create(api, "survey", "LOOK_UNUSED", "Look unused (synthetic)")
    r = await api.post(
        f"{SV}/{draft['version_id']}/discard",
        headers=staff(MKR_A),
        json={"expected_row_version": draft["row_version"]},
    )
    assert r.status_code == 200, r.text
    listed = check(await api.get(SURVEYS, headers=staff(MKR_A)), "listSurveys")["items"]
    assert "LOOK_UNUSED" not in {s["survey_code"] for s in listed}
    everything = check(
        await api.get(SURVEYS, headers=staff(MKR_A), params={"include_unused": "true"}),
        "listSurveys",
    )["items"]
    assert "LOOK_UNUSED" in {s["survey_code"] for s in everything}
    # Nothing was deleted: the survey and its discarded version are still there, with history.
    r = await api.get(f"{SV}/{draft['version_id']}", headers=staff(MKR_A))
    assert r.status_code == 200
    assert r.json()["state"] == "ARCHIVED"
    # A survey that has ever been live stays in the list even after it is retired.
    assert "PSV_GENERAL" in {s["survey_code"] for s in listed}

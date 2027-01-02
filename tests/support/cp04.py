"""CP-04 Milestone 1 test support: the synthetic survey fixtures read from the specs exactly as
the fixture loader publishes them (seed/synthetic-cp03.json, selection set), compiled into
workflow snapshots without a database, and small helpers to drive the engine."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from functools import cache
from typing import Any

from callbacksurvey.modules.conversation import snapshot as snapshots
from callbacksurvey.modules.surveys import linter
from callbacksurvey.modules.surveys.model import Section, inline_section
from tests.support.cp02 import SPECS

CONTRACTS = SPECS / "04-contracts"
EXAMPLES = CONTRACTS / "examples" / "cp03"
PSV, SFU = "POST_SALE_VERIFICATION", "SERVICE_FOLLOW_UP"
# Live module documents after the selection set is loaded (latest fixture revision of each).
MODULE_FILES = {"PRODUCT_UNDERSTANDING": "module.PRODUCT_UNDERSTANDING.v2.json"}
SURVEYS: dict[str, tuple[str, str]] = {
    "PSV_GENERAL": ("survey.PSV_GENERAL.selection.json", PSV),
    "PSV_ILP_NFTF": ("survey.PSV_ILP_NFTF.selection.json", PSV),
    "PSV_ENHANCED": ("survey.PSV_ENHANCED.draft.json", PSV),
    "PSV_DETAILED": ("survey.PSV_DETAILED.draft.json", PSV),
    "SFU_STANDARD": ("survey.SFU_STANDARD.draft.json", SFU),
    "SFU_PRIORITY": ("survey.SFU_PRIORITY.draft.json", SFU),
}
PROGRAMS = {
    PSV: (
        EXAMPLES / "POST_SALE_VERIFICATION.v3.input.schema.example.json",
        EXAMPLES / "program-document.POST_SALE_VERIFICATION.json",
    ),
    SFU: (
        CONTRACTS / "program-schemas" / "SERVICE_FOLLOW_UP.v1.input.schema.json",
        EXAMPLES / "program-document.SERVICE_FOLLOW_UP.json",
    ),
}


def load(path: Any) -> Any:
    return json.loads(path.read_text())


def _fake_hash(label: str) -> str:
    return hashlib.sha256(f"synthetic-test:{label}".encode()).hexdigest()


def _uuid(label: str) -> str:
    h = _fake_hash(label)
    return f"{h[:8]}-{h[8:12]}-4{h[13:16]}-8{h[17:20]}-{h[20:32]}"


def program(code: str) -> linter.Program:
    schema, document = PROGRAMS[code]
    return linter.Program(input_schema=load(schema), program_document=load(document), code=code)


def module(code: str, version_no: int = 1) -> dict[str, Any]:
    name = MODULE_FILES.get(code, f"module.{code}.v{version_no}.json")
    data: dict[str, Any] = load(EXAMPLES / name)
    return data


def sections_of(document: dict[str, Any]) -> list[Section]:
    """The survey's sections as the freeze resolves them: pinned module content looked up."""
    out: list[Section] = []
    for i, raw in enumerate(document["sections"]):
        if "inline" in raw:
            out.append(inline_section(len(out), raw))
            continue
        ref = raw["module"]
        definition = module(ref["module_code"], ref["version_no"])
        sec = Section(
            index=len(out),
            alias=raw["alias"],
            definition=definition,
            pointer=f"/sections/{i}",
            content_pointer=None,
            module_code=ref["module_code"],
            # pins in the published fixtures follow the live version of what they pin
            version_no=2 if ref["module_code"] in MODULE_FILES else ref["version_no"],
            content_hash=_fake_hash(json.dumps(definition, sort_keys=True)),
            extra_condition=raw.get("applicable_if"),
        )
        for item in raw.get("route_overrides") or []:
            sec.route_overrides[str(item["step"])] = item["routes"]
            sec.route_override_pointers[str(item["step"])] = f"/sections/{i}/route_overrides"
        out.append(sec)
    return out


@dataclass
class Compiled:
    code: str
    document: dict[str, Any]
    sections: list[Section]
    profile: dict[str, Any]
    program: linter.Program
    snapshot: dict[str, Any]


def compile_document(code: str, document: dict[str, Any], program_code: str) -> Compiled:
    sections = sections_of(document)
    ref = document["profile"]
    profile = load(EXAMPLES / f"profile.{ref['profile_code']}.v1.json")
    prog = program(program_code)
    snap = snapshots.compile_workflow(
        document=document,
        sections=sections,
        profile=profile,
        program=prog,
        survey=snapshots.SurveySource(
            code=code,
            market_code="SG",
            version_no=1,
            version_id=_uuid(f"survey {code}"),
            definition_hash=_fake_hash(json.dumps(document, sort_keys=True)),
            title=str(document["metadata"]["title"])[:200],
            test_only=True,
        ),
        program_source=snapshots.ProgramSource(
            code=program_code,
            market_code="SG",
            version_no=1,
            version_id=_uuid(f"program {program_code}"),
            input_schema_hash=_fake_hash(json.dumps(prog.input_schema, sort_keys=True)),
            test_only=True,
        ),
        profile_source=snapshots.ProfileSource(
            code=ref["profile_code"], version_no=ref["version_no"], content_hash=_fake_hash("p")
        ),
    )
    return Compiled(code, document, sections, profile, prog, snap)


@cache
def _compiled(code: str) -> Compiled:
    name, program_code = SURVEYS[code]
    return compile_document(code, load(EXAMPLES / name), program_code)


def compiled(code: str) -> Compiled:
    """A fresh copy, so a test can never change what another test reads."""
    return copy.deepcopy(_compiled(code))


# --- synthetic customers (cp04-conversation-scenarios.md). All fictitious. ----------------------

CU_A: dict[str, Any] = {
    "customer": {"name": "Tan Mei Ling", "preferred_language": "en"},
    "policy": {
        "policy_reference": "SYN-POL-9001",
        "product_type": "ILP",
        "sales_channel": "NFTF",
        "premium": {"amount": "60000.00", "currency": "SGD", "payment_frequency": "ANNUAL"},
        "purchase_date": "2026-12-12",
        "policy_term_years": 20,
        "is_replacement": True,
        "riders": [],
    },
    "selected_client": True,
}
CU_B: dict[str, Any] = {
    "customer": {"name": "Lim Wei Jie"},
    "policy": {
        "policy_reference": "SYN-POL-9002",
        "product_type": "PAR",
        "sales_channel": "F2F",
        "premium": {"amount": "1200.00", "currency": "SGD", "payment_frequency": "MONTHLY"},
        "purchase_date": "2026-11-20",
        "is_replacement": False,
        "riders": [],
    },
    "selected_client": False,
}
CU_C: dict[str, Any] = {
    "customer": {"display_name": "Nur Aisyah Binte Rahman"},
    "service_request": {
        "ticket_reference": "SR-204518",
        "category": "BILLING",
        "channel": "APP",
        "closed_at": "2026-12-18T09:30:00+08:00",
    },
    "follow_up": {"topics": ["RESOLUTION_CONFIRMATION", "NEXT_STEPS"], "previous_score": 3},
    "campaign_code": "SG_Q4_FOLLOWUP",
}
CU_D: dict[str, Any] = {
    "customer": {"display_name": "Rajesh Kumar"},
    "service_request": {
        "ticket_reference": "SR-204733",
        "category": "DELIVERY",
        "closed_at": "2026-12-20T14:00:00+08:00",
    },
    "follow_up": {"topics": ["SATISFACTION"]},
    "campaign_code": "SG_Q4_FOLLOWUP",
}


# --- driving the engine ------------------------------------------------------------------------

DECLINE, UNCLEAR = object(), object()


class Conv:
    """One conversation through the real engine, in memory: each call is exactly the action an
    agent would send (tool, opaque state alias, turn token, call id)."""

    def __init__(self, code: str | Compiled, customer: dict[str, Any]) -> None:
        from callbacksurvey.modules.conversation import engine as engines

        self.compiled = compiled(code) if isinstance(code, str) else code
        self.facts = engines.facts_for(
            self.compiled.program.input_schema, self.compiled.program.program_document, customer
        )
        self.engine = engines.Engine(self.compiled.snapshot, self.facts)
        self.token = engines.turn_token
        self.n = 0
        self.events: list[dict[str, Any]] = []
        self.revisions: list[dict[str, Any]] = []
        self.said: list[str] = []
        self.actions: list[dict[str, Any]] = []
        self.last = self._take(self.engine.start())

    def _take(self, out: Any) -> Any:
        self.state, self.values = out.state, out.values
        self.events += out.events
        self.revisions += out.revisions
        self.said += [s["text"] for s in out.directive["say"]] if out.result == "ACCEPTED" else []
        self.last = out
        return out

    @property
    def at(self) -> str | None:
        """Canonical id of the current question (None once ended)."""
        return None if self.state["ended"] else str(self.state["position"])

    @property
    def key(self) -> str:
        return str(self.at).removeprefix("step:")

    @property
    def alias(self) -> str:
        return str(self.last.directive["state_id"])

    @property
    def ended(self) -> dict[str, Any] | None:
        ended: dict[str, Any] | None = self.state["ended"]
        return ended

    def raw(self, action: dict[str, Any]) -> Any:
        self.actions.append(copy.deepcopy(action))
        return self._take(self.engine.apply(self.state, self.values, action))

    def call(self, tool: str, *, token: str | None = None, **args: Any) -> Any:
        self.n += 1
        return self.raw(
            {
                "tool": tool,
                "call_id": f"c-{self.n:04d}",
                "turn_token": token or self.token(self.state),
                "args": args,
            }
        )

    def answer(self, value: Any, **extra: Any) -> Any:
        return self.call(
            "submit_answer", state_id=self.alias, status="ANSWERED", value=value, **extra
        )

    def decline(self) -> Any:
        return self.call("submit_answer", state_id=self.alias, status="DECLINED")

    def unclear(self, reason: str = "UNCLEAR") -> Any:
        return self.call("request_clarification", state_id=self.alias, reason=reason)

    def correct(self, question: str, value: Any) -> Any:
        alias = self.engine.alias[f"step:{question}"]
        return self.call(
            "submit_answer", state_id=alias, status="ANSWERED", value=value, correction=True
        )

    def channel(self, event: str) -> Any:
        return self.raw({"channel_event": event})

    def run(self, replies: dict[str, Any], *, consent: str = "AGREED") -> Conv:
        """Reply to every question the engine asks, from `replies` (question -> value, DECLINE or
        UNCLEAR). Stops at the ending, or at the first question that has no reply."""
        for _ in range(200):
            if self.ended is not None:
                return self
            if self.at == "gate:disclosure":
                self.answer(consent)
                continue
            if self.key not in replies:
                return self
            reply = replies[self.key]
            if reply is DECLINE:
                self.decline()
            elif reply is UNCLEAR:
                for _ in range(4):
                    if self.ended is not None or self.last.outcome == "CLARIFICATION_LIMIT_REACHED":
                        break
                    self.unclear()
            else:
                self.answer(reply)
            assert self.last.result == "ACCEPTED", (self.key, self.last.error_code)
        raise AssertionError("the conversation did not come to rest")

    def asked(self) -> list[str]:
        """Questions the customer was actually asked, in order (each once)."""
        out: list[str] = []
        for e in self.events:
            if e["type"] in ("ANSWER_RECORDED", "CLARIFICATION_LIMIT_REACHED"):
                key = str(e["details"]["state"]).removeprefix("step:")
                if key not in out:
                    out.append(key)
        return out

    def summary(self) -> dict[str, Any]:
        result: dict[str, Any] = self.engine.summary(self.state, self.values)
        return result


# --- the same, through the run service and the test database -----------------------------------


async def run_context(database: Any, settings: Any, session: Any, now: Any) -> Any:
    from callbacksurvey.core.crypto import Keyring
    from callbacksurvey.modules.conversation.service import RunContext
    from tests.support.cp02 import org_writer

    org_id, writer = await org_writer(database, settings)
    return RunContext(
        session=session,
        organisation_id=org_id,
        actor_type="STAFF",
        actor_ref="tester:cp04",
        writer=writer,
        now=now,
        keyring=Keyring.from_settings(settings),
        specs_path=settings.callbacksurvey_specs_path,  # needed only when a draft is run
    )


async def live_versions(session: Any, survey_code: str) -> tuple[Any, Any]:
    """(live survey version, live version of the program that selects it) in the test schema."""
    from sqlalchemy import select

    from callbacksurvey.modules.configuration.models import (
        Program,
        ProgramVersion,
        Survey,
        SurveyVersion,
    )

    sv = (
        await session.execute(
            select(SurveyVersion)
            .join(Survey, Survey.id == SurveyVersion.survey_id)
            .where(Survey.survey_code == survey_code, SurveyVersion.state == "ACTIVE")
        )
    ).scalar_one()
    program_code = SURVEYS[survey_code][1]
    pv = (
        await session.execute(
            select(ProgramVersion)
            .join(Program, Program.id == ProgramVersion.program_id)
            .where(Program.program_code == program_code, ProgramVersion.state == "ACTIVE")
        )
    ).scalar_one()
    return sv, pv


class ServiceConv:
    """One conversation through the run service: every reply is one tool call in its own unit
    of work, exactly as an agent session would send it."""

    def __init__(self, database: Any, settings: Any, clock: Any) -> None:
        self.database, self.settings, self.clock = database, settings, clock
        self.run_id: Any = None
        self.n = 0
        self.last: dict[str, Any] = {}
        self.said: list[str] = []
        self.aliases: dict[str, str] = {}

    async def ctx(self, session: Any) -> Any:
        return await run_context(self.database, self.settings, session, self.clock.now())

    async def start(self, survey_code: str, customer: dict[str, Any], **extra: Any) -> ServiceConv:
        from callbacksurvey.modules.conversation import service

        async with self.database.unit_of_work() as s:
            sv, pv = await live_versions(s, survey_code)
            loaded, _created = await service.start_test_run(
                await self.ctx(s), sv.id, pv.id, customer, **extra
            )
            self.adopt(loaded)
        return self

    def adopt(self, loaded: Any) -> None:
        self.run_id = loaded.run.id
        self.aliases = dict(loaded.engine.alias)
        directive = loaded.directive
        self.last = {
            "result": "ACCEPTED",
            "directive": directive,
            "turn_token": f"t-{loaded.state['state_version']:04d}",
        }
        self.said += [x["text"] for x in directive["say"]]

    @property
    def ended(self) -> dict[str, Any] | None:
        ended: dict[str, Any] | None = self.last["directive"].get("ended")
        return ended

    @property
    def key(self) -> str:
        alias = self.last["directive"]["state_id"]
        return next(k for k, v in self.aliases.items() if v == alias).removeprefix("step:")

    async def send(self, call: dict[str, Any]) -> dict[str, Any]:
        from callbacksurvey.modules.conversation import service

        async with self.database.unit_of_work() as s:
            out: dict[str, Any] = await service.dispatch(await self.ctx(s), self.run_id, call)
        if out["result"] == "ACCEPTED":
            self.said += [x["text"] for x in out["directive"]["say"]]
        self.last = out
        return out

    def build(self, tool: str, *, token: str | None = None, **args: Any) -> dict[str, Any]:
        self.n += 1
        return {
            "tool": tool,
            "call_id": f"c-{self.n:04d}",
            "turn_token": token or self.last["turn_token"],
            "args": args,
        }

    async def call(self, tool: str, **args: Any) -> dict[str, Any]:
        return await self.send(self.build(tool, **args))

    async def answer(self, value: Any, **extra: Any) -> dict[str, Any]:
        alias = self.last["directive"]["state_id"]
        return await self.call(
            "submit_answer", state_id=alias, status="ANSWERED", value=value, **extra
        )

    async def run(self, replies: dict[str, Any]) -> ServiceConv:
        for _ in range(200):
            if self.ended is not None:
                return self
            alias = self.last["directive"]["state_id"]
            if alias == self.aliases["gate:disclosure"]:
                await self.answer("AGREED")
                continue
            if self.key not in replies:
                return self
            reply = replies[self.key]
            if reply is DECLINE:
                await self.call("submit_answer", state_id=alias, status="DECLINED")
            elif reply is UNCLEAR:
                for _ in range(4):
                    out = await self.call("request_clarification", state_id=alias, reason="UNCLEAR")
                    if out.get("outcome") != "CLARIFY":
                        break
            else:
                await self.answer(reply)
            assert self.last["result"] == "ACCEPTED", (self.key, self.last.get("error_code"))
        raise AssertionError("the conversation did not come to rest")

    async def row(self) -> Any:
        from callbacksurvey.modules.conversation.models import SurveyRun

        async with self.database.session() as s:
            return await s.get(SurveyRun, self.run_id)

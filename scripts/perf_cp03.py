"""Local performance measurement for CP-03 Milestone 4: AC-F004-052 / TC-F004-052 and
AC-F005-029 / TC-F005-029 (NFR-PERF-003). Dev tool only; local engineering targets, not SLAs.

Three approved workloads, all on the validated test schema `callbacksurvey_test` with synthetic
data, test-only token signing and ephemeral keys:

1. **Survey validation.** A synthetic survey with 12 sections and 120 steps (conditions on 40
   steps, 30 routes) is validated 200 times through the real API operation. It is also submitted
   (frozen) 20 times; freeze latency is recorded separately. Target: validation p95 <= 1 s.
2. **Rule evaluation.** A rule set of 50 rules, each with 10 comparisons, is evaluated 10,000
   times in-process with the engine intake uses (calculated fields included).
   Target: p95 <= 20 ms.
3. **Intake.** The approved CP-02 workload (10 concurrent callers, 1,000 requests, both
   programs) with that 50-rule set published for the insurance program through the ordinary
   lifecycle. Every case is then read back and its status and survey compared with what the
   rules must give. Target: intake p95 <= 500 ms, and no incorrect assignment.

Results: p50/p95/p99, throughput, errors, machine, configuration and warm-up conditions are
written to `.local/perf-cp03.json`. A missed target is reported (exit code 1), never hidden.

**Rate limit.** The per-person limit (default 300 per minute) is raised for this process only,
as in the accepted CP-02 measurement, because one synthetic source sends all 1,000 requests in
a few seconds. The figures therefore describe the service's processing time, not what a single
caller is permitted to send under the normal limit.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from sqlalchemy import text  # noqa: E402
from tests.support import cp02, cp03, m2, m3, testdb, tokens  # noqa: E402

from callbacksurvey.core.clock import SystemClock  # noqa: E402
from callbacksurvey.core.crypto import Keyring  # noqa: E402
from callbacksurvey.core.db import Database, build_engine  # noqa: E402
from callbacksurvey.core.dbtarget import require_test_target  # noqa: E402
from callbacksurvey.core.testdb_ops import controlled_cleanup  # noqa: E402
from callbacksurvey.main import create_app  # noqa: E402
from callbacksurvey.modules.assignment import engine as selection  # noqa: E402
from callbacksurvey.modules.configuration import facts  # noqa: E402
from callbacksurvey.modules.configuration.synthetic_seed import seed_cp02  # noqa: E402
from callbacksurvey.modules.organisation.bootstrap import bootstrap_organisation  # noqa: E402

WORKERS, INTAKES = 10, 1000
VALIDATIONS, FREEZES, EVALUATIONS = 200, 20, 10_000
RULES, LEAVES = 50, 10
TARGETS = {"validation_p95_ms": 1000.0, "rule_evaluation_p95_ms": 20.0, "intake_p95_ms": 500.0}
SURVEYS = ["PSV_GENERAL", "PSV_ILP_NFTF", "PSV_ENHANCED", "PSV_DETAILED"]
PSV, SFU = "POST_SALE_VERIFICATION", "SERVICE_FOLLOW_UP"


def _require(condition: bool, what: object) -> None:
    """Stop the measurement with a clear message; never continue on a broken setup."""
    if not condition:
        raise SystemExit(f"performance setup failed: {what}")


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round(q * (len(ordered) - 1))))
    return round(ordered[k], 3)


def _summary(values: list[float]) -> dict[str, float]:
    return {
        "count": len(values),
        "p50_ms": _pct(values, 0.50),
        "p95_ms": _pct(values, 0.95),
        "p99_ms": _pct(values, 0.99),
        "mean_ms": round(statistics.fmean(values), 3),
        "max_ms": round(max(values), 3),
    }


def _machine() -> dict[str, str]:
    def sh(*cmd: str) -> str:
        try:
            # fixed local `sysctl` arguments only; no external input
            return subprocess.run(cmd, capture_output=True, text=True, check=False).stdout.strip()  # noqa: S603
        except OSError:
            return "unknown"

    return {
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "cpu": sh("sysctl", "-n", "machdep.cpu.brand_string") or platform.processor(),
        "cpu_cores": str(os.cpu_count()),
        "memory_bytes": sh("sysctl", "-n", "hw.memsize"),
        "python": platform.python_version(),
    }


# --- workload 2 and 3: a 50-rule set with 10 comparisons per rule --------------------------------


def band(i: int) -> tuple[str, str]:
    """Rule i applies to premiums in its own band; bands do not touch."""
    low = 1000 + i * 1000
    return f"{low}.00", f"{low + 999}.99"


def complex_rules(products: list[str]) -> dict[str, Any]:
    """50 enabled rules, 10 comparisons each, over customer fields and the calculated field.
    Every rule is reachable; rule i decides only for premiums in band i."""
    rules = []
    for i in range(RULES):
        low, high = band(i)
        when = {
            "all": [
                {"fact": "input:/policy/premium/amount", "op": "between", "value": [low, high]},
                {"fact": "input:/policy/premium/amount", "op": "gte", "value": low},
                {"fact": "input:/policy/product_type", "op": "in", "value": products},
                {"fact": "input:/policy/sales_channel", "op": "in", "value": ["F2F", "NFTF"]},
                {
                    "any": [
                        {"fact": "input:/selected_client", "op": "is_true"},
                        {"fact": "input:/selected_client", "op": "is_false"},
                    ]
                },
                {
                    "any": [
                        {"fact": "input:/policy/is_replacement", "op": "is_true"},
                        {"fact": "input:/policy/is_replacement", "op": "is_false"},
                    ]
                },
                {
                    "fact": "derived:risk_tier",
                    "op": "in",
                    "value": ["STANDARD", "ELEVATED", "HIGH"],
                },
                {"fact": "case:is_synthetic", "op": "is_true"},
            ]
        }
        _require(sum(1 for _ in _leaves(when)) == LEAVES, "each rule needs 10 comparisons")
        rules.append(
            {
                "rule_id": f"band-{i:02d}",
                "name": f"Premium band {i + 1}",
                "priority": (i + 1) * 10,
                "enabled": True,
                "on_unknown": "BLOCK",
                "when": when,
                "then": {"survey_code": SURVEYS[i % len(SURVEYS)]},
            }
        )
    return {
        "allowed_survey_codes": SURVEYS,
        "explicit_request": "DISABLED",
        "rules": rules,
        "default": {"action": "ASSIGN", "survey_code": "PSV_GENERAL"},
    }


def _leaves(condition: Any) -> Any:
    if isinstance(condition, dict):
        for key in ("all", "any"):
            if key in condition:
                for child in condition[key]:
                    yield from _leaves(child)
                return
        if "fact" in condition:
            yield condition


def customer(i: int, base: dict[str, Any], products: list[str]) -> tuple[dict[str, Any], str]:
    """Synthetic customer i and the survey the 50 rules must give it. Every 51st customer is
    below all bands ("Otherwise"); the others fall into band i mod 50, so most evaluations run
    through many rules before one applies."""
    out = copy.deepcopy(base)
    slot = i % (RULES + 1)
    policy = out["policy"]
    policy["product_type"] = products[i % len(products)]
    policy["sales_channel"] = "NFTF" if i % 3 == 0 else "F2F"
    policy["is_replacement"] = i % 4 == 0
    out["selected_client"] = i % 5 == 0
    if slot == RULES:
        policy["premium"]["amount"] = "500.00"
        return out, "PSV_GENERAL"
    low = 1000 + slot * 1000
    policy["premium"]["amount"] = f"{low + (i * 7) % 999}.{i % 100:02d}"
    return out, SURVEYS[slot % len(SURVEYS)]


def scenarios(base: dict[str, Any], products: list[str]) -> list[dict[str, Any]]:
    """Required coverage: one example per rule and one for "Otherwise"."""
    out = []
    for i in range(RULES + 1):
        variables, survey = customer(i, base, products)
        out.append(
            {
                "scenario_id": f"band-{i:02d}" if i < RULES else "below-all-bands",
                "name": f"Premium band {i + 1}" if i < RULES else "Below every band",
                "variables": variables,
                "requested_survey_code": None,
                "expected": {
                    "outcome": "ASSIGNED",
                    "survey_code": survey,
                    "pending_reason": None,
                    "rule_id": f"band-{i:02d}" if i < RULES else None,
                },
            }
        )
    return out


def measure_rule_evaluation(
    program: dict[str, Any], document: dict[str, Any], base: dict[str, Any], products: list[str]
) -> dict[str, Any]:
    """10,000 in-process evaluations: calculated fields, then the rules, as intake does."""
    registry = facts.program_registry(program["input_schema"], program["program_document"])
    case = {"case:market_code": "SG", "case:program_code": PSV, "case:is_synthetic": True}
    people = [customer(i, base, products) for i in range(RULES + 1)]

    def target(code: str) -> selection.Target:
        return selection.Target("AVAILABLE") if code in SURVEYS else selection.NOT_LIVE

    def once(variables: dict[str, Any]) -> selection.Trace:
        inputs = facts.lookup_in(variables, case)
        derived = facts.evaluate_derived_detail(program["program_document"], registry, inputs)
        return selection.evaluate(
            rule_document=document,
            registry=registry,
            lookup=facts.with_derived(inputs, derived),
            derived=derived,
            requested_survey_code=None,
            targets=target,
        )

    for variables, _ in people:  # warm-up, excluded
        once(variables)
    timings: list[float] = []
    wrong = 0
    started = time.perf_counter()
    for n in range(EVALUATIONS):
        variables, survey = people[n % len(people)]
        t0 = time.perf_counter()
        trace = once(variables)
        timings.append((time.perf_counter() - t0) * 1000)
        if trace.outcome["survey_code"] != survey or trace.outcome["kind"] != selection.ASSIGNED:
            wrong += 1
    wall = time.perf_counter() - started
    return {
        **_summary(timings),
        "incorrect_results": wrong,
        "evaluations_per_second": round(EVALUATIONS / wall, 1),
        "rules": RULES,
        "comparisons_per_rule": LEAVES,
        "note": "in-process, single thread; calculated field evaluated in every run; "
        "one warm-up pass over the 51 customers excluded",
    }


# --- workload 1: a 12-section, 120-step survey -------------------------------------------------


def big_survey(base: dict[str, Any]) -> dict[str, Any]:
    """Verification (1 step, from the library) and 11 inline sections with 119 steps: 120 steps,
    conditions on 40 of them, 30 answer-specific routes."""
    document = copy.deepcopy(base)
    sections = [s for s in document["sections"] if s["alias"] == "verification"]
    sizes = [11] * 10 + [9]
    conditions = routes = 0
    ilp_or_par = {"fact": "input:/policy/product_type", "op": "in", "value": ["ILP", "PAR"]}
    for n, size in enumerate(sizes):
        steps = []
        for k in range(size):
            tail = k >= size - 4  # the last four questions of a section are optional
            step = m2.question(f"q{n:02d}_{k:02d}", required=not tail, on_decline="CONTINUE")
            conditional = (tail and k != size - 4) or (not tail and k % 5 == 1)
            if conditional and conditions < 40:
                step["applicable_if"] = ilp_or_par
                conditions += 1
            if tail and k < size - 1 and routes < 30:
                step["routes"] = [
                    {
                        "when": {"fact": f"answer:{step['key']}", "op": "is_false"},
                        "go_to": {"special": "NEXT_SECTION"},
                        "label": "Nothing more on this topic",
                    }
                ]
                routes += 1
            steps.append(step)
        sections.append(m2.inline(f"topic_{n:02d}", *steps))
    document["sections"] = sections
    document["metadata"]["title"] = "Synthetic performance survey"
    counted = sum(len(s["inline"]["steps"]) for s in sections if "inline" in s) + 1
    shape = (len(sections), counted, conditions, routes)
    _require(shape == (12, 120, 40, 30), shape)
    return document


async def measure_survey(api: httpx.AsyncClient) -> dict[str, Any]:
    staff = cp02.staff(m3.MKR)
    general = await m2.by_code(api, "survey", "PSV_GENERAL")
    live = await m2.get_version(api, "survey", general["active_version"]["version_id"])
    draft = await m2.create(api, "survey", "PERF_BIG", "Synthetic performance survey")
    saved = await m2.save(
        api,
        "survey",
        draft,
        big_survey(live["definition_document"]),
        reference_program_version_id=await m2.program_version_id(api, PSV),
    )
    url = f"{m2.SV}/{saved['version_id']}"
    first = (await api.post(f"{url}/validate", headers=staff)).json()
    if first["error_count"]:
        raise SystemExit(f"performance survey does not validate: {first['findings'][:5]}")
    validations: list[float] = []
    started = time.perf_counter()
    for _ in range(VALIDATIONS):
        t0 = time.perf_counter()
        r = await api.post(f"{url}/validate", headers=staff)
        validations.append((time.perf_counter() - t0) * 1000)
        _require(r.status_code == 200, r.text)
    wall = time.perf_counter() - started
    acknowledged = [
        {"code": f["code"], "pointer": f["pointer"]}
        for f in first["findings"]
        if f["severity"] == "W"
    ]
    freezes: list[float] = []
    version = saved
    for n in range(FREEZES):
        t0 = time.perf_counter()
        r = await api.post(
            f"{m2.SV}/{version['version_id']}/submit",
            headers=staff,
            json={
                "expected_row_version": version["row_version"],
                "change_note": "Synthetic performance run",
                "acknowledged_warnings": acknowledged,
            },
        )
        freezes.append((time.perf_counter() - t0) * 1000)
        _require(r.status_code == 200, r.text)
        pending = r.json()
        if n == FREEZES - 1:
            break
        # Take the submission back and start the next draft from it, with ordinary commands.
        r = await api.post(
            f"{m2.SV}/{pending['version_id']}/cancel-submission",
            headers=staff,
            json={
                "expected_row_version": pending["row_version"],
                "comment": "Synthetic performance run",
            },
        )
        _require(r.status_code == 200, r.text)
        r = await api.post(
            f"{m2.SURVEYS}/{draft['survey_id']}/versions",
            headers=staff,
            json={"based_on_version_id": pending["version_id"]},
        )
        _require(r.status_code == 201, r.text)
        version = r.json()
    return {
        "survey": {
            "sections": 12,
            "steps": 120,
            "steps_with_conditions": 40,
            "routes": 30,
            "warnings_acknowledged": len(acknowledged),
        },
        "validation": {
            **_summary(validations),
            "throughput_rps": round(VALIDATIONS / wall, 1),
            "operation": "POST /api/v1/survey-versions/{id}/validate (sequential, one caller)",
        },
        "freeze": {
            **_summary(freezes),
            "operation": "POST /api/v1/survey-versions/{id}/submit: validation, pin resolution, "
            "graph compilation, hashing, evidence, review, events and audit in one transaction",
        },
    }


# --- workload 3: intake under the complex rule set ---------------------------------------------


async def measure_intake(
    client: httpx.AsyncClient, base: dict[str, Any], products: list[str]
) -> dict[str, Any]:
    source, supervisor = cp02.source_a(), cp02.staff(m3.SUP)
    follow_up = {
        "priority": ("READY", "SFU_PRIORITY"),
        "satisfaction-topic": ("READY", "SFU_STANDARD"),
        "no-match": ("PENDING_ASSIGNMENT", "NO_RULE_MATCHED"),
        "missing-previous-score": ("PENDING_ASSIGNMENT", "RULE_INPUT_UNKNOWN"),
    }
    names = list(follow_up)
    latencies: list[float] = []
    errors = 0
    expected: dict[str, tuple[str, str]] = {}
    sem = asyncio.Semaphore(WORKERS)

    async def intake(i: int) -> None:
        nonlocal errors
        if i % 2:
            variables, survey = customer(i // 2, base, products)
            program, want = PSV, ("READY", survey)
        else:
            name = names[(i // 2) % len(names)]
            variables, program, want = m3.customer(SFU, name), SFU, follow_up[name]
        body = {
            "external_reference_id": f"PERF3-{i:05d}",
            "program_code": program,
            "market_code": "SG",
            "phone_number": "+6580000001",
            "variables": variables,
        }
        async with sem:
            t0 = time.perf_counter()
            r = await client.post("/api/v1/callback-requests", headers=source, json=body)
            latencies.append((time.perf_counter() - t0) * 1000)
        if r.status_code != 201:
            errors += 1
        else:
            expected[r.json()["case_id"]] = want

    for _ in range(10):  # warm-up, excluded from the results
        await client.get("/health/ready")
    started = time.perf_counter()
    await asyncio.gather(*(intake(i) for i in range(INTAKES)))
    wall = time.perf_counter() - started

    # Correctness, not timed: every case read back and compared with what the rules must give.
    wrong: list[str] = []

    async def verify(case_id: str, want: tuple[str, str]) -> None:
        async with sem:
            r = await client.get(f"/api/v1/callback-cases/{case_id}", headers=supervisor)
        case = r.json()
        got = (
            case.get("status"),
            (case.get("assignment") or {}).get("survey_code")
            if case.get("status") == "READY"
            else case.get("assignment_reason"),
        )
        if r.status_code != 200 or got != want:
            wrong.append(case_id)

    await asyncio.gather(*(verify(c, w) for c, w in expected.items()))
    return {
        **_summary(latencies),
        "errors": errors,
        "throughput_rps": round(INTAKES / wall, 1),
        "cases_verified": len(expected),
        "incorrect_assignments": len(wrong),
        "mix": "50% POST_SALE_VERIFICATION under the 50-rule set (51 customer patterns: each "
        "rule and Otherwise), 50% SERVICE_FOLLOW_UP under its own rules (ready and waiting)",
    }


async def main() -> int:
    settings = testdb.test_settings().model_copy(
        update={
            "organisation_code": "SYNTH_ORG",
            "auth_issuer": tokens.ISSUER,
            "auth_audience": tokens.AUDIENCE,
            "auth_staff_clients": [tokens.STAFF_CLIENT],
            "auth_synthetic_enabled": True,
            # PERFORMANCE-MEASUREMENT-ONLY OVERRIDE (see the module docstring). The application
            # default is 300 per person per minute and is not changed by this script.
            "rate_limit_per_minute": 1_000_000,
        }
    )
    target = testdb.test_target(settings)
    require_test_target(target)
    engine = build_engine(target, pool_size=10, max_overflow=10)
    db = Database(engine, target)
    await db.verify_destination()
    lock = await engine.connect()
    await lock.execute(text("SET lock_timeout = '15min'"))
    await lock.execute(text("SELECT pg_advisory_lock(:k)"), {"k": testdb.ADVISORY_LOCK_KEY})
    await lock.commit()
    async with engine.connect() as conn:
        pg_version = str(await conn.scalar(text("SHOW server_version")))
        await controlled_cleanup(conn, target)
    try:
        org = await bootstrap_organisation(db, settings, "Synthetic organisation")
        await seed_cp02(db, settings, org)
        app = create_app(
            settings,
            database=db,
            token_validator=tokens.validator(),
            clock=SystemClock(),
            keyring=Keyring.ephemeral(),
        )
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
        )
        task = asyncio.create_task(server.serve())
        while not server.started:  # noqa: ASYNC110 - uvicorn exposes no 'started' event
            await asyncio.sleep(0.05)
        limits = httpx.Limits(max_connections=WORKERS, max_keepalive_connections=WORKERS)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", limits=limits, timeout=60
        ) as client:
            client.app = app  # type: ignore[attr-defined]
            # Fixtures through the lifecycle, then the 50-rule set through the lifecycle.
            await m3.world(client, db)
            pv, draft = await m3.new_rule_draft(client, PSV)
            r = await client.get(f"{cp03.PV}/{pv}", headers=cp02.staff(m3.MKR))
            program = r.json()
            policy = program["input_schema"]["properties"]["policy"]["properties"]
            products = list(policy["product_type"]["enum"])
            base = m3.customer(PSV, "ordinary-sale")
            document = complex_rules(products)
            saved = await m3.save_rules(client, draft, document, scenarios(base, products))
            report = await m3.validate_rules(client, saved["version_id"])
            blocking = [f for f in report["findings"] if f["severity"] == "E"]
            if blocking:
                raise SystemExit(f"performance rule set does not validate: {blocking[:5]}")
            await m3.release_rules(client, saved)

            survey = await measure_survey(client)
            rules = measure_rule_evaluation(program, document, base, products)
            intake = await measure_intake(client, base, products)
        server.should_exit = True
        await task
        met = {
            "validation_p95": survey["validation"]["p95_ms"] <= TARGETS["validation_p95_ms"],
            "rule_evaluation_p95": rules["p95_ms"] <= TARGETS["rule_evaluation_p95_ms"],
            "intake_p95": intake["p95_ms"] <= TARGETS["intake_p95_ms"],
            "no_errors": intake["errors"] == 0,
            "assignments_correct": intake["incorrect_assignments"] == 0
            and rules["incorrect_results"] == 0
            and intake["cases_verified"] == INTAKES,
        }
        result: dict[str, Any] = {
            "acceptance": "AC-F004-052 / TC-F004-052; AC-F005-029 / TC-F005-029 (NFR-PERF-003)",
            "status": "local engineering targets on one development machine; not a production "
            "SLA and not evidence of voice-call concurrency",
            "configuration": {
                "transport": "HTTP/1.1 loopback, uvicorn single process, access log off",
                "database": "callbacksurvey_test (local PostgreSQL), pool 10 + 10",
                "concurrency": WORKERS,
                "intake_requests": INTAKES,
                "rate_limit": "raised to 1,000,000 per minute for this process only "
                "(application default: 300 per person per minute, unchanged)",
                "warm_up": "10 readiness calls before the intake run; one pass over the 51 "
                "customers before the in-process evaluations; the first validation (which also "
                "checks the survey is valid) is not among the 200 timed runs",
                "caching": "no result cache: every validation, freeze and intake evaluates "
                "from the stored documents; JSON Schema validators are compiled once per process",
                "fixtures": "CP-03 synthetic fixture set and the 50-rule set, both published "
                "through the ordinary lifecycle (submit, approve, publish)",
            },
            "machine": {**_machine(), "postgresql": pg_version},
            "survey_validation": survey,
            "rule_evaluation": rules,
            "intake": intake,
            "targets": TARGETS,
            "targets_met": met,
            "all_targets_met": all(met.values()),
        }
        out = ROOT / ".local" / "perf-cp03.json"
        out.parent.mkdir(exist_ok=True)
        out.write_text(json.dumps(result, indent=2))
        print(json.dumps(result, indent=2))
        return 0 if result["all_targets_met"] else 1
    finally:
        async with engine.connect() as conn:
            await controlled_cleanup(conn, target)
        await lock.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": testdb.ADVISORY_LOCK_KEY})
        await lock.close()
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

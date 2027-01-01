"""Local performance measurement for AC-F002-019 / TC-F002-019 (NFR-PERF-003). Dev tool only.

Starts the real API (uvicorn, loopback HTTP) on the validated test schema `callbacksurvey_test`
with test-only token signing and ephemeral keys, then runs 10 concurrent workers sending
1,000 intake requests (both synthetic programs) and 1,000 staff case-detail GETs.
Records p50/p95/p99, errors, workload and machine details to .local/perf-intake.json.
Target: p95 <= 500 ms. A miss is reported, never hidden. The in-process rate limiter
(CP-01 documented limitation) is raised for the measurement so that it does not throttle it.
"""

from __future__ import annotations

import asyncio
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
from tests.support import cp02, testdb, tokens  # noqa: E402

from callbacksurvey.core.clock import SystemClock  # noqa: E402
from callbacksurvey.core.crypto import Keyring  # noqa: E402
from callbacksurvey.core.db import Database, build_engine  # noqa: E402
from callbacksurvey.core.dbtarget import require_test_target  # noqa: E402
from callbacksurvey.core.testdb_ops import controlled_cleanup  # noqa: E402
from callbacksurvey.main import create_app  # noqa: E402
from callbacksurvey.modules.access.synthetic_seed import seed_synthetic  # noqa: E402
from callbacksurvey.modules.configuration.synthetic_seed import seed_cp02  # noqa: E402
from callbacksurvey.modules.organisation.bootstrap import bootstrap_organisation  # noqa: E402

WORKERS, INTAKES, READS, TARGET_P95_MS = 10, 1000, 1000, 500.0


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round(q * (len(ordered) - 1))))
    return round(ordered[k], 2)


def _summary(values: list[float]) -> dict[str, float]:
    return {
        "count": len(values),
        "p50_ms": _pct(values, 0.50),
        "p95_ms": _pct(values, 0.95),
        "p99_ms": _pct(values, 0.99),
        "mean_ms": round(statistics.fmean(values), 2),
        "max_ms": round(max(values), 2),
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


async def main() -> int:
    settings = testdb.test_settings().model_copy(
        update={
            "organisation_code": "SYNTH_ORG",
            "auth_issuer": tokens.ISSUER,
            "auth_audience": tokens.AUDIENCE,
            "auth_staff_clients": [tokens.STAFF_CLIENT],
            "auth_synthetic_enabled": True,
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
        await seed_synthetic(db, settings)
        await seed_cp02(db, settings, org)
        await cp02.register(db, settings, "SYNTH_SOURCE_A", cp02.CLIENT_A)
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
        base = f"http://127.0.0.1:{port}"
        source = cp02.source_a()
        staff = cp02.staff("supervisor")
        latencies: dict[str, list[float]] = {"intake": [], "get_case": []}
        errors: dict[str, int] = {"intake": 0, "get_case": 0}
        case_ids: list[str] = []
        sem = asyncio.Semaphore(WORKERS)
        limits = httpx.Limits(max_connections=WORKERS, max_keepalive_connections=WORKERS)
        async with httpx.AsyncClient(base_url=base, limits=limits, timeout=30) as client:

            async def intake(i: int) -> None:
                body = cp02.insurance(f"PERF-{i:05d}") if i % 2 else cp02.follow_up(f"PERF-{i:05d}")
                async with sem:
                    t0 = time.perf_counter()
                    r = await client.post("/api/v1/callback-requests", headers=source, json=body)
                    latencies["intake"].append((time.perf_counter() - t0) * 1000)
                if r.status_code != 201:
                    errors["intake"] += 1
                else:
                    case_ids.append(r.json()["case_id"])

            async def read(i: int) -> None:
                cid = case_ids[i % len(case_ids)]
                async with sem:
                    t0 = time.perf_counter()
                    r = await client.get(f"/api/v1/callback-cases/{cid}", headers=staff)
                    latencies["get_case"].append((time.perf_counter() - t0) * 1000)
                if r.status_code != 200:
                    errors["get_case"] += 1

            for warm in range(10):  # warm-up, excluded from the results
                await client.get("/health/ready")
                _ = warm
            started = time.perf_counter()
            await asyncio.gather(*(intake(i) for i in range(INTAKES)))
            intake_wall = time.perf_counter() - started
            started = time.perf_counter()
            await asyncio.gather(*(read(i) for i in range(READS)))
            read_wall = time.perf_counter() - started
        server.should_exit = True
        await task
        report: dict[str, Any] = {
            "acceptance": "AC-F002-019 / TC-F002-019 (NFR-PERF-003)",
            "workload": {
                "concurrency": WORKERS,
                "intake_requests": INTAKES,
                "intake_mix": "50% POST_SALE_VERIFICATION v1, 50% SERVICE_FOLLOW_UP v1",
                "case_reads": READS,
                "case_read_operation": "GET /api/v1/callback-cases/{id} (staff, masked CaseDetail)",
                "transport": "HTTP/1.1 loopback, uvicorn single process",
                "database": "callbacksurvey_test (local PostgreSQL)",
                "rate_limit_note": "in-process rate limiter raised for the measurement",
            },
            "machine": {**_machine(), "postgresql": pg_version},
            "intake": {
                **_summary(latencies["intake"]),
                "errors": errors["intake"],
                "throughput_rps": round(INTAKES / intake_wall, 1),
            },
            "get_case": {
                **_summary(latencies["get_case"]),
                "errors": errors["get_case"],
                "throughput_rps": round(READS / read_wall, 1),
            },
            "target_p95_ms": TARGET_P95_MS,
        }
        report["target_met"] = (
            report["intake"]["p95_ms"] <= TARGET_P95_MS
            and report["get_case"]["p95_ms"] <= TARGET_P95_MS
            and errors["intake"] == errors["get_case"] == 0
        )
        out = ROOT / ".local" / "perf-intake.json"
        out.parent.mkdir(exist_ok=True)
        out.write_text(json.dumps(report, indent=2))
        print(json.dumps(report, indent=2))
        return 0 if report["target_met"] else 1
    finally:
        async with engine.connect() as conn:
            await controlled_cleanup(conn, target)
        await lock.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": testdb.ADVISORY_LOCK_KEY})
        await lock.close()
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

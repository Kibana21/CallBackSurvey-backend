"""CP-04 Milestone 2: generate the workflow examples kept in the evidence package
(`make examples-cp04`).

For each of the six synthetic survey fixtures (read from the specs exactly as the fixture loader
publishes them) this writes, through the real compiler and the real context builder:

  canonical/workflow-snapshot.json        internal canonical workflow (never given to a model)
  outline.json, outline.txt               business-readable conversation flow
  provider/<MODE>.<release>.json          provider-safe context (conversation-context.v1)
  provider/<MODE>.<release>.prompt.md     the same context as the readable prompt

and for two running synthetic conversations the contexts actually built before verification,
at the moment verification passes, and after it fails. It also writes the size comparison.

No database, no model, no network. Token figures are ESTIMATES (characters / 4).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from tests.support import cp04  # noqa: E402
from tests.support.cp04 import Conv  # noqa: E402
from tests.unit.conversation.test_engine_golden import PSV_A, SFU_C  # noqa: E402

from callbacksurvey.modules.conversation import context as contexts  # noqa: E402
from callbacksurvey.modules.conversation import interface  # noqa: E402

OUT = cp04.CONTRACTS.parent / "08-delivery" / "acceptance-evidence" / "CP-04" / "M2-examples"
RUN = "0b6f2d0e-3a41-4f0a-8c1d-5c2e7a9d0001"
ORDER = (
    "PSV_ILP_NFTF",
    "PSV_DETAILED",
    "PSV_GENERAL",
    "PSV_ENHANCED",
    "SFU_STANDARD",
    "SFU_PRIORITY",
)


def write(path: Path, content: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        content if isinstance(content, str) else json.dumps(content, indent=2, ensure_ascii=False)
    )
    path.write_text(text if text.endswith("\n") else text + "\n")


def fixture(code: str) -> dict[str, Any]:
    c = cp04.compiled(code)
    docs = interface.workflow_documents(
        c.snapshot, c.program.input_schema, c.program.program_document
    )
    base = OUT / code
    write(base / "canonical" / "workflow-snapshot.json", docs["canonical"]["snapshot"])
    write(base / "outline.json", docs["outline"])
    write(base / "outline.txt", docs["outline_text"])
    row: dict[str, Any] = {
        "survey": code,
        "states": len(c.snapshot["states"]),
        "questions": sum(1 for s in c.snapshot["states"] if s["type"] == "question"),
        "canonical_characters": docs["canonical"]["size"]["characters"],
    }
    for mode in contexts.MODES:
        for release in ("before_verification", "verified"):
            entry = docs["provider"][mode][release]
            write(base / "provider" / f"{mode}.{release}.json", entry["json"])
            write(base / "provider" / f"{mode}.{release}.prompt.md", entry["prompt"])
            row[f"{mode}.{release}"] = entry["size"]
    return row


def running(code: str, customer: dict[str, Any], replies: dict[str, Any], wrong: str) -> None:
    """Contexts of a conversation in progress, with a synthetic customer's data."""
    base = OUT / "running" / code

    def dump(c: Conv, label: str, kind: str = "SESSION_START", release: bool = False) -> None:
        for mode in contexts.MODES:
            ctx = contexts.build_context(
                c.engine, c.state, c.values, run_id=RUN, mode=mode, kind=kind, release=release
            )
            write(base / f"{label}.{mode}.json", ctx)
            write(base / f"{label}.{mode}.prompt.md", contexts.render_prompt(ctx))

    c = Conv(code, customer)
    dump(c, "1-session-start-before-verification")
    names = list(replies)
    gate = next(i for i, k in enumerate(names) if k.startswith("verification."))
    c.run({k: replies[k] for k in names[:gate]})
    dump(c, "2-at-the-verification-question", kind="UPDATE")
    c.run({k: replies[k] for k in names[: gate + 1]})
    if c.state["gates"]["identity"] != "PASSED":
        raise RuntimeError("the scripted customer was not verified")
    dump(c, "3-update-when-verification-passes", kind="UPDATE", release=True)
    dump(c, "4-session-start-after-verification")
    c.run({k: replies[k] for k in names[: gate + 4]})
    dump(c, "5-ordinary-update-after-verification", kind="UPDATE")
    failed = Conv(code, customer).run({k: replies[k] for k in names[:gate]})
    for _ in range(3):
        if failed.ended is None:
            failed.answer(wrong)
    if failed.ended is None or failed.ended["end_reason"] != "IDENTITY_FAILED":
        raise RuntimeError("the scripted verification failure did not happen")
    dump(failed, "6-after-verification-failed")


def main() -> None:
    rows = [fixture(code) for code in ORDER]
    running("SFU_STANDARD", cp04.CU_C, SFU_C, "Someone Else")
    running("PSV_ILP_NFTF", cp04.CU_A, PSV_A, "Someone Else")
    write(
        OUT / "sizes.json",
        {"token_count_is_estimate": True, "method": "characters / 4", "surveys": rows},
    )
    head = (
        "# Context size comparison (generated)\n\n"
        "Characters are exact for the generated documents. **Token figures are estimates "
        "(characters / 4); no model tokenizer was used and no model was called.** "
        '"Before" is the session start before verification; "verified" is the same context '
        "with the whole workflow released.\n\n"
        "| Survey | States | Questions | Canonical (chars, internal) | STEP_BY_STEP JSON | "
        "FULL_WORKFLOW JSON before | FULL_WORKFLOW JSON verified | HYBRID JSON before | "
        "HYBRID JSON verified | FULL_WORKFLOW prompt verified | HYBRID prompt verified |\n"
        "|---|---|---|---|---|---|---|---|---|---|---|\n"
    )

    def cell(size: dict[str, Any], form: str = "json") -> str:
        return f"{size[form]['characters']:,} / ~{size[form]['approx_tokens']:,}"

    body = ""
    for r in rows:
        body += (
            f"| {r['survey']} | {r['states']} | {r['questions']} | {r['canonical_characters']:,} | "
            f"{cell(r['STEP_BY_STEP.verified'])} | "
            f"{cell(r['FULL_WORKFLOW.before_verification'])} | "
            f"{cell(r['FULL_WORKFLOW.verified'])} | {cell(r['HYBRID.before_verification'])} | "
            f"{cell(r['HYBRID.verified'])} | {cell(r['FULL_WORKFLOW.verified'], 'prompt')} | "
            f"{cell(r['HYBRID.verified'], 'prompt')} |\n"
        )
    write(OUT / "sizes.md", head + body)
    sys.stdout.write(head + body)
    files = sorted(p for p in OUT.rglob("*") if p.is_file())
    sys.stdout.write(f"\n{len(files)} files written under {OUT}\n")


if __name__ == "__main__":
    main()

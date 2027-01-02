"""CP-04 Milestone 1 demonstration (`make demo-cp04`).

Runs synthetic conversations through the real snapshot compiler and the real Conversation
Execution Engine, in memory: no database, no model, no network, no real data. The surveys are the
synthetic fixtures in the specs repository, read exactly as the fixture loader publishes them.
(The same conversations through the run service and the test database are in
tests/integration/conversation/test_runs.py.)
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.support import cp04
from tests.support.cp04 import DECLINE, Conv
from tests.unit.conversation.test_engine_golden import PSV_A, SFU_C

GENERAL = {k: v for k, v in PSV_A.items() if not k.startswith(("nftf", "enhanced"))}
CONDITIONAL = ("ROUTE", "APPLICABILITY_SKIP", "GATE_PASS", "DECLINE")


def line(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def structure(code: str) -> None:
    snap = cp04.compiled(code).snapshot
    kinds: dict[str, int] = {}
    for s in snap["states"]:
        kinds[s["type"]] = kinds.get(s["type"], 0) + 1
    counts = ", ".join(f"{v} {k}" for k, v in sorted(kinds.items()))
    transitions = sum(len(s["transitions"]) for s in snap["states"])
    line(f"  workflow snapshot: {len(snap['states'])} states ({counts});")
    line(f"    {transitions} transitions; hash {snap['integrity']['snapshot_hash'][:16]}…")
    pins = [
        s["alias"] + (" [inline]" if s["inline"] else f" [{s['module_code']} v{s['version_no']}]")
        for s in snap["source"]["sections"]
    ]
    line("  sections: " + ", ".join(pins))


def result(c: Conv) -> None:
    summary = c.summary()
    line("  --- result")
    line(f"  ended: {summary['how_it_ended']}")
    line(f"  verification: {summary['verification']}")
    line(f"  questions asked ({len(summary['questions_asked'])}):")
    for q in summary["questions_asked"]:
        answer = repr(q.get("answer"))
        if q.get("checked_privately"):
            answer = "checked privately: " + str(q.get("result"))
        marks = "  [mandatory]" if q["mandatory"] else ""
        marks += f"  revisions: {q['revisions']}" if q["revisions"] > 1 else ""
        line(f"    - {q['question']:<38} {q['status']:<9} {answer}{marks}")
    line(f"  not needed: {[(q['question'], q['reason']) for q in summary['not_needed']]}")
    undecided = [
        (q.get("question") or q.get("section"), q["cause"]) for q in summary["could_not_be_decided"]
    ]
    line(f"  could not be decided: {undecided}")
    line(f"  mandatory outstanding: {summary['mandatory_outstanding']}")
    line(f"  mandatory declined: {summary['mandatory_declined']}")
    line(f"  evidence: {summary['evidence']}   requests: {summary['requests']}")
    line("  conditional transitions taken:")
    for e in c.events:
        d = e["details"]
        if e["type"] == "STATE_TRANSITIONED" and d["transition"] in CONDITIONAL:
            line(f"    {d['transition']:<18} {d['state_from']} -> {d['state_to']}")
    changed = [r for r in c.revisions if r["revision_no"] > 1 or r["revision_reason"] != "INITIAL"]
    if changed:
        line("  response revisions other than a first answer:")
    for r in changed:
        value = (r["answer"] or {}).get("value")
        if "verification" in r["question_key"]:
            value = "(private)"
        line(
            f"    {r['question_key']} #{r['revision_no']} {r['answer_status']} "
            f"{r['revision_reason']} applicability={r['applicability']} value={value!r}"
        )


def show(
    title: str, code: str, customer: dict[str, Any], replies: dict[str, Any], **kw: Any
) -> Conv:
    line()
    line("=" * 100)
    line(title)
    line("=" * 100)
    structure(code)
    c = Conv(code, customer)
    line("  --- conversation (A: assistant, as delivered by the engine; C: the scripted reply)")
    shown = 0

    def flush() -> None:
        nonlocal shown
        for text in c.said[shown:]:
            line(f"  A: {text}")
        shown = len(c.said)

    flush()
    correction = kw.get("correct")
    for _ in range(100):
        if c.ended is not None:
            break
        if correction and c.key == correction[0]:
            question, value = correction[1]
            line(f"  C: (corrects an earlier answer) {question} -> {value!r}")
            out = c.correct(question, value)
            line(f"     -> {out.result} {out.outcome}; the conversation goes to {c.key}")
            correction = None
            flush()
            continue
        if c.at == "gate:disclosure":
            reply: Any = "AGREED"
        elif c.key in replies:
            reply = replies[c.key]
        else:
            break
        private = c.last.directive["question"].get("checked_privately")
        if reply is DECLINE:
            line("  C: (declines to answer)")
            out = c.decline()
        else:
            line(f"  C: {'(answer given; checked privately)' if private else repr(reply)}")
            out = c.answer(reply)
        line(f"     -> {out.result} {out.outcome or out.error_code}")
        if kw.get("try_completion") == (c.at or ""):
            early = c.call("request_completion")
            line(f"  agent asks to finish early -> {early.result} {early.error_code}")
            line(f"     outstanding (opaque aliases): {early.directive['outstanding_mandatory']}")
        flush()
    result(c)
    return c


def main() -> None:
    line("CP-04 Milestone 1 demonstration: synthetic data only.")
    line("No model, provider, database or network is used.")
    show(
        "1. Insurance post-sale verification, completed (PSV_ILP_NFTF; CU-A; several modules)",
        "PSV_ILP_NFTF",
        cp04.CU_A,
        PSV_A,
    )
    first = {**SFU_C, "service.issue_resolved": True, "service.satisfaction_score": 7}
    show(
        "2. Non-insurance service follow-up, completed, with a correction (SFU_STANDARD; CU-C)",
        "SFU_STANDARD",
        cp04.CU_C,
        first,
        correct=("service.contact_again", ("service.satisfaction_score", 4)),
    )
    show(
        "3. NEGATIVE: completion correctly refused (PSV_GENERAL; the customer declines the "
        "question that decides whether a mandatory question applies)",
        "PSV_GENERAL",
        cp04.CU_A,
        {**GENERAL, "replacement.replaced_existing": DECLINE},
        try_completion="step:replacement.documents_received",
    )
    show(
        "4. NEGATIVE: verification fails; nothing about the purchase is said (PSV_GENERAL; CU-B)",
        "PSV_GENERAL",
        cp04.CU_B,
        {"opening.good_time": True, "verification.full_name": "William Lim"},
    )
    line()


if __name__ == "__main__":
    main()

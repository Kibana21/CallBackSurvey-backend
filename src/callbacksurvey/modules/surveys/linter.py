"""Checks for library modules, conversation styles and surveys (configuration-authoring.md §8.2).

One pipeline: the same functions answer "validate" on demand and run authoritatively inside
Submit for approval. Findings carry a code, a severity, a pointer into the document and controlled
parameters; they never echo wording. Everything is computed from documents passed in (no I/O).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from referencing import Registry, Resource

from callbacksurvey.modules.conditions import engine
from callbacksurvey.modules.conditions.engine import FactType
from callbacksurvey.modules.configuration import facts as program_facts
from callbacksurvey.modules.configuration.facts import EXPOSURE_ORDER, EXPOSURES
from callbacksurvey.modules.configuration.validation import Finding
from callbacksurvey.modules.surveys import graph as graphs
from callbacksurvey.modules.surveys.model import (
    ANSWER_STATUSES,
    CONTROL,
    FORMATTERS,
    GATE_RESULTS,
    LANG,
    MATCH_RESULTS,
    PLATFORM_LANGUAGES,
    Section,
    answer_type,
    as_dict,
    esc,
    spoken_texts,
    tokens,
    unbalanced,
)

DOC = "definition_document"
SCHEMA_DIR = "04-contracts/survey-schemas"
SCHEMA_FILES = {
    "condition": "condition.v1.schema.json",
    "module": "module-definition.v1.schema.json",
    "profile": "conversation-profile.v1.schema.json",
    "survey": "survey-definition.v2.schema.json",
}
MAX_SCHEMA_FINDINGS = 50
RUN_FACTS: dict[str, FactType] = {
    "run:language": FactType("string", optional=False),
    "run:clarifications_exhausted": FactType("boolean", optional=False),
}
COMPARABLE = {
    "EXACT": {"string", "enum", "integer", "decimal", "date"},
    "CASE_INSENSITIVE": {"string", "enum"},
    "NUMERIC_TOLERANCE": {"integer", "decimal"},
    "DATE": {"date", "date-time"},
}
ANSWER_KINDS = {
    "YES_NO": {"boolean"},
    "SINGLE_CHOICE": {"string", "enum"},
    "MULTI_SELECT": set(),
    "NUMBER": {"integer", "decimal"},
    "FREE_TEXT": {"string", "enum", "date", "date-time", "integer", "decimal"},
}


def _f(code: str, severity: str, pointer: str, **params: str | int | bool) -> Finding:
    return Finding(code, severity, DOC, pointer, dict(params))


# --- JSON Schema ----------------------------------------------------------------------------


@lru_cache(maxsize=2)
def _validators(specs_path: str) -> dict[str, Draft202012Validator]:
    docs = {
        name: json.loads((Path(specs_path) / SCHEMA_DIR / file).read_text())
        for name, file in SCHEMA_FILES.items()
    }
    registry: Registry[Any] = Registry().with_resources(
        [(d["$id"], Resource.from_contents(d)) for d in docs.values()]
    )
    return {name: Draft202012Validator(d, registry=registry) for name, d in docs.items()}


def _leaf_errors(err: ValidationError) -> list[ValidationError]:
    """Descend into the branch of a `oneOf` that the author evidently meant (a section is a
    library reference or an inline module), so the pointer reaches the real defect."""
    if err.validator != "oneOf" or not err.context or not isinstance(err.instance, dict):
        return [err]
    instance = err.instance
    if "inline" in instance or "module" in instance:
        branch = 1 if "inline" in instance else 0
        chosen = [c for c in err.context if list(c.schema_path)[:1] == [branch]]
        return [leaf for c in chosen for leaf in _leaf_errors(c)] or [err]
    return [err]


def _schema_findings(validator: Draft202012Validator, document: Any) -> list[Finding]:
    out: list[Finding] = []
    errors = sorted(
        validator.iter_errors(document), key=lambda e: [str(p) for p in e.absolute_path]
    )
    for top in errors:
        for err in _leaf_errors(top):
            path = [str(p) for p in err.absolute_path]
            pointer = "".join("/" + esc(p) for p in path)
            last = path[-1] if path else ""
            code, reason = "SUR-001", str(err.validator)
            if last == "options" and err.validator in ("minItems", "maxItems"):
                code = "SUR-010"
            elif last in ("key", "alias") and err.validator == "pattern":
                code = "SUR-002"
            elif err.validator == "maxLength" and LANG.match(last):
                code = "SUR-025"
            elif (
                err.validator == "not"
                and isinstance(err.instance, dict)
                and "routes" in err.instance
            ):
                code, reason = "SUR-009", "route_on_statement"
            elif path[:1] == ["inactivity"] or path[:2] == ["limits", "max_duration_seconds"]:
                code = "SUR-021"
            out.append(_f(code, "E", pointer, reason=reason))
            if len(out) >= MAX_SCHEMA_FINDINGS:
                return out
    return out


# --- context --------------------------------------------------------------------------------


@dataclass
class Program:
    """The program version a module or survey is being written for (drafting reference)."""

    input_schema: Any
    program_document: Any
    code: str = ""

    @property
    def registry(self) -> dict[str, FactType]:
        return program_facts.program_registry(self.input_schema, self.program_document)

    @property
    def verification_required(self) -> bool:
        doc = self.program_document if isinstance(self.program_document, dict) else {}
        return doc.get("verification_required") is not False


@dataclass
class Context:
    program: Program | None
    languages: tuple[str, ...] = PLATFORM_LANGUAGES
    exposure: dict[str, str] = field(default_factory=dict)  # the survey's own choices
    fallbacks: dict[str, Any] = field(default_factory=dict)
    indicator_tags: frozenset[str] | None = None  # None: not checked (module on its own)
    standalone: bool = False  # a library module checked on its own

    def __post_init__(self) -> None:
        self.registry: dict[str, FactType] = self.program.registry if self.program else {}


@dataclass
class Answers:
    """Every answer the sections produce: qualified key -> (section index, step index, type)."""

    table: dict[str, tuple[int, int, FactType, bool]] = field(default_factory=dict)

    @classmethod
    def of(cls, sections: list[Section]) -> Answers:
        out = cls()
        for sec in sections:
            for i, step in enumerate(sec.steps):
                t = answer_type(step)
                if t is not None:
                    out.table[sec.qualified(str(step.get("key")))] = (
                        sec.index,
                        i,
                        t,
                        isinstance(step.get("expected"), dict),
                    )
        return out


def _normalise(fact: str, sec: Section) -> str:
    """`answer:key` written inside a section means that section's own question."""
    for ns in ("answer:", "answer_status:", "answer_match:"):
        if fact.startswith(ns):
            name = fact[len(ns) :]
            return fact if "." in name or not sec.alias else f"{ns}{sec.alias}.{name}"
    return fact


def _site_registry(
    sections: list[Section],
    answers: Answers,
    ctx: Context,
    sec: Section,
    upto: int,
    *,
    own_answer: bool = False,
    whole_module: bool = False,
    routes: bool = False,
) -> tuple[dict[str, FactType], set[str]]:
    """Facts usable at one place, and facts that exist but are produced later.

    `upto` is the step index the condition belongs to (-1: the section itself). A question's own
    answer is usable in its routes; a gate sees every answer of its own module."""
    now: dict[str, FactType] = dict(ctx.registry)
    later: set[str] = set()
    if routes:
        now.update(RUN_FACTS)
    identity = next((s.index for s in sections if s.kind == "IDENTITY"), None)
    for name, (s_idx, i, t, has_expected) in answers.table.items():
        earlier = s_idx < sec.index or (
            s_idx == sec.index and (whole_module or i < upto or (own_answer and i == upto))
        )
        produced = {
            f"answer:{name}": t,
            f"answer_status:{name}": FactType("enum", enum=ANSWER_STATUSES, optional=False),
        }
        if has_expected:
            produced[f"answer_match:{name}"] = FactType("enum", enum=MATCH_RESULTS, optional=False)
        if earlier:
            now.update(produced)
        else:
            later.update(produced)
    gate = FactType("enum", enum=GATE_RESULTS, optional=False)
    now["gate:disclosure"] = gate
    if identity is not None:
        if sec.index > identity:
            now["gate:identity"] = gate
        else:
            later.add("gate:identity")
    if sec.kind == "CONCLUSION":
        now["gate:completion"] = gate
    else:
        later.add("gate:completion")
    return now, later


def _rewrite(condition: Any, sec: Section) -> Any:
    """The same condition with answer facts written in full (section.question)."""
    if isinstance(condition, dict):
        out = {k: _rewrite(v, sec) for k, v in condition.items()}
        if isinstance(out.get("fact"), str) and "where" not in condition:
            out["fact"] = _normalise(out["fact"], sec)
        elif isinstance(out.get("fact"), str):
            out["fact"] = _normalise(condition["fact"], sec)
            out["where"] = condition["where"]
        return out
    if isinstance(condition, list):
        return [_rewrite(c, sec) for c in condition]
    return condition


def qualified_condition(condition: Any, sec: Section) -> Any:
    return _rewrite(condition, sec)


def _condition(
    condition: Any,
    pointer: str,
    sections: list[Section],
    answers: Answers,
    ctx: Context,
    sec: Section,
    upto: int,
    **site: bool,
) -> list[Finding]:
    """SUR-006, -007, -008 and -023 for one condition."""
    if not condition:
        return []
    out: list[Finding] = []
    now, later = _site_registry(sections, answers, ctx, sec, upto, **site)
    full = _rewrite(condition, sec)
    where = pointer if sec.content_pointer is not None or pointer.startswith("/sections") else ""
    for problem in engine.check(full, now, pointer):
        at = problem.pointer if where else sec.pointer
        fact = problem.fact or ""
        if problem.reason in ("too_deep", "too_many_conditions"):
            out.append(_f("SUR-001", "E", at, reason=problem.reason))
        elif problem.reason == "unknown_fact":
            if fact in later:
                out.append(_f("SUR-008", "E", at, fact=fact))
            elif fact.startswith(("input:", "derived:")) and ctx.program is None:
                out.append(_f("SUR-006", "E", at, fact=fact, reason="no_reference_program"))
            else:
                out.append(_f("SUR-006", "E", at, fact=fact))
        else:
            out.append(_f("SUR-007", "E", at, fact=fact, reason=problem.reason))
    inputs = {k: v for k, v in now.items() if k.startswith("input:")}
    for leaf in engine.may_be_unknown(full, inputs, pointer):
        at = leaf.pointer if where else sec.pointer
        out.append(_f("SUR-023", "W", at, fact=str(leaf.node.get("fact"))))
    return out


# --- wording --------------------------------------------------------------------------------


def exposure_of(fact: str, ctx: Context, expected: frozenset[str]) -> str:
    """How a customer field is shared with the assistant in this survey (§4.4)."""
    if fact in expected:
        return "BACKEND_ONLY"
    chosen = ctx.exposure.get(fact)
    if chosen in EXPOSURES:
        return str(chosen)
    t = ctx.registry.get(fact)
    default = program_facts.default_exposure(t.classification if t else None)
    if ctx.program is None:
        return default
    limit = program_facts.sharing_limit(
        ctx.program.program_document, fact, t.classification if t else None
    )
    return limit if EXPOSURE_ORDER[limit] > EXPOSURE_ORDER[default] else default


def _text(
    texts: list[tuple[str, dict[str, str]]],
    ctx: Context,
    expected: frozenset[str],
    *,
    before_gate: bool,
    frame: bool = False,
    collapse_to: str | None = None,
    check_languages: bool = True,
) -> list[Finding]:
    """SUR-020 (languages), SUR-025 (tokens), SUR-006 (unknown field), SUR-015 / SUR-030."""
    out: list[Finding] = []
    for pointer, text in texts:
        at = collapse_to if collapse_to is not None else pointer
        if check_languages:
            for lang in ctx.languages:
                if lang not in text:
                    out.append(_f("SUR-020", "E", at, language=lang, reason="missing"))
            for lang in text:
                if lang not in ctx.languages:
                    out.append(_f("SUR-020", "E", at, language=lang, reason="not_supported"))
        for lang, value in text.items():
            where = at if collapse_to is not None else f"{pointer}/{lang}"
            if CONTROL.search(value) or unbalanced(value):
                out.append(_f("SUR-025", "E", where, reason="malformed_text"))
            for _body, fact, formatter in tokens(value):
                if fact is None:
                    out.append(_f("SUR-025", "E", where, reason="malformed_field_reference"))
                    continue
                t = ctx.registry.get(fact)
                if t is None:
                    reason = "no_reference_program" if ctx.program is None else "unknown_field"
                    out.append(_f("SUR-006", "E", where, fact=fact, reason=reason))
                    continue
                if t.kind in ("array", "object_array"):
                    out.append(_f("SUR-025", "E", where, fact=fact, reason="list_cannot_be_spoken"))
                elif formatter is not None and (
                    formatter not in FORMATTERS or t.kind not in FORMATTERS[formatter]
                ):
                    out.append(_f("SUR-025", "E", where, fact=fact, reason="format_not_allowed"))
                level = exposure_of(fact, ctx, expected)
                if level == "BACKEND_ONLY":
                    code = "SUR-030" if frame and before_gate else "SUR-015"
                    out.append(_f(code, "E", where, fact=fact, reason="never_shared"))
                elif level == "POST_VERIFICATION" and before_gate:
                    code = "SUR-030" if frame else "SUR-015"
                    out.append(_f(code, "E", where, fact=fact, reason="before_verification"))
    return out


# --- conversation style ---------------------------------------------------------------------


def validate_profile(definition: Any, specs_path: str) -> list[Finding]:
    out = _schema_findings(_validators(specs_path)["profile"], definition)
    if not isinstance(definition, dict):
        return out
    language = as_dict(definition.get("language"))
    supported = [x for x in language.get("supported", []) if isinstance(x, str)]
    for i, lang in enumerate(supported):
        if lang not in PLATFORM_LANGUAGES:
            out.append(
                _f(
                    "SUR-020",
                    "E",
                    f"/language/supported/{i}",
                    language=lang,
                    reason="not_supported",
                )
            )
    if language.get("default") not in supported and supported:
        out.append(_f("SUR-020", "E", "/language/default", reason="default_not_supported"))
    languages = tuple(x for x in supported if x in PLATFORM_LANGUAGES) or PLATFORM_LANGUAGES
    for pointer, text in spoken_texts(definition):
        disclosure = pointer.startswith("/disclosures/")
        for lang in languages:
            if lang not in text:
                code = "SUR-022" if disclosure else "SUR-020"
                out.append(_f(code, "E", pointer, language=lang, reason="missing"))
        for lang, value in text.items():
            if lang not in languages:
                out.append(_f("SUR-020", "E", pointer, language=lang, reason="not_supported"))
            if CONTROL.search(value) or unbalanced(value):
                out.append(_f("SUR-025", "E", f"{pointer}/{lang}", reason="malformed_text"))
            for _body, fact, _fmt in tokens(value):
                if fact is None:
                    out.append(
                        _f("SUR-025", "E", f"{pointer}/{lang}", reason="malformed_field_reference")
                    )
    if not isinstance(definition.get("disclosures"), dict):
        out.append(_f("SUR-022", "E", "/disclosures", reason="missing"))
    steps = definition.get("inactivity")
    if isinstance(steps, list) and all(isinstance(s, dict) for s in steps) and steps:
        seconds = [s.get("after_seconds") for s in steps]
        for i in range(1, len(seconds)):
            a, b = seconds[i - 1], seconds[i]
            if isinstance(a, int) and isinstance(b, int) and b <= a:
                out.append(
                    _f("SUR-021", "E", f"/inactivity/{i}/after_seconds", reason="not_increasing")
                )
        if steps[-1].get("action") != "END":
            out.append(
                _f("SUR-021", "E", f"/inactivity/{len(steps) - 1}/action", reason="last_must_end")
            )
        for i, s in enumerate(steps[:-1]):
            if s.get("action") == "END":
                out.append(_f("SUR-021", "E", f"/inactivity/{i}/action", reason="ends_too_early"))
    return _dedupe(out)


# --- sections -------------------------------------------------------------------------------


def _expected_facts(sections: list[Section]) -> frozenset[str]:
    return frozenset(
        str(step["expected"].get("fact"))
        for sec in sections
        for step in sec.steps
        if isinstance(step.get("expected"), dict)
    )


def _steps(
    sections: list[Section], answers: Answers, ctx: Context, expected: frozenset[str]
) -> list[Finding]:
    out: list[Finding] = []
    identity = next((s.index for s in sections if s.kind == "IDENTITY"), None)
    for sec in sections:
        before_gate = identity is not None and sec.index <= identity
        if identity is None:
            # No verification in this survey: nothing is ever "after verification". A library
            # module checked on its own is judged by where its kind is placed.
            before_gate = not ctx.standalone or sec.kind in ("OPENING", "IDENTITY")
        collapse = sec.pointer if sec.content_pointer is None else None
        base = sec.content_pointer or ""
        seen: set[str] = set()
        out += _condition(
            sec.definition.get("applicable_if"),
            f"{base}/applicable_if",
            sections,
            answers,
            ctx,
            sec,
            -1,
        )
        if sec.extra_condition:
            out += _condition(
                sec.extra_condition, f"{sec.pointer}/applicable_if", sections, answers, ctx, sec, -1
            )
        gate = sec.definition.get("gate")
        if sec.kind == "IDENTITY":
            if not isinstance(gate, dict):
                out.append(_f("SUR-018", "E", sec.pointer or "/gate", reason="gate_missing"))
            else:
                attempts = gate.get("max_attempts")
                if not isinstance(attempts, int) or not 1 <= attempts <= 3:
                    out.append(_f("SUR-018", "E", f"{base}/gate/max_attempts", reason="attempts"))
                own = {
                    f"{ns}:{sec.qualified(str(s.get('key')))}"
                    for s in sec.steps
                    for ns in ("answer", "answer_status", "answer_match")
                }
                full = _rewrite(gate.get("pass_when"), sec)
                for leaf in engine.leaves(full, f"{base}/gate/pass_when"):
                    if str(leaf.node.get("fact")) not in own:
                        at = leaf.pointer if collapse is None else collapse
                        out.append(_f("SUR-018", "E", at, reason="reads_other_answers"))
                out += [
                    f
                    for f in _condition(
                        gate.get("pass_when"),
                        f"{base}/gate/pass_when",
                        sections,
                        answers,
                        ctx,
                        sec,
                        len(sec.steps),
                        whole_module=True,
                    )
                    if f.code != "SUR-006" or f.params.get("fact") in own
                ]
        elif isinstance(gate, dict):
            out.append(
                _f(
                    "SUR-018",
                    "E",
                    f"{base}/gate" if collapse is None else collapse,
                    reason="gate_outside_verification",
                )
            )
        for i, step in enumerate(sec.steps):
            key = str(step.get("key"))
            here = sec.step_pointer(i)
            if key in seen:
                out.append(_f("SUR-002", "E", sec.step_pointer(i, "/key"), key=key))
            seen.add(key)
            out += _condition(
                step.get("applicable_if"),
                sec.step_pointer(i, "/applicable_if"),
                sections,
                answers,
                ctx,
                sec,
                i,
            )
            routes, route_base = sec.routes(i)
            conditions: list[str] = []
            closed = False
            for r, route in enumerate(routes):
                rp = f"{route_base}/{r}"
                if step.get("type") == "STATEMENT":
                    out.append(_f("SUR-009", "E", rp, reason="route_on_statement"))
                canonical = json.dumps(route.get("when"), sort_keys=True)
                if closed:
                    out.append(_f("SUR-014", "E", rp, reason="after_always"))
                elif canonical in conditions:
                    out.append(_f("SUR-014", "E", rp, reason="same_condition"))
                conditions.append(canonical)
                closed = closed or engine.is_always(route.get("when"))
                out += _condition(
                    route.get("when"),
                    f"{rp}/when",
                    sections,
                    answers,
                    ctx,
                    sec,
                    i,
                    own_answer=True,
                    routes=True,
                )
            remedial = step.get("remedial")
            if isinstance(remedial, dict):
                out += _condition(
                    remedial.get("when"),
                    sec.step_pointer(i, "/remedial/when"),
                    sections,
                    answers,
                    ctx,
                    sec,
                    i,
                    own_answer=True,
                )
            out += _options(step, sec, i)
            out += _expected(step, sec, i, ctx)
            if ctx.indicator_tags is not None:
                rubric = as_dict(step.get("rubric"))
                for t_i, tag in enumerate(rubric.get("indicator_tags", []) or []):
                    if tag not in ctx.indicator_tags:
                        out.append(
                            _f(
                                "SUR-006",
                                "E",
                                sec.step_pointer(i, f"/rubric/indicator_tags/{t_i}"),
                                reason="unknown_indicator",
                                tag=str(tag),
                            )
                        )
            if (
                step.get("type") != "STATEMENT"
                and step.get("required") is True
                and step.get("on_decline") == "CONTINUE"
            ):
                out.append(_f("SUR-024", "W", here, reason="required_but_may_decline", key=key))
            texts = spoken_texts(
                {k: step.get(k) for k in ("prompt", "clarification", "remedial", "options")},
                here if collapse is None else "",
            )
            out += _text(
                texts,
                ctx,
                expected,
                before_gate=before_gate or sec.kind in ("OPENING", "IDENTITY"),
                collapse_to=collapse,
            )
    return out


def _options(step: dict[str, Any], sec: Section, i: int) -> list[Finding]:
    out: list[Finding] = []
    options = step.get("options")
    if step.get("type") not in ("SINGLE_CHOICE", "MULTI_SELECT") or not isinstance(options, list):
        return out
    values = [o.get("value") for o in options if isinstance(o, dict)]
    if len(set(values)) != len(values):
        out.append(_f("SUR-010", "E", sec.step_pointer(i, "/options"), reason="duplicate_value"))
    lo, hi = step.get("min_selected"), step.get("max_selected")
    if isinstance(lo, int) and isinstance(hi, int) and lo > hi:
        out.append(_f("SUR-010", "E", sec.step_pointer(i, "/min_selected"), reason="min_above_max"))
    if isinstance(hi, int) and hi > len(values):
        out.append(_f("SUR-010", "E", sec.step_pointer(i, "/max_selected"), reason="above_options"))
    return out


def _expected(step: dict[str, Any], sec: Section, i: int, ctx: Context) -> list[Finding]:
    """SUR-017: an answer on file is compared privately with a field of a comparable type."""
    expected = step.get("expected")
    if not isinstance(expected, dict):
        return []
    fact = str(expected.get("fact"))
    at = sec.step_pointer(i, "/expected")
    t = ctx.registry.get(fact)
    if t is None:
        reason = "no_reference_program" if ctx.program is None else "unknown_field"
        return [_f("SUR-006", "E", at, fact=fact, reason=reason)]
    kinds = COMPARABLE.get(str(expected.get("match")), set()) & ANSWER_KINDS.get(
        str(step.get("type")), set()
    )
    out = []
    if t.kind not in kinds:
        out.append(_f("SUR-017", "E", at, fact=fact, reason="not_comparable"))
    if ctx.exposure.get(fact) in ("IMMEDIATE", "POST_VERIFICATION"):
        out.append(_f("SUR-017", "E", at, fact=fact, reason="must_never_be_shared"))
    return out


def _graph_findings(sections: list[Section], answers: Answers, g: graphs.Graph) -> list[Finding]:
    """SUR-009 (targets), SUR-011 (reachable), SUR-012 (required questions), SUR-013 (endings)."""
    out = [_f("SUR-009", "E", p.pointer, reason=p.reason) for p in g.route_problems]
    for node in graphs.unreachable_steps(g):
        sec = node.section
        if sec is None or node.step_index is None:
            continue
        out.append(_f("SUR-011", "E", sec.step_pointer(node.step_index), key=str(node.id)[5:]))
    for node in graphs.dead_ends(g):
        out.append(_f("SUR-013", "E", _node_pointer(node), node=node.id))
    registry: dict[str, FactType] = {}
    for name, (_s, _i, t, _e) in answers.table.items():
        registry[f"answer:{name}"] = t
    for edge in g.edges:
        if edge.kind != "ROUTE":
            continue
        source = g.node(edge.source)
        if source is None or source.section is None:
            continue
        known = engine.implied_values(_rewrite(edge.when, source.section))
        lookup = _known_lookup(known)
        for node in graphs.jumped_over(g, edge):
            if not node.mandatory or node.section is None or node.step is None:
                continue
            sec = node.section
            conditions = [
                _rewrite(c, sec)
                for c in (
                    sec.definition.get("applicable_if"),
                    sec.extra_condition,
                    node.step.get("applicable_if"),
                )
                if c
            ]
            asked = (
                engine.evaluate({"all": conditions}, registry, lookup)
                if conditions
                else engine.TRUE
            )
            if asked != engine.FALSE:
                out.append(
                    _f(
                        "SUR-012",
                        "E",
                        edge.pointer or _node_pointer(source),
                        skipped=sec.qualified(str(node.step.get("key"))),
                    )
                )
    return out


def _known_lookup(known: dict[str, Any]) -> engine.Lookup:
    return lambda fact: known.get(fact, engine.ABSENT)


def _node_pointer(node: graphs.Node) -> str:
    if node.section is not None and node.step_index is not None:
        return node.section.step_pointer(node.step_index)
    return node.section.pointer if node.section is not None else ""


def _placement(sections: list[Section]) -> list[Finding]:
    """SUR-005 and duplicate section names (SUR-002)."""
    out: list[Finding] = []
    seen: set[str] = set()
    for sec in sections:
        if sec.alias in seen:
            out.append(_f("SUR-002", "E", f"{sec.pointer}/alias", key=sec.alias))
        seen.add(sec.alias)
    kinds = [s.kind for s in sections]
    firsts = {kind: next((s for s in sections if s.kind == kind), None) for kind in set(kinds)}
    for kind in ("OPENING", "IDENTITY", "CONCLUSION"):
        found = [s for s in sections if s.kind == kind]
        for extra in found[1:]:
            out.append(_f("SUR-005", "E", extra.pointer, reason=f"second_{kind.lower()}"))
    opening, identity, conclusion = (
        firsts.get("OPENING"),
        firsts.get("IDENTITY"),
        firsts.get("CONCLUSION"),
    )
    if opening is not None and opening.index != 0:
        out.append(_f("SUR-005", "E", opening.pointer, reason="opening_not_first"))
    if conclusion is not None and conclusion.index != len(sections) - 1:
        out.append(_f("SUR-005", "E", conclusion.pointer, reason="conclusion_not_last"))
    if identity is not None and "STANDARD" in kinds[: identity.index]:
        out.append(_f("SUR-005", "E", identity.pointer, reason="verification_after_questions"))
    return out


def _no_guidance(sections: list[Section]) -> list[Finding]:
    """SUR-024, reported once for the whole document: questions without "things to listen for".
    Information for the approver rather than one acknowledgement per question, so that a simple
    survey can be submitted without extra steps (owner direction: simple by default)."""
    missing = [
        sec.qualified(str(step.get("key")))
        for sec in sections
        if sec.content_pointer is not None
        for step in sec.steps
        if step.get("type") != "STATEMENT" and not step.get("rubric")
    ]
    if not missing:
        return []
    return [_f("SUR-024", "I", "", reason="no_guidance", count=len(missing), first=missing[0])]


def _dedupe(findings: list[Finding]) -> list[Finding]:
    seen: set[tuple[str, str, str]] = set()
    out = []
    for f in findings:
        key = (f.code, f.pointer, json.dumps(f.params, sort_keys=True))
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


# --- library module -------------------------------------------------------------------------


def validate_module(definition: Any, program: Program | None, specs_path: str) -> list[Finding]:
    out = _schema_findings(_validators(specs_path)["module"], definition)
    if not isinstance(definition, dict):
        return out
    from callbacksurvey.modules.surveys.model import module_section

    sec = module_section(definition)
    sections = [sec]
    ctx = Context(program=program, standalone=True)
    answers = Answers.of(sections)
    expected = _expected_facts(sections)
    out += _steps(sections, answers, ctx, expected)
    g = graphs.compile_graph(sections)
    out += [f for f in _graph_findings(sections, answers, g) if f.code != "SUR-013"]
    out += _no_guidance(sections)
    return _dedupe(out)


# --- survey ---------------------------------------------------------------------------------


@dataclass
class SurveyInput:
    document: Any
    sections: list[Section]  # every section that could be built (references resolved)
    reference_findings: list[Finding]  # SUR-003 / SUR-004 from resolving the pins
    profile: dict[str, Any] | None  # the pinned conversation style's content, if it resolves
    program: Program | None
    test_only: bool = True
    dependencies_test_only: bool = True


@dataclass
class SurveyResult:
    findings: list[Finding]
    graph: graphs.Graph
    path_summary: dict[str, int] | None
    input_contract: list[dict[str, Any]]


def validate_survey(data: SurveyInput, specs_path: str) -> SurveyResult:
    document = data.document
    out = _schema_findings(_validators(specs_path)["survey"], document)
    out += data.reference_findings
    doc = document if isinstance(document, dict) else {}
    sections = data.sections
    profile = data.profile or {}
    language = as_dict(profile.get("language"))
    languages = (
        tuple(x for x in language.get("supported", []) if x in PLATFORM_LANGUAGES)
        or PLATFORM_LANGUAGES
    )
    evaluation = as_dict(doc.get("evaluation"))
    tags = frozenset(
        str(t.get("tag")) for t in evaluation.get("indicator_tags", []) or [] if isinstance(t, dict)
    )
    exposure = as_dict(doc.get("variable_exposure"))
    ctx = Context(
        program=data.program,
        languages=languages,
        exposure={str(k): str(v) for k, v in exposure.items()},
        fallbacks=as_dict(doc.get("token_fallbacks")),
        indicator_tags=tags,
    )
    answers = Answers.of(sections)
    expected = _expected_facts(sections)
    out += _placement(sections)
    out += _steps(sections, answers, ctx, expected)
    g = graphs.compile_graph(sections)
    out += _graph_findings(sections, answers, g)
    out += _no_guidance(sections)

    has_identity = any(s.kind == "IDENTITY" for s in sections)
    style_requires = profile.get("identity_verification") != "NOT_REQUIRED"
    program_requires = data.program.verification_required if data.program else True
    if not has_identity:
        if program_requires and data.program is not None:
            out.append(_f("SUR-029", "E", "/sections", reason="program_requires_verification"))
        elif style_requires:
            out.append(_f("SUR-029", "E", "/sections", reason="style_requires_verification"))
        else:
            out.append(_f("SUR-019", "W", "/sections"))

    # Sharing of customer fields (§4.4).
    for fact, level in ctx.exposure.items():
        pointer = f"/variable_exposure/{esc(fact)}"
        t = ctx.registry.get(fact)
        if t is None:
            reason = "no_reference_program" if data.program is None else "unknown_field"
            out.append(_f("SUR-006", "E", pointer, fact=fact, reason=reason))
            continue
        assert data.program is not None  # noqa: S101 - the registry is empty without a program
        limit = program_facts.sharing_limit(data.program.program_document, fact, t.classification)
        if level in EXPOSURE_ORDER and EXPOSURE_ORDER[level] < EXPOSURE_ORDER[limit]:
            out.append(_f("SUR-028", "E", pointer, fact=fact, limit=limit))
        elif level == "IMMEDIATE" and t.classification in ("PII", "CONFIDENTIAL"):
            out.append(_f("SUR-016", "W", pointer, fact=fact))

    # Wording spoken before the customer is verified: the style's opening and any override.
    overrides = (
        doc.get("profile", {}).get("overrides") if isinstance(doc.get("profile"), dict) else {}
    )
    overrides = overrides if isinstance(overrides, dict) else {}
    out += _text(
        spoken_texts(overrides, "/profile/overrides"),
        ctx,
        expected,
        before_gate=True,
        frame=True,
    )
    style_texts = spoken_texts(
        {k: profile.get(k) for k in ("opening", "disclosures", "conclusion", "handlers")}
    )
    style = _text(
        style_texts,
        ctx,
        expected,
        before_gate=True,
        frame=True,
        collapse_to="/profile",
        check_languages=False,
    )
    out += [f for f in style if f.code in ("SUR-030", "SUR-015", "SUR-006")]
    if not data.test_only and not data.dependencies_test_only:
        out.append(_f("SUR-026", "E", "/sections"))
    if not data.test_only:
        out.append(_f("SUR-026", "E", "/test_only", reason="must_be_test_only"))

    summary = graphs.path_summary(g) if not any(f.severity == "E" for f in out) else None
    if summary is not None:
        out.append(_f("SUR-027", "I", "", **summary))
    return SurveyResult(_dedupe(out), g, summary, input_contract(sections, ctx, overrides))


# --- input contract -------------------------------------------------------------------------


def _used_in_text(node: Any) -> set[str]:
    out: set[str] = set()
    for _pointer, text in spoken_texts(node):
        for value in text.values():
            out |= {fact for _b, fact, _f in tokens(value) if fact}
    return out


def input_contract(
    sections: list[Section], ctx: Context, overrides: Any = None
) -> list[dict[str, Any]]:
    """Every customer field and calculated field the content reads (§4.3), with the type the
    reference program gives it. `needs_value`: spoken without a fallback, or compared without a
    guard for a missing value."""
    used: dict[str, dict[str, Any]] = {}

    def touch(fact: str) -> dict[str, Any] | None:
        if not fact.startswith(("input:", "derived:")) or fact not in ctx.registry:
            return None
        return used.setdefault(fact, {"enum": set(), "needs": False})

    def read(condition: Any) -> None:
        if not condition:
            return
        for leaf in engine.leaves(condition):
            entry = touch(str(leaf.node.get("fact")))
            if entry is None:
                continue
            value = leaf.node.get("value")
            for v in value if isinstance(value, list) else [value]:
                if isinstance(v, str):
                    entry["enum"].add(v)
            if leaf.node.get("op") not in engine.PRESENCE and not leaf.guarded:
                entry["needs"] = True

    spoken = _used_in_text(overrides)
    for sec in sections:
        read(sec.definition.get("applicable_if"))
        read(sec.extra_condition)
        gate = sec.definition.get("gate")
        if isinstance(gate, dict):
            read(gate.get("pass_when"))
        for i, step in enumerate(sec.steps):
            read(step.get("applicable_if"))
            for route in sec.routes(i)[0]:
                read(route.get("when"))
            if isinstance(step.get("remedial"), dict):
                read(step["remedial"].get("when"))
            if isinstance(step.get("expected"), dict):
                touch(str(step["expected"].get("fact")))
            spoken |= _used_in_text(
                {k: step.get(k) for k in ("prompt", "clarification", "remedial", "options")}
            )
    for fact in spoken:
        entry = touch(fact)
        if entry is not None and fact not in ctx.fallbacks:
            entry["needs"] = True
    out = []
    for fact in sorted(used):
        t = ctx.registry[fact]
        kind = t.kind
        values = sorted(v for v in used[fact]["enum"] if kind == "enum" and v in t.enum)
        if kind == "array" and t.item is not None and t.item.kind == "enum":
            values = sorted(v for v in used[fact]["enum"] if v in t.item.enum)
        out.append(
            {
                "fact": fact,
                "type": kind,
                "enum_values": values,
                "needs_value": bool(used[fact]["needs"]),
            }
        )
    return out


def unsatisfied(contract: list[dict[str, Any]] | None, program: Program) -> list[dict[str, str]]:
    """Why a program version does not satisfy an input contract; empty when it does (§4.3)."""
    registry = program.registry
    out: list[dict[str, str]] = []
    for entry in contract or []:
        fact = str(entry.get("fact"))
        t = registry.get(fact)
        if t is None:
            out.append({"fact": fact, "reason": "missing"})
            continue
        if t.kind != entry.get("type"):
            out.append({"fact": fact, "reason": "type"})
            continue
        allowed = set(t.enum) | (set(t.item.enum) if t.item is not None else set())
        if any(v not in allowed for v in entry.get("enum_values", []) or []):
            out.append({"fact": fact, "reason": "value"})
        elif entry.get("needs_value") and t.optional:
            out.append({"fact": fact, "reason": "optional"})
    return out

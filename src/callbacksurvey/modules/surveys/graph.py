"""Graph compiler (configuration-authoring.md §5.3-§5.5).

Turns an ordered list of sections into the explicit conversation graph: the fixed frame
(opening, disclosure, verification gate, completion gate, closing), every question, the routes,
the skips, the standard handlers and the endings. The graph is what the routing picture draws,
what the checks analyse and what the engine will consume at CP-04. Authors never write it.

Routes only go forward, so the graph has no cycles and every conversation ends.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from callbacksurvey.modules.conditions import engine
from callbacksurvey.modules.surveys.model import HANDLERS, TERMINALS, Section

COMPILER_VERSION = "cp03-graph-1"
START = "frame:opening"
COMPLETED = "end:COMPLETED"
FLOW_KINDS = frozenset({"DEFAULT", "ROUTE", "APPLICABILITY_SKIP", "GATE_PASS"})
PATH_CAP = 10**12
STAGE = {"OPENING": "OPENING", "IDENTITY": "IDENTITY", "CONCLUSION": "CONCLUSION"}


@dataclass
class Node:
    id: str
    kind: str  # FRAME | GATE | STEP | HANDLER | TERMINAL
    label: str
    stage: str | None = None
    section: Section | None = None
    step_index: int | None = None
    terminal: str | None = None
    position: int = 0  # order along the main flow (used to tell what a route jumps over)

    @property
    def step(self) -> dict[str, Any] | None:
        if self.section is None or self.step_index is None:
            return None
        return self.section.steps[self.step_index]

    @property
    def mandatory(self) -> bool:
        s = self.step
        return bool(s and s.get("type") != "STATEMENT" and s.get("required") is True)


@dataclass
class Edge:
    source: str
    target: str
    kind: str
    order: int | None = None
    when: Any = None
    label: str | None = None
    pointer: str | None = None  # where the author wrote it (routes)

    @property
    def id(self) -> str:
        suffix = "" if self.order is None else f"#{self.order}"
        return f"{self.source}>{self.target}:{self.kind}{suffix}"


@dataclass
class RouteProblem:
    pointer: str
    reason: str  # missing_target | backward | section_target_in_library_module | gate_bypass


@dataclass
class Graph:
    nodes: list[Node] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    route_problems: list[RouteProblem] = field(default_factory=list)

    def node(self, node_id: str) -> Node | None:
        return next((n for n in self.nodes if n.id == node_id), None)

    def out(self, node_id: str) -> list[Edge]:
        return [e for e in self.edges if e.source == node_id]


def step_id(section: Section, key: str) -> str:
    return f"step:{section.qualified(key)}"


def section_id(section: Section) -> str:
    return f"section:{section.alias}" if section.alias else "section:"


def compile_graph(sections: list[Section]) -> Graph:
    g = Graph()
    pos = 0

    def add(node: Node) -> Node:
        nonlocal pos
        pos += 1
        node.position = pos
        g.nodes.append(node)
        return node

    identity_at = next((s.index for s in sections if s.kind == "IDENTITY"), None)
    conclusion = next((s for s in sections if s.kind == "CONCLUSION"), None)

    def entry(k: int) -> str:
        return section_id(sections[k]) if k < len(sections) else "gate:completion"

    def after(k: int) -> str:
        return "gate:identity" if sections[k].kind == "IDENTITY" else entry(k + 1)

    add(Node(START, "FRAME", "Greeting and purpose", "OPENING"))
    add(Node("frame:disclosure", "FRAME", "Assistant and recording disclosure", "OPENING"))
    add(Node("gate:disclosure", "GATE", "Customer agrees to continue", "OPENING"))
    g.edges.append(Edge(START, "frame:disclosure", "DEFAULT"))
    g.edges.append(Edge("frame:disclosure", "gate:disclosure", "DEFAULT"))
    g.edges.append(Edge("gate:disclosure", entry(0), "GATE_PASS"))
    g.edges.append(Edge("gate:disclosure", "end:END_REFUSED", "GATE_FAIL"))

    for k, sec in enumerate(sections):
        stage = STAGE.get(sec.kind, "BODY")
        sid = section_id(sec)
        add(Node(sid, "FRAME", sec.title[:200], stage, section=sec))
        steps = sec.steps
        first = step_id(sec, str(steps[0].get("key"))) if steps else after(k)
        g.edges.append(Edge(sid, first, "DEFAULT"))
        conditions = [c for c in (sec.definition.get("applicable_if"), sec.extra_condition) if c]
        if conditions:
            when = conditions[0] if len(conditions) == 1 else {"all": conditions}
            g.edges.append(Edge(sid, after(k), "APPLICABILITY_SKIP", when=when))
        keys = [str(s.get("key")) for s in steps]
        for i, step in enumerate(steps):
            nid = step_id(sec, keys[i])
            add(Node(nid, "STEP", str(step.get("title") or keys[i])[:200], stage, sec, i))
            following = step_id(sec, keys[i + 1]) if i + 1 < len(steps) else after(k)
            skip_to = following  # a question that does not apply is passed over in order
            routes, base = sec.routes(i)
            closed = False  # an "always" route leaves nothing after it
            for order, route in enumerate(routes):
                if closed:
                    break
                pointer = f"{base}/{order}"
                target, reason = _target(
                    route.get("go_to"), sections, k, i, keys, identity_at, conclusion, after, entry
                )
                if reason:
                    g.route_problems.append(RouteProblem(f"{pointer}/go_to", reason))
                if target:
                    label = route.get("label") if isinstance(route.get("label"), str) else None
                    g.edges.append(
                        Edge(nid, target, "ROUTE", order, route.get("when"), label, pointer)
                    )
                closed = engine.is_always(route.get("when"))
                if closed:
                    # An "always" route is where the conversation goes whatever happens here.
                    following = target or following
            if not closed:
                g.edges.append(Edge(nid, following, "DEFAULT"))
            if step.get("applicable_if"):
                g.edges.append(
                    Edge(nid, skip_to, "APPLICABILITY_SKIP", when=step.get("applicable_if"))
                )
            if step.get("type") != "STATEMENT":
                decline = step.get("on_decline")
                end = f"end:{decline}" if decline in TERMINALS else following
                g.edges.append(Edge(nid, end, "DECLINE"))
                g.edges.append(Edge(nid, following, "CLARIFICATION_LIMIT"))
        if sec.kind == "IDENTITY":
            gate = sec.definition.get("gate")
            gate = gate if isinstance(gate, dict) else {}
            add(Node("gate:identity", "GATE", "Customer verified", "IDENTITY", section=sec))
            g.edges.append(
                Edge("gate:identity", entry(k + 1), "GATE_PASS", when=gate.get("pass_when"))
            )
            fail = gate.get("on_fail") if gate.get("on_fail") in TERMINALS else "END_UNVERIFIABLE"
            g.edges.append(Edge("gate:identity", f"end:{fail}", "GATE_FAIL"))

    add(Node("gate:completion", "GATE", "Required questions covered", "CONCLUSION"))
    add(Node("frame:closing", "FRAME", "Closing", "CONCLUSION"))
    g.edges.append(Edge("gate:completion", "frame:closing", "GATE_PASS"))
    g.edges.append(Edge("gate:completion", "end:END_UNVERIFIABLE", "GATE_FAIL"))
    g.edges.append(Edge("frame:closing", COMPLETED, "DEFAULT"))
    for name, label, outcome in HANDLERS:
        add(Node(f"handler:{name}", "HANDLER", label))
        g.edges.append(Edge(f"handler:{name}", f"end:{outcome}", "HANDLER"))
    for outcome, label in (
        ("COMPLETED", "Conversation completed"),
        ("END_UNVERIFIABLE", "Ended: could not be verified"),
        ("END_REFUSED", "Ended: customer declined"),
        ("HANDOFF", "Handed over to a person"),
        ("WRONG_PERSON", "Ended: wrong number"),
        ("CALLBACK_REQUESTED", "Ended: callback requested"),
        ("UNSUPPORTED_LANGUAGE", "Ended: language not supported"),
        ("UNRESPONSIVE", "Ended: no response"),
        ("TIMEOUT", "Ended: time limit"),
    ):
        add(Node(f"end:{outcome}", "TERMINAL", label, terminal=outcome))
    return g


def _target(
    go_to: Any,
    sections: list[Section],
    k: int,
    i: int,
    keys: list[str],
    identity_at: int | None,
    conclusion: Section | None,
    after: Any,
    entry: Any,
) -> tuple[str | None, str | None]:
    """(node id, problem). A route that would go around the verification gate is refused."""
    sec = sections[k]
    if not isinstance(go_to, dict):
        return None, "missing_target"
    before_gate = identity_at is not None and k <= identity_at
    if "step" in go_to:
        key = str(go_to["step"])
        if key not in keys:
            return None, "missing_target"
        return (step_id(sec, key), None) if keys.index(key) > i else (None, "backward")
    if "section" in go_to:
        if sec.content_pointer is None and str(keys[i]) not in sec.route_overrides:
            return None, "section_target_in_library_module"
        alias = str(go_to["section"])
        found = next((s for s in sections if s.alias == alias), None)
        if found is None:
            return None, "missing_target"
        if found.index <= k:
            return None, "backward"
        if before_gate and identity_at is not None and found.index > identity_at:
            return None, "gate_bypass"
        return entry(found.index), None
    special = go_to.get("special")
    if special in TERMINALS:
        return f"end:{special}", None
    if special == "NEXT_SECTION":
        return after(k), None
    if special == "CONCLUSION":
        if before_gate:
            return None, "gate_bypass"
        if conclusion is not None and conclusion.index > k:
            return entry(conclusion.index), None
        if conclusion is not None and conclusion.index == k:
            return None, "backward"
        return "gate:completion", None
    return None, "missing_target"


# --- analyses -------------------------------------------------------------------------------


def unreachable_steps(g: Graph) -> list[Node]:
    seen = {START}
    stack = [START]
    while stack:
        for e in g.out(stack.pop()):
            # Declining or an unclear answer continues the same way as the normal flow, so only
            # the normal flow decides what can be reached.
            if e.kind in FLOW_KINDS and e.target not in seen:
                seen.add(e.target)
                stack.append(e.target)
    return [n for n in g.nodes if n.kind == "STEP" and n.id not in seen]


def dead_ends(g: Graph) -> list[Node]:
    """Nodes a conversation can be left in with nowhere to go (no ending reached)."""
    ids = {n.id for n in g.nodes}
    out = []
    for n in g.nodes:
        if n.kind in ("TERMINAL", "HANDLER"):
            continue
        onward = [
            e
            for e in g.out(n.id)
            if e.target in ids and e.kind in ("DEFAULT", "ROUTE", "GATE_PASS", "GATE_FAIL")
        ]
        if not onward:
            out.append(n)
    return out


def jumped_over(g: Graph, edge: Edge) -> list[Node]:
    """Questions that lie between a route's question and where the route goes."""
    a, b = g.node(edge.source), g.node(edge.target)
    if a is None or b is None or b.kind == "TERMINAL":
        return []
    return [n for n in g.nodes if n.kind == "STEP" and a.position < n.position < b.position]


def path_summary(g: Graph) -> dict[str, int]:
    """SUR-027 over the ways a conversation can run from the greeting to a normal completion
    (early endings and handlers are not counted)."""
    memo: dict[str, tuple[int, int, int, int, int] | None] = {}

    def walk(node_id: str) -> tuple[int, int, int, int, int] | None:
        if node_id == COMPLETED:
            return (1, 0, 0, 0, 0)
        if node_id in memo:
            return memo[node_id]
        memo[node_id] = None  # guards against a malformed (cyclic) graph
        node = g.node(node_id)
        best: tuple[int, int, int, int, int] | None = None
        for e in g.out(node_id):
            if e.kind not in FLOW_KINDS:
                continue
            rest = walk(e.target)
            if rest is None:
                continue
            asked = node is not None and node.kind == "STEP" and e.kind != "APPLICABILITY_SKIP"
            steps = 1 if asked else 0
            mand = 1 if asked and node is not None and node.mandatory else 0
            cand = (rest[0], rest[1] + steps, rest[2] + steps, rest[3] + mand, rest[4] + mand)
            best = (
                cand
                if best is None
                else (
                    min(best[0] + cand[0], PATH_CAP),
                    min(best[1], cand[1]),
                    max(best[2], cand[2]),
                    min(best[3], cand[3]),
                    max(best[4], cand[4]),
                )
            )
        memo[node_id] = best
        return best

    total = walk(START) or (0, 0, 0, 0, 0)
    return {
        "path_count": total[0],
        "shortest_path_steps": total[1],
        "longest_path_steps": total[2],
        "min_mandatory_questions": total[3],
        "max_mandatory_questions": total[4],
    }


# --- serialised forms -----------------------------------------------------------------------


def stored(g: Graph) -> dict[str, Any]:
    """The graph as it is frozen inside the survey document (survey-definition.v2 `graph`)."""
    nodes = []
    for n in g.nodes:
        item: dict[str, Any] = {"id": n.id, "kind": n.kind, "label": n.label}
        if n.section is not None and n.kind in ("STEP", "FRAME", "GATE") and n.section.alias:
            item["section"] = n.section.alias
        if n.kind == "STEP" and n.step is not None:
            item["step"] = str(n.step.get("key"))
            item["mandatory"] = n.mandatory
        nodes.append(item)
    edges = []
    for e in g.edges:
        item = {"from": e.source, "to": e.target, "kind": e.kind}
        if e.when:
            item["when"] = e.when
        if e.label:
            item["label"] = e.label
        edges.append(item)
    return {"compiler_version": COMPILER_VERSION, "nodes": nodes, "edges": edges}


def api_nodes(g: Graph) -> list[dict[str, Any]]:
    out = []
    for n in g.nodes:
        step = n.step
        sec = n.section
        out.append(
            {
                "node_id": n.id,
                "kind": n.kind,
                "label": n.label,
                "frame_stage": n.stage,
                "section_alias": sec.alias if sec is not None and sec.alias else None,
                "module_code": sec.module_code if sec is not None else None,
                "module_version_no": sec.version_no if sec is not None else None,
                "step_key": str(step.get("key")) if step else None,
                "step_type": step.get("type") if step else None,
                "required": n.mandatory if step else None,
                "terminal_outcome": n.terminal,
            }
        )
    return out


def is_unavailability_route(source_stage: str | None, kind: str, target: str) -> bool:
    """The one statement of the derived rule (owner decision Q4-6, CP-04 Milestone 1 closure):
    an answer to a question of the OPENING section whose authored route points at the "customer
    declined" ending means it is not a good time. It is unavailability, not a refusal. Authors
    have no separate ending to choose, so the conversation engine ends such a route politely as
    "not a good time", and every picture of the routing says so. Used by the workflow compiler
    and by the routing picture; nowhere else is the rule written."""
    return kind == "ROUTE" and source_stage == "OPENING" and target == "end:END_REFUSED"


def display_edges(g: Graph) -> list[dict[str, Any]]:
    """The edges for the routing picture: as stored, with `ends_as: NOT_AVAILABLE` on a route
    the engine ends as "not a good time", so the picture never words it as a refusal."""
    stages = {n.id: n.stage for n in g.nodes}
    out = api_edges(g)
    for edge in out:
        if is_unavailability_route(stages.get(edge["from"]), edge["kind"], edge["to"]):
            edge["ends_as"] = "NOT_AVAILABLE"
    return out


def api_edges(g: Graph) -> list[dict[str, Any]]:
    return [
        {
            "edge_id": e.id[:200],
            "from": e.source,
            "to": e.target,
            "kind": e.kind,
            "order": e.order,
            "condition": e.when or None,
            "label": e.label,
        }
        for e in g.edges
    ]

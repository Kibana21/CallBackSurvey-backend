"""Structural difference between two versions' content documents (FR-SUR-011).

Pure functions over JSON values. Objects are compared key by key; arrays whose items are objects
carrying a stable key (`rule_id`, `key`, `scenario_id`, `name`, `alias`) are matched by that key;
any other array is compared as one value. Pointers are RFC 6901 JSON Pointers into the document.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from callbacksurvey.modules.configuration.schema import sha256_jcs

MAX_ENTRIES = 2000
_KEYS = ("rule_id", "key", "scenario_id", "alias", "name")
_MISSING: Any = object()


@dataclass(frozen=True)
class Entry:
    document: str
    pointer: str
    change: str  # ADDED | REMOVED | CHANGED
    label: str | None
    before: Any = _MISSING
    after: Any = _MISSING

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "document": self.document,
            "pointer": self.pointer,
            "change": self.change,
            "label": self.label,
        }
        if self.before is not _MISSING:
            out["before"] = self.before
        if self.after is not _MISSING:
            out["after"] = self.after
        return out


def _esc(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _label(value: Any) -> str | None:
    if isinstance(value, dict):
        for k in ("title", "name"):
            v = value.get(k)
            if isinstance(v, str):
                return v[:200]
    return None


def _keyed(items: list[Any]) -> str | None:
    if not items or not all(isinstance(i, dict) for i in items):
        return None
    for k in _KEYS:
        values = [i.get(k) for i in items]
        if all(isinstance(v, str) for v in values) and len(set(values)) == len(values):
            return k
    return None


def _walk(document: str, pointer: str, before: Any, after: Any, out: list[Entry]) -> None:
    if before == after:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            child = f"{pointer}/{_esc(str(key))}"
            if key not in before:
                out.append(Entry(document, child, "ADDED", _label(after[key]), after=after[key]))
            elif key not in after:
                out.append(
                    Entry(document, child, "REMOVED", _label(before[key]), before=before[key])
                )
            else:
                _walk(document, child, before[key], after[key], out)
        return
    if isinstance(before, list) and isinstance(after, list):
        key = _keyed(before) if before else _keyed(after)
        if (
            key is not None
            and (not after or _keyed(after) == key)
            and (not before or _keyed(before) == key)
        ):
            old = {i[key]: i for i in before}
            new = {i[key]: i for i in after}
            for k in [*old, *[n for n in new if n not in old]]:
                child = f"{pointer}/{_esc(str(k))}"
                if k not in old:
                    out.append(Entry(document, child, "ADDED", _label(new[k]), after=new[k]))
                elif k not in new:
                    out.append(Entry(document, child, "REMOVED", _label(old[k]), before=old[k]))
                else:
                    _walk(document, child, old[k], new[k], out)
            return
    out.append(Entry(document, pointer, "CHANGED", _label(after), before=before, after=after))


def diff_documents(
    before: dict[str, Any] | None, after: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, int], bool, str]:
    """(entries, summary counts, truncated, hash of the full entry list).

    `before`/`after` map document names (`input_schema`, `program_document`, `rule_document`) to
    their content. With no `before`, every top-level member is reported as ADDED.
    """
    out: list[Entry] = []
    for name in sorted(after):
        if before is None or name not in before:
            value = after[name]
            if isinstance(value, dict) and value:
                for key in sorted(value):
                    out.append(
                        Entry(
                            name,
                            f"/{_esc(str(key))}",
                            "ADDED",
                            _label(value[key]),
                            after=value[key],
                        )
                    )
            else:
                out.append(Entry(name, "", "ADDED", None, after=value))
        else:
            _walk(name, "", before[name], after[name], out)
    entries = [e.as_dict() for e in out]
    summary = {
        "added": sum(1 for e in out if e.change == "ADDED"),
        "changed": sum(1 for e in out if e.change == "CHANGED"),
        "removed": sum(1 for e in out if e.change == "REMOVED"),
    }
    return entries[:MAX_ENTRIES], summary, len(entries) > MAX_ENTRIES, sha256_jcs(entries)

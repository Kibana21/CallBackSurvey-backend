"""Covers AC-F001-005 / TC-F001-005: specs matrix == frozen seed (DB leg in integration)."""

from __future__ import annotations

import re

from callbacksurvey.modules.access import seed_v1
from tests.support import specs

ROLE_COLUMNS = [
    "OPERATIONS_OFFICER",
    "SURVEY_MAKER",
    "SURVEY_CHECKER",
    "COMPLIANCE_REVIEWER",
    "SUPERVISOR",
    "PLATFORM_ADMIN",
    "AUDITOR",
]


def specs_matrix() -> dict[tuple[str, str], tuple[str, bool] | None]:
    md = (specs.specs_root() / "02-architecture/access-control-model.md").read_text()
    section = md.split("## 5.")[1].split("## 6.")[0]
    out: dict[tuple[str, str], tuple[str, bool] | None] = {}
    for perm, cells in re.findall(r"^\| ([a-z]+\.[a-z_]+) \| ([^\n]+) \|$", section, re.M):
        for role, c in zip(ROLE_COLUMNS, [x.strip() for x in cells.split("|")], strict=True):
            out[(role, perm)] = None if c == "—" else (c[0], c.endswith("¹"))
    return out


def seed_matrix() -> dict[tuple[str, str], tuple[str, bool] | None]:
    perms = [p for p, _, _ in seed_v1.PERMISSIONS]
    out: dict[tuple[str, str], tuple[str, bool] | None] = {
        (r, p): None for r in ROLE_COLUMNS for p in perms
    }
    for r, p, lvl, st in seed_v1.ROLE_PERMISSIONS:
        out[(r, p)] = (lvl, st)
    return out


def test_all_259_cells_match_specs() -> None:
    spec, seed = specs_matrix(), seed_matrix()
    assert len(spec) == len(seed) == 7 * 37
    assert spec == seed


def test_catalogue_and_sod_match_specs() -> None:
    md = (specs.specs_root() / "02-architecture/access-control-model.md").read_text()
    cat = re.findall(r"^\| ([a-z]+\.[a-z_]+) \| [^|]+ \| (CP-\d\d) \|$", md, re.M)
    assert [(p, cp) for p, _, cp in seed_v1.PERMISSIONS] == cat
    assert [i for i, _ in seed_v1.SOD_RULES] == re.findall(r"^\| (SOD-\d{3}) \|", md, re.M)


def test_mutation_is_detected() -> None:
    mutated = dict(seed_matrix())
    mutated[("PLATFORM_ADMIN", "audit.read")] = ("O", False)
    assert mutated != specs_matrix()

"""Covers AC-F001-005 / TC-F001-005: specs matrix == frozen seed (DB leg in integration)."""

from __future__ import annotations

import re
from pathlib import Path

from callbacksurvey.modules.access import catalogue_amendments, seed_v1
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
    # The catalogue as it stands: frozen v1 with its recorded amendments (migration 0014).
    assert [(p, cp) for p, _, cp in catalogue_amendments.permissions()] == cat
    assert [p for p, _, _ in seed_v1.PERMISSIONS] == [p for p, _ in cat]  # no code added
    assert [i for i, _ in seed_v1.SOD_RULES] == re.findall(r"^\| (SOD-\d{3}) \|", md, re.M)


def test_mutation_is_detected() -> None:
    mutated = dict(seed_matrix())
    mutated[("PLATFORM_ADMIN", "audit.read")] = ("O", False)
    assert mutated != specs_matrix()


def test_amended_descriptions_match_specs_and_their_migration() -> None:
    """CP-04 M2-F5: the `call.test` description is the same in the specification, the recorded
    amendment and the migration that applies it (the database leg is in the integration test)."""
    md = (specs.specs_root() / "02-architecture/access-control-model.md").read_text()
    described = dict(re.findall(r"^\| ([a-z]+\.[a-z_]+) \| ([^|]+) \| CP-\d\d \|$", md, re.M))
    root = Path(__file__).resolve().parents[3]
    for code, (description, checkpoint, migration) in catalogue_amendments.AMENDMENTS.items():
        assert described[code].strip() == description
        source = next((root / "migrations/versions").glob(f"{migration}_*.py")).read_text()
        assert code in source
        assert checkpoint in source
        assert " ".join(description.split()[:6]) in " ".join(source.split())
    text = catalogue_amendments.AMENDMENTS["call.test"][0]
    assert "text tests" in text
    assert "browser" in text

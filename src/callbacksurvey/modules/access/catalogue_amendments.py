"""Amendments to the frozen access catalogue v1 (`seed_v1`, applied by migration 0002).

`seed_v1` is never edited. A later change to a catalogue row is made by its own migration and
recorded here, so that the specification (access-control-model.md), this record and the database
can be compared by test (AC-F001-005). An amendment never adds a permission code, a role or a
grant.
"""

from callbacksurvey.modules.access import seed_v1

# permission code -> (description, enforced from checkpoint, migration)
AMENDMENTS: dict[str, tuple[str, str, str]] = {
    # CP-04 Milestone 2 closure item M2-F5 (owner decision, 2 Jan 2027).
    "call.test": (
        "Start or stop authorised synthetic test conversations: text tests in the Conversation "
        "Playground from CP-04, browser test attempts from CP-05. Synthetic and test "
        "configurations only",
        "CP-04",
        "0014",
    ),
}


def permissions() -> tuple[tuple[str, str, str], ...]:
    """The catalogue as it stands: v1 with the amendments applied. Same codes, same order."""
    return tuple(
        (code, *AMENDMENTS[code][:2]) if code in AMENDMENTS else (code, description, checkpoint)
        for code, description, checkpoint in seed_v1.PERMISSIONS
    )

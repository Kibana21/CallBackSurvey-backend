"""Covers AC-F001-012 (redaction unit level) / TC-F001-012."""

from __future__ import annotations

import io

from callbacksurvey.core.logging import configure_logging, get_logger

SENTINEL = "SENTINEL-7f3c"


def test_sensitive_keys_and_values_redacted() -> None:
    stream = io.StringIO()
    configure_logging("INFO", stream=stream)
    log = get_logger("t")
    log.info(
        "e",
        authorization=f"Bearer {SENTINEL}",
        email=SENTINEL,
        password=SENTINEL,
        dsn=f"postgresql+psycopg://u:{SENTINEL}@localhost/db",
        nested={"token": SENTINEL, "ok": "fine"},
        message=f"connect postgresql://u:{SENTINEL}@h/db with Bearer {SENTINEL}",
    )
    out = stream.getvalue()
    assert SENTINEL not in out
    assert "fine" in out

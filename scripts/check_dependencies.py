"""Fail if any forbidden dependency is installed (CP-01 independence; ADR-011/015).

Checks every installed distribution in the project environment.
"""

from __future__ import annotations

import re
import sys
from importlib import metadata

FORBIDDEN = re.compile(
    r"^(google-genai|google-generativeai|google-adk|google-cloud-aiplatform|vertexai|openai|"
    r"anthropic|langchain.*|litellm|twilio|vonage|genesys.*|purecloud.*|redis|taskiq.*|celery|"
    r"kombu|rq|dramatiq|boto3|google-cloud-.*|azure-.*|sqlite-utils|aiosqlite)$",
    re.IGNORECASE,
)


def main() -> int:
    found = sorted(
        d.metadata["Name"]
        for d in metadata.distributions()
        if d.metadata["Name"] and FORBIDDEN.match(d.metadata["Name"])
    )
    if found:
        print("forbidden dependencies installed: " + ", ".join(found))
        return 1
    print(f"dependency allowlist ok ({sum(1 for _ in metadata.distributions())} distributions)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

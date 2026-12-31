"""`python -m tools.synthetic_issuer` — start on 127.0.0.1:8090 (local/test only)."""

from __future__ import annotations

import sys
from urllib.parse import urlsplit

import uvicorn

from tools.synthetic_issuer.app import IssuerSettings, RefusedEnvironmentError, create_issuer_app


def main() -> None:
    try:
        settings = IssuerSettings()
        app = create_issuer_app(settings)
    except RefusedEnvironmentError as exc:
        sys.stderr.write(f"synthetic issuer refused: {exc}\n")
        raise SystemExit(78) from None
    except Exception as exc:
        sys.stderr.write(f"synthetic issuer configuration invalid ({type(exc).__name__})\n")
        raise SystemExit(78) from None
    port = urlsplit(settings.synthetic_issuer_url).port or 8090
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()

"""CLI entry for localhost trading_process dashboard."""

from __future__ import annotations

import sys
from pathlib import Path


def main() -> None:
    dashboard_dir = Path(__file__).resolve().parents[2] / "dashboard"
    sys.path.insert(0, str(dashboard_dir))
    from app import main as app_main

    raise SystemExit(app_main())


if __name__ == "__main__":
    main()

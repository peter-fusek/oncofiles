"""Alias of ``oncofiles.secret_check`` (#1221), kept for the #1244 infra steps:

python -m oncofiles.inbound_secret_check [--candidate-stdin] [--key NAME]
"""

from __future__ import annotations

from oncofiles.secret_check import key_report, report
from oncofiles.secret_check import main as _main

__all__ = ["key_report", "main", "report"]


def main(argv: list[str] | None = None) -> int:
    return _main(argv, prog="python -m oncofiles.inbound_secret_check")


if __name__ == "__main__":
    raise SystemExit(main())

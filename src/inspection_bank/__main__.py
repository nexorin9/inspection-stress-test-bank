"""支持 ``python -m inspection_bank`` 调用。"""

from __future__ import annotations

from inspection_bank.cli.main import main


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

"""命令行接口（CLI）。

基于 Click 的命令框架：

- ``main``：主命令组 ``inspection_bank`` + 全局选项（--db-path / --config /
  --mode / --verbose / --version）
- 6 大子命令分组（task 21 注册空分组，具体子命令在 task 22-27 补齐）：
  - ``collect``   — 采集通报（local / web / status）
  - ``distill``   — 蒸馏（run / show-top / export）
  - ``bank``      — 题库管理（list / search / show / add / update / delete）
  - ``drill``     — 压力测试演练（start / answer / history）
  - ``checklist`` — 自查清单（list / update / assign / progress）
  - ``report``    — 汇总报告（summary / risk / dept / clause / html）

中式实务优先：所有命令与中文帮助文本贴合医保办 / 医务科 / 信息科语境，
避免西式法庭 / 指控隐喻。
"""

from __future__ import annotations

from inspection_bank.cli.main import (
    PROGRAM_NAME,
    cli,
    get_context_db_path,
    get_context_llm_mode,
    main,
    resolve_db_path,
)

# ---------------------------------------------------------------------------
# 加载子命令分组的具体子命令
# ---------------------------------------------------------------------------
# ``main.py`` 只注册 6 大子命令分组（空壳），具体子命令在
# ``collect_cmd.py`` / ``distill_cmd.py`` / ``bank_cmd.py`` /
# ``drill_cmd.py`` / ``checklist_cmd.py`` / ``report_cmd.py`` 中以
# ``@<group>.command()`` 形式追加。Click 装饰器在 import 时即刻求值，
# 因此这些模块必须显式 import 才能让 ``inspection_bank collect local``
# 之类的子命令注册到 ``cli`` 上。
# ---------------------------------------------------------------------------
from inspection_bank.cli import (  # noqa: F401  -- 副作用：注册子命令
    collect_cmd as _collect_cmd_module,  # noqa: F401
)
from inspection_bank.cli import (  # noqa: F401  -- 副作用：注册子命令
    distill_cmd as _distill_cmd_module,  # noqa: F401
)
from inspection_bank.cli import (  # noqa: F401  -- 副作用：注册子命令
    bank_cmd as _bank_cmd_module,  # noqa: F401
)
from inspection_bank.cli import (  # noqa: F401  -- 副作用：注册子命令
    drill_cmd as _drill_cmd_module,  # noqa: F401
)
from inspection_bank.cli import (  # noqa: F401  -- 副作用：注册子命令
    checklist_cmd as _checklist_cmd_module,  # noqa: F401
)
from inspection_bank.cli import (  # noqa: F401  -- 副作用：注册子命令
    report_cmd as _report_cmd_module,  # noqa: F401
)
# 顶级命令 ``run-all``（端到端流程；非子命令分组，单独注册到 cli 上）
from inspection_bank.cli.e2e_cmd import (  # noqa: F401  -- 副作用：注册顶级命令
    run_all_cmd as _run_all_cmd_module,  # noqa: F401
)

__all__ = [
    "PROGRAM_NAME",
    "cli",
    "main",
    "resolve_db_path",
    "get_context_db_path",
    "get_context_llm_mode",
]

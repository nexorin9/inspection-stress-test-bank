"""Click CLI 框架与子命令注册。

本模块仅搭建 CLI 骨架：

- 顶层命令组 :func:`cli`（``inspection_bank``） + 4 个全局选项
- 6 大子命令分组（空壳，具体子命令由 task 22-27 补齐）：
  ``collect`` / ``distill`` / ``bank`` / ``drill`` / ``checklist`` / ``report``
- ``__main__`` 入口 :func:`main`

子命令分组以模块级 ``@click.group`` 形式定义；具体子命令在 ``cli/collect_cmd.py``
等文件中以 ``@<group>.command()`` 形式追加。
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import click

from inspection_bank import __version__
from inspection_bank.storage import DEFAULT_DB_FILENAME

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

PROGRAM_NAME = "inspection_bank"

ENV_DB_PATH = "INSPECTION_BANK_DB"
ENV_CONFIG_PATH = "INSPECTION_BANK_CONFIG"
ENV_LLM_MODE = "LLM_MODE"
ENV_VERBOSE = "INSPECTION_BANK_VERBOSE"

VALID_LLM_MODES = ("mock", "api")

CONTEXT_KEY_DB_PATH = "db_path"
CONTEXT_KEY_CONFIG_PATH = "config_path"
CONTEXT_KEY_LLM_MODE = "llm_mode"
CONTEXT_KEY_VERBOSE = "verbose"

CONTEXT_SETTINGS = dict(
    help_option_names=["-h", "--help"],
    max_content_width=120,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def resolve_db_path(db_path: Optional[str]) -> str:
    """把 ``--db-path`` 参数解析为绝对 / 相对路径字符串。

    - ``None`` 或空字符串 → ``data/<DEFAULT_DB_FILENAME>``
    - 已是路径字符串 → 原样返回（让 SQLite 自行处理）
    """
    if db_path is None or (isinstance(db_path, str) and not db_path.strip()):
        return str(Path("data") / DEFAULT_DB_FILENAME)
    return str(db_path)


def get_context_db_path(ctx: click.Context) -> str:
    """从 Click context 中读取已解析的 db_path。"""
    if ctx.obj is None:
        return resolve_db_path(None)
    return ctx.obj.get(CONTEXT_KEY_DB_PATH) or resolve_db_path(None)


def get_context_llm_mode(ctx: click.Context) -> str:
    """从 Click context 中读取 LLM mode（默认 ``"mock"``）。"""
    if ctx.obj is None:
        return "mock"
    mode = ctx.obj.get(CONTEXT_KEY_LLM_MODE)
    if not mode:
        return "mock"
    return str(mode).lower()


def _configure_logging(verbose: bool) -> None:
    """根据 ``--verbose`` 标志设置根 logger。"""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stderr,
        force=False,  # 幂等：已配置过的不重复写
    )


# ---------------------------------------------------------------------------
# 6 大子命令分组（空壳，子命令在 task 22-27 中追加）
# ---------------------------------------------------------------------------


@click.group(name="collect")
def collect_cmd() -> None:
    """采集通报语料（local / web / status）。"""
    pass


@click.group(name="distill")
def distill_cmd() -> None:
    """蒸馏流水线（run / show-top / export）。"""
    pass


@click.group(name="bank")
def bank_cmd() -> None:
    """题库管理（list / search / show / add / update / delete）。"""
    pass


@click.group(name="drill")
def drill_cmd() -> None:
    """压力测试演练（start / answer / history）。"""
    pass


@click.group(name="checklist")
def checklist_cmd() -> None:
    """自查清单（list / update / assign / progress）。"""
    pass


@click.group(name="report")
def report_cmd() -> None:
    """汇总报告（summary / risk / dept / clause / html）。"""
    pass


# ---------------------------------------------------------------------------
# 顶层命令组
# ---------------------------------------------------------------------------


@click.group(
    name=PROGRAM_NAME,
    context_settings=CONTEXT_SETTINGS,
    invoke_without_command=True,
)
@click.version_option(
    __version__,
    "-V",
    "--version",
    prog_name=PROGRAM_NAME,
    message="%(prog)s, version %(version)s",
)
@click.option(
    "--db-path",
    "db_path",
    type=click.Path(dir_okay=False, writable=True, resolve_path=False),
    default=None,
    envvar=ENV_DB_PATH,
    show_default=False,
    help=(
        "SQLite 数据库文件路径。"
        f"未指定时默认 ./data/{DEFAULT_DB_FILENAME}。"
        f"可经环境变量 {ENV_DB_PATH} 设置。"
    ),
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(dir_okay=False, readable=True, resolve_path=False),
    default=None,
    envvar=ENV_CONFIG_PATH,
    show_default=False,
    help=(
        "YAML 配置文件路径（覆盖内置默认）。"
        f"可经环境变量 {ENV_CONFIG_PATH} 设置。"
    ),
)
@click.option(
    "--mode",
    "llm_mode",
    type=click.Choice(VALID_LLM_MODES, case_sensitive=False),
    default=None,
    envvar=ENV_LLM_MODE,
    show_default=False,
    help=(
        "LLM 调用模式：mock（默认，离线 + 关键词字典）或 "
        "api（OpenAI 兼容接口，需 LLM_API_KEY）。"
        f"可经环境变量 {ENV_LLM_MODE} 覆盖。"
    ),
)
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    default=False,
    envvar=ENV_VERBOSE,
    help="启用详细日志（DEBUG 级）。",
)
@click.pass_context
def cli(
    ctx: click.Context,
    db_path: Optional[str],
    config_path: Optional[str],
    llm_mode: Optional[str],
    verbose: bool,
) -> None:
    """医保飞检院内压力测试题库 CLI。

    从公开医保飞检通报反向蒸馏出「TOP 条款 → 院内证据点 → 自查题库 → 进度看板」，
    让医保办按「上次飞检被通报的条款」主动备战。

    \b
    主要子命令分组：
      collect    采集通报（local / web / status）
      distill    蒸馏（run / show-top / export）
      bank       题库管理（list / search / show / add / update / delete）
      drill      压力测试演练（start / answer / history）
      checklist  自查清单（list / update / assign / progress）
      report     汇总报告（summary / risk / dept / clause / html）
    """
    # 确保 ctx.obj 可用
    ctx.ensure_object(dict)

    # 解析 db_path
    resolved_db_path = resolve_db_path(db_path)
    ctx.obj[CONTEXT_KEY_DB_PATH] = resolved_db_path

    # 其它全局配置仅入 ctx，不在此处触发副作用
    ctx.obj[CONTEXT_KEY_CONFIG_PATH] = config_path
    ctx.obj[CONTEXT_KEY_LLM_MODE] = (llm_mode or "mock").lower()
    ctx.obj[CONTEXT_KEY_VERBOSE] = bool(verbose)

    # 配置日志
    _configure_logging(verbose)

    logger.debug(
        "CLI 启动: db_path=%s config=%s llm_mode=%s verbose=%s",
        resolved_db_path,
        config_path,
        ctx.obj[CONTEXT_KEY_LLM_MODE],
        verbose,
    )

    # 无子命令时，输出友好提示（不视为错误）
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())
        click.echo("")
        click.echo(
            "提示：未指定子命令。可用 `inspection_bank <command> --help` "
            "查看子命令帮助，例如 `inspection_bank collect --help`。"
        )


# 注册 6 大子命令分组
cli.add_command(collect_cmd)
cli.add_command(distill_cmd)
cli.add_command(bank_cmd)
cli.add_command(drill_cmd)
cli.add_command(checklist_cmd)
cli.add_command(report_cmd)

# 延迟导入：顶级端到端命令 ``run-all``（避免循环依赖 + 启动开销）
# 这里用 try/except 让 e2e 模块缺失（极端环境下）不阻塞其它命令。
try:  # pragma: no cover - 注册路径
    from inspection_bank.cli.e2e_cmd import run_all_cmd as _run_all_cmd  # noqa: E402

    cli.add_command(_run_all_cmd)
except Exception as _e2e_exc:  # noqa: BLE001
    import logging as _logging

    _logging.getLogger(__name__).warning(
        "run-all 顶级命令注册失败（已忽略，不影响其它命令）: %s", _e2e_exc
    )


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main() -> None:
    """console_scripts 与 ``python -m inspection_bank`` 入口。"""
    # 显式传 obj={}，确保子命令可通过 ctx.obj 访问全局选项
    cli(obj={}, standalone_mode=True)


if __name__ == "__main__":  # pragma: no cover
    main()

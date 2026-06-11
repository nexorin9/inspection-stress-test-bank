"""CLI 主入口测试 — 验证 --help / --version / 全局选项 / 6 大子命令分组 / __main__ 入口。

说明
----
本测试仅覆盖 Task #21 范围内的 CLI 骨架。子命令分组（collect / distill /
bank / drill / checklist / report）目前为空壳，具体子命令在 task 22-27 中追加。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from inspection_bank import __version__
from inspection_bank.cli import (
    PROGRAM_NAME,
    cli,
    get_context_db_path,
    get_context_llm_mode,
    resolve_db_path,
)
from inspection_bank.cli.main import (
    CONTEXT_KEY_CONFIG_PATH,
    CONTEXT_KEY_DB_PATH,
    CONTEXT_KEY_LLM_MODE,
    CONTEXT_KEY_VERBOSE,
    ENV_DB_PATH,
    ENV_LLM_MODE,
    VALID_LLM_MODES,
    bank_cmd,
    checklist_cmd,
    collect_cmd,
    distill_cmd,
    drill_cmd,
    report_cmd,
)
from inspection_bank.storage import DEFAULT_DB_FILENAME

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def runner() -> CliRunner:
    # click 8.4+ 移除了 mix_stderr 参数；stderr 单独走 result.stderr
    return CliRunner()


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


class TestResolveDbPath:
    """resolve_db_path 工具函数。"""

    def test_none_returns_default(self):
        result = resolve_db_path(None)
        assert result.endswith(DEFAULT_DB_FILENAME)
        assert "data" in result

    def test_empty_string_returns_default(self):
        result = resolve_db_path("")
        assert result.endswith(DEFAULT_DB_FILENAME)

    def test_whitespace_returns_default(self):
        result = resolve_db_path("   ")
        assert result.endswith(DEFAULT_DB_FILENAME)

    def test_custom_path_preserved(self, tmp_path):
        custom = str(tmp_path / "my.db")
        result = resolve_db_path(custom)
        assert result == custom

    def test_relative_path_preserved(self):
        result = resolve_db_path("./sub/foo.db")
        assert result == "./sub/foo.db"


# ---------------------------------------------------------------------------
# Click group 元数据
# ---------------------------------------------------------------------------


class TestCliGroupMetadata:
    """cli 主命令组的元信息。"""

    def test_program_name(self):
        assert PROGRAM_NAME == "inspection_bank"
        assert cli.name == PROGRAM_NAME

    def test_version_defined(self):
        assert isinstance(__version__, str)
        assert __version__  # 非空

    def test_help_option_names(self):
        # -h / --help 通过 context_settings.help_option_names 注入，
        # 不会出现在 cli.params 中。验证 context_settings 即可。
        ctx_settings = cli.context_settings or {}
        help_names = ctx_settings.get("help_option_names", [])
        assert "-h" in help_names
        assert "--help" in help_names

    def test_version_option(self):
        opts = [p.opts for p in cli.params if isinstance(p, click.Option)]
        flat = [o for opts_ in opts for o in opts_]
        assert "--version" in flat
        assert "-V" in flat

    def test_global_options_present(self):
        opts = [p.name for p in cli.params if isinstance(p, click.Option)]
        assert "db_path" in opts
        assert "config_path" in opts
        assert "llm_mode" in opts
        assert "verbose" in opts

    def test_db_path_envvar(self):
        opt = next(
            p for p in cli.params
            if isinstance(p, click.Option) and p.name == "db_path"
        )
        assert opt.envvar == ENV_DB_PATH

    def test_llm_mode_envvar(self):
        opt = next(
            p for p in cli.params
            if isinstance(p, click.Option) and p.name == "llm_mode"
        )
        assert opt.envvar == ENV_LLM_MODE

    def test_llm_mode_choices(self):
        opt = next(
            p for p in cli.params
            if isinstance(p, click.Option) and p.name == "llm_mode"
        )
        assert opt.type.choices == VALID_LLM_MODES

    def test_invoke_without_command(self):
        # invoke_without_command=True 时，无子命令不应立即抛错
        assert cli.invoke_without_command is True


# ---------------------------------------------------------------------------
# 6 大子命令分组
# ---------------------------------------------------------------------------


EXPECTED_SUBGROUPS = [
    ("collect", collect_cmd),
    ("distill", distill_cmd),
    ("bank", bank_cmd),
    ("drill", drill_cmd),
    ("checklist", checklist_cmd),
    ("report", report_cmd),
]


class TestSubcommandGroups:
    """6 大子命令分组注册与可达性。"""

    def test_six_subgroups_registered(self):
        # Click group 已注册的命令名集合
        names = set(cli.commands.keys())
        for name, _ in EXPECTED_SUBGROUPS:
            assert name in names, f"subgroup {name!r} not registered"

    def test_subgroup_names(self):
        for name, grp in EXPECTED_SUBGROUPS:
            assert grp.name == name

    def test_subgroup_is_click_group(self):
        for _, grp in EXPECTED_SUBGROUPS:
            assert isinstance(grp, click.Group)

    def test_subgroups_empty_for_now(self):
        """Task #21 起各分组陆续注入子命令；当前（task 27 完成）应满足：

        - ``collect`` 注入 3 条子命令（local / web / status）
        - ``distill`` 注入 3 条子命令（run / show-top / export）
        - ``bank`` 注入 7 条子命令（list / search / show / add / update / delete / export）
        - ``drill`` 注入 3 条子命令（start / answer / history）
        - ``checklist`` 注入 4 条子命令（list / update / assign / progress）
        - ``report`` 注入 5 条子命令（summary / risk / dept / clause / html）
        """
        for name, grp in EXPECTED_SUBGROUPS:
            if name == "collect":
                assert set(grp.commands.keys()) == {"local", "web", "status"}, (
                    f"subgroup 'collect' 应有 local/web/status 三条子命令，"
                    f"实际：{set(grp.commands.keys())}"
                )
            elif name == "distill":
                assert set(grp.commands.keys()) == {"run", "show-top", "export"}, (
                    f"subgroup 'distill' 应有 run/show-top/export 三条子命令，"
                    f"实际：{set(grp.commands.keys())}"
                )
            elif name == "bank":
                assert set(grp.commands.keys()) == {
                    "list",
                    "search",
                    "show",
                    "add",
                    "update",
                    "delete",
                    "export",
                }, (
                    f"subgroup 'bank' 应有 list/search/show/add/update/delete/export "
                    f"七条子命令，实际：{set(grp.commands.keys())}"
                )
            elif name == "drill":
                assert set(grp.commands.keys()) == {"start", "answer", "history"}, (
                    f"subgroup 'drill' 应有 start/answer/history 三条子命令，"
                    f"实际：{set(grp.commands.keys())}"
                )
            elif name == "checklist":
                assert set(grp.commands.keys()) == {
                    "list",
                    "update",
                    "assign",
                    "progress",
                }, (
                    f"subgroup 'checklist' 应有 list/update/assign/progress "
                    f"四条子命令，实际：{set(grp.commands.keys())}"
                )
            elif name == "report":
                assert set(grp.commands.keys()) == {
                    "summary",
                    "risk",
                    "dept",
                    "clause",
                    "html",
                }, (
                    f"subgroup 'report' 应有 summary/risk/dept/clause/html "
                    f"五条子命令，实际：{set(grp.commands.keys())}"
                )
            else:
                assert grp.commands == {}, (
                    f"subgroup {grp.name!r} 不应预置子命令 "
                    f"（实际命令由后续 task 注入）"
                )

    def test_subgroup_help_renders(self, runner):
        for name, _ in EXPECTED_SUBGROUPS:
            result = runner.invoke(cli, [name, "--help"], catch_exceptions=False)
            assert result.exit_code == 0
            assert "Usage:" in result.output

    def test_cli_help_lists_all_subgroups(self, runner):
        result = runner.invoke(cli, ["--help"], catch_exceptions=False)
        assert result.exit_code == 0
        for name, _ in EXPECTED_SUBGROUPS:
            assert name in result.output, (
                f"--help 输出应列出子命令 {name!r}"
            )


# ---------------------------------------------------------------------------
# --help / --version
# ---------------------------------------------------------------------------


class TestHelpAndVersion:
    """--help / --version 行为。"""

    def test_top_help_exit_code(self, runner):
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        assert "Usage:" in result.output
        assert "inspection_bank" in result.output

    def test_version_short_flag(self, runner):
        result = runner.invoke(cli, ["-V"])
        assert result.exit_code == 0
        assert __version__ in result.output

    def test_version_long_flag(self, runner):
        result = runner.invoke(cli, ["--version"])
        assert result.exit_code == 0
        assert __version__ in result.output

    def test_version_format(self, runner):
        result = runner.invoke(cli, ["--version"])
        # 形如 "inspection_bank 0.1.0"
        assert "inspection_bank" in result.output
        assert "0.1.0" in result.output

    def test_no_subcommand_shows_hint(self, runner):
        result = runner.invoke(cli, [])
        assert result.exit_code == 0
        assert "提示" in result.output or "未指定" in result.output


# ---------------------------------------------------------------------------
# 全局选项 → ctx.obj 透传
# ---------------------------------------------------------------------------


class TestGlobalOptions:
    """全局选项写入 ctx.obj，供子命令读取。"""

    def test_default_db_path(self, runner):
        @cli.command(name="_probe_default_db")
        @click.pass_context
        def _probe(ctx):
            click.echo(get_context_db_path(ctx))

        try:
            result = runner.invoke(cli, ["_probe_default_db"])
        finally:
            cli.commands.pop("_probe_default_db", None)

        assert result.exit_code == 0
        assert DEFAULT_DB_FILENAME in result.output
        assert "data" in result.output

    def test_custom_db_path(self, runner, tmp_path):
        custom = str(tmp_path / "custom.db")

        @cli.command(name="_probe_custom_db")
        @click.pass_context
        def _probe(ctx):
            click.echo(get_context_db_path(ctx))

        try:
            result = runner.invoke(cli, ["--db-path", custom, "_probe_custom_db"])
        finally:
            cli.commands.pop("_probe_custom_db", None)

        assert result.exit_code == 0
        assert custom in result.output

    def test_llm_mode_default_mock(self, runner):
        @cli.command(name="_probe_default_mode")
        @click.pass_context
        def _probe(ctx):
            click.echo(get_context_llm_mode(ctx))

        try:
            result = runner.invoke(cli, ["_probe_default_mode"])
        finally:
            cli.commands.pop("_probe_default_mode", None)

        assert result.exit_code == 0
        assert "mock" in result.output

    def test_llm_mode_api(self, runner):
        @cli.command(name="_probe_api_mode")
        @click.pass_context
        def _probe(ctx):
            click.echo(get_context_llm_mode(ctx))

        try:
            result = runner.invoke(cli, ["--mode", "api", "_probe_api_mode"])
        finally:
            cli.commands.pop("_probe_api_mode", None)

        assert result.exit_code == 0
        assert "api" in result.output

    def test_llm_mode_uppercase_normalized(self, runner):
        @cli.command(name="_probe_upper_mode")
        @click.pass_context
        def _probe(ctx):
            click.echo(get_context_llm_mode(ctx))

        try:
            result = runner.invoke(cli, ["--mode", "MOCK", "_probe_upper_mode"])
        finally:
            cli.commands.pop("_probe_upper_mode", None)

        assert result.exit_code == 0
        assert "mock" in result.output

    def test_verbose_flag(self, runner):
        @cli.command(name="_probe_verbose")
        @click.pass_context
        def _probe(ctx):
            click.echo(str(ctx.obj.get(CONTEXT_KEY_VERBOSE)))

        try:
            result = runner.invoke(cli, ["--verbose", "_probe_verbose"])
        finally:
            cli.commands.pop("_probe_verbose", None)

        assert result.exit_code == 0
        assert "True" in result.output

    def test_verbose_default_false(self, runner):
        @cli.command(name="_probe_no_verbose")
        @click.pass_context
        def _probe(ctx):
            click.echo(str(ctx.obj.get(CONTEXT_KEY_VERBOSE)))

        try:
            result = runner.invoke(cli, ["_probe_no_verbose"])
        finally:
            cli.commands.pop("_probe_no_verbose", None)

        assert result.exit_code == 0
        assert "False" in result.output

    def test_invalid_llm_mode_rejected(self, runner):
        result = runner.invoke(cli, ["--mode", "bogus"])
        # Click Choice 校验失败 → exit_code != 0
        assert result.exit_code != 0


# ---------------------------------------------------------------------------
# __main__ 入口
# ---------------------------------------------------------------------------


class TestMainEntry:
    """``python -m inspection_bank`` 入口。"""

    def test_python_m_invokes(self):
        """通过子进程跑 ``python -m inspection_bank --version``。"""
        project_root = Path(__file__).resolve().parent.parent
        env = os.environ.copy()
        env["PYTHONPATH"] = str(project_root / "src") + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONIOENCODING"] = "utf-8"

        result = subprocess.run(
            [sys.executable, "-m", "inspection_bank", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",  # Windows 默认 GBK 会解码失败
            env=env,
            timeout=20,
        )
        assert result.returncode == 0
        combined = (result.stdout or "") + (result.stderr or "")
        assert __version__ in combined, (
            f"--version 应输出 {__version__!r}，实际输出片段={combined[:400]!r}"
        )
        assert "inspection_bank" in combined

    def test_python_m_help(self):
        project_root = Path(__file__).resolve().parent.parent
        env = os.environ.copy()
        env["PYTHONPATH"] = str(project_root / "src") + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONIOENCODING"] = "utf-8"

        result = subprocess.run(
            [sys.executable, "-m", "inspection_bank", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",  # Windows 默认 GBK 会解码失败
            env=env,
            timeout=20,
        )
        assert result.returncode == 0
        # 部分运行环境下 stdout 可能为 None；同时兼容 stdout + stderr 检索
        combined = (result.stdout or "") + (result.stderr or "")
        for name in ("collect", "distill", "bank", "drill", "checklist", "report"):
            assert name in combined, (
                f"--help 输出应列出子命令 {name!r}，实际输出片段={combined[:400]!r}"
            )


# ---------------------------------------------------------------------------
# 上下文辅助函数（无 ctx 时）
# ---------------------------------------------------------------------------


class TestContextHelpersEdgeCases:
    """ctx.obj 为 None 或缺失键时的兜底。"""

    def test_get_context_db_path_with_none_ctx_obj(self):
        ctx = click.Context(cli)
        # 不调用 ensure_object → obj 仍为 None
        result = get_context_db_path(ctx)
        assert result.endswith(DEFAULT_DB_FILENAME)

    def test_get_context_llm_mode_with_none_ctx_obj(self):
        ctx = click.Context(cli)
        result = get_context_llm_mode(ctx)
        assert result == "mock"

    def test_get_context_db_path_with_partial_obj(self):
        ctx = click.Context(cli)
        ctx.ensure_object(dict)
        # 不设置 db_path 键
        result = get_context_db_path(ctx)
        assert result.endswith(DEFAULT_DB_FILENAME)

    def test_get_context_llm_mode_with_partial_obj(self):
        ctx = click.Context(cli)
        ctx.ensure_object(dict)
        result = get_context_llm_mode(ctx)
        assert result == "mock"

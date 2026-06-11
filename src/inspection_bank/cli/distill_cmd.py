"""``distill`` 子命令 — 蒸馏流水线入口。

提供三个子命令，对应蒸馏流水线的三种典型用法：

- ``distill run``       跑完整蒸馏流水线（条款抽取 → 频率聚合 → 证据点 → 题库 → 入库）
- ``distill show-top``  显示当前 TOP-N 条款（基于 DB 现存通报重跑一遍 dry-run 流水线）
- ``distill export``    导出题库为 JSON / CSV（按条款 / 标签 / 优先级过滤）

设计原则
--------

1. **离线可用**：默认 mock LLM，跑通不需要 API key；``--mode mock`` 是最稳的选择。
2. **错误不中断**：单条通报 / 单条条款的失败仅计入 ``DistillResult.errors``，不阻断流水线。
3. **Rich 进度反馈**：以 Rich ``Progress`` 实时显示各阶段进度；阶段名 + 已完成 / 总数。
4. **dry-run 友好**：``--dry-run`` 不写库，输出中间聚合结果便于人工核对（医保办 / 医务科）。
5. **增量更新**：``--since YYYY-MM-DD`` 仅处理指定日期后的通报，缩短重复蒸馏时间。

中式实务：所有帮助 / 错误 / 摘要文案贴合医保办 / 信息科日常工作语境，避免
「起诉 / 定罪 / 审判」等西式法庭隐喻。
"""

from __future__ import annotations

import datetime as _dt
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import click
from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from inspection_bank.bank import (
    EXPORT_FORMAT_CSV,
    EXPORT_FORMAT_JSON,
    QuestionBankManager,
)
from inspection_bank.bank.manager import SUPPORTED_EXPORT_FORMATS
from inspection_bank.cli.main import (
    CONTEXT_KEY_LLM_MODE,
    distill_cmd,
    get_context_db_path,
)
from inspection_bank.distiller import (
    DEFAULT_TOP_N,
    ClauseFrequency,
    DistillResult,
    PIPELINE_STAGES,
    aggregate_by_category,
    run_pipeline,
)
from inspection_bank.distiller.pipeline import (
    ProgressCallback,
    STAGE_AGGREGATE,
    STAGE_EVIDENCE,
    STAGE_EXTRACT,
    STAGE_LOAD_NOTICES,
    STAGE_PERSIST,
    STAGE_QUESTION,
)
from inspection_bank.llm.client import LLMMode, get_client
from inspection_bank.storage.db import init_db

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: ``--mode`` 选项的合法值（与 ``LLMMode.VALID`` 对齐，子命令级覆盖全局）。
DISTILL_LLM_MODES: Tuple[str, ...] = (LLMMode.MOCK, LLMMode.API)

#: ``--since`` 接受的日期格式（按顺序尝试）。
SINCE_DATE_FORMATS: Tuple[str, ...] = ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f")

#: ``distill show-top`` 默认 TOP-N（与 ``DEFAULT_TOP_N`` 一致）。
DEFAULT_SHOW_TOP_N: int = DEFAULT_TOP_N

#: ``distill export`` 默认输出目录。
DEFAULT_EXPORT_DIR: str = "output"

#: ``distill export`` 默认导出格式。
DEFAULT_EXPORT_FORMAT: str = EXPORT_FORMAT_JSON

#: ``distill export`` 默认文件名前缀。
DEFAULT_EXPORT_BASENAME: str = "question_bank"

console = Console()
err_console = Console(stderr=True, style="bold red")


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _parse_since_date(value: Optional[str]) -> Optional[_dt.date]:
    """把 ``--since`` 字符串解析为 ``date``。失败返 None（由 Click 校验后置）。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in SINCE_DATE_FORMATS:
        try:
            return _dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    # 兜底：ISO 解析
    try:
        return _dt.datetime.fromisoformat(text).date()
    except ValueError:
        return None


def _ensure_db(db_path: Path) -> None:
    """DB 不存在时自动建表（idempotent）。"""
    db_path = Path(db_path)
    if not db_path.exists():
        logger.info("数据库不存在，自动建表: %s", db_path)
        init_db(db_path)


def _resolve_llm_mode(ctx: click.Context, override: Optional[str]) -> str:
    """决定本次命令实际使用的 LLM mode。

    优先级：``--mode`` 子命令级显式值 > ``ctx.obj[llm_mode]`` 全局值 > ``mock``。
    """
    if override is not None and override.strip():
        return override.strip().lower()
    if ctx.obj is not None:
        global_mode = ctx.obj.get(CONTEXT_KEY_LLM_MODE)
        if isinstance(global_mode, str) and global_mode.strip():
            return global_mode.strip().lower()
    return LLMMode.MOCK


def _make_progress_callback(
    progress: Progress,
    task_ids: Dict[str, Any],
) -> ProgressCallback:
    """构造 pipeline 用的 progress 回调：把 stage 映射到 Rich Progress 任务。"""

    def _cb(stage: str, current: int, total: int, message: str) -> None:
        if stage not in task_ids:
            return
        tid = task_ids[stage]
        # 兼容 total=0 的阶段（如频率聚合只有 1 步）
        total_int = max(int(total), int(current), 1)
        progress.update(
            tid,
            completed=int(current),
            total=total_int,
            description=f"[cyan]{stage}[/cyan] {message}".strip(),
        )

    return _cb


def _format_run_summary(result: DistillResult) -> Table:
    """把 ``DistillResult`` 渲染为 Rich ``Table``（蒸馏主表 + 阶段小表）。"""
    # 1) 主汇总表
    main = Table(
        title="[bold]蒸馏汇总[/bold]",
        show_header=False,
    )
    main.add_column("指标", style="cyan", justify="left")
    main.add_column("数值", justify="left")
    main.add_row("载入通报", str(result.notices_loaded))
    main.add_row("跳过通报", str(result.notices_skipped))
    main.add_row("抽中条款总数", str(sum(r.total() for r in result.extractions)))
    main.add_row(
        "  ├─ confident",
        str(sum(len(r.confident_hits) for r in result.extractions)),
    )
    main.add_row(
        "  └─ uncertain",
        str(sum(len(r.uncertain_hits) for r in result.extractions)),
    )
    main.add_row(
        "TOP-N distinct codes",
        str(len(result.frequency_report.top_clauses)) if result.frequency_report else "0",
    )
    main.add_row("写入题目", str(len(result.question_ids)))
    main.add_row("写入证据点", str(len(result.evidence_ids)))
    main.add_row(
        "错误数",
        f"[red]{result.error_count}[/red]" if result.error_count else "0",
    )
    main.add_row("模式", "[yellow]dry-run[/yellow]" if result.dry_run else "[green]write[/green]")
    main.add_row("开始时间", result.started_at or "-")
    main.add_row("结束时间", result.finished_at or "-")
    console.print(main)

    # 2) 阶段小表
    stage_table = Table(
        title="[bold]各阶段统计[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    stage_table.add_column("阶段", style="cyan", justify="left")
    stage_table.add_column("总数", justify="right")
    stage_table.add_column("成功", justify="right")
    stage_table.add_column("失败", justify="right")
    for stage in PIPELINE_STAGES:
        stats = result.stage_stats.get(stage)
        if stats is None:
            continue
        stage_table.add_row(
            stage,
            str(stats.total),
            f"[green]{stats.succeeded}[/green]",
            f"[red]{stats.failed}[/red]" if stats.failed else "0",
        )
    console.print(stage_table)
    return main


def _format_top_table(
    top_clauses: Sequence[ClauseFrequency],
    *,
    title: str = "TOP 条款",
) -> Table:
    """把 ``ClauseFrequency`` 序列渲染为 Rich ``Table``。"""
    table = Table(
        title=f"[bold]{title}[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("排名", justify="right", style="cyan")
    table.add_column("条款 code", style="cyan", justify="left")
    table.add_column("名称", justify="left")
    table.add_column("类别", justify="left")
    table.add_column("层级", justify="left")
    table.add_column("频次", justify="right")
    table.add_column("占比", justify="right")
    table.add_column("严重度", justify="right")
    table.add_column("样本通报数", justify="right")
    if not top_clauses:
        table.add_row("[dim]暂无数据[/dim]", "-", "-", "-", "-", "-", "-", "-", "-")
        return table
    for idx, c in enumerate(top_clauses, start=1):
        table.add_row(
            str(idx),
            c.clause_code or "-",
            c.name or "-",
            c.category or "[dim]未分类[/dim]",
            c.level.value if hasattr(c.level, "value") else str(c.level),
            str(c.count),
            f"{c.ratio * 100:.1f}%",
            f"{c.severity:.2f}",
            str(len(c.sample_notice_ids)),
        )
    return table


def _format_category_table(by_category: Dict[str, List[ClauseFrequency]]) -> Table:
    """把按 category 二次聚合的结果渲染为 Rich ``Table``。"""
    table = Table(
        title="[bold]按类别分布[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("类别", style="cyan", justify="left")
    table.add_column("条款数", justify="right")
    table.add_column("累计频次", justify="right")
    if not by_category:
        table.add_row("[dim]暂无数据[/dim]", "-", "-")
        return table
    total_freq = 0
    for cat, items in by_category.items():
        cnt = len(items)
        freq_sum = sum(c.count for c in items)
        total_freq += freq_sum
        table.add_row(cat, str(cnt), str(freq_sum))
    table.add_row("[bold]合计[/bold]", str(sum(len(v) for v in by_category.values())), str(total_freq))
    return table


def _print_error_list(result: DistillResult, limit: int = 10) -> None:
    """打印 ``DistillResult.errors``（限前 ``limit`` 条，避免刷屏）。"""
    if not result.errors:
        return
    console.print(f"[dim]错误明细（前 {min(limit, len(result.errors))} 条）:[/dim]")
    for e in result.errors[:limit]:
        idx = e.get("index")
        idx_str = f"#{idx}" if idx is not None else "-"
        console.print(
            f"  [red]•[/red] stage=[cyan]{e.get('stage', '?')}[/cyan] "
            f"index={idx_str} {e.get('message', '')}"
        )
    if len(result.errors) > limit:
        console.print(f"  [dim]… 其余 {len(result.errors) - limit} 条已省略[/dim]")


# ---------------------------------------------------------------------------
# distill run
# ---------------------------------------------------------------------------


@distill_cmd.command("run")
@click.option(
    "--top-n",
    "top_n",
    type=click.IntRange(min=1, max=100),
    default=DEFAULT_TOP_N,
    show_default=True,
    help="TOP-N 截断（最大 100）。",
)
@click.option(
    "--since",
    "since",
    type=str,
    default=None,
    help=(
        "增量日期（YYYY-MM-DD 或 ISO 8601）。"
        "仅处理 publish_date >= since 的通报。"
    ),
)
@click.option(
    "--source",
    "source",
    type=str,
    default=None,
    help="仅处理指定 source 的通报（如「国家医保局」）。",
)
@click.option(
    "--region",
    "region",
    type=str,
    default=None,
    help="仅处理指定 region 的通报（如「北京市」）。",
)
@click.option(
    "--max-notices",
    "max_notices",
    type=click.IntRange(min=1, max=10_000),
    default=None,
    help="限制处理的最大通报数（便于调试 / 演示）。",
)
@click.option(
    "--dry-run/--no-dry-run",
    "dry_run",
    default=False,
    show_default=True,
    help="dry-run：不写库，仅输出中间结果。",
)
@click.option(
    "--include-uncertain/--exclude-uncertain",
    "include_uncertain",
    default=True,
    show_default=True,
    help="是否把 uncertain 抽中纳入频率统计。",
)
@click.option(
    "--mode",
    "mode_override",
    type=click.Choice(DISTILL_LLM_MODES, case_sensitive=False),
    default=None,
    help=(
        "LLM 调用模式（子命令级覆盖全局 ``--mode``）："
        "``mock``（默认，离线）或 ``api``（OpenAI 兼容接口）。"
    ),
)
@click.option(
    "--questions-per-clause",
    "questions_per_clause",
    type=click.IntRange(min=1, max=20),
    default=None,
    help="每条款生成的题目数量上限（默认与 ``DEFAULT_QUESTION_COUNT`` 一致）。",
)
@click.option(
    "--evidence-per-clause",
    "evidence_per_clause",
    type=click.IntRange(min=1, max=20),
    default=None,
    help="每条款生成的证据点数量上限（默认与 ``DEFAULT_EVIDENCE_COUNT`` 一致）。",
)
@click.pass_context
def distill_run_cmd(
    ctx: click.Context,
    top_n: int,
    since: Optional[str],
    source: Optional[str],
    region: Optional[str],
    max_notices: Optional[int],
    dry_run: bool,
    include_uncertain: bool,
    mode_override: Optional[str],
    questions_per_clause: Optional[int],
    evidence_per_clause: Optional[int],
) -> None:
    """跑完整蒸馏流水线（条款抽取 → 频率聚合 → 证据点 → 题库 → 入库）。

    默认 LLM 模式为 ``mock``，跑通不需要任何 API key；如需真实 LLM，
    使用 ``--mode api`` 并确保环境变量 ``LLM_API_KEY`` 已设置。
    """
    db_path = Path(get_context_db_path(ctx))
    llm_mode = _resolve_llm_mode(ctx, mode_override)
    since_date = _parse_since_date(since) if since else None
    if since and since_date is None:
        err_console.print(f"[red]--since 解析失败: {since!r}（期望 YYYY-MM-DD 或 ISO 8601）[/red]")
        ctx.exit(2)
        return

    console.print(
        f"[bold]distill run[/bold]：DB [cyan]{db_path}[/cyan]，"
        f"top_n={top_n}, dry_run={dry_run}, llm_mode=[cyan]{llm_mode}[/cyan]"
        + (f", since={since_date.isoformat()}" if since_date else "")
    )
    _ensure_db(db_path)

    # 准备 LLM client（按 mode 显式选择，确保覆盖全局）
    llm_client = get_client(mode=llm_mode)

    # 准备 Rich Progress
    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
        console=console,
        transient=False,
    )

    task_ids: Dict[str, Any] = {}
    with progress:
        for stage in PIPELINE_STAGES:
            task_ids[stage] = progress.add_task(
                f"[cyan]{stage}[/cyan] 等待",
                total=1,
            )
        callback = _make_progress_callback(progress, task_ids)

        result: DistillResult = run_pipeline(
            db_path=str(db_path),
            top_n=top_n,
            since=since_date,
            source=source,
            region=region,
            max_notices=max_notices,
            include_uncertain=include_uncertain,
            dry_run=dry_run,
            llm_client=llm_client,
            progress_callback=callback,
            question_max=questions_per_clause or 5,
            evidence_max=evidence_per_clause or 5,
        )

    console.print()  # 空行分隔
    _format_run_summary(result)
    _print_error_list(result)

    if result.error_count:
        ctx.exit(1)


# ---------------------------------------------------------------------------
# distill show-top
# ---------------------------------------------------------------------------


@distill_cmd.command("show-top")
@click.option(
    "--top-n",
    "top_n",
    type=click.IntRange(min=1, max=100),
    default=DEFAULT_SHOW_TOP_N,
    show_default=True,
    help="显示 TOP-N 条款。",
)
@click.option(
    "--since",
    "since",
    type=str,
    default=None,
    help=(
        "增量日期（YYYY-MM-DD 或 ISO 8601）。"
        "仅统计 publish_date >= since 的通报。"
    ),
)
@click.option(
    "--source",
    "source",
    type=str,
    default=None,
    help="仅处理指定 source 的通报。",
)
@click.option(
    "--region",
    "region",
    type=str,
    default=None,
    help="仅处理指定 region 的通报。",
)
@click.option(
    "--by-category/--no-by-category",
    "by_category",
    default=True,
    show_default=True,
    help="是否同时按 category 二次聚合展示。",
)
@click.option(
    "--include-uncertain/--exclude-uncertain",
    "include_uncertain",
    default=True,
    show_default=True,
    help="是否把 uncertain 抽中纳入频率统计。",
)
@click.option(
    "--mode",
    "mode_override",
    type=click.Choice(DISTILL_LLM_MODES, case_sensitive=False),
    default=None,
    help="LLM 调用模式（子命令级覆盖全局 ``--mode``）。",
)
@click.pass_context
def distill_show_top_cmd(
    ctx: click.Context,
    top_n: int,
    since: Optional[str],
    source: Optional[str],
    region: Optional[str],
    by_category: bool,
    include_uncertain: bool,
    mode_override: Optional[str],
) -> None:
    """显示当前 TOP-N 条款。

    实现方式：以 ``dry_run=True`` 跑一次蒸馏流水线（不写库），
    然后从 ``FrequencyReport`` 渲染 TOP-N 排行 + 可选 category 分布。
    """
    db_path = Path(get_context_db_path(ctx))
    llm_mode = _resolve_llm_mode(ctx, mode_override)
    since_date = _parse_since_date(since) if since else None
    if since and since_date is None:
        err_console.print(f"[red]--since 解析失败: {since!r}（期望 YYYY-MM-DD 或 ISO 8601）[/red]")
        ctx.exit(2)
        return

    console.print(
        f"[bold]distill show-top[/bold]：DB [cyan]{db_path}[/cyan]，"
        f"top_n={top_n}, llm_mode=[cyan]{llm_mode}[/cyan]"
        + (f", since={since_date.isoformat()}" if since_date else "")
    )
    _ensure_db(db_path)
    llm_client = get_client(mode=llm_mode)

    # 静默跑一次 dry_run：进度回调只打日志，不渲染
    def _silent_cb(stage: str, current: int, total: int, message: str) -> None:
        logger.debug("show-top: %s %d/%d %s", stage, current, total, message)

    with console.status("[bold green]正在统计 TOP 条款…[/bold green]"):
        result: DistillResult = run_pipeline(
            db_path=str(db_path),
            top_n=top_n,
            since=since_date,
            source=source,
            region=region,
            include_uncertain=include_uncertain,
            dry_run=True,
            llm_client=llm_client,
            progress_callback=_silent_cb,
        )

    if not result.frequency_report or not result.frequency_report.top_clauses:
        console.print(
            "[yellow]当前筛选条件下没有命中的条款。"
            "可尝试：1) 先执行 `collect local` 导入通报；"
            "2) 检查 --since / --source / --region 过滤条件。[/yellow]"
        )
        return

    console.print()
    console.print(
        _format_top_table(
            result.frequency_report.top_clauses,
            title=f"TOP-{len(result.frequency_report.top_clauses)} 条款",
        )
    )

    if by_category:
        by_cat = aggregate_by_category(result.frequency_report)
        console.print(_format_category_table(by_cat))

    if result.error_count:
        console.print(f"[dim]本轮统计累计 {result.error_count} 条错误（已忽略）。[/dim]")


# ---------------------------------------------------------------------------
# distill export
# ---------------------------------------------------------------------------


@distill_cmd.command("export")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(SUPPORTED_EXPORT_FORMATS, case_sensitive=False),
    default=DEFAULT_EXPORT_FORMAT,
    show_default=True,
    help="导出格式：``json``（默认）或 ``csv``。",
)
@click.option(
    "--output-dir",
    "output_dir",
    type=click.Path(file_okay=False, resolve_path=False),
    default=DEFAULT_EXPORT_DIR,
    show_default=True,
    help="导出目录（不存在则自动创建）。",
)
@click.option(
    "--basename",
    "basename",
    type=str,
    default=DEFAULT_EXPORT_BASENAME,
    show_default=True,
    help="导出文件名前缀（不含扩展名）。",
)
@click.option(
    "--clause",
    "clause_code",
    type=str,
    default=None,
    help="仅导出指定条款代码的题目。",
)
@click.option(
    "--priority",
    "priority",
    type=click.Choice(["high", "medium", "low"], case_sensitive=False),
    default=None,
    help="仅导出指定优先级的题目。",
)
@click.pass_context
def distill_export_cmd(
    ctx: click.Context,
    fmt: str,
    output_dir: str,
    basename: str,
    clause_code: Optional[str],
    priority: Optional[str],
) -> None:
    """导出题库为 JSON / CSV（按条款 / 优先级过滤可选）。

    文件名格式：``<basename>_YYYYMMDD_HHMMSS.<ext>``，便于多次导出归档。
    """
    db_path = Path(get_context_db_path(ctx))
    output_dir_p = Path(output_dir)
    fmt_lc = (fmt or DEFAULT_EXPORT_FORMAT).strip().lower()

    console.print(
        f"[bold]distill export[/bold]：DB [cyan]{db_path}[/cyan] → "
        f"[cyan]{output_dir_p}/[/cyan]（format=[cyan]{fmt_lc}[/cyan]）"
    )
    _ensure_db(db_path)

    manager = QuestionBankManager(db_path, ensure_db=False)
    try:
        questions = manager.list_questions(
            clause_code=clause_code,
            priority=priority,
            limit=None,
        )
    except Exception as exc:  # noqa: BLE001
        err_console.print(f"[red]读取题库失败: {exc}[/red]")
        ctx.exit(2)
        return

    if not questions:
        console.print(
            "[yellow]题库为空：未生成任何题目。"
            "可先执行 `distill run` 写入题目后再导出。[/yellow]"
        )
        return

    output_dir_p.mkdir(parents=True, exist_ok=True)
    ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = "json" if fmt_lc == EXPORT_FORMAT_JSON else "csv"
    file_path = output_dir_p / f"{basename}_{ts}.{suffix}"

    try:
        written = manager.export_to_format(fmt_lc, file_path, questions=questions)
    except Exception as exc:  # noqa: BLE001
        err_console.print(f"[red]导出失败: {exc}[/red]")
        ctx.exit(1)
        return

    # 摘要表
    summary = Table(
        title="[bold]导出摘要[/bold]",
        show_header=False,
    )
    summary.add_column("指标", style="cyan", justify="left")
    summary.add_column("数值", justify="left")
    summary.add_row("格式", fmt_lc)
    summary.add_row("导出条数", f"[bold]{written}[/bold]")
    summary.add_row("输出文件", str(file_path))
    if clause_code:
        summary.add_row("条款过滤", clause_code)
    if priority:
        summary.add_row("优先级过滤", priority)
    console.print(summary)


__all__ = [
    "distill_run_cmd",
    "distill_show_top_cmd",
    "distill_export_cmd",
    "DEFAULT_SHOW_TOP_N",
    "DEFAULT_EXPORT_DIR",
    "DEFAULT_EXPORT_FORMAT",
]

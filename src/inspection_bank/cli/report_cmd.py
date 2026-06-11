"""``report`` 子命令 — 汇总报告（终端 Rich 渲染 + 自包含 HTML 导出）。

提供 5 个子命令，对应医保办日常工作「自查看板 / 风险条目 / 部门视图 /
条款视图 / 院长办会汇报」场景：

- ``report summary``         — 全院汇总：TOP-N 条款 + 部门进度 + 风险分布
- ``report risk --level L``  — 按风险等级列出条目（high / medium / low）
- ``report dept <name>``     — 单部门进度详情 + 部门内条目
- ``report clause <code>``   — 单条款详情：题干 + 证据 + 关联进度
- ``report html``            — 自包含 HTML 报告（内嵌 CSS / 表格，可邮件直发）

设计原则
--------

1. **离线可用**：所有计算走 SQLite + 离线流程，CI 中可安全运行。
2. **Rich 彩色输出**：终端汇总用 Rich ``Table`` / ``Panel`` 渲染，便于
   医保办 / 医务科 / 信息科在终端一目了然。
3. **HTML 自包含**：HTML 报告把 CSS / 表格 inline 在单个文件里，不依赖
   外链样式 / 模板，便于邮件附件 / 飞书 / 钉钉 直接转发。
4. **错误兜底**：库空 / 条款无 / 部门不存在等场景均有明确提示。
5. **可重入 / 幂等**：所有子命令只读 DB，不写库；多次执行结果一致。

中式实务：所有帮助 / 日志 / 错误文本贴合医保办日常工作语境，避免
「起诉 / 定罪 / 审判」等西式法庭隐喻；高风险条目用「建议医保办优先介入」
等务实措辞。
"""

from __future__ import annotations

import html
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from inspection_bank.checklist.items import ChecklistItem, ChecklistManager
from inspection_bank.checklist.progress import (
    DEFAULT_COMPLETED_STATUSES,
    DeptProgress,
    OverdueItem,
    ProgressSummary,
    ProgressTracker,
    RiskDistribution,
    compute_clause_progress,
)
from inspection_bank.cli.main import (
    get_context_db_path,
    report_cmd,
)
# 注意：dashboard.export 反向依赖本模块的私有工具（_load_all_progresses
# / _build_extraction_results / _frequency_top_clauses），故此处用延迟导入，
# 避免循环依赖。
from inspection_bank.distiller.clause_extractor import ExtractionResult
from inspection_bank.distiller.frequency_aggregator import (
    ClauseFrequency,
    FrequencyReport,
    aggregate_clause_frequency,
)
from inspection_bank.models.clause_catalog import CLAUSE_CATALOG
from inspection_bank.models.clause import ClauseLevel, RegulationClause
from inspection_bank.models.notice import ClauseHit, InspectionNotice
from inspection_bank.models.progress import (
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.storage.dao import (
    ClauseDAO,
    EvidenceDAO,
    NoticeDAO,
    ProgressDAO,
    QuestionDAO,
)
from inspection_bank.storage.db import init_db

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

VALID_RISK_LEVELS: Tuple[str, ...] = tuple(rl.value for rl in RiskLevel)
"""``report risk --level`` 合法值。"""

RISK_LEVEL_LABELS: Dict[str, str] = {
    "high": "高风险",
    "medium": "中风险",
    "low": "低风险",
}
"""risk_level → 中文标签。"""

RISK_LEVEL_STYLE: Dict[str, str] = {
    "high": "red",
    "medium": "yellow",
    "low": "dim",
}
"""risk_level → Rich 颜色。"""

PROGRESS_STATUS_LABELS: Dict[str, str] = {
    "not_started": "未开始",
    "in_progress": "进行中",
    "self_checked": "自查通过",
    "risk": "发现风险",
    "remediated": "已整改",
}
"""status → 中文标签。"""

PROGRESS_STATUS_STYLE: Dict[str, str] = {
    "not_started": "dim",
    "in_progress": "yellow",
    "self_checked": "green",
    "risk": "red",
    "remediated": "cyan",
}
"""status → Rich 颜色。"""

DEFAULT_TOP_N: int = 10
"""``report summary`` / ``report html`` 默认 TOP-N 条款数。"""

DEFAULT_RISK_LIST_LIMIT: int = 100
"""``report risk`` / ``report dept`` 默认最多显示条目数。"""

DEFAULT_HTML_FILENAME: str = "report.html"
"""``report html`` 默认输出文件名。"""

# 注：与 dashboard.export.DEFAULT_PDF_FILENAME / DEFAULT_XLSX_FILENAME
# 保持一致。出于避免循环依赖（dashboard.export → cli.report_cmd），
# 此处直接复制定义字符串，不从 dashboard.export 导入。
DEFAULT_PDF_FILENAME: str = "report.pdf"
"""``--format pdf`` 默认输出文件名。"""

DEFAULT_XLSX_FILENAME: str = "report.xlsx"
"""``--format xlsx`` 默认输出文件名。"""

HTML_TITLE: str = "医保飞检院内压力测试汇总报告"
"""HTML 报告固定标题。"""

console = Console()
err_console = Console(stderr=True, style="bold red")


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _ensure_db(db_path: Path) -> None:
    """DB 不存在时自动建表（idempotent）。"""
    db_path = Path(db_path)
    if not db_path.exists():
        logger.info("数据库不存在，自动建表: %s", db_path)
        init_db(db_path)


def _normalize_text(value: Optional[str], default: str = "") -> str:
    """strip；空值返 default。"""
    if value is None:
        return default
    s = str(value).strip()
    return s if s else default


def _normalize_clause_code(value: Optional[str]) -> str:
    """clause code 归一：strip + upper。空值返空串。"""
    if value is None:
        return ""
    return str(value).strip().upper()


def _parse_risk_level(value: Optional[str]) -> Optional[str]:
    """``--level`` 字符串归一为合法值；空值 → None。"""
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s:
        return None
    if s not in VALID_RISK_LEVELS:
        return None
    return s


def _format_risk_level(level: Optional[str]) -> str:
    """risk_level → 带中文标签 + 颜色。"""
    if not level:
        return "[dim]-[/dim]"
    label = RISK_LEVEL_LABELS.get(level, level)
    style = RISK_LEVEL_STYLE.get(level, "dim")
    return f"[{style}]{level}[/{style}] ({label})"


def _format_status(status: Optional[str]) -> str:
    """status → 带中文标签 + 颜色。"""
    if not status:
        return "[dim]-[/dim]"
    label = PROGRESS_STATUS_LABELS.get(status, status)
    style = PROGRESS_STATUS_STYLE.get(status, "dim")
    return f"[{style}]{status}[/{style}] ({label})"


def _format_last_updated(dt: Optional[datetime]) -> str:
    """last_updated 渲染为 ISO 短字符串。"""
    if not dt:
        return "[dim]-[/dim]"
    if isinstance(dt, datetime):
        return dt.isoformat(timespec="seconds")
    return str(dt)


def _format_pct(rate: float) -> str:
    """比例（0-1）渲染为百分比字符串。"""
    return f"{rate * 100:.1f}%"


# ---------------------------------------------------------------------------
# 数据加载与聚合
# ---------------------------------------------------------------------------


def _load_all_progresses(db_path: Path) -> List[SelfCheckProgress]:
    """从 DB 读出全部进度（供多场景复用）。

    注：``ProgressDAO.list`` 当前不支持 ``limit`` 关键字，调用时不传。
    """
    return ProgressDAO().list(db_path)


def _build_extraction_results(db_path: Path) -> List[ExtractionResult]:
    """从 DB notices 重建 ExtractionResult 列表（用于频率聚合）。"""
    notices: List[InspectionNotice] = NoticeDAO().list(db_path, limit=1_000_000)
    results: List[ExtractionResult] = []
    for n in notices:
        confident: List[ClauseHit] = []
        uncertain: List[ClauseHit] = []
        for hit in n.clause_hits or []:
            try:
                conf = float(hit.confidence or 0.0)
            except (TypeError, ValueError):
                conf = 0.0
            if conf >= 0.6:
                confident.append(hit)
            else:
                uncertain.append(hit)
        results.append(
            ExtractionResult(
                notice_id=n.id,
                confident_hits=confident,
                uncertain_hits=uncertain,
            )
        )
    return results


def _frequency_top_clauses(
    db_path: Path,
    top_n: int = DEFAULT_TOP_N,
) -> FrequencyReport:
    """从 DB 重建 FrequencyReport。

    合并内置条款字典 + DB 中 ``clauses`` 表所有自定义条款，确保新插入的
    条款名 / 类别 / 级别能在 TOP-N 表中正确显示（内置字典仅含 TOP10）。
    """
    builtin = list(CLAUSE_CATALOG)
    db_clauses = ClauseDAO().list(db_path)
    catalog = builtin + [
        c for c in db_clauses if c.code not in {x.code for x in builtin}
    ]
    return aggregate_clause_frequency(
        _build_extraction_results(db_path),
        clause_catalog=catalog,
        top_n=top_n,
    )


def _filter_items_by_risk(
    progresses: Sequence[SelfCheckProgress],
    risk_level: str,
) -> List[SelfCheckProgress]:
    """按风险等级过滤进度条目；空值返空列表。"""
    if not risk_level:
        return []
    rl = RiskLevel.coerce(risk_level)
    return [p for p in progresses if p.risk_level == rl]


def _filter_items_by_dept(
    progresses: Sequence[SelfCheckProgress],
    dept: str,
) -> List[SelfCheckProgress]:
    """按部门过滤进度条目。"""
    dept_n = _normalize_text(dept, default="")
    if not dept_n:
        return []
    return [p for p in progresses if _normalize_text(p.dept) == dept_n]


def _compute_dept_progress_for(
    dept: str,
    progresses: Sequence[SelfCheckProgress],
) -> DeptProgress:
    """单部门进度（复用 progress.compute_dept_progress）。"""
    from inspection_bank.checklist.progress import compute_dept_progress

    return compute_dept_progress(
        dept,
        progresses,
        completed_statuses=DEFAULT_COMPLETED_STATUSES,
    )


def _compute_risk_distribution(
    progresses: Sequence[SelfCheckProgress],
) -> RiskDistribution:
    """全院风险等级分布。"""
    from inspection_bank.checklist.progress import compute_risk_distribution

    return compute_risk_distribution(progresses)


def _compute_clause_progress_for(
    clause_code: str,
    progresses: Sequence[SelfCheckProgress],
    db_path: Path,
):
    """单条款进度。"""
    q_dao = QuestionDAO()
    return compute_clause_progress(
        clause_code,
        progresses,
        question_dao=q_dao,
        db_path=db_path,
    )


# ---------------------------------------------------------------------------
# 渲染：TOP-N 条款表
# ---------------------------------------------------------------------------


def _build_top_clauses_table(
    top_clauses: Sequence[ClauseFrequency],
    notices_total: int,
) -> Table:
    """构造 TOP-N 条款 Rich 表格。"""
    table = Table(
        title="[bold]TOP 条款（被通报频次）[/bold]",
        show_header=True,
        header_style="bold magenta",
        show_lines=False,
    )
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("条款编码", justify="left", style="cyan", no_wrap=True)
    table.add_column("条款名称", justify="left", style="cyan")
    table.add_column("类别", justify="left")
    table.add_column("级别", justify="center", no_wrap=True)
    table.add_column("频次", justify="right", style="red", no_wrap=True)
    table.add_column("占比", justify="right", no_wrap=True)
    table.add_column("严重度", justify="right", no_wrap=True)
    table.add_column("样例通报数", justify="right", style="dim", no_wrap=True)

    if not top_clauses:
        table.add_row(
            "[dim]-[/dim]",
            "[dim]-[/dim]",
            "[dim]（暂无被通报条款数据；请先 `distill run`）[/dim]",
            "[dim]-[/dim]",
            "[dim]-[/dim]",
            "[dim]-[/dim]",
            "[dim]-[/dim]",
            "[dim]-[/dim]",
            "[dim]-[/dim]",
        )
        return table

    for i, c in enumerate(top_clauses, 1):
        ratio_text = (
            f"{c.ratio * 100:.1f}%" if notices_total > 0 else "[dim]-[/dim]"
        )
        severity_text = f"{c.severity:.2f}"
        level_label = c.level.value if isinstance(c.level, ClauseLevel) else str(
            c.level or "-"
        )
        sample_count = len(c.sample_notice_ids or [])
        table.add_row(
            str(i),
            c.clause_code or "[dim]-[/dim]",
            c.name or "[dim](未命名)[/dim]",
            c.category or "[dim]-[/dim]",
            level_label,
            str(c.count),
            ratio_text,
            severity_text,
            str(sample_count),
        )
    return table


# ---------------------------------------------------------------------------
# 渲染：部门进度表 / 风险分布表
# ---------------------------------------------------------------------------


def _build_dept_summary_table(depts: Sequence[DeptProgress]) -> Table:
    """构造部门进度 Rich 表格。"""
    table = Table(
        title="[bold]按部门进度汇总[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("部门", justify="left", style="cyan")
    table.add_column("总数", justify="right")
    table.add_column("未开始", justify="right", style="dim")
    table.add_column("进行中", justify="right", style="yellow")
    table.add_column("自查通过", justify="right", style="green")
    table.add_column("风险", justify="right", style="red")
    table.add_column("已整改", justify="right", style="cyan")
    table.add_column("完成率", justify="right", style="cyan")
    table.add_column("高风险数", justify="right", style="red")

    for d in depts:
        table.add_row(
            d.dept or "[dim]-[/dim]",
            str(d.total),
            str(d.not_started),
            str(d.in_progress),
            str(d.self_checked),
            str(d.risk),
            str(d.remediated),
            _format_pct(d.completion_rate),
            str(d.high_risk_count),
        )
    return table


def _build_risk_summary_table(risk: RiskDistribution) -> Table:
    """构造风险等级分布 Rich 表格。"""
    table = Table(
        title="[bold]风险等级分布[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("等级", justify="left", style="cyan")
    table.add_column("条目数", justify="right")
    table.add_column("占比", justify="right")
    table.add_column("提示", justify="left", style="dim")

    high_rate = (
        f"{risk.high_risk_rate * 100:.1f}%"
        if risk.total > 0
        else "[dim]-[/dim]"
    )
    table.add_row(
        f"[red]high[/red] (高风险)",
        str(risk.high_risk_count),
        high_rate,
        "建议医保办优先介入",
    )
    medium_rate = (
        f"{(risk.medium_risk_count / risk.total * 100):.1f}%"
        if risk.total > 0
        else "[dim]-[/dim]"
    )
    low_rate = (
        f"{(risk.low_risk_count / risk.total * 100):.1f}%"
        if risk.total > 0
        else "[dim]-[/dim]"
    )
    table.add_row(
        f"[yellow]medium[/yellow] (中风险)",
        str(risk.medium_risk_count),
        medium_rate,
        "常规跟踪",
    )
    table.add_row(
        f"[dim]low[/dim] (低风险)",
        str(risk.low_risk_count),
        low_rate,
        "维持现状",
    )
    table.add_row(
        "[bold]合计[/bold]",
        f"[bold]{risk.total}[/bold]",
        "100.0%" if risk.total > 0 else "[dim]-[/dim]",
        "",
    )
    return table


# ---------------------------------------------------------------------------
# 渲染：风险条目 / 部门条目 / 条款条目表
# ---------------------------------------------------------------------------


def _build_risk_items_table(
    items: Sequence[SelfCheckProgress],
    title: str = "[bold]风险条目列表[/bold]",
) -> Table:
    """构造风险条目 Rich 表格。"""
    table = Table(
        title=title,
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("条目ID", justify="right", style="cyan", no_wrap=True)
    table.add_column("题目ID", justify="right", style="cyan", no_wrap=True)
    table.add_column("部门", justify="left", style="cyan")
    table.add_column("责任人", justify="left")
    table.add_column("状态", justify="center", no_wrap=True)
    table.add_column("风险", justify="center", no_wrap=True)
    table.add_column("最近更新", justify="left", style="dim", no_wrap=True)
    table.add_column("备注", justify="left", overflow="fold")

    for p in items:
        table.add_row(
            str(p.id if p.id is not None else "?"),
            str(p.question_id if p.question_id is not None else "?"),
            p.dept or "[dim]-[/dim]",
            p.owner or "[dim]-[/dim]",
            _format_status(p.status.value if p.status else None),
            _format_risk_level(p.risk_level.value if p.risk_level else None),
            _format_last_updated(p.last_updated),
            p.note or "[dim]-[/dim]",
        )
    return table


def _print_item_detail(item: SelfCheckProgress) -> None:
    """打印进度条目详情 Panel（精简版：不含题干 / 证据，留给 clause 视图）。"""
    body_lines = [
        f"[bold]条目 ID[/bold]: [cyan]{item.id}[/cyan]",
        f"[bold]题目 ID[/bold]: [cyan]{item.question_id if item.question_id is not None else '-'}[/cyan]",
        f"[bold]责任部门[/bold]: [cyan]{item.dept or '-'}[/cyan]",
        f"[bold]责任人[/bold]: [cyan]{item.owner or '-'}[/cyan]",
        f"[bold]状态[/bold]: {_format_status(item.status.value if item.status else None)}",
        f"[bold]风险等级[/bold]: {_format_risk_level(item.risk_level.value if item.risk_level else None)}",
        f"[bold]最近更新[/bold]: {_format_last_updated(item.last_updated)}",
    ]
    if item.note:
        body_lines.append("")
        body_lines.append(f"[bold]备注[/bold]: {item.note}")
    console.print(
        Panel(
            "\n".join(body_lines),
            title=f"[bold]条目 #{item.id}[/bold]",
            border_style="cyan",
            expand=False,
        )
    )


# ---------------------------------------------------------------------------
# ``report summary`` 入口
# ---------------------------------------------------------------------------


@report_cmd.command("summary")
@click.option(
    "--top-n",
    "top_n",
    type=click.IntRange(min=1, max=1000),
    default=DEFAULT_TOP_N,
    show_default=True,
    help="TOP 条款最多显示多少条。",
)
@click.pass_context
def report_summary_cmd(ctx: click.Context, top_n: int) -> None:
    """全院汇总：TOP 条款 + 部门进度 + 风险分布。"""
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)

    progresses = _load_all_progresses(db_path)
    notice_count = NoticeDAO().count(db_path)
    freq_report = _frequency_top_clauses(db_path, top_n=top_n)
    tracker = ProgressTracker(db_path, ensure_db=False)

    dept_progresses = tracker.list_dept_progress(progresses=progresses)
    risk_dist = _compute_risk_distribution(progresses)

    console.print(f"[bold]report summary[/bold]  全院汇总（DB: {db_path}）")
    console.print(
        f"通报总数 [cyan]{notice_count}[/cyan]；"
        f"命中通报 [cyan]{freq_report.hit_notices}[/cyan]；"
        f"自查条目 [cyan]{len(progresses)}[/cyan]；"
        f"风险条目 [cyan red]{risk_dist.high_risk_count}[/cyan red]（高）"
    )
    console.print("")

    # TOP 条款表
    console.print(_build_top_clauses_table(freq_report.top_clauses, notice_count))
    console.print("")

    # 部门进度表
    if dept_progresses:
        console.print(_build_dept_summary_table(dept_progresses))
        console.print("")
    else:
        console.print(
            "[yellow]尚无任何自查条目。请先 `distill run` 生成题库，"
            "再用 `bank add` 录入或展开为 checklist 条目。[/yellow]"
        )
        console.print("")

    # 风险分布
    console.print(_build_risk_summary_table(risk_dist))


# ---------------------------------------------------------------------------
# ``report risk`` 入口
# ---------------------------------------------------------------------------


def _format_level_choices() -> str:
    parts: List[str] = []
    for r in VALID_RISK_LEVELS:
        parts.append(f"{r}={RISK_LEVEL_LABELS.get(r, r)}")
    return "/".join(parts)


@report_cmd.command("risk")
@click.option(
    "--level",
    "level",
    type=click.Choice(VALID_RISK_LEVELS, case_sensitive=False),
    default="high",
    show_default=True,
    help=f"风险等级（{_format_level_choices()}）。",
)
@click.option(
    "--limit",
    "limit",
    type=click.IntRange(min=1, max=10_000),
    default=DEFAULT_RISK_LIST_LIMIT,
    show_default=True,
    help="最多显示多少条。",
)
@click.pass_context
def report_risk_cmd(
    ctx: click.Context, level: str, limit: int
) -> None:
    """按风险等级列出条目。"""
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)

    parsed = _parse_risk_level(level)
    if not parsed:
        err_console.print(f"[red]非法风险等级: {level}[/red]")
        ctx.exit(2)
        return

    progresses = _load_all_progresses(db_path)
    items = _filter_items_by_risk(progresses, parsed)
    if limit is not None and len(items) > limit:
        items = items[:limit]
        truncated = True
    else:
        truncated = False

    console.print(
        f"[bold]report risk[/bold]  风险等级 [cyan]{parsed}[/cyan]"
        f"（{RISK_LEVEL_LABELS.get(parsed, parsed)}）"
    )
    if not items:
        console.print(
            f"[yellow]无匹配的风险条目（level={parsed}）。"
            "可尝试 `--level medium` / `--level low`，或先 `checklist update` 录入风险等级。[/yellow]"
        )
        return

    console.print(
        f"命中 [bold]{len(items)}[/bold] 条"
        + ("（已截断）" if truncated else "")
    )
    console.print(
        _build_risk_items_table(
            items,
            title=f"[bold]{RISK_LEVEL_LABELS.get(parsed, parsed)}条目[/bold]",
        )
    )


# ---------------------------------------------------------------------------
# ``report dept`` 入口
# ---------------------------------------------------------------------------


@report_cmd.command("dept")
@click.argument("dept", type=str)
@click.option(
    "--limit",
    "limit",
    type=click.IntRange(min=1, max=10_000),
    default=DEFAULT_RISK_LIST_LIMIT,
    show_default=True,
    help="部门条目最多显示多少条。",
)
@click.pass_context
def report_dept_cmd(
    ctx: click.Context, dept: str, limit: int
) -> None:
    """单部门进度详情 + 部门内条目列表。"""
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)

    dept_n = _normalize_text(dept, default="")
    if not dept_n:
        err_console.print("[red]部门名称不能为空[/red]")
        ctx.exit(2)
        return

    progresses = _load_all_progresses(db_path)
    items = _filter_items_by_dept(progresses, dept_n)

    if not items:
        err_console.print(
            f"[red]未找到部门 '{dept_n}' 的任何自查条目。[/red]\n"
            f"[dim]提示：可先 `checklist list` 查看现有部门；"
            f"或 `distill run` 生成题库后用 `bank add` 录入。[/dim]"
        )
        ctx.exit(2)
        return

    dept_progress = _compute_dept_progress_for(dept_n, progresses)
    console.print(
        f"[bold]report dept[/bold]  部门 [cyan]{dept_n}[/cyan]"
    )
    console.print(_build_dept_summary_table([dept_progress]))
    console.print("")

    if limit is not None and len(items) > limit:
        items = items[:limit]
        truncated = True
    else:
        truncated = False

    console.print(
        f"[bold]部门条目[/bold]：命中 [bold]{len(items)}[/bold] 条"
        + ("（已截断）" if truncated else "")
    )
    console.print(
        _build_risk_items_table(
            items,
            title=f"[bold]{dept_n} - 自查条目[/bold]",
        )
    )


# ---------------------------------------------------------------------------
# ``report clause`` 入口
# ---------------------------------------------------------------------------


@report_cmd.command("clause")
@click.argument("code", type=str)
@click.pass_context
def report_clause_cmd(ctx: click.Context, code: str) -> None:
    """单条款详情：基本信息 + 关联题目 + 证据点 + 进度。"""
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)

    code_n = _normalize_clause_code(code)
    if not code_n:
        err_console.print("[red]条款编码不能为空[/red]")
        ctx.exit(2)
        return

    clause = ClauseDAO().get(db_path, code_n)
    q_dao = QuestionDAO()
    questions = q_dao.list(db_path, clause_code=code_n)
    progresses = _load_all_progresses(db_path)
    clause_progress = _compute_clause_progress_for(code_n, progresses, db_path)

    console.print(
        f"[bold]report clause[/bold]  条款 [cyan]{code_n}[/cyan]"
    )

    if clause is None and not questions:
        err_console.print(
            f"[red]未找到条款 '{code_n}'（字典与题库均无）。[/red]\n"
            f"[dim]提示：可先 `distill run` 生成题库；"
            f"或 `bank add` 时确认 clause_code 拼写正确。[/dim]"
        )
        ctx.exit(2)
        return

    # 条款基本信息 Panel
    if clause is not None:
        body_lines: List[str] = [
            f"[bold]条款编码[/bold]: [cyan]{clause.code}[/cyan]",
            f"[bold]条款名称[/bold]: [cyan]{clause.name}[/cyan]",
            f"[bold]类别[/bold]: [cyan]{clause.category or '-'}[/cyan]",
            f"[bold]级别[/bold]: [cyan]{clause.level.value}[/cyan]",
            f"[bold]描述[/bold]: {clause.description or '[dim]-[/dim]'}",
        ]
        if clause.source_url:
            body_lines.append(f"[bold]来源链接[/bold]: {clause.source_url}")
        console.print(
            Panel(
                "\n".join(body_lines),
                title="[bold]条款基本信息[/bold]",
                border_style="cyan",
                expand=False,
            )
        )
    else:
        console.print(
            f"[yellow]条款 '{code_n}' 不在字典中（仅题库 / 进度中引用），"
            "以下为题库与进度视图。[/yellow]"
        )

    # 进度汇总
    console.print("")
    clause_progress_table = Table(
        title="[bold]该条款自查进度[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    clause_progress_table.add_column("总数", justify="right")
    clause_progress_table.add_column("未开始", justify="right", style="dim")
    clause_progress_table.add_column("进行中", justify="right", style="yellow")
    clause_progress_table.add_column("自查通过", justify="right", style="green")
    clause_progress_table.add_column("风险", justify="right", style="red")
    clause_progress_table.add_column("已整改", justify="right", style="cyan")
    clause_progress_table.add_column("完成率", justify="right", style="cyan")
    clause_progress_table.add_column("涉及部门数", justify="right")
    clause_progress_table.add_row(
        str(clause_progress.total),
        str(clause_progress.not_started),
        str(clause_progress.in_progress),
        str(clause_progress.self_checked),
        str(clause_progress.risk),
        str(clause_progress.remediated),
        _format_pct(clause_progress.completion_rate),
        str(clause_progress.dept_count),
    )
    console.print(clause_progress_table)

    # 题目 + 证据点
    console.print("")
    if not questions:
        console.print(
            f"[yellow]条款 '{code_n}' 在题库中暂无题目。[/yellow]"
        )
    else:
        ev_dao = EvidenceDAO()
        for q in questions:
            evidences = ev_dao.list(db_path, question_id=q.id)
            q_lines: List[str] = [
                f"[bold]题目 ID[/bold]: [cyan]{q.id}[/cyan]",
                f"[bold]优先级[/bold]: [cyan]{q.priority.value if q.priority else '-'}[/cyan]",
                f"[bold]标签[/bold]: {', '.join(q.tags) if q.tags else '[dim]-[/dim]'}",
                "",
                f"[bold]题干[/bold]: {q.stem or '[dim]-[/dim]'}",
                "",
                f"[bold]判定标准[/bold]: {q.judge_criteria or '[dim]-[/dim]'}",
            ]
            if q.evidence_required:
                q_lines.append("")
                q_lines.append("[bold]题干中提到的证据要求[/bold]:")
                for i, e in enumerate(q.evidence_required, 1):
                    q_lines.append(f"  {i}. {e}")
            if evidences:
                q_lines.append("")
                q_lines.append("[bold]证据点[/bold]:")
                for i, ev in enumerate(evidences, 1):
                    q_lines.append(
                        f"  {i}. [{ev.evidence_type.value}] {ev.name} — {ev.description}"
                        + (
                            f"（责任角色: {ev.owner_role}）"
                            if ev.owner_role
                            else ""
                        )
                    )
            console.print(
                Panel(
                    "\n".join(q_lines),
                    title=f"[bold]题目 #{q.id}[/bold]",
                    border_style="cyan",
                    expand=False,
                )
            )

    # 关联的进度条目（精简）
    relevant: List[SelfCheckProgress] = [
        p
        for p in progresses
        if p.question_id is not None
        and any(int(p.question_id) == int(q.id) for q in questions if q.id is not None)
    ]
    if relevant:
        console.print("")
        console.print(
            f"[bold]关联自查条目[/bold]（[cyan]{len(relevant)}[/cyan] 条）"
        )
        console.print(_build_risk_items_table(relevant))


# ---------------------------------------------------------------------------
# ``report html`` 入口
# ---------------------------------------------------------------------------


# ---- HTML CSS（中式 B 端：深蓝主色 + 灰白 + 暖橙提示） ----
_HTML_CSS = """
:root {
    --c-primary: #1f3a5f;
    --c-primary-light: #e8eef5;
    --c-accent: #d97706;
    --c-bg: #f5f5f5;
    --c-text: #1f2937;
    --c-muted: #6b7280;
    --c-success: #16a34a;
    --c-warn: #d97706;
    --c-danger: #dc2626;
    --c-table-border: #d1d5db;
    --c-table-header: #1f3a5f;
}

* { box-sizing: border-box; }

body {
    font-family: "Microsoft YaHei", "PingFang SC", "Hiragino Sans GB", "Source Han Sans CN", sans-serif;
    background: var(--c-bg);
    color: var(--c-text);
    margin: 0;
    padding: 24px;
    line-height: 1.5;
}

.container {
    max-width: 1180px;
    margin: 0 auto;
    background: #fff;
    border-radius: 8px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.08);
    padding: 32px 36px;
}

h1 {
    color: var(--c-primary);
    border-bottom: 3px solid var(--c-primary);
    padding-bottom: 12px;
    margin: 0 0 8px 0;
    font-size: 24px;
}

h2 {
    color: var(--c-primary);
    border-left: 4px solid var(--c-primary);
    padding-left: 12px;
    margin: 28px 0 12px 0;
    font-size: 18px;
}

.meta {
    color: var(--c-muted);
    font-size: 13px;
    margin-bottom: 20px;
}

.summary-cards {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
    gap: 12px;
    margin: 16px 0 24px 0;
}

.card {
    background: var(--c-primary-light);
    border-left: 4px solid var(--c-primary);
    padding: 14px 16px;
    border-radius: 4px;
}

.card .label {
    color: var(--c-muted);
    font-size: 12px;
    margin-bottom: 6px;
    letter-spacing: 0.5px;
}

.card .value {
    color: var(--c-primary);
    font-size: 22px;
    font-weight: 600;
}

.card.warn {
    background: #fef3c7;
    border-left-color: var(--c-accent);
}
.card.warn .value { color: var(--c-accent); }

.card.danger {
    background: #fee2e2;
    border-left-color: var(--c-danger);
}
.card.danger .value { color: var(--c-danger); }

table {
    width: 100%;
    border-collapse: collapse;
    margin: 12px 0 24px 0;
    font-size: 14px;
}

th {
    background: var(--c-table-header);
    color: #fff;
    text-align: left;
    padding: 10px 12px;
    font-weight: 600;
    letter-spacing: 0.3px;
}

td {
    padding: 9px 12px;
    border-bottom: 1px solid var(--c-table-border);
}

tbody tr:hover {
    background: #f9fafb;
}

tbody tr:nth-child(even) {
    background: #fafafa;
}

.tag {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 3px;
    font-size: 12px;
    margin-right: 4px;
}

.tag.high { background: #fee2e2; color: var(--c-danger); }
.tag.medium { background: #fef3c7; color: var(--c-accent); }
.tag.low { background: #f3f4f6; color: var(--c-muted); }
.tag.status-not_started { background: #f3f4f6; color: var(--c-muted); }
.tag.status-in_progress { background: #fef3c7; color: var(--c-accent); }
.tag.status-self_checked { background: #dcfce7; color: var(--c-success); }
.tag.status-risk { background: #fee2e2; color: var(--c-danger); }
.tag.status-remediated { background: #cffafe; color: #0e7490; }

.bar {
    display: inline-block;
    height: 8px;
    background: var(--c-primary);
    border-radius: 4px;
    vertical-align: middle;
}

.bar-bg {
    display: inline-block;
    width: 120px;
    height: 8px;
    background: #e5e7eb;
    border-radius: 4px;
    vertical-align: middle;
    margin-right: 6px;
}

.muted {
    color: var(--c-muted);
    font-size: 12px;
}

.alert {
    background: #fef3c7;
    border-left: 4px solid var(--c-accent);
    padding: 12px 16px;
    border-radius: 4px;
    margin: 12px 0;
    color: #92400e;
}

.footer {
    margin-top: 36px;
    padding-top: 16px;
    border-top: 1px solid var(--c-table-border);
    color: var(--c-muted);
    font-size: 12px;
    text-align: center;
}
"""


def _html_escape(value: Any) -> str:
    """HTML 转义。"""
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def _render_html_top_clauses(
    top_clauses: Sequence[ClauseFrequency],
    notices_total: int,
) -> str:
    """渲染 TOP-N 条款表 HTML。"""
    rows: List[str] = []
    for i, c in enumerate(top_clauses, 1):
        ratio_text = (
            f"{c.ratio * 100:.1f}%"
            if notices_total > 0
            else "-"
        )
        level = c.level.value if isinstance(c.level, ClauseLevel) else str(c.level or "-")
        rows.append(
            "<tr>"
            f"<td>{i}</td>"
            f"<td><code>{_html_escape(c.clause_code)}</code></td>"
            f"<td>{_html_escape(c.name or '(未命名)')}</td>"
            f"<td>{_html_escape(c.category or '-')}</td>"
            f"<td>{_html_escape(level)}</td>"
            f"<td>{c.count}</td>"
            f"<td>{ratio_text}</td>"
            f"<td>{c.severity:.2f}</td>"
            f"<td class='muted'>{len(c.sample_notice_ids or [])}</td>"
            "</tr>"
        )
    if not rows:
        rows.append(
            "<tr><td colspan='9' class='muted'>"
            "暂无被通报条款数据；请先 `distill run` 蒸馏。"
            "</td></tr>"
        )
    return (
        "<table>"
        "<thead><tr>"
        "<th>#</th><th>条款编码</th><th>条款名称</th><th>类别</th>"
        "<th>级别</th><th>频次</th><th>占比</th><th>严重度</th><th>样例通报数</th>"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _render_html_dept_summary(depts: Sequence[DeptProgress]) -> str:
    """渲染部门进度表 HTML。"""
    if not depts:
        return "<p class='muted'>尚无任何自查条目。</p>"
    rows: List[str] = []
    for d in depts:
        completion_pct = d.completion_rate * 100
        bar_width = int(d.completion_rate * 120)
        rows.append(
            "<tr>"
            f"<td>{_html_escape(d.dept)}</td>"
            f"<td>{d.total}</td>"
            f"<td class='muted'>{d.not_started}</td>"
            f"<td>{d.in_progress}</td>"
            f"<td>{d.self_checked}</td>"
            f"<td>{d.risk}</td>"
            f"<td>{d.remediated}</td>"
            f"<td>"
            f"<span class='bar-bg'><span class='bar' style='width:{bar_width}px'></span></span>"
            f"{completion_pct:.1f}%"
            "</td>"
            f"<td>{d.high_risk_count}</td>"
            "</tr>"
        )
    return (
        "<table>"
        "<thead><tr>"
        "<th>部门</th><th>总数</th><th>未开始</th><th>进行中</th>"
        "<th>自查通过</th><th>风险</th><th>已整改</th><th>完成率</th><th>高风险数</th>"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _render_html_risk_summary(risk: RiskDistribution) -> str:
    """渲染风险等级分布 HTML。"""
    high_rate = (
        f"{risk.high_risk_rate * 100:.1f}%" if risk.total > 0 else "-"
    )
    medium_pct = (
        f"{(risk.medium_risk_count / risk.total * 100):.1f}%"
        if risk.total > 0
        else "-"
    )
    low_pct = (
        f"{(risk.low_risk_count / risk.total * 100):.1f}%"
        if risk.total > 0
        else "-"
    )
    return (
        "<table>"
        "<thead><tr>"
        "<th>等级</th><th>条目数</th><th>占比</th><th>提示</th>"
        "</tr></thead><tbody>"
        f"<tr><td><span class='tag high'>high (高风险)</span></td>"
        f"<td>{risk.high_risk_count}</td><td>{high_rate}</td>"
        f"<td class='muted'>建议医保办优先介入</td></tr>"
        f"<tr><td><span class='tag medium'>medium (中风险)</span></td>"
        f"<td>{risk.medium_risk_count}</td><td>{medium_pct}</td>"
        f"<td class='muted'>常规跟踪</td></tr>"
        f"<tr><td><span class='tag low'>low (低风险)</span></td>"
        f"<td>{risk.low_risk_count}</td><td>{low_pct}</td>"
        f"<td class='muted'>维持现状</td></tr>"
        f"<tr><td><b>合计</b></td><td><b>{risk.total}</b></td>"
        f"<td>100.0%</td><td></td></tr>"
        "</tbody></table>"
    )


def _render_html_high_risk_items(
    items: Sequence[SelfCheckProgress], max_rows: int = 50
) -> str:
    """渲染高风险条目 HTML（限前 max_rows 行）。"""
    rows: List[str] = []
    shown = items[:max_rows]
    for p in shown:
        status = p.status.value if p.status else "-"
        risk = p.risk_level.value if p.risk_level else "-"
        last_updated = (
            p.last_updated.isoformat(timespec="seconds")
            if p.last_updated
            else "-"
        )
        rows.append(
            "<tr>"
            f"<td>{p.id if p.id is not None else '-'}</td>"
            f"<td>{p.question_id if p.question_id is not None else '-'}</td>"
            f"<td>{_html_escape(p.dept or '-')}</td>"
            f"<td>{_html_escape(p.owner or '-')}</td>"
            f"<td><span class='tag status-{_html_escape(status)}'>{_html_escape(status)}</span></td>"
            f"<td><span class='tag {_html_escape(risk)}'>{_html_escape(risk)}</span></td>"
            f"<td class='muted'>{_html_escape(last_updated)}</td>"
            f"<td>{_html_escape(p.note or '-')}</td>"
            "</tr>"
        )
    if not rows:
        return (
            "<p class='muted'>无高风险条目。</p>"
        )
    extra = (
        f"<p class='muted'>（已截断，仅显示前 {max_rows} 条）</p>"
        if len(items) > max_rows
        else ""
    )
    return (
        "<table>"
        "<thead><tr>"
        "<th>条目ID</th><th>题目ID</th><th>部门</th><th>责任人</th>"
        "<th>状态</th><th>风险</th><th>最近更新</th><th>备注</th>"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
        + extra
    )


def _render_html_overdue_items(
    overdue: Sequence[OverdueItem], max_rows: int = 30
) -> str:
    """渲染逾期条目 HTML。"""
    rows: List[str] = []
    shown = overdue[:max_rows]
    for o in shown:
        status = o.status.value if o.status else "-"
        risk = o.risk_level.value if o.risk_level else "-"
        last_updated = (
            o.last_updated.isoformat(timespec="seconds")
            if o.last_updated
            else "-"
        )
        days = o.days_since_update if o.days_since_update is not None else "-"
        rows.append(
            "<tr>"
            f"<td>{o.id if o.id is not None else '-'}</td>"
            f"<td>{o.question_id if o.question_id is not None else '-'}</td>"
            f"<td>{_html_escape(o.dept or '-')}</td>"
            f"<td>{_html_escape(o.owner or '-')}</td>"
            f"<td><span class='tag status-{_html_escape(status)}'>{_html_escape(status)}</span></td>"
            f"<td><span class='tag {_html_escape(risk)}'>{_html_escape(risk)}</span></td>"
            f"<td class='muted'>{_html_escape(last_updated)}</td>"
            f"<td><b>{days}</b></td>"
            "</tr>"
        )
    if not rows:
        return "<p class='muted'>无逾期条目。</p>"
    extra = (
        f"<p class='muted'>（已截断，仅显示前 {max_rows} 条）</p>"
        if len(overdue) > max_rows
        else ""
    )
    return (
        "<table>"
        "<thead><tr>"
        "<th>条目ID</th><th>题目ID</th><th>部门</th><th>责任人</th>"
        "<th>状态</th><th>风险</th><th>最近更新</th><th>未更新天数</th>"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
        + extra
    )


def render_summary_html(
    db_path: Path,
    top_n: int = DEFAULT_TOP_N,
    overdue_days: int = 7,
) -> str:
    """汇总 HTML 报告的纯函数（便于测试 + 复用）。

    包含：
    - 标题 + 生成时间
    - 4 张概览卡：通报数 / 自查条目数 / 风险条目数 / 高风险数
    - TOP-N 条款表
    - 部门进度表
    - 风险等级分布表
    - 高风险条目列表
    - 逾期条目列表（默认 7 天）
    """
    db_path = Path(db_path)
    progresses = _load_all_progresses(db_path)
    notice_count = NoticeDAO().count(db_path)
    freq_report = _frequency_top_clauses(db_path, top_n=top_n)
    tracker = ProgressTracker(db_path, ensure_db=False)
    dept_progresses = tracker.list_dept_progress(progresses=progresses)
    risk_dist = _compute_risk_distribution(progresses)
    high_items = _filter_items_by_risk(progresses, "high")
    overdue = tracker.get_overdue_items(
        days_threshold=overdue_days, progresses=progresses
    )

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>{_html_escape(HTML_TITLE)}</title>
<style>{_HTML_CSS}</style>
</head>
<body>
<div class="container">
    <h1>{_html_escape(HTML_TITLE)}</h1>
    <div class="meta">生成时间：{_html_escape(now_str)}　|　数据源：{_html_escape(str(db_path))}</div>

    <div class="summary-cards">
        <div class="card">
            <div class="label">通报总数</div>
            <div class="value">{notice_count}</div>
        </div>
        <div class="card">
            <div class="label">自查条目总数</div>
            <div class="value">{len(progresses)}</div>
        </div>
        <div class="card warn">
            <div class="label">风险条目数</div>
            <div class="value">{risk_dist.high_risk_count + risk_dist.medium_risk_count}</div>
        </div>
        <div class="card danger">
            <div class="label">高风险条目数</div>
            <div class="value">{risk_dist.high_risk_count}</div>
        </div>
    </div>

    <h2>TOP 条款（被通报频次）</h2>
    {_render_html_top_clauses(freq_report.top_clauses, notice_count)}

    <h2>部门进度汇总</h2>
    {_render_html_dept_summary(dept_progresses)}

    <h2>风险等级分布</h2>
    {_render_html_risk_summary(risk_dist)}

    <h2>高风险条目（{len(high_items)} 条）</h2>
    {('<div class="alert">存在高风险条目，建议医保办 / 医务科优先介入。</div>' if high_items else '')}
    {_render_html_high_risk_items(high_items)}

    <h2>逾期条目（{overdue_days} 天未更新，共 {len(overdue)} 条）</h2>
    {_render_html_overdue_items(overdue)}

    <div class="footer">
        医保飞检院内压力测试题库 · 自包含 HTML 报告 · 由
        <code>inspection_bank report html</code> 生成
    </div>
</div>
</body>
</html>
"""


@report_cmd.command("html")
@click.option(
    "--output",
    "output_path",
    type=click.Path(dir_okay=False, writable=True, resolve_path=False),
    default=None,
    help=(
        "（可选）报告输出路径。默认按 --format 取值："
        f"html → ./output/{DEFAULT_HTML_FILENAME} / "
        f"pdf → ./output/{DEFAULT_PDF_FILENAME} / "
        f"xlsx → ./output/{DEFAULT_XLSX_FILENAME}。"
    ),
)
@click.option(
    "--top-n",
    "top_n",
    type=click.IntRange(min=1, max=1000),
    default=DEFAULT_TOP_N,
    show_default=True,
    help="TOP 条款最多显示多少条。",
)
@click.option(
    "--overdue-days",
    "overdue_days",
    type=click.IntRange(min=1, max=3650),
    default=7,
    show_default=True,
    help="逾期阈值（多少天未更新算逾期）。",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["html", "pdf", "xlsx"], case_sensitive=False),
    default="html",
    show_default=True,
    help=(
        "导出格式：html（自包含 HTML）/ pdf（需 reportlab）/ "
        "xlsx（需 openpyxl）。依赖缺失时给出明确提示。"
    ),
)
@click.pass_context
def report_html_cmd(
    ctx: click.Context,
    output_path: Optional[str],
    top_n: int,
    overdue_days: int,
    fmt: str,
) -> None:
    """生成汇总报告：HTML（默认） / PDF / Excel。"""
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)

    fmt_normalized = (fmt or "html").strip().lower()

    # 1) 决定输出路径
    if output_path:
        out = Path(output_path)
    else:
        if fmt_normalized == "pdf":
            out = Path("output") / DEFAULT_PDF_FILENAME
        elif fmt_normalized == "xlsx":
            out = Path("output") / DEFAULT_XLSX_FILENAME
        else:
            out = Path("output") / DEFAULT_HTML_FILENAME

    # 2) HTML 走老路径（自包含报告）
    if fmt_normalized == "html":
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            html_content = render_summary_html(
                db_path, top_n=top_n, overdue_days=overdue_days
            )
            out.write_text(html_content, encoding="utf-8")
        except OSError as exc:
            err_console.print(f"[red]HTML 报告生成失败：{exc}[/red]")
            ctx.exit(2)
            return

        console.print(
            f"[green]已生成 HTML 报告：{out}[/green] "
            f"（top_n={top_n}, overdue_days={overdue_days}）"
        )
        console.print(
            "[dim]提示：HTML 报告为自包含格式（内嵌 CSS / 表格），"
            "可直接邮件附件 / 飞书 / 钉钉转发给院长办或医保办。[/dim]"
        )
        return

    # 3) PDF / XLSX 走 dashboard.export（可选依赖）
    from inspection_bank.dashboard.export import (  # 延迟导入：避免循环
        build_summary_from_db as _build_summary,
        export_report as _export_report,
        is_pdf_export_available as _pdf_ok,
        is_xlsx_export_available as _xlsx_ok,
    )

    if fmt_normalized == "pdf" and not _pdf_ok():
        err_console.print(
            "[red]PDF 导出需要可选依赖 reportlab。[/red]\n"
            "[yellow]请执行 `pip install reportlab>=4.0` 后重试，"
            "或改用 `--format html` / `--format xlsx` 导出。[/yellow]"
        )
        ctx.exit(2)
        return
    if fmt_normalized == "xlsx" and not _xlsx_ok():
        err_console.print(
            "[red]Excel 导出需要可选依赖 openpyxl。[/red]\n"
            "[yellow]请执行 `pip install openpyxl>=3.0` 后重试，"
            "或改用 `--format html` / `--format pdf` 导出。[/yellow]"
        )
        ctx.exit(2)
        return

    try:
        summary = _build_summary(
            db_path,
            top_n=top_n,
            overdue_days=overdue_days,
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        _export_report(summary, out, format=fmt_normalized)
    except (OSError, RuntimeError, ValueError) as exc:
        err_console.print(
            f"[red]{fmt_normalized.upper()} 报告生成失败：{exc}[/red]"
        )
        ctx.exit(2)
        return

    if fmt_normalized == "pdf":
        console.print(
            f"[green]已生成 PDF 报告：{out}[/green] "
            f"（top_n={top_n}, overdue_days={overdue_days}）"
        )
        console.print(
            "[dim]提示：PDF 报告为横向 A4 + 内置中文 STSong 字体，"
            "可直接打印归档 / 邮件附件转医保办。[/dim]"
        )
    else:
        console.print(
            f"[green]已生成 Excel 报告：{out}[/green] "
            f"（top_n={top_n}, overdue_days={overdue_days}）"
        )
        console.print(
            "[dim]提示：Excel 报告含 5 张 sheet（概览 / TOP条款 / 部门进度 / "
            "风险条目 / 逾期条目），列宽自适应，可二次筛选。[/dim]"
        )


__all__ = [
    "report_summary_cmd",
    "report_risk_cmd",
    "report_dept_cmd",
    "report_clause_cmd",
    "report_html_cmd",
    # 工具 / 渲染
    "render_summary_html",
    "VALID_RISK_LEVELS",
    "RISK_LEVEL_LABELS",
    "RISK_LEVEL_STYLE",
    "PROGRESS_STATUS_LABELS",
    "PROGRESS_STATUS_STYLE",
    "DEFAULT_TOP_N",
    "DEFAULT_RISK_LIST_LIMIT",
    "DEFAULT_HTML_FILENAME",
    "HTML_TITLE",
    "_ensure_db",
    "_normalize_text",
    "_normalize_clause_code",
    "_parse_risk_level",
    "_format_risk_level",
    "_format_status",
    "_format_last_updated",
    "_format_pct",
    "_format_level_choices",
    "_load_all_progresses",
    "_build_extraction_results",
    "_frequency_top_clauses",
    "_filter_items_by_risk",
    "_filter_items_by_dept",
    "_compute_dept_progress_for",
    "_compute_risk_distribution",
    "_compute_clause_progress_for",
    "_build_top_clauses_table",
    "_build_dept_summary_table",
    "_build_risk_summary_table",
    "_build_risk_items_table",
    "_print_item_detail",
]

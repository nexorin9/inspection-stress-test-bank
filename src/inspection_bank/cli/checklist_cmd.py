"""``checklist`` 子命令 — 自查清单管理。

提供 4 个子命令，对应自查条目的「列表 → 状态更新 → 责任分配 → 进度汇总」：

- ``checklist list``     列出条目（支持 --dept / --status / --risk-level /
  --owner / --question-id 过滤）
- ``checklist update``   更新条目状态（status / note / risk-level / owner）
- ``checklist assign``   单独分配责任人
- ``checklist progress`` 显示部门 / 风险等级 / 条款 维度进度汇总

设计原则
--------

1. **离线可用**：所有操作都走 SQLite + 离线流程，CI 中可安全运行。
2. **Rich 彩色输出**：列表与详情均以 Rich ``Table`` / ``Panel`` 渲染，便于
   终端阅读。
3. **二次确认**（``checklist update`` / ``checklist assign``）：写库前
   默认要求 ``--yes`` 跳过确认，避免误改。
4. **写库前校验**：update 调用 ``ChecklistManager.mark_item_status``（状态机
   校验 + 存在性校验）；assign 走 ``ProgressDAO.update``。
5. **进度汇总**支持按部门 / 风险 / 条款 三维度，并附逾期条目（可选）。

中式实务：所有帮助 / 日志 / 错误文本贴合医保办 / 信息科日常工作语境，避免
「起诉 / 定罪 / 审判」等西式法庭隐喻。
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Sequence

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from inspection_bank.checklist.assignment import (
    DEFAULT_FALLBACK_DEPT,
    DEFAULT_FALLBACK_OWNER_NAME,
    DEFAULT_FALLBACK_OWNER_ROLE,
    AssignmentEngine,
)
from inspection_bank.checklist.items import (
    ChecklistItem,
    ChecklistManager,
    DEFAULT_DEPT,
    DEFAULT_OWNER,
)
from inspection_bank.checklist.progress import (
    DeptProgress,
    OverdueItem,
    ProgressSummary,
    ProgressTracker,
    RiskDistribution,
)
from inspection_bank.cli.main import (
    checklist_cmd,
    get_context_db_path,
)
from inspection_bank.models.progress import (
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.storage.dao import ProgressDAO
from inspection_bank.storage.db import init_db

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

VALID_PROGRESS_STATUSES: tuple = tuple(st.value for st in ProgressStatus)
"""``--status`` 选项的合法值（5 个 ProgressStatus）。"""

VALID_RISK_LEVELS: tuple = tuple(rl.value for rl in RiskLevel)
"""``--risk-level`` 选项的合法值（3 个 RiskLevel）。"""

PROGRESS_STATUS_LABELS: dict = {
    "not_started": "未开始",
    "in_progress": "进行中",
    "self_checked": "自查通过",
    "risk": "发现风险",
    "remediated": "已整改",
}
"""``status`` → 中文标签。"""

RISK_LEVEL_LABELS: dict = {
    "high": "高风险",
    "medium": "中风险",
    "low": "低风险",
}
"""``risk_level`` → 中文标签。"""

PROGRESS_STATUS_STYLE: dict = {
    "not_started": "dim",
    "in_progress": "yellow",
    "self_checked": "green",
    "risk": "red",
    "remediated": "cyan",
}
"""``status`` → Rich 颜色。"""

RISK_LEVEL_STYLE: dict = {
    "high": "red",
    "medium": "yellow",
    "low": "dim",
}
"""``risk_level`` → Rich 颜色。"""

DEFAULT_LIST_LIMIT: int = 50
"""``checklist list`` 默认最多显示 50 条。"""

DEFAULT_OVERDUE_DAYS: int = 7
"""``checklist progress`` 默认逾期阈值（7 天）。"""

DEFAULT_PROGRESS_TOP_CLAUSES: int = 10
"""``checklist progress`` 默认显示条款 TOP 数。"""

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


def _parse_status(value: Optional[str]) -> Optional[str]:
    """``--status`` 字符串归一为合法值；空值 → None。"""
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s:
        return None
    if s not in VALID_PROGRESS_STATUSES:
        return None
    return s


def _parse_risk_level(value: Optional[str]) -> Optional[str]:
    """``--risk-level`` 字符串归一为合法值；空值 → None。"""
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s:
        return None
    if s not in VALID_RISK_LEVELS:
        return None
    return s


def _format_status(status: Optional[str]) -> str:
    """status → 带中文标签 + 颜色。"""
    if not status:
        return "[dim]-[/dim]"
    label = PROGRESS_STATUS_LABELS.get(status, status)
    style = PROGRESS_STATUS_STYLE.get(status, "dim")
    return f"[{style}]{status}[/{style}] ({label})"


def _format_risk_level(level: Optional[str]) -> str:
    """risk_level → 带中文标签 + 颜色。"""
    if not level:
        return "[dim]-[/dim]"
    label = RISK_LEVEL_LABELS.get(level, level)
    style = RISK_LEVEL_STYLE.get(level, "dim")
    return f"[{style}]{level}[/{style}] ({label})"


def _format_tags(tags: Sequence[str], max_len: int = 30) -> str:
    """tags 列表渲染为可读字符串。"""
    if not tags:
        return "[dim]-[/dim]"
    joined = ", ".join(str(t) for t in tags)
    if len(joined) <= max_len:
        return joined
    return joined[: max_len - 1] + "…"


def _format_evidence(evidence_list: Sequence[str], max_len: int = 40) -> str:
    """evidence_required 渲染为可读字符串。"""
    if not evidence_list:
        return "[dim]-[/dim]"
    joined = "; ".join(str(e) for e in evidence_list)
    if len(joined) <= max_len:
        return joined
    return joined[: max_len - 1] + "…"


def _format_last_updated(dt: Optional[datetime]) -> str:
    """last_updated 渲染为 ISO 短字符串。"""
    if not dt:
        return "[dim]-[/dim]"
    if isinstance(dt, datetime):
        return dt.isoformat(timespec="seconds")
    return str(dt)


# ---------------------------------------------------------------------------
# 渲染辅助
# ---------------------------------------------------------------------------


def _build_items_table(items: Sequence[ChecklistItem]) -> Table:
    """构造自查条目列表 Rich 表格。"""
    table = Table(
        title="[bold]自查清单条目[/bold]",
        show_header=True,
        header_style="bold magenta",
        show_lines=False,
    )
    table.add_column("ID", justify="right", style="cyan", no_wrap=True)
    table.add_column("题目ID", justify="right", style="cyan", no_wrap=True)
    table.add_column("条款", justify="left", style="cyan")
    table.add_column("责任部门", justify="left", style="cyan")
    table.add_column("责任人", justify="left")
    table.add_column("状态", justify="center", no_wrap=True)
    table.add_column("风险", justify="center", no_wrap=True)
    table.add_column("更新时间", justify="left", style="dim", no_wrap=True)
    table.add_column("备注", justify="left", overflow="fold")

    for it in items:
        table.add_row(
            str(it.id if it.id is not None else "?"),
            str(it.question_id if it.question_id is not None else "?"),
            it.clause_code or "[dim]-[/dim]",
            it.dept or "[dim]-[/dim]",
            it.owner or "[dim]-[/dim]",
            _format_status(it.status.value if it.status else None),
            _format_risk_level(it.risk_level.value if it.risk_level else None),
            _format_last_updated(it.last_updated),
            it.note or "[dim]-[/dim]",
        )
    return table


def _print_item_detail(item: ChecklistItem) -> None:
    """打印条目详情 Panel。"""
    body_lines = [
        f"[bold]条目 ID[/bold]: [cyan]{item.id}[/cyan]",
        f"[bold]题目 ID[/bold]: [cyan]{item.question_id}[/cyan]",
        f"[bold]关联条款[/bold]: [cyan]{item.clause_code or '-'}[/cyan]",
        f"[bold]责任部门[/bold]: [cyan]{item.dept or '-'}[/cyan]",
        f"[bold]责任人[/bold]: [cyan]{item.owner or '-'}[/cyan]",
        f"[bold]状态[/bold]: {_format_status(item.status.value if item.status else None)}",
        f"[bold]风险等级[/bold]: {_format_risk_level(item.risk_level.value if item.risk_level else None)}",
        f"[bold]更新时间[/bold]: {_format_last_updated(item.last_updated)}",
        f"[bold]优先级[/bold]: [cyan]{item.priority.value if item.priority else '-'}[/cyan]",
        "",
        f"[bold]题干[/bold]: {item.stem or '[dim]-[/dim]'}",
        "",
        f"[bold]判定标准[/bold]: {item.judge_criteria or '[dim]-[/dim]'}",
        "",
        "[bold]需要自证的证据点[/bold]:",
    ]
    for i, ev in enumerate(item.evidence_required, 1):
        body_lines.append(f"  {i}. {ev}")
    if item.tags:
        body_lines.append("")
        body_lines.append(f"[bold]标签[/bold]: {', '.join(item.tags)}")
    if item.note:
        body_lines.append("")
        body_lines.append(f"[bold]备注[/bold]: {item.note}")

    console.print(
        Panel(
            "\n".join(body_lines),
            title=f"[bold]自查条目 #{item.id}[/bold]",
            border_style="cyan",
            expand=False,
        )
    )


def _build_dept_progress_table(depts: Sequence[DeptProgress]) -> Table:
    """构造部门进度 Rich 表格。"""
    table = Table(
        title="[bold]按部门进度汇总[/bold]",
        show_header=True,
        header_style="bold magenta",
        show_lines=False,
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
        completion_pct = f"{d.completion_rate * 100:.1f}%"
        table.add_row(
            d.dept,
            str(d.total),
            str(d.not_started),
            str(d.in_progress),
            str(d.self_checked),
            str(d.risk),
            str(d.remediated),
            completion_pct,
            str(d.high_risk_count),
        )
    return table


def _build_risk_table(risk: RiskDistribution) -> Table:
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

    high_rate = f"{risk.high_risk_rate * 100:.1f}%"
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


def _build_overdue_table(overdue: Sequence[OverdueItem]) -> Table:
    """构造逾期条目 Rich 表格。"""
    table = Table(
        title="[bold]逾期条目（超过阈值天数未更新）[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("ID", justify="right", style="cyan", no_wrap=True)
    table.add_column("题目ID", justify="right", style="cyan", no_wrap=True)
    table.add_column("部门", justify="left", style="cyan")
    table.add_column("责任人", justify="left")
    table.add_column("状态", justify="center", no_wrap=True)
    table.add_column("风险", justify="center", no_wrap=True)
    table.add_column("未更新天数", justify="right", style="red")
    table.add_column("最近更新", justify="left", style="dim", no_wrap=True)

    for o in overdue:
        days = (
            str(o.days_since_update) if o.days_since_update is not None else "-"
        )
        table.add_row(
            str(o.id if o.id is not None else "?"),
            str(o.question_id if o.question_id is not None else "?"),
            o.dept or "[dim]-[/dim]",
            o.owner or "[dim]-[/dim]",
            _format_status(o.status.value if o.status else None),
            _format_risk_level(o.risk_level.value if o.risk_level else None),
            days,
            _format_last_updated(o.last_updated),
        )
    return table


# ---------------------------------------------------------------------------
# checklist list
# ---------------------------------------------------------------------------


def _format_status_choices() -> str:
    """合法 status 选项的中文说明。"""
    parts = []
    for s in VALID_PROGRESS_STATUSES:
        parts.append(f"{s}={PROGRESS_STATUS_LABELS.get(s, s)}")
    return "/".join(parts)


def _format_risk_choices() -> str:
    """合法 risk-level 选项的中文说明。"""
    parts = []
    for r in VALID_RISK_LEVELS:
        parts.append(f"{r}={RISK_LEVEL_LABELS.get(r, r)}")
    return "/".join(parts)


@checklist_cmd.command("list")
@click.option(
    "--dept",
    "dept",
    type=str,
    default=None,
    help="按责任部门精确过滤。",
)
@click.option(
    "--status",
    "status",
    type=click.Choice(VALID_PROGRESS_STATUSES, case_sensitive=False),
    default=None,
    help=f"按状态过滤（{_format_status_choices()}）。",
)
@click.option(
    "--risk-level",
    "risk_level",
    type=click.Choice(VALID_RISK_LEVELS, case_sensitive=False),
    default=None,
    help=f"按风险等级过滤（{_format_risk_choices()}）。",
)
@click.option(
    "--owner",
    "owner",
    type=str,
    default=None,
    help="按责任人精确过滤。",
)
@click.option(
    "--question-id",
    "question_id",
    type=click.IntRange(min=1),
    default=None,
    help="按关联题目 id 精确过滤。",
)
@click.option(
    "--limit",
    "limit",
    type=click.IntRange(min=1, max=10_000),
    default=DEFAULT_LIST_LIMIT,
    show_default=True,
    help="最多显示的条目数。",
)
@click.pass_context
def checklist_list_cmd(
    ctx: click.Context,
    dept: Optional[str],
    status: Optional[str],
    risk_level: Optional[str],
    owner: Optional[str],
    question_id: Optional[int],
    limit: int,
) -> None:
    """列出自查条目（支持多条件过滤）。"""
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)
    mgr = ChecklistManager(db_path, ensure_db=False)

    filter_dict = {
        "dept": _normalize_text(dept, default="") or None,
        "status": _parse_status(status),
        "risk_level": _parse_risk_level(risk_level),
        "owner": _normalize_text(owner, default="") or None,
        "question_id": question_id,
    }
    items = mgr.list_items(filter_dict=filter_dict)
    if limit is not None and len(items) > limit:
        items = items[:limit]
        truncated = True
    else:
        truncated = False

    if not items:
        console.print("[yellow]无匹配的自查条目。[/yellow]")
        console.print(
            "[dim]提示：可先 `distill run` 生成题库，再用 `bank add` 录入，"
            "或通过 `checklist update` 创建条目。[/dim]"
        )
        return

    console.print(
        f"[bold]checklist list[/bold]：命中 [bold]{len(items)}[/bold] 条"
        + ("（已截断）" if truncated else "")
    )
    console.print(_build_items_table(items))


# ---------------------------------------------------------------------------
# checklist update
# ---------------------------------------------------------------------------


@checklist_cmd.command("update")
@click.argument("item_id", type=click.IntRange(min=1))
@click.option(
    "--status",
    "status",
    type=click.Choice(VALID_PROGRESS_STATUSES, case_sensitive=False),
    default=None,
    help=f"新状态（{_format_status_choices()}）。",
)
@click.option(
    "--note",
    "note",
    type=str,
    default=None,
    help="新备注（如风险描述、整改记录等）。",
)
@click.option(
    "--risk-level",
    "risk_level",
    type=click.Choice(VALID_RISK_LEVELS, case_sensitive=False),
    default=None,
    help=f"新风险等级（{_format_risk_choices()}）。",
)
@click.option(
    "--owner",
    "owner",
    type=str,
    default=None,
    help="新责任人。",
)
@click.option(
    "--yes",
    "-y",
    "skip_confirm",
    is_flag=True,
    default=False,
    help="跳过二次确认（默认要求确认）。",
)
@click.pass_context
def checklist_update_cmd(
    ctx: click.Context,
    item_id: int,
    status: Optional[str],
    note: Optional[str],
    risk_level: Optional[str],
    owner: Optional[str],
    skip_confirm: bool,
) -> None:
    """更新自查条目（status / note / risk-level / owner）。

    条目不存在或状态机不合法跳变时退出码 2。
    """
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)
    mgr = ChecklistManager(db_path, ensure_db=False)

    # 必须至少指定一个变更字段
    if (
        status is None
        and note is None
        and risk_level is None
        and owner is None
    ):
        err_console.print(
            "[red]至少指定一个更新字段（--status / --note / --risk-level / --owner）。[/red]"
        )
        ctx.exit(2)
        return

    # 先检查条目是否存在 + 读出详情
    existing = mgr.get_item(int(item_id))
    if existing is None:
        err_console.print(f"[red]未找到自查条目 id={item_id}[/red]")
        ctx.exit(2)
        return

    parsed_status = _parse_status(status)
    parsed_risk = _parse_risk_level(risk_level)
    new_status = (
        ProgressStatus.coerce(parsed_status) if parsed_status else None
    )
    new_risk = RiskLevel.coerce(parsed_risk) if parsed_risk else None

    # 状态机预校验（仅当指定 status 时）
    if new_status is not None and not existing.can_transition_to(new_status):
        err_console.print(
            f"[red]状态机不允许从 {existing.status.value} 跳变到 "
            f"{new_status.value}。当前状态：{existing.status.value}，"
            f"合法跳变：{[s.value for s in ALLOWED_TRANSITIONS_FOR_ITEM(existing.status)]}[/red]"
        )
        ctx.exit(2)
        return

    if not skip_confirm:
        console.print(
            f"将更新自查条目 [cyan]id={item_id}[/cyan]："
        )
        if new_status is not None:
            console.print(
                f"  状态: {_format_status(existing.status.value)} → "
                f"{_format_status(new_status.value)}"
            )
        if new_risk is not None:
            console.print(
                f"  风险: {_format_risk_level(existing.risk_level.value)} → "
                f"{_format_risk_level(new_risk.value)}"
            )
        if owner is not None:
            console.print(
                f"  责任人: {existing.owner or '[dim]-[/dim]'} → "
                f"{_normalize_text(owner) or DEFAULT_OWNER}"
            )
        if note is not None:
            note_preview = (
                note if len(note) <= 60 else note[:59] + "…"
            )
            console.print(
                f"  备注: {existing.note or '[dim]-[/dim]'} → {note_preview}"
            )
        confirmed = click.confirm("确认更新？", default=False)
        if not confirmed:
            console.print("[yellow]已取消更新。[/yellow]")
            return

    try:
        if new_status is not None:
            # 指定 status：走 mark_item_status 强制状态机校验
            updated = mgr.mark_item_status(
                int(item_id),
                status=new_status,
                note=note,
                risk_level=(new_risk if new_risk is not None else None),
                owner=(_normalize_text(owner) or None) if owner is not None else None,
            )
        else:
            # 仅更新 note / risk-level / owner：不走状态机
            p_dao = ProgressDAO()
            kwargs: dict = {"last_updated": datetime.now()}
            if note is not None:
                kwargs["note"] = str(note)
            if new_risk is not None:
                kwargs["risk_level"] = new_risk
            if owner is not None:
                kwargs["owner"] = _normalize_text(owner) or DEFAULT_OWNER
            ok = p_dao.update(db_path, int(item_id), **kwargs)
            if not ok:
                err_console.print(
                    f"[red]更新失败：条目 id={item_id} 更新返回 0 行[/red]"
                )
                ctx.exit(2)
                return
            refreshed = mgr.get_item(int(item_id))
            if refreshed is None:
                err_console.print(
                    f"[red]更新后无法读出条目 id={item_id}[/red]"
                )
                ctx.exit(2)
                return
            updated = refreshed
    except ValueError as exc:
        err_console.print(f"[red]更新失败：{exc}[/red]")
        ctx.exit(2)
        return

    console.print(
        f"[green]已更新自查条目 id={item_id}[/green] "
        f"状态={_format_status(updated.status.value)}"
    )
    _print_item_detail(updated)


def ALLOWED_TRANSITIONS_FOR_ITEM(
    current: ProgressStatus,
) -> Sequence[ProgressStatus]:
    """暴露 ALLOWED_TRANSITIONS 的便捷包装（供 update 错误信息使用）。"""
    from inspection_bank.models.progress import ALLOWED_TRANSITIONS

    return ALLOWED_TRANSITIONS.get(current, [])


# ---------------------------------------------------------------------------
# checklist assign
# ---------------------------------------------------------------------------


@checklist_cmd.command("assign")
@click.argument("item_id", type=click.IntRange(min=1))
@click.option(
    "--owner",
    "owner",
    type=str,
    default=None,
    help="新责任人（姓名 / 工号）。",
)
@click.option(
    "--dept",
    "dept",
    type=str,
    default=None,
    help="（可选）同时更新责任部门。",
)
@click.option(
    "--yes",
    "-y",
    "skip_confirm",
    is_flag=True,
    default=False,
    help="跳过二次确认（默认要求确认）。",
)
@click.pass_context
def checklist_assign_cmd(
    ctx: click.Context,
    item_id: int,
    owner: Optional[str],
    dept: Optional[str],
    skip_confirm: bool,
) -> None:
    """分配责任人（可选同时更新部门）。

    条目不存在时退出码 2。
    """
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)
    dao = ProgressDAO()

    owner_n = _normalize_text(owner, default="") or None
    dept_n = _normalize_text(dept, default="") or None
    if owner_n is None and dept_n is None:
        err_console.print(
            "[red]至少指定 --owner 或 --dept 之一。[/red]"
        )
        ctx.exit(2)
        return

    existing = dao.get(db_path, int(item_id))
    if existing is None:
        err_console.print(f"[red]未找到自查条目 id={item_id}[/red]")
        ctx.exit(2)
        return

    new_owner = owner_n if owner_n is not None else existing.owner
    new_dept = dept_n if dept_n is not None else existing.dept

    if not skip_confirm:
        console.print(
            f"将分配自查条目 [cyan]id={item_id}[/cyan]："
        )
        console.print(
            f"  部门: {existing.dept or '[dim]-[/dim]'} → "
            f"{new_dept or '[dim]-[/dim]'}"
        )
        console.print(
            f"  责任人: {existing.owner or '[dim]-[/dim]'} → "
            f"{new_owner or '[dim]-[/dim]'}"
        )
        confirmed = click.confirm("确认分配？", default=False)
        if not confirmed:
            console.print("[yellow]已取消分配。[/yellow]")
            return

    kwargs = {
        "owner": new_owner,
        "dept": new_dept,
        "last_updated": datetime.now(),
    }
    ok = dao.update(db_path, int(item_id), **kwargs)
    if not ok:
        err_console.print(f"[red]分配失败：条目 id={item_id} 更新返回 0 行[/red]")
        ctx.exit(2)
        return

    refreshed = dao.get(db_path, int(item_id))
    if refreshed is None:
        err_console.print(f"[red]分配后无法读出条目 id={item_id}[/red]")
        ctx.exit(2)
        return

    console.print(
        f"[green]已分配自查条目 id={item_id}[/green] "
        f"部门=[cyan]{refreshed.dept}[/cyan] "
        f"责任人=[cyan]{refreshed.owner}[/cyan]"
    )


# ---------------------------------------------------------------------------
# checklist progress
# ---------------------------------------------------------------------------


@checklist_cmd.command("progress")
@click.option(
    "--dept",
    "dept",
    type=str,
    default=None,
    help="按部门过滤（默认输出全院各部门的进度）。",
)
@click.option(
    "--include-clauses/--no-include-clauses",
    "include_clauses",
    default=True,
    show_default=True,
    help="是否同时输出条款维度进度。",
)
@click.option(
    "--top-clauses",
    "top_clauses",
    type=click.IntRange(min=1, max=10_000),
    default=DEFAULT_PROGRESS_TOP_CLAUSES,
    show_default=True,
    help="条款维度最多显示多少条（按 clause_code 字母序截断）。",
)
@click.option(
    "--include-overdue/--no-include-overdue",
    "include_overdue",
    default=True,
    show_default=True,
    help="是否同时输出逾期条目列表。",
)
@click.option(
    "--days-threshold",
    "days_threshold",
    type=click.IntRange(min=1, max=3650),
    default=DEFAULT_OVERDUE_DAYS,
    show_default=True,
    help="逾期阈值（多少天未更新算逾期）。",
)
@click.option(
    "--export",
    "export_path",
    type=click.Path(dir_okay=False, writable=True, resolve_path=False),
    default=None,
    help="（可选）导出 JSON 汇总到指定路径。",
)
@click.pass_context
def checklist_progress_cmd(
    ctx: click.Context,
    dept: Optional[str],
    include_clauses: bool,
    top_clauses: int,
    include_overdue: bool,
    days_threshold: int,
    export_path: Optional[str],
) -> None:
    """显示自查进度汇总（部门 / 风险 / 条款 / 逾期）。"""
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)
    tracker = ProgressTracker(db_path, ensure_db=False)
    mgr = ChecklistManager(db_path, ensure_db=False)

    dept_n = _normalize_text(dept, default="") or None
    items = mgr.list_items(
        filter_dict={"dept": dept_n} if dept_n else None,
        enrich_with_questions=False,
    )
    progresses: List[SelfCheckProgress] = [it.to_progress() for it in items]

    if dept_n:
        # 单部门模式：只输出该部门
        dept_progress = tracker.compute_dept_progress(dept_n, progresses=progresses)
        console.print(
            f"[bold]checklist progress[/bold] 部门 [cyan]{dept_n}[/cyan]"
        )
        console.print(_build_dept_progress_table([dept_progress]))
    else:
        # 全院：所有部门 + 风险分布
        depts = tracker.list_dept_progress(progresses=progresses)
        if not depts:
            console.print(
                "[yellow]尚无任何自查条目。请先 `checklist list` 确认条目已创建，"
                "或 `distill run` 生成题库后用 `bank add` 录入。[/yellow]"
            )
            return
        console.print("[bold]checklist progress[/bold] 全院汇总")
        console.print(_build_dept_progress_table(depts))
        console.print("")

    # 风险分布（始终输出，跨部门）
    risk = tracker.compute_risk_distribution(progresses=progresses)
    console.print(_build_risk_table(risk))
    console.print("")

    # 条款维度（可选）
    if include_clauses:
        clauses = tracker.list_clause_progress(progresses=progresses)
        if top_clauses is not None and len(clauses) > top_clauses:
            clauses = clauses[:top_clauses]
        if clauses:
            clause_table = Table(
                title="[bold]按条款进度汇总[/bold]",
                show_header=True,
                header_style="bold magenta",
            )
            clause_table.add_column("条款编码", justify="left", style="cyan")
            clause_table.add_column("总数", justify="right")
            clause_table.add_column("未开始", justify="right", style="dim")
            clause_table.add_column("进行中", justify="right", style="yellow")
            clause_table.add_column("自查通过", justify="right", style="green")
            clause_table.add_column("风险", justify="right", style="red")
            clause_table.add_column("已整改", justify="right", style="cyan")
            clause_table.add_column("完成率", justify="right", style="cyan")
            clause_table.add_column("涉及部门数", justify="right")
            clause_table.add_column("风险条目数", justify="right", style="red")
            for c in clauses:
                clause_table.add_row(
                    c.clause_code,
                    str(c.total),
                    str(c.not_started),
                    str(c.in_progress),
                    str(c.self_checked),
                    str(c.risk),
                    str(c.remediated),
                    f"{c.completion_rate * 100:.1f}%",
                    str(c.dept_count),
                    str(c.risk_count),
                )
            console.print(clause_table)
            console.print("")

    # 逾期条目（可选）
    if include_overdue:
        overdue = tracker.get_overdue_items(
            days_threshold=days_threshold, progresses=progresses
        )
        if overdue:
            console.print(_build_overdue_table(overdue))
        else:
            console.print(
                f"[dim]无超过 {days_threshold} 天未更新的条目。[/dim]"
            )

    # 导出（可选）
    if export_path:
        try:
            summary: ProgressSummary = tracker.build_summary(
                progresses=progresses,
                include_clauses=include_clauses,
            )
            out = Path(export_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            import json as _json

            with out.open("w", encoding="utf-8") as f:
                _json.dump(summary.to_dict(), f, ensure_ascii=False, indent=2)
            console.print(
                f"[green]已导出进度汇总 JSON：{out}[/green]"
            )
        except OSError as exc:
            err_console.print(
                f"[red]导出失败：{exc}[/red]"
            )
            ctx.exit(2)
            return


__all__ = [
    "checklist_list_cmd",
    "checklist_update_cmd",
    "checklist_assign_cmd",
    "checklist_progress_cmd",
    # 工具类（供测试与复用）
    "VALID_PROGRESS_STATUSES",
    "VALID_RISK_LEVELS",
    "PROGRESS_STATUS_LABELS",
    "PROGRESS_STATUS_STYLE",
    "RISK_LEVEL_LABELS",
    "RISK_LEVEL_STYLE",
    "DEFAULT_LIST_LIMIT",
    "DEFAULT_OVERDUE_DAYS",
    "DEFAULT_PROGRESS_TOP_CLAUSES",
    "_ensure_db",
    "_normalize_text",
    "_parse_status",
    "_parse_risk_level",
    "_format_status",
    "_format_risk_level",
    "_format_tags",
    "_format_evidence",
    "_format_last_updated",
    "_build_items_table",
    "_print_item_detail",
    "_build_dept_progress_table",
    "_build_risk_table",
    "_build_overdue_table",
]

"""``bank`` 子命令 — 题库管理。

提供 6 个子命令，对应题库的「查询 / 录入 / 修改 / 删除 / 详情」：

- ``bank list``     列出题目（支持 --clause / --priority / --tag 过滤）
- ``bank search``   多条件关键词检索（keyword + clause_code + tag + priority）
- ``bank show``     显示题目详情 + 关联证据点 + 关联通报
- ``bank add``      新增题目（交互式 / 命令行）
- ``bank update``   更新题目字段
- ``bank delete``   删除题目（带二次确认）

设计原则
--------

1. **离线可用**：所有操作都走 SQLite + 离线流程，CI 中可安全运行。
2. **Rich 彩色输出**：列表与详情均以 Rich ``Table`` / ``Panel`` 渲染，便于终端阅读。
3. **错误不中断**：单条记录的失败仅计入返回的退出码，不批量中断。
4. **二次确认**：``bank delete`` 默认要求 ``--yes`` 跳过确认，避免误删。
5. **写库前校验**：``add`` / ``update`` 调用 ``DrillQuestion.validate()``，缺字段直接报错。

中式实务：所有帮助 / 日志 / 错误文本贴合医保办 / 信息科日常工作语境，避免
「起诉 / 定罪 / 审判」等西式法庭隐喻。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import List, Optional, Sequence

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from inspection_bank.bank.linker import QuestionNoticeLinker
from inspection_bank.bank.manager import (
    EXPORT_FORMAT_CSV,
    EXPORT_FORMAT_JSON,
    SUPPORTED_EXPORT_FORMATS,
    QuestionBankManager,
    compute_priority_breakdown,
    questions_to_csv_text,
)
from inspection_bank.cli.main import (
    bank_cmd,
    get_context_db_path,
)
from inspection_bank.models.evidence import EvidenceType
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import (
    EvidenceDAO,
    LinkDAO,
    NoticeDAO,
    QuestionDAO,
)
from inspection_bank.storage.db import init_db

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

VALID_PRIORITIES: tuple = tuple(p.value for p in QuestionPriority)
"""``--priority`` 选项的合法值。"""

VALID_EVIDENCE_TYPES: tuple = tuple(et.value for et in EvidenceType)
"""``--evidence-type`` 选项的合法值。"""

DEFAULT_LIST_LIMIT: int = 50
"""``bank list`` 默认最多显示 50 条。"""

DEFAULT_TAG_DELIM: str = ","
"""``--tags`` 的分隔符。"""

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


def _parse_tags(raw: Optional[str], delim: str = DEFAULT_TAG_DELIM) -> List[str]:
    """把 ``--tags "a,b,c"`` 解析为 ``["a", "b", "c"]``，去除空白与空项。"""
    if not raw:
        return []
    return [t.strip() for t in str(raw).split(delim) if t and t.strip()]


def _parse_priority(value: Optional[str]) -> Optional[QuestionPriority]:
    """把 ``--priority`` 的字符串归一为枚举；空值 → None。"""
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s:
        return None
    return QuestionPriority.coerce(s)


def _format_tags(tags: Sequence[str], max_len: int = 40) -> str:
    """把 tags 列表渲染为 ``"tag1, tag2"`` 形式，长度截断 + 后缀。"""
    if not tags:
        return "[dim]-[/dim]"
    joined = ", ".join(str(t) for t in tags)
    if len(joined) <= max_len:
        return joined
    return joined[: max_len - 1] + "…"


def _format_evidence(evidence_list: Sequence[str], max_len: int = 40) -> str:
    """把 evidence_required 列表渲染为可读字符串。"""
    if not evidence_list:
        return "[dim]-[/dim]"
    joined = "; ".join(str(t) for t in evidence_list)
    if len(joined) <= max_len:
        return joined
    return joined[: max_len - 1] + "…"


def _priority_style(priority: QuestionPriority) -> str:
    """优先级 → Rich 颜色：high 红、medium 黄、low 灰。"""
    if priority == QuestionPriority.HIGH:
        return "red"
    if priority == QuestionPriority.MEDIUM:
        return "yellow"
    return "dim"


def _build_list_table(
    questions: Sequence[DrillQuestion],
    *,
    show_clause: bool = True,
    show_tags: bool = True,
) -> Table:
    """构造题目列表 Rich 表格。"""
    table = Table(
        title="[bold]题库列表[/bold]",
        show_header=True,
        header_style="bold magenta",
        show_lines=False,
    )
    table.add_column("ID", justify="right", style="cyan", no_wrap=True)
    if show_clause:
        table.add_column("条款", justify="left", style="cyan")
    table.add_column("题干", justify="left", overflow="fold")
    table.add_column("证据", justify="left", overflow="fold")
    if show_tags:
        table.add_column("标签", justify="left", overflow="fold")
    table.add_column("优先级", justify="center", no_wrap=True)
    table.add_column("创建时间", justify="left", style="dim", no_wrap=True)

    for q in questions:
        style = _priority_style(q.priority)
        ts = q.created_at.isoformat(timespec="seconds") if q.created_at else "-"
        row = [str(q.id if q.id is not None else "?")]
        if show_clause:
            row.append(q.clause_code or "[dim]-[/dim]")
        row.append(q.stem or "[dim]-[/dim]")
        row.append(_format_evidence(q.evidence_required))
        if show_tags:
            row.append(_format_tags(q.tags))
        row.append(f"[{style}]{q.priority.value}[/{style}]")
        row.append(ts)
        table.add_row(*row)
    return table


def _print_question_detail(
    question: DrillQuestion,
    *,
    evidence_points: Optional[Sequence] = None,
    related_notices: Optional[Sequence] = None,
) -> None:
    """打印题目详情卡 + 证据点表 + 关联通报表。"""
    # 顶部 Panel：题干 + 关键字段
    priority_color = _priority_style(question.priority)
    body_lines = [
        f"[bold]题目 ID[/bold]: [cyan]{question.id}[/cyan]",
        f"[bold]关联条款[/bold]: [cyan]{question.clause_code or '-'}[/cyan]",
        f"[bold]优先级[/bold]: [{priority_color}]{question.priority.value}[/{priority_color}]",
        f"[bold]创建时间[/bold]: "
        + (
            question.created_at.isoformat(timespec="seconds")
            if question.created_at
            else "[dim]-[/dim]"
        ),
        "",
        f"[bold]题干[/bold]: {question.stem or '[dim]-[/dim]'}",
        "",
        f"[bold]判定标准[/bold]: {question.judge_criteria or '[dim]-[/dim]'}",
        "",
        "[bold]证据点列表[/bold]:",
    ]
    for ev in question.evidence_required:
        body_lines.append(f"  • {ev}")

    if question.tags:
        body_lines.append("")
        body_lines.append(f"[bold]标签[/bold]: {', '.join(question.tags)}")

    console.print(
        Panel(
            "\n".join(body_lines),
            title=f"[bold]题目详情 #{question.id}[/bold]",
            border_style="cyan",
            expand=False,
        )
    )

    # 关联证据点（来自 evidence_points 表）
    if evidence_points is not None:
        ev_table = Table(
            title="[bold]关联证据点（evidence_points）[/bold]",
            show_header=True,
            header_style="bold magenta",
        )
        ev_table.add_column("ID", justify="right", style="cyan", no_wrap=True)
        ev_table.add_column("名称", justify="left")
        ev_table.add_column("说明", justify="left", overflow="fold")
        ev_table.add_column("类型", justify="center", no_wrap=True)
        ev_table.add_column("责任角色", justify="left", no_wrap=True)
        if evidence_points:
            for ep in evidence_points:
                etype = (
                    ep.evidence_type.value
                    if hasattr(ep.evidence_type, "value")
                    else str(ep.evidence_type)
                )
                ev_table.add_row(
                    str(ep.id if ep.id is not None else "?"),
                    ep.name or "-",
                    ep.description or "-",
                    etype,
                    ep.owner_role or "-",
                )
        else:
            ev_table.add_row(
                "[dim]-[/dim]", "[dim]暂无证据点[/dim]", "-", "-", "-"
            )
        console.print(ev_table)

    # 关联通报（通过 linker）
    if related_notices is not None:
        nt_table = Table(
            title="[bold]关联通报（来自原通报溯源）[/bold]",
            show_header=True,
            header_style="bold magenta",
        )
        nt_table.add_column("通报 ID", justify="right", style="cyan", no_wrap=True)
        nt_table.add_column("地区", justify="left", no_wrap=True)
        nt_table.add_column("发布日期", justify="left", no_wrap=True)
        nt_table.add_column("标题", justify="left", overflow="fold")
        nt_table.add_column("来源", justify="left", no_wrap=True)
        if related_notices:
            for n in related_notices:
                pub = (
                    n.publish_date.isoformat() if n.publish_date is not None else "-"
                )
                nt_table.add_row(
                    str(n.id if n.id is not None else "?"),
                    n.region or "-",
                    pub,
                    n.title or "-",
                    n.source or "-",
                )
        else:
            nt_table.add_row(
                "[dim]-[/dim]",
                "[dim]暂无关联通报[/dim]",
                "-",
                "-",
                "-",
            )
        console.print(nt_table)


def _print_priority_breakdown(breakdown: dict) -> None:
    """打印优先级分布小卡。"""
    if not breakdown:
        return
    table = Table(
        title="[bold]优先级分布[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("优先级", justify="left", style="cyan")
    table.add_column("题数", justify="right")
    for key in ("high", "medium", "low"):
        if key in breakdown:
            count = breakdown[key]
            style = _priority_style(QuestionPriority.coerce(key))
            table.add_row(
                f"[{style}]{key}[/{style}]",
                str(count),
            )
    console.print(table)


# ---------------------------------------------------------------------------
# bank list
# ---------------------------------------------------------------------------


@bank_cmd.command("list")
@click.option(
    "--clause",
    "clause_code",
    type=str,
    default=None,
    help="按条款编码精确过滤（例：HIGH_VALUE_CONSUMABLE）。",
)
@click.option(
    "--priority",
    "priority",
    type=click.Choice(VALID_PRIORITIES, case_sensitive=False),
    default=None,
    help="按优先级过滤（high/medium/low）。",
)
@click.option(
    "--tag",
    "tag",
    type=str,
    default=None,
    help="按 tag 模糊过滤（例：高值耗材）。",
)
@click.option(
    "--limit",
    "limit",
    type=click.IntRange(min=1, max=10_000),
    default=DEFAULT_LIST_LIMIT,
    show_default=True,
    help="最多显示的题数。",
)
@click.option(
    "--show-breakdown/--no-show-breakdown",
    "show_breakdown",
    default=True,
    show_default=True,
    help="是否在列表下方打印优先级分布。",
)
@click.pass_context
def bank_list_cmd(
    ctx: click.Context,
    clause_code: Optional[str],
    priority: Optional[str],
    tag: Optional[str],
    limit: int,
    show_breakdown: bool,
) -> None:
    """列出题目，支持按条款 / 优先级 / 标签 过滤。

    数据源：SQLite ``questions`` 表。默认最多显示 50 条；如需全部请
    调大 ``--limit``，或使用 ``bank search`` 检索。
    """
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)
    dao = QuestionDAO()

    # 过滤组合：有 tag 或 keyword-style 过滤走 search；否则走 list
    has_filter = bool(
        (clause_code and clause_code.strip())
        or priority
        or (tag and tag.strip())
    )
    if has_filter:
        # tag 过滤：先按 clause/priority 走 list，再用 tag 二次过滤
        if tag and tag.strip():
            items = dao.search(
                db_path,
                clause_code=(clause_code.strip() if clause_code else None),
                tag=tag.strip(),
                priority=priority,
                limit=limit,
            )
        else:
            items = dao.list(
                db_path,
                clause_code=(clause_code.strip() if clause_code else None),
                priority=priority,
                limit=limit,
            )
    else:
        items = dao.list(db_path, limit=limit)

    if not items:
        console.print(
            "[yellow]题库为空或当前过滤无匹配。可使用 `bank add` 新增题目，"
            "或 `distill run` 蒸馏生成题目。[/yellow]"
        )
        return

    console.print(
        f"[bold]bank list[/bold]：数据库 [cyan]{db_path}[/cyan]，"
        f"共 [bold]{len(items)}[/bold] 条"
        + (
            f"（已截断到 {limit}）"
            if len(items) >= limit
            else ""
        )
    )
    console.print(_build_list_table(items))

    if show_breakdown:
        breakdown = compute_priority_breakdown(items)
        _print_priority_breakdown(breakdown)


# ---------------------------------------------------------------------------
# bank search
# ---------------------------------------------------------------------------


@bank_cmd.command("search")
@click.argument("keyword", required=False, default=None)
@click.option(
    "--clause",
    "clause_code",
    type=str,
    default=None,
    help="按条款编码精确过滤。",
)
@click.option(
    "--tag",
    "tag",
    type=str,
    default=None,
    help="按 tag 模糊过滤。",
)
@click.option(
    "--priority",
    "priority",
    type=click.Choice(VALID_PRIORITIES, case_sensitive=False),
    default=None,
    help="按优先级过滤。",
)
@click.option(
    "--limit",
    "limit",
    type=click.IntRange(min=1, max=10_000),
    default=DEFAULT_LIST_LIMIT,
    show_default=True,
    help="最多返回的题数。",
)
@click.pass_context
def bank_search_cmd(
    ctx: click.Context,
    keyword: Optional[str],
    clause_code: Optional[str],
    tag: Optional[str],
    priority: Optional[str],
    limit: int,
) -> None:
    """按关键词 + 多条件检索题库。

    KEYWORD 可省略；省略时仅按 clause/tag/priority 过滤。关键词在题干与
    判定标准中做 LIKE 模糊匹配（不区分大小写）。
    """
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)
    dao = QuestionDAO()

    kw = (keyword or "").strip() or None
    clause = (clause_code or "").strip() or None
    tg = (tag or "").strip() or None
    prio = _parse_priority(priority)

    items = dao.search(
        db_path,
        keyword=kw,
        clause_code=clause,
        tag=tg,
        priority=prio,
        limit=limit,
    )

    if not items:
        console.print("[yellow]未检索到匹配题目。[/yellow]")
        return

    console.print(
        f"[bold]bank search[/bold]：关键词=[cyan]{kw or '*'}[/cyan] "
        f"条款=[cyan]{clause or '*'}[/cyan] 标签=[cyan]{tg or '*'}[/cyan] "
        f"优先级=[cyan]{prio.value if prio else '*'}[/cyan]，"
        f"命中 [bold]{len(items)}[/bold] 条"
    )
    console.print(_build_list_table(items))


# ---------------------------------------------------------------------------
# bank show
# ---------------------------------------------------------------------------


@bank_cmd.command("show")
@click.argument("question_id", type=click.IntRange(min=1))
@click.option(
    "--evidence/--no-evidence",
    "show_evidence",
    default=True,
    show_default=True,
    help="是否打印关联证据点（默认开启）。",
)
@click.option(
    "--notices/--no-notices",
    "show_notices",
    default=True,
    show_default=True,
    help="是否打印关联通报（默认开启）。",
)
@click.pass_context
def bank_show_cmd(
    ctx: click.Context,
    question_id: int,
    show_evidence: bool,
    show_notices: bool,
) -> None:
    """显示题目详情 + 关联证据点 + 关联通报。

    QUESTION_ID 必须是 > 0 的整数。题目不存在时退出码 2。
    """
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)

    q_dao = QuestionDAO()
    question = q_dao.get(db_path, int(question_id))
    if question is None:
        err_console.print(f"[red]未找到题目 id={question_id}[/red]")
        ctx.exit(2)
        return

    # 关联证据点
    evidence_points = None
    if show_evidence:
        evidence_points = EvidenceDAO().list(db_path, question_id=question.id)

    # 关联通报：通过 linker 走 SQLite 关系表
    related_notices = None
    if show_notices:
        linker = QuestionNoticeLinker(db_path=db_path)
        try:
            related_notices = linker.list_notice_objects_for_question(question.id)
        except Exception as e:  # pragma: no cover - 极端环境
            logger.warning("拉取关联通报失败: %s", e)
            related_notices = []

    console.print(
        f"[bold]bank show[/bold]：题目 id=[cyan]{question_id}[/cyan] "
        f"数据库 [cyan]{db_path}[/cyan]"
    )
    _print_question_detail(
        question,
        evidence_points=evidence_points,
        related_notices=related_notices,
    )


# ---------------------------------------------------------------------------
# bank add
# ---------------------------------------------------------------------------


@bank_cmd.command("add")
@click.option(
    "--clause",
    "clause_code",
    type=str,
    default="",
    help="关联条款编码（单题模式必填）。",
)
@click.option(
    "--stem",
    "stem",
    type=str,
    default="",
    help="题干（单题模式必填，一句话陈述）。",
)
@click.option(
    "--judge",
    "--judge-criteria",
    "judge_criteria",
    type=str,
    default="",
    help="判定标准（单题模式必填，人工核对时的依据）。",
)
@click.option(
    "--evidence",
    "--evidence-required",
    "evidence_required",
    type=str,
    default="",
    help=(
        "证据点列表（单题模式必填，≥1 条）。以逗号分隔多个，例："
        '"高值耗材使用登记表,医保结算单"'
    ),
)
@click.option(
    "--tags",
    "tags",
    type=str,
    default=None,
    help="标签列表（可选），以逗号分隔，例：'高值耗材,耗材类'。",
)
@click.option(
    "--priority",
    "priority",
    type=click.Choice(VALID_PRIORITIES, case_sensitive=False),
    default="medium",
    show_default=True,
    help="优先级（high/medium/low），默认 medium。",
)
@click.option(
    "--from-json",
    "from_json",
    type=click.Path(dir_okay=False, readable=True, exists=True, resolve_path=False),
    default=None,
    help=(
        "从 JSON 文件批量导入（顶层 list 或含 'questions' 键的 dict）；"
        "提供此参数时其他字段可省略。"
    ),
)
@click.pass_context
def bank_add_cmd(
    ctx: click.Context,
    clause_code: str,
    stem: str,
    judge_criteria: str,
    evidence_required: str,
    tags: Optional[str],
    priority: Optional[str],
    from_json: Optional[str],
) -> None:
    """新增一道题目（或从 JSON 批量导入）。

    单题模式：必填 ``--clause / --stem / --judge / --evidence``，可选
    ``--tags / --priority``。批量模式：仅 ``--from-json <file>``，按
    ``QuestionBankManager.import_from_json`` 走批量导入并打印摘要。
    """
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)
    mgr = QuestionBankManager(db_path=db_path)

    # 批量模式
    if from_json:
        json_path = Path(from_json)
        console.print(
            f"[bold]bank add --from-json[/bold]：从 [cyan]{json_path}[/cyan] 导入"
        )
        summary = mgr.import_from_json(json_path, skip_invalid=True, dedup_stem=False)
        table = Table(
            title="[bold]JSON 批量导入摘要[/bold]",
            show_header=True,
            header_style="bold magenta",
        )
        table.add_column("指标", style="cyan", justify="left")
        table.add_column("数值", justify="right")
        table.add_row("待处理总数", str(summary.total))
        table.add_row("成功插入", f"[green]{summary.inserted}[/green]")
        table.add_row("已存在跳过", f"[yellow]{summary.skipped}[/yellow]")
        table.add_row(
            "失败",
            f"[red]{summary.failed}[/red]" if summary.failed else "0",
        )
        console.print(table)
        if summary.inserted_ids:
            console.print(
                f"[dim]新插入 id 列表（前 10）: {summary.inserted_ids[:10]}[/dim]"
            )
        # 错误摘要
        if summary.errors:
            console.print(
                f"[dim]前 {min(10, len(summary.errors))} 条错误：[/dim]"
            )
            for e in summary.errors[:10]:
                console.print(f"  [red]•[/red] {e}")
        if summary.failed:
            ctx.exit(1)
        return

    # 单题模式：要求四个核心字段都已填
    missing: List[str] = []
    if not clause_code.strip():
        missing.append("--clause")
    if not stem.strip():
        missing.append("--stem")
    if not judge_criteria.strip():
        missing.append("--judge")
    if not evidence_required.strip():
        missing.append("--evidence")
    if missing:
        err_console.print(
            f"[red]单题模式缺少必填参数: {', '.join(missing)}。"
            "或使用 --from-json 走批量导入。[/red]"
        )
        ctx.exit(2)
        return

    prio = _parse_priority(priority) or QuestionPriority.MEDIUM
    evidence_list = _parse_tags(evidence_required)  # 共用逗号分隔
    tag_list = _parse_tags(tags) if tags else []

    if not evidence_list:
        err_console.print("[red]证据点至少 1 条，--evidence 不可为空。[/red]")
        ctx.exit(2)
        return

    question = DrillQuestion(
        clause_code=clause_code.strip(),
        stem=stem.strip(),
        judge_criteria=judge_criteria.strip(),
        evidence_required=evidence_list,
        tags=tag_list,
        priority=prio,
    )

    errs = question.validate()
    if errs:
        err_console.print(
            f"[red]题目不合法: {'; '.join(errs)}[/red]"
        )
        ctx.exit(2)
        return

    try:
        new_id = mgr.add_question(question)
    except (ValueError, TypeError) as e:
        err_console.print(f"[red]写入失败: {e}[/red]")
        ctx.exit(2)
        return

    console.print(
        f"[green]已新增题目 id={new_id}[/green] 条款 [cyan]{clause_code}[/cyan] "
        f"优先级 [{_priority_style(prio)}]{prio.value}[/{_priority_style(prio)}]"
    )
    # 打印题目详情卡
    persisted = mgr.get_question(new_id)
    if persisted is not None:
        _print_question_detail(persisted, evidence_points=[], related_notices=[])


# ---------------------------------------------------------------------------
# bank update
# ---------------------------------------------------------------------------


@bank_cmd.command("update")
@click.argument("question_id", type=click.IntRange(min=1))
@click.option(
    "--stem",
    "stem",
    type=str,
    default=None,
    help="新题干（留空不修改）。",
)
@click.option(
    "--judge",
    "--judge-criteria",
    "judge_criteria",
    type=str,
    default=None,
    help="新判定标准（留空不修改）。",
)
@click.option(
    "--evidence",
    "--evidence-required",
    "evidence_required",
    type=str,
    default=None,
    help="新证据点列表（以逗号分隔，留空不修改）。",
)
@click.option(
    "--tags",
    "tags",
    type=str,
    default=None,
    help="新标签列表（以逗号分隔，留空不修改）。",
)
@click.option(
    "--priority",
    "priority",
    type=click.Choice(VALID_PRIORITIES, case_sensitive=False),
    default=None,
    help="新优先级（留空不修改）。",
)
@click.pass_context
def bank_update_cmd(
    ctx: click.Context,
    question_id: int,
    stem: Optional[str],
    judge_criteria: Optional[str],
    evidence_required: Optional[str],
    tags: Optional[str],
    priority: Optional[str],
) -> None:
    """更新题目字段。

    仅传入的字段会被更新；未传入字段保持原值。题目不存在或更新失败时
    退出码 2。
    """
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)
    mgr = QuestionBankManager(db_path=db_path)

    existing = mgr.get_question(int(question_id))
    if existing is None:
        err_console.print(f"[red]未找到题目 id={question_id}[/red]")
        ctx.exit(2)
        return

    # 字段收集：None 表示「未指定」；空字符串表示「指定为空」
    new_stem = stem if stem is not None else None
    new_judge = judge_criteria if judge_criteria is not None else None
    new_evidence: Optional[List[str]] = None
    if evidence_required is not None:
        new_evidence = _parse_tags(evidence_required)
        if not new_evidence:
            err_console.print(
                "[red]--evidence 不可设置为空（至少 1 条证据点）。[/red]"
            )
            ctx.exit(2)
            return
    new_tags: Optional[List[str]] = None
    if tags is not None:
        new_tags = _parse_tags(tags)
    new_priority: Optional[QuestionPriority] = None
    if priority is not None:
        new_priority = _parse_priority(priority)

    # 至少需要指定一个字段
    if all(
        v is None
        for v in (
            new_stem,
            new_judge,
            new_evidence,
            new_tags,
            new_priority,
        )
    ):
        err_console.print(
            "[red]未指定任何更新字段。请至少传入一个 --stem / --judge / "
            "--evidence / --tags / --priority。[/red]"
        )
        ctx.exit(2)
        return

    ok = mgr.update_question(
        int(question_id),
        stem=new_stem,
        judge_criteria=new_judge,
        evidence_required=new_evidence,
        tags=new_tags,
        priority=new_priority,
    )
    if not ok:
        err_console.print(f"[red]更新失败：题目 id={question_id} 字段值未变化[/red]")
        ctx.exit(2)
        return

    # 重新读取并打印更新后的详情
    persisted = mgr.get_question(int(question_id))
    console.print(
        f"[green]已更新题目 id={question_id}[/green]"
    )
    if persisted is not None:
        _print_question_detail(persisted, evidence_points=[], related_notices=[])


# ---------------------------------------------------------------------------
# bank delete
# ---------------------------------------------------------------------------


@bank_cmd.command("delete")
@click.argument("question_id", type=click.IntRange(min=1))
@click.option(
    "--yes",
    "-y",
    "skip_confirm",
    is_flag=True,
    default=False,
    help="跳过二次确认（默认要求确认）。",
)
@click.pass_context
def bank_delete_cmd(
    ctx: click.Context,
    question_id: int,
    skip_confirm: bool,
) -> None:
    """删除题目。

    默认要求二次确认；传 ``-y/--yes`` 跳过。题目不存在时退出码 2。
    """
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)
    mgr = QuestionBankManager(db_path=db_path)

    existing = mgr.get_question(int(question_id))
    if existing is None:
        err_console.print(f"[red]未找到题目 id={question_id}[/red]")
        ctx.exit(2)
        return

    if not skip_confirm:
        # 默认要求确认
        console.print(
            f"将删除题目 id=[cyan]{question_id}[/cyan]："
        )
        console.print(
            f"  题干: {existing.stem or '[dim]-[/dim]'}"
        )
        console.print(
            f"  条款: {existing.clause_code or '[dim]-[/dim]'}"
        )
        confirmed = click.confirm("确认删除？", default=False)
        if not confirmed:
            console.print("[yellow]已取消删除。[/yellow]")
            return

    ok = mgr.delete_question(int(question_id))
    if not ok:
        err_console.print(f"[red]删除失败：题目 id={question_id} 未变化[/red]")
        ctx.exit(2)
        return

    console.print(
        f"[green]已删除题目 id={question_id}[/green]（关联证据点 / 进度 / 链接 "
        "已由外键级联自动清理）"
    )


# ---------------------------------------------------------------------------
# 工具函数：导出为 JSON / CSV（便利子命令）
# ---------------------------------------------------------------------------


@bank_cmd.command("export")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(SUPPORTED_EXPORT_FORMATS, case_sensitive=False),
    default=EXPORT_FORMAT_JSON,
    show_default=True,
    help="导出格式。",
)
@click.option(
    "--output",
    "output_path",
    type=click.Path(dir_okay=False, writable=True, resolve_path=False),
    required=True,
    help="输出文件路径。父目录不存在时自动创建。",
)
@click.option(
    "--clause",
    "clause_code",
    type=str,
    default=None,
    help="按条款编码过滤。",
)
@click.option(
    "--priority",
    "priority",
    type=click.Choice(VALID_PRIORITIES, case_sensitive=False),
    default=None,
    help="按优先级过滤。",
)
@click.option(
    "--tag",
    "tag",
    type=str,
    default=None,
    help="按 tag 模糊过滤。",
)
@click.pass_context
def bank_export_cmd(
    ctx: click.Context,
    fmt: str,
    output_path: str,
    clause_code: Optional[str],
    priority: Optional[str],
    tag: Optional[str],
) -> None:
    """导出题库到 JSON / CSV 文件。"""
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)
    mgr = QuestionBankManager(db_path=db_path)

    # 按过滤条件检索
    prio = _parse_priority(priority)
    items = mgr.search_questions(
        keyword=None,
        clause_code=(clause_code.strip() if clause_code else None),
        tag=(tag.strip() if tag else None),
        priority=prio,
        limit=None,
    )

    if not items:
        console.print("[yellow]当前过滤下无题目，未生成导出文件。[/yellow]")
        return

    written = mgr.export_to_format(fmt, output_path, items)
    console.print(
        f"[green]已导出 {written} 条题目[/green] 到 [cyan]{output_path}[/cyan] "
        f"（格式：{fmt}）"
    )


__all__ = [
    "bank_list_cmd",
    "bank_search_cmd",
    "bank_show_cmd",
    "bank_add_cmd",
    "bank_update_cmd",
    "bank_delete_cmd",
    "bank_export_cmd",
    # 工具函数（供测试与复用）
    "_build_list_table",
    "_format_evidence",
    "_format_tags",
    "_parse_tags",
    "_parse_priority",
    "_priority_style",
    "_print_question_detail",
    "_print_priority_breakdown",
]

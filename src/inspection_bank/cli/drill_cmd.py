"""``drill`` 子命令 — 压力测试演练。

提供 3 个子命令，对应「随机抽题演练 → 单题答题 → 历史查询」：

- ``drill start``     启动一次演练：按过滤条件随机抽题，逐题展示题干 / 判定 / 证据点
- ``drill answer``    提交一道题的答案（写入 ``drill_records`` 表）
- ``drill history``   查看历史答题记录（按时间倒序）

设计原则
--------

1. **离线可用**：所有操作都走 SQLite + 离线流程，CI 中可安全运行。
2. **Rich 彩色输出**：列表与详情均以 Rich ``Table`` / ``Panel`` 渲染，便于终端阅读。
3. **start 不写库**：``drill start`` 只读不写；真正落库在 ``drill answer``。
4. **answer 二次确认**（``--yes`` 跳过）：避免误录。
5. **写库前校验**：``drill answer`` 校验 question_id 存在、status 合法、duration >= 0。
6. **history 多维过滤**：支持 ``--question-id / --owner / --status / --since / --limit``。

中式实务：所有帮助 / 日志 / 错误文本贴合医保办 / 信息科日常工作语境，
避免「起诉 / 定罪 / 审判」等西式法庭隐喻。
"""

from __future__ import annotations

import json
import logging
import random
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from inspection_bank.cli.main import (
    drill_cmd,
    get_context_db_path,
)
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import QuestionDAO
from inspection_bank.storage.db import get_connection, init_db

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

VALID_PRIORITIES: tuple = tuple(p.value for p in QuestionPriority)
"""``--priority`` 选项的合法值。"""

# drill answer_status 合法值（与 ProgressStatus 区分语义）
VALID_ANSWER_STATUSES: tuple = ("pass", "risk", "need_review", "skip")
"""``drill answer --status`` 选项的合法值。"""

ANSWER_STATUS_LABELS: Dict[str, str] = {
    "pass": "自查通过",
    "risk": "发现风险",
    "need_review": "待复核",
    "skip": "跳过",
}
"""``answer_status`` → 中文标签。"""

DEFAULT_START_COUNT: int = 10
"""``drill start`` 默认抽题数。"""

DEFAULT_HISTORY_LIMIT: int = 50
"""``drill history`` 默认最多显示 50 条。"""

MAX_START_COUNT: int = 500
"""``drill start`` 抽题数上限。"""

ANSWER_STATUS_STYLE: Dict[str, str] = {
    "pass": "green",
    "risk": "red",
    "need_review": "yellow",
    "skip": "dim",
}
"""``answer_status`` → Rich 颜色。"""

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


def _parse_priority(value: Optional[str]) -> Optional[QuestionPriority]:
    """``--priority`` 字符串归一为枚举；空值 → None。"""
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s:
        return None
    return QuestionPriority.coerce(s)


def _parse_status(value: Optional[str]) -> Optional[str]:
    """``--status`` 字符串归一为合法 answer_status；空值 → None。"""
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s:
        return None
    if s not in VALID_ANSWER_STATUSES:
        return None
    return s


def _parse_since(value: Optional[str]) -> Optional[datetime]:
    """``--since`` 解析为 datetime；非法返回 None（不抛错）。"""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    for fmt in (
        "%Y-%m-%d",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
    ):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _format_status(status: Optional[str]) -> str:
    """answer_status → 带中文标签 + 颜色。"""
    if not status:
        return "[dim]-[/dim]"
    label = ANSWER_STATUS_LABELS.get(status, status)
    style = ANSWER_STATUS_STYLE.get(status, "dim")
    return f"[{style}]{status}[/{style}] ({label})"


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


def _priority_style(priority: QuestionPriority) -> str:
    """优先级 → Rich 颜色：high 红、medium 黄、low 灰。"""
    if priority == QuestionPriority.HIGH:
        return "red"
    if priority == QuestionPriority.MEDIUM:
        return "yellow"
    return "dim"


def _priority_label(priority: QuestionPriority) -> str:
    """QuestionPriority → 简短中文标签。"""
    if priority == QuestionPriority.HIGH:
        return "高"
    if priority == QuestionPriority.MEDIUM:
        return "中"
    return "低"


# ---------------------------------------------------------------------------
# drill_records 表 DAO（仅本子命令使用，不污染 storage/dao.py）
# ---------------------------------------------------------------------------


class DrillRecordDAO:
    """演练记录表 CRUD + 检索。

    字段映射：drill_records 表（id / question_id / drill_date /
    answer_status / answer_note / owner / duration_sec）。
    """

    def insert(
        self,
        db_path: Path,
        *,
        question_id: int,
        answer_status: Optional[str] = None,
        answer_note: Optional[str] = None,
        owner: Optional[str] = None,
        duration_sec: Optional[int] = None,
        drill_date: Optional[datetime] = None,
    ) -> int:
        """插入一条演练记录，返回新 id（int）。"""
        with get_connection(db_path) as conn:
            new_id = self._next_id(conn)
            drill_dt = (
                drill_date
                if drill_date is not None
                else datetime.now()
            )
            conn.execute(
                """
                INSERT INTO drill_records
                  (id, question_id, drill_date, answer_status, answer_note, owner, duration_sec)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(new_id),
                    str(int(question_id)),
                    drill_dt.isoformat(timespec="seconds"),
                    answer_status,
                    answer_note,
                    owner,
                    int(duration_sec) if duration_sec is not None else None,
                ),
            )
            return new_id

    def get(self, db_path: Path, record_id: int) -> Optional[Dict[str, Any]]:
        """按 id 查记录。"""
        with get_connection(db_path) as conn:
            cur = conn.execute(
                "SELECT * FROM drill_records WHERE id = ?",
                (str(int(record_id)),),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return self._row_to_record(row)

    def list(
        self,
        db_path: Path,
        *,
        question_id: Optional[int] = None,
        owner: Optional[str] = None,
        status: Optional[str] = None,
        since: Optional[datetime] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """列出演练记录，支持多条件过滤。

        - question_id: 按题目 id 精确过滤
        - owner: 按责任人模糊匹配
        - status: 按 answer_status 精确过滤
        - since: 起始时间（>= since）
        - limit: 最多返回条数；None 表示不限制
        """
        clauses: List[str] = []
        params: List[Any] = []
        if question_id is not None:
            clauses.append("question_id = ?")
            params.append(str(int(question_id)))
        if owner and owner.strip():
            clauses.append("LOWER(owner) LIKE LOWER(?)")
            params.append(f"%{owner.strip()}%")
        if status:
            clauses.append("answer_status = ?")
            params.append(status)
        if since is not None:
            clauses.append("drill_date >= ?")
            params.append(since.isoformat(timespec="seconds"))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        order = " ORDER BY drill_date DESC, id DESC"
        limit_sql = f" LIMIT {int(limit)}" if limit is not None else ""
        sql = f"SELECT * FROM drill_records{where}{order}{limit_sql}"
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return [self._row_to_record(row) for row in cur.fetchall()]

    def count(
        self,
        db_path: Path,
        *,
        status: Optional[str] = None,
        owner: Optional[str] = None,
    ) -> int:
        """统计记录数（按 status / owner 可选过滤）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if status:
            clauses.append("answer_status = ?")
            params.append(status)
        if owner and owner.strip():
            clauses.append("LOWER(owner) LIKE LOWER(?)")
            params.append(f"%{owner.strip()}%")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT COUNT(*) AS c FROM drill_records{where}"
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return int(cur.fetchone()["c"])

    def status_breakdown(
        self,
        db_path: Path,
        records: Sequence[Dict[str, Any]],
    ) -> Dict[str, int]:
        """按 answer_status 统计分布（仅对当前 records 集合）。"""
        breakdown = {s: 0 for s in VALID_ANSWER_STATUSES}
        for r in records:
            s = r.get("answer_status")
            if s and s in breakdown:
                breakdown[s] += 1
        else_count = sum(1 for r in records if not r.get("answer_status"))
        if else_count:
            breakdown["(空)"] = else_count
        return breakdown

    @staticmethod
    def _next_id(conn) -> int:
        """计算下一条 id（基于当前最大 id + 1，库空时返回 1）。"""
        cur = conn.execute(
            "SELECT MAX(CAST(id AS INTEGER)) AS m FROM drill_records"
        )
        row = cur.fetchone()
        if row is None or row["m"] is None:
            return 1
        return int(row["m"]) + 1

    @staticmethod
    def _row_to_record(row) -> Dict[str, Any]:
        """sqlite3.Row → dict（保持字段名）。"""
        d = {k: row[k] for k in row.keys()}
        # 友好化：id 转为 int，drill_date 转 datetime
        if d.get("id") is not None:
            try:
                d["id"] = int(d["id"])
            except (TypeError, ValueError):
                pass
        if d.get("question_id") is not None:
            try:
                d["question_id"] = int(d["question_id"])
            except (TypeError, ValueError):
                pass
        if d.get("duration_sec") is not None:
            try:
                d["duration_sec"] = int(d["duration_sec"])
            except (TypeError, ValueError):
                d["duration_sec"] = None
        if d.get("drill_date"):
            try:
                d["drill_date"] = datetime.fromisoformat(str(d["drill_date"]))
            except ValueError:
                pass
        return d


# ---------------------------------------------------------------------------
# 渲染辅助
# ---------------------------------------------------------------------------


def _print_question_for_drill(
    question: DrillQuestion,
    *,
    index: int,
    total: int,
) -> None:
    """打印一道演练题目（题干 + 判定 + 证据点 + 标签）。"""
    prio_color = _priority_style(question.priority)
    body_lines = [
        f"[bold]演练进度[/bold]: [cyan]{index}[/cyan] / [cyan]{total}[/cyan]",
        f"[bold]题目 ID[/bold]: [cyan]{question.id}[/cyan]   "
        f"[bold]条款[/bold]: [cyan]{question.clause_code or '-'}[/cyan]   "
        f"[bold]优先级[/bold]: [{prio_color}]{_priority_label(question.priority)}"
        f"({question.priority.value})[/{prio_color}]",
        "",
        f"[bold]题干[/bold]: {question.stem or '[dim]-[/dim]'}",
        "",
        f"[bold]判定标准[/bold]: {question.judge_criteria or '[dim]-[/dim]'}",
        "",
        "[bold]需要自证的证据点[/bold]:",
    ]
    for i, ev in enumerate(question.evidence_required, 1):
        body_lines.append(f"  {i}. {ev}")

    if question.tags:
        body_lines.append("")
        body_lines.append(
            f"[bold]标签[/bold]: {', '.join(question.tags)}"
        )

    body_lines.append("")
    body_lines.append(
        "[dim]提示：演练答题请用 `drill answer <id> --status <status>` "
        "将答案记录到 drill_records 表。[/dim]"
    )

    console.print(
        Panel(
            "\n".join(body_lines),
            title=f"[bold]演练题目 #{question.id}[/bold]",
            border_style=prio_color,
            expand=False,
        )
    )


def _print_history_table(records: Sequence[Dict[str, Any]]) -> None:
    """渲染历史记录 Rich 表格。"""
    table = Table(
        title="[bold]演练历史记录[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("ID", justify="right", style="cyan", no_wrap=True)
    table.add_column("题目 ID", justify="right", style="cyan", no_wrap=True)
    table.add_column("答题时间", justify="left", style="dim", no_wrap=True)
    table.add_column("结果", justify="center", no_wrap=True)
    table.add_column("责任人", justify="left", no_wrap=True)
    table.add_column("用时(秒)", justify="right", no_wrap=True)
    table.add_column("备注", justify="left", overflow="fold")

    if not records:
        table.add_row(
            "[dim]-[/dim]", "-", "-", "[dim]暂无记录[/dim]", "-", "-", "-"
        )
    else:
        for r in records:
            dt = r.get("drill_date")
            ts = (
                dt.isoformat(timespec="seconds")
                if isinstance(dt, datetime)
                else (str(dt) if dt else "-")
            )
            dur = r.get("duration_sec")
            dur_str = str(dur) if dur is not None else "-"
            note = r.get("answer_note") or "-"
            if len(note) > 60:
                note = note[:59] + "…"
            table.add_row(
                str(r.get("id", "?")),
                str(r.get("question_id", "?")),
                ts,
                _format_status(r.get("answer_status")),
                r.get("owner") or "[dim]-[/dim]",
                dur_str,
                note,
            )
    console.print(table)


def _print_status_breakdown(breakdown: Dict[str, int]) -> None:
    """打印结果分布小卡。"""
    if not breakdown:
        return
    table = Table(
        title="[bold]结果分布[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("结果", justify="left", style="cyan")
    table.add_column("次数", justify="right")
    for k, v in breakdown.items():
        if v <= 0 and k != "(空)":
            continue
        style = ANSWER_STATUS_STYLE.get(k, "dim")
        table.add_row(
            f"[{style}]{k}[/{style}] ({ANSWER_STATUS_LABELS.get(k, k)})",
            str(v),
        )
    console.print(table)


# ---------------------------------------------------------------------------
# drill start
# ---------------------------------------------------------------------------


@drill_cmd.command("start")
@click.option(
    "--count",
    "count",
    type=click.IntRange(min=1, max=MAX_START_COUNT),
    default=DEFAULT_START_COUNT,
    show_default=True,
    help=f"抽题数量（1-{MAX_START_COUNT}）。",
)
@click.option(
    "--by-clause",
    "by_clause",
    type=str,
    default=None,
    help="按条款编码精确过滤（与 --priority 组合使用）。",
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
    "--seed",
    "seed",
    type=int,
    default=None,
    help="随机种子（缺省时使用系统时间，便于复现时设固定值）。",
)
@click.option(
    "--no-shuffle",
    "no_shuffle",
    is_flag=True,
    default=False,
    help="不随机洗牌（按题目 id 顺序展示）。",
)
@click.pass_context
def drill_start_cmd(
    ctx: click.Context,
    count: int,
    by_clause: Optional[str],
    priority: Optional[str],
    tag: Optional[str],
    seed: Optional[int],
    no_shuffle: bool,
) -> None:
    """启动一次演练：按过滤条件抽题并逐题展示。

    演练抽题不写库；答题请用 ``drill answer <question_id>`` 记录结果。
    题库为空或无匹配时打印友好提示并以退出码 0 返回。
    """
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)
    dao = QuestionDAO()

    prio = _parse_priority(priority)
    clause = (by_clause or "").strip() or None
    tg = (tag or "").strip() or None

    # 拉取候选题目（先按 clause/priority 过滤，再用 tag 二次过滤）
    if tg:
        candidates = dao.search(
            db_path,
            clause_code=clause,
            tag=tg,
            priority=prio,
            limit=10_000,
        )
    else:
        candidates = dao.list(
            db_path,
            clause_code=clause,
            priority=prio,
            limit=10_000,
        )

    if not candidates:
        if not (clause or prio or tg):
            console.print(
                "[yellow]题库为空，无法启动演练。请先 `distill run` 蒸馏生成"
                "题目或 `bank add` 手工录入。[/yellow]"
            )
        else:
            console.print(
                "[yellow]当前过滤条件下无可用题目。请调整 --by-clause / "
                "--priority / --tag 后重试。[/yellow]"
            )
        return

    if no_shuffle:
        picked = candidates[:count]
    else:
        rng = random.Random(seed)
        picked = list(candidates)
        rng.shuffle(picked)
        picked = picked[:count]

    console.print(
        f"[bold]drill start[/bold]：候选 [cyan]{len(candidates)}[/cyan] 题，"
        f"本次演练抽取 [bold]{len(picked)}[/bold] 题"
        + (
            f"，过滤：条款=[cyan]{clause or '*'}[/cyan] "
            f"优先级=[cyan]{prio.value if prio else '*'}[/cyan] "
            f"标签=[cyan]{tg or '*'}[/cyan]"
        )
    )
    console.print(
        f"[dim]（提示：答题请用 `drill answer <id> --status <status> "
        "--note <note> --owner <name>`，状态取值："
        f"{'/'.join(VALID_ANSWER_STATUSES)}）[/dim]"
    )
    console.print("")

    for i, q in enumerate(picked, 1):
        _print_question_for_drill(q, index=i, total=len(picked))
        console.print("")


def _format_status_choices() -> str:
    """合法 status 选项的中文说明。"""
    parts = []
    for s in VALID_ANSWER_STATUSES:
        parts.append(f"{s}={ANSWER_STATUS_LABELS[s]}")
    return "/".join(parts)


# ---------------------------------------------------------------------------
# drill answer
# ---------------------------------------------------------------------------


@drill_cmd.command("answer")
@click.argument("question_id", type=click.IntRange(min=1))
@click.option(
    "--status",
    "status",
    type=click.Choice(VALID_ANSWER_STATUSES, case_sensitive=False),
    required=True,
    help=_format_status_choices(),
)
@click.option(
    "--note",
    "note",
    type=str,
    default=None,
    help="答题备注（如风险描述、整改意见、引用证据点等）。",
)
@click.option(
    "--owner",
    "owner",
    type=str,
    default=None,
    help="答题人 / 责任人姓名或工号。",
)
@click.option(
    "--duration-sec",
    "duration_sec",
    type=click.IntRange(min=0, max=86_400),
    default=None,
    help="本次答题用时（秒，0-86400）。",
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
def drill_answer_cmd(
    ctx: click.Context,
    question_id: int,
    status: str,
    note: Optional[str],
    owner: Optional[str],
    duration_sec: Optional[int],
    skip_confirm: bool,
) -> None:
    """提交一道题的答案，写入 ``drill_records`` 表。

    STATUS 取值：pass（自查通过）/ risk（发现风险）/ need_review（待复核）/
    skip（跳过）。题目不存在时退出码 2。
    """
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)

    q_dao = QuestionDAO()
    question = q_dao.get(db_path, int(question_id))
    if question is None:
        err_console.print(f"[red]未找到题目 id={question_id}[/red]")
        ctx.exit(2)
        return

    if not skip_confirm:
        console.print(
            f"将记录演练答题：题目 id=[cyan]{question.id}[/cyan] "
            f"结果=[cyan]{status}[/cyan]"
        )
        console.print(f"  题干: {question.stem or '[dim]-[/dim]'}")
        if owner:
            console.print(f"  责任人: {owner}")
        if duration_sec is not None:
            console.print(f"  用时(秒): {duration_sec}")
        if note:
            console.print(f"  备注: {note}")
        confirmed = click.confirm("确认提交？", default=False)
        if not confirmed:
            console.print("[yellow]已取消提交。[/yellow]")
            return

    dao = DrillRecordDAO()
    new_id = dao.insert(
        db_path,
        question_id=int(question_id),
        answer_status=status,
        answer_note=(note.strip() if note else None),
        owner=(owner.strip() if owner else None),
        duration_sec=duration_sec,
    )

    console.print(
        f"[green]已记录演练答题 id={new_id}[/green] "
        f"题目 id=[cyan]{question_id}[/cyan] "
        f"结果=[{ANSWER_STATUS_STYLE.get(status, 'dim')}]{status}[/] "
        f"({ANSWER_STATUS_LABELS.get(status, status)})"
    )
    if owner:
        console.print(f"  责任人: {owner}")
    if duration_sec is not None:
        console.print(f"  用时(秒): {duration_sec}")


# ---------------------------------------------------------------------------
# drill history
# ---------------------------------------------------------------------------


@drill_cmd.command("history")
@click.option(
    "--question-id",
    "question_id",
    type=click.IntRange(min=1),
    default=None,
    help="按题目 id 精确过滤。",
)
@click.option(
    "--owner",
    "owner",
    type=str,
    default=None,
    help="按责任人模糊过滤。",
)
@click.option(
    "--status",
    "status",
    type=click.Choice(VALID_ANSWER_STATUSES, case_sensitive=False),
    default=None,
    help="按答题结果过滤。",
)
@click.option(
    "--since",
    "since",
    type=str,
    default=None,
    help="起始时间（YYYY-MM-DD 或 ISO 8601 datetime）。",
)
@click.option(
    "--limit",
    "limit",
    type=click.IntRange(min=1, max=10_000),
    default=DEFAULT_HISTORY_LIMIT,
    show_default=True,
    help="最多显示的记录数。",
)
@click.option(
    "--show-breakdown/--no-show-breakdown",
    "show_breakdown",
    default=True,
    show_default=True,
    help="是否在列表下方打印结果分布。",
)
@click.pass_context
def drill_history_cmd(
    ctx: click.Context,
    question_id: Optional[int],
    owner: Optional[str],
    status: Optional[str],
    since: Optional[str],
    limit: int,
    show_breakdown: bool,
) -> None:
    """查看历史演练答题记录（按时间倒序）。

    支持 ``--question-id / --owner / --status / --since / --limit`` 过滤。
    """
    db_path = Path(get_context_db_path(ctx))
    _ensure_db(db_path)
    dao = DrillRecordDAO()

    since_dt = _parse_since(since)
    if since and since_dt is None:
        err_console.print(
            f"[red]--since 解析失败: {since!r}（期望 YYYY-MM-DD 或 ISO 8601）[/red]"
        )
        ctx.exit(2)
        return

    records = dao.list(
        db_path,
        question_id=question_id,
        owner=owner,
        status=status,
        since=since_dt,
        limit=limit,
    )

    if not records:
        console.print("[yellow]无演练历史记录。[/yellow]")
        return

    console.print(
        f"[bold]drill history[/bold]：命中 [bold]{len(records)}[/bold] 条"
        + (
            f"（已截断到 {limit}）"
            if len(records) >= limit
            else ""
        )
    )
    _print_history_table(records)

    if show_breakdown:
        breakdown = dao.status_breakdown(db_path, records)
        _print_status_breakdown(breakdown)


__all__ = [
    "drill_start_cmd",
    "drill_answer_cmd",
    "drill_history_cmd",
    # 工具类（供测试与复用）
    "DrillRecordDAO",
    "VALID_ANSWER_STATUSES",
    "ANSWER_STATUS_LABELS",
    "DEFAULT_START_COUNT",
    "DEFAULT_HISTORY_LIMIT",
    "MAX_START_COUNT",
    "_ensure_db",
    "_parse_priority",
    "_parse_status",
    "_parse_since",
    "_format_status",
    "_format_tags",
    "_format_evidence",
    "_priority_style",
    "_priority_label",
    "_print_question_for_drill",
    "_print_history_table",
    "_print_status_breakdown",
]

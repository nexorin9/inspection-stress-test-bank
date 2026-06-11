"""``collect`` 子命令 — 采集医保飞检通报语料。

提供三个子命令，对应通报语料的三种来源 / 状态：

- ``collect local``  从本地 JSON 目录导入通报到 SQLite（默认离线入口）
- ``collect web``    从 URL 列表抓取公开通报，落盘 JSON 并可选导入 SQLite
- ``collect status`` 查看当前已采集通报数 + 最近采集时间 + 来源/地区分布

设计原则
--------

1. **离线可用**：``collect local`` 与 ``collect status`` 不依赖网络，CI 中可安全运行。
2. **抓取模式可降级**：``collect web --mode only_local``（默认）不发起任何 HTTP，
   仅完成「读 URL 列表 → 落盘 JSON 骨架 / 返回空结果」，便于演练 / 演示。
3. **抓取后自动入库**：``collect web`` 默认 ``--import-after-fetch``，抓取完成后
   把落盘的 JSON 立即导入 SQLite，一次命令完成两段流水线。
4. **Rich 彩色输出**：所有子命令以 Rich ``Table`` 输出摘要，便于终端阅读与复制。
5. **错误不中断**：单文件 / 单 URL 失败仅计入摘要的 ``failed``，不影响整体。

中式实务：所有帮助 / 日志 / 错误文本贴合医保办 / 信息科日常工作语境，避免
「起诉 / 定罪 / 审判」等西式法庭隐喻。
"""

from __future__ import annotations

import datetime as _dt
import logging
import os
from collections import Counter
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

import click
from rich.console import Console
from rich.table import Table

from inspection_bank.cli.main import (
    CONTEXT_KEY_DB_PATH,
    collect_cmd,
    get_context_db_path,
)
from inspection_bank.collector import ImportSummary
from inspection_bank.collector.local_loader import load_local_notices
from inspection_bank.collector.web_scraper import (
    VALID_MODES,
    ScrapeSummary,
    fetch_notices,
)
from inspection_bank.storage.db import init_db
from inspection_bank.storage.dao import NoticeDAO

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_LOCAL_DATA_DIR = "data/raw"
"""``collect local`` 默认读取的本地 JSON 目录。"""

DEFAULT_WEB_OUTPUT_DIR = "data/raw_web"
"""``collect web`` 默认落盘 JSON 的目录（与 raw/ 区分，避免混淆来源）。"""

DEFAULT_WEB_MODE = "only_local"
"""``collect web`` 默认抓取模式：不发起 HTTP，便于演示 / 离线 CI。"""

DEFAULT_SOURCE = "国家医保局"
"""URL 抓取结果无 ``site_name`` hint 时使用的来源默认值。"""

DEFAULT_REQUEST_TIMEOUT = 15.0
"""单个 HTTP 请求的超时秒数。"""

console = Console()
err_console = Console(stderr=True, style="bold red")


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _read_url_file(url_file: Path) -> List[str]:
    """从 ``url_file`` 读取 URL 列表：每行一个，``#`` 开头的视为注释。

    行为约定：

    - 跳过空行
    - ``#`` 开头整行视为注释（左侧 trim 后再判断）
    - 非法行（既非注释也非空）若像 URL 则保留，否则记入 ``bad_lines`` 跳过
    """
    urls: List[str] = []
    bad_lines: List[Tuple[int, str]] = []
    with url_file.open("r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            # 极简合法性判断：以 http(s):// 开头
            if line.startswith(("http://", "https://")):
                urls.append(line)
            else:
                bad_lines.append((lineno, line))
    if bad_lines:
        for lineno, line in bad_lines:
            logger.warning("URL 文件第 %s 行格式非法，已跳过: %r", lineno, line)
    return urls


def _ensure_db(db_path: Path) -> None:
    """DB 不存在时自动建表（idempotent）。"""
    db_path = Path(db_path)
    if not db_path.exists():
        logger.info("数据库不存在，自动建表: %s", db_path)
        init_db(db_path)


def _fmt_import_summary(summary: ImportSummary) -> Table:
    """把 ``ImportSummary`` 渲染为 Rich ``Table``。"""
    table = Table(
        title="[bold]本地导入摘要[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("指标", style="cyan", justify="left")
    table.add_column("数值", justify="right")
    table.add_row("待处理总数", str(summary.total))
    table.add_row(
        "成功导入",
        f"[green]{summary.imported}[/green]",
    )
    table.add_row(
        "已存在跳过",
        f"[yellow]{summary.skipped}[/yellow]",
    )
    table.add_row(
        "失败",
        f"[red]{summary.failed}[/red]" if summary.failed else "0",
    )
    return table


def _fmt_scrape_summary(summary: ScrapeSummary) -> Table:
    """把 ``ScrapeSummary`` 渲染为 Rich ``Table``。"""
    table = Table(
        title="[bold]公开抓取摘要[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("指标", style="cyan", justify="left")
    table.add_column("数值", justify="right")
    table.add_row("URL 总数", str(summary.total))
    table.add_row("抓取成功 (fetched)", f"[green]{summary.fetched}[/green]")
    table.add_row("落盘成功 (written)", f"[green]{summary.written}[/green]")
    table.add_row("已存在跳过", f"[yellow]{summary.skipped}[/yellow]")
    table.add_row(
        "失败",
        f"[red]{summary.failed}[/red]" if summary.failed else "0",
    )
    return table


def _print_failure_reasons(reasons: Sequence[str], limit: int = 10) -> None:
    """在 Rich 控制台打印失败原因（仅显示前 ``limit`` 条，避免刷屏）。"""
    if not reasons:
        return
    console.print(f"[dim]失败原因（前 {min(limit, len(reasons))} 条）:[/dim]")
    for r in reasons[:limit]:
        console.print(f"  [red]•[/red] {r}")
    if len(reasons) > limit:
        console.print(f"  [dim]… 其余 {len(reasons) - limit} 条已省略[/dim]")


def _print_status_table(
    *,
    db_path: Path,
    total: int,
    by_source: List[Tuple[str, int]],
    by_region: List[Tuple[str, int]],
    most_recent_publish_date: Optional[str],
    db_mtime: Optional[str],
) -> None:
    """汇总表 + 来源分布 + 地区分布 一并打印。"""
    # 汇总
    summary = Table(
        title="[bold]采集总览[/bold]",
        show_header=False,
    )
    summary.add_column("指标", style="cyan")
    summary.add_column("数值", justify="left")
    summary.add_row("数据库路径", str(db_path))
    summary.add_row("通报总数", f"[bold]{total}[/bold]")
    summary.add_row(
        "最新通报发布日期",
        most_recent_publish_date or "[dim]暂无[/dim]",
    )
    summary.add_row(
        "数据库最后修改时间",
        db_mtime or "[dim]暂无[/dim]",
    )
    console.print(summary)

    # 来源分布
    src_table = Table(
        title="[bold]按来源（source）[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    src_table.add_column("来源", style="cyan")
    src_table.add_column("通报数", justify="right")
    if by_source:
        for src, cnt in by_source:
            src_table.add_row(src or "[dim]未知[/dim]", str(cnt))
    else:
        src_table.add_row("[dim]暂无数据[/dim]", "-")
    console.print(src_table)

    # 地区分布
    reg_table = Table(
        title="[bold]按地区（region）[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    reg_table.add_column("地区", style="cyan")
    reg_table.add_column("通报数", justify="right")
    if by_region:
        for reg, cnt in by_region:
            reg_table.add_row(reg or "[dim]未知[/dim]", str(cnt))
    else:
        reg_table.add_row("[dim]暂无数据[/dim]", "-")
    console.print(reg_table)


# ---------------------------------------------------------------------------
# collect local
# ---------------------------------------------------------------------------


@collect_cmd.command("local")
@click.option(
    "--data-dir",
    "data_dir",
    type=click.Path(file_okay=False, dir_okay=True, resolve_path=False),
    default=DEFAULT_LOCAL_DATA_DIR,
    show_default=True,
    help=(
        "本地 JSON 通报所在目录。"
        f"默认 ``{DEFAULT_LOCAL_DATA_DIR}/``。"
        "支持一层子目录递归（``rglob``）。"
    ),
)
@click.option(
    "--pattern",
    "pattern",
    type=str,
    default="*.json",
    show_default=True,
    help="glob 模式，默认 ``*.json``。",
)
@click.pass_context
def collect_local_cmd(
    ctx: click.Context,
    data_dir: str,
    pattern: str,
) -> None:
    """从本地 JSON 目录导入通报到 SQLite。

    默认目录 ``data/raw/``，含项目自带的 12 条 mock 通报与公开通报摘录（脱敏）。
    重复 URL 视为跳过；JSON 损坏 / 字段缺失计入失败但不中断。
    """
    db_path = Path(get_context_db_path(ctx))
    data_dir_p = Path(data_dir)

    console.print(
        f"[bold]collect local[/bold]：从 [cyan]{data_dir_p}[/cyan] 导入 → [cyan]{db_path}[/cyan]"
    )

    _ensure_db(db_path)
    summary = load_local_notices(
        data_dir=data_dir_p,
        db_path=db_path,
        pattern=pattern,
        init_db_if_missing=False,
    )

    console.print(_fmt_import_summary(summary))
    _print_failure_reasons(summary.failure_reasons)

    # 退出码：失败为 1
    if summary.failed:
        ctx.exit(1)


# ---------------------------------------------------------------------------
# collect web
# ---------------------------------------------------------------------------


@collect_cmd.command("web")
@click.option(
    "--url-file",
    "url_file",
    type=click.Path(dir_okay=False, readable=True, exists=True, resolve_path=False),
    required=True,
    help=(
        "URL 列表文件路径，每行一个，``#`` 开头视为注释。"
        "空行自动跳过。"
    ),
)
@click.option(
    "--output-dir",
    "output_dir",
    type=click.Path(file_okay=False, resolve_path=False),
    default=DEFAULT_WEB_OUTPUT_DIR,
    show_default=True,
    help=(
        "抓取结果 JSON 落盘目录。"
        f"默认 ``{DEFAULT_WEB_OUTPUT_DIR}/``（与本地 raw/ 区分来源）。"
    ),
)
@click.option(
    "--mode",
    "mode",
    type=click.Choice(VALID_MODES, case_sensitive=False),
    default=DEFAULT_WEB_MODE,
    show_default=True,
    help=(
        "抓取模式：``only_local``（默认，不发请求）/ ``web``（真实抓取）/ "
        "``dry_run``（解析 URL 但不抓取）。"
    ),
)
@click.option(
    "--import-after-fetch/--no-import-after-fetch",
    "import_after_fetch",
    default=True,
    show_default=True,
    help=(
        "抓取完成后是否把落盘的 JSON 立即导入 SQLite。"
        "默认开启（一次命令完成抓取 + 入库）。"
    ),
)
@click.option(
    "--source",
    "source",
    type=str,
    default=DEFAULT_SOURCE,
    show_default=True,
    help="URL 抓取结果无 ``site_name`` hint 时使用的来源默认值。",
)
@click.option(
    "--request-timeout",
    "request_timeout",
    type=click.FloatRange(min=1.0, max=120.0),
    default=DEFAULT_REQUEST_TIMEOUT,
    show_default=True,
    help="单个 HTTP 请求的超时秒数。",
)
@click.option(
    "--overwrite/--no-overwrite",
    "overwrite",
    default=False,
    show_default=True,
    help="``overwrite`` 时覆盖已存在的 JSON；默认跳过。",
)
@click.pass_context
def collect_web_cmd(
    ctx: click.Context,
    url_file: str,
    output_dir: str,
    mode: str,
    import_after_fetch: bool,
    source: str,
    request_timeout: float,
    overwrite: bool,
) -> None:
    """从 URL 列表抓取公开通报，落盘 JSON 并可选导入 SQLite。

    默认模式 ``only_local``，不发起任何 HTTP，仅演练「读 URL → 落盘」
    链路，便于演示 / CI。生产抓取请显式传 ``--mode web``。
    """
    db_path = Path(get_context_db_path(ctx))
    url_file_p = Path(url_file)
    output_dir_p = Path(output_dir)
    mode = mode.lower()

    console.print(
        f"[bold]collect web[/bold]：模式 [cyan]{mode}[/cyan]，"
        f"URL 列表 [cyan]{url_file_p}[/cyan] → JSON 目录 [cyan]{output_dir_p}[/cyan]"
        + (f" → SQLite [cyan]{db_path}[/cyan]" if import_after_fetch else "（不入库）")
    )

    urls = _read_url_file(url_file_p)
    if not urls:
        console.print("[yellow]URL 列表为空，未执行任何抓取。[/yellow]")
        return

    console.print(f"读取到 [bold]{len(urls)}[/bold] 个 URL（已跳过空行与注释）")

    # 1) 抓取
    scrape_summary: ScrapeSummary = fetch_notices(
        url_list=urls,
        output_dir=output_dir_p,
        mode=mode,
        source=source,
        overwrite=overwrite,
        request_timeout=request_timeout,
    )
    console.print(_fmt_scrape_summary(scrape_summary))
    _print_failure_reasons(scrape_summary.failure_reasons)

    # 2) 可选：抓取后入库
    if import_after_fetch:
        _ensure_db(db_path)
        import_summary: ImportSummary = load_local_notices(
            data_dir=output_dir_p,
            db_path=db_path,
            pattern="*.json",
            init_db_if_missing=False,
        )
        console.print(
            f"[dim]已对落盘目录执行入库，结果如下：[/dim]"
        )
        console.print(_fmt_import_summary(import_summary))
        _print_failure_reasons(import_summary.failure_reasons)

        if scrape_summary.failed or import_summary.failed:
            ctx.exit(1)
    else:
        if scrape_summary.failed:
            ctx.exit(1)


# ---------------------------------------------------------------------------
# collect status
# ---------------------------------------------------------------------------


@collect_cmd.command("status")
@click.option(
    "--top-n",
    "top_n",
    type=click.IntRange(min=1, max=100),
    default=10,
    show_default=True,
    help="按来源 / 地区分布时仅显示前 N 项。",
)
@click.pass_context
def collect_status_cmd(ctx: click.Context, top_n: int) -> None:
    """查看当前已采集通报数 + 最近采集时间 + 来源/地区分布。

    数据来源：SQLite ``notices`` 表。若 DB 不存在则自动建表（空库）。
    """
    db_path = Path(get_context_db_path(ctx))

    console.print(f"[bold]collect status[/bold]：数据库 [cyan]{db_path}[/cyan]")

    _ensure_db(db_path)
    dao = NoticeDAO()

    try:
        total = dao.count(db_path)
    except Exception as e:  # pragma: no cover - 极端环境
        err_console.print(f"统计通报数失败: {e}")
        ctx.exit(2)
        return

    if total == 0:
        console.print("[yellow]当前数据库中暂无通报，可先执行 `collect local`。[/yellow]")
        # 仍打印一份「空」汇总
        _print_status_table(
            db_path=db_path,
            total=0,
            by_source=[],
            by_region=[],
            most_recent_publish_date=None,
            db_mtime=_fmt_mtime(db_path),
        )
        return

    # 列出所有通报（用于聚合），按发布日期降序
    rows = dao.list(db_path, limit=10_000, order_desc=True)

    src_counter: Counter = Counter()
    reg_counter: Counter = Counter()
    most_recent: Optional[str] = None
    for n in rows:
        src_counter[n.source or ""] += 1
        reg_counter[n.region or ""] += 1
        if most_recent is None and n.publish_date is not None:
            most_recent = n.publish_date.isoformat()

    by_source = src_counter.most_common(top_n)
    by_region = reg_counter.most_common(top_n)

    _print_status_table(
        db_path=db_path,
        total=total,
        by_source=by_source,
        by_region=by_region,
        most_recent_publish_date=most_recent,
        db_mtime=_fmt_mtime(db_path),
    )


def _fmt_mtime(db_path: Path) -> Optional[str]:
    """把 ``db_path`` 的 mtime 格式化为可读字符串；文件不存在返回 ``None``。"""
    if not db_path.exists():
        return None
    try:
        ts = db_path.stat().st_mtime
        return _dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except OSError:
        return None


__all__ = [
    "collect_local_cmd",
    "collect_web_cmd",
    "collect_status_cmd",
]

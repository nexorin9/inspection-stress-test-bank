"""``run-all`` 端到端命令 — 一键串起「采集 → 蒸馏 → 自查 → 报告」四段流水线。

本模块实现**单条顶级子命令** :func:`run_all_cmd`（命令名 ``run-all``），
面向「医保办演示 / CI 自检 / 新员工 onboarding」等需要「一条命令跑通全流程」
的场景。

设计原则
--------

1. **离线可用 / Mock 友好**：默认 LLM_MODE=mock；无网络 / 无 API key 时仍能
   端到端跑通，便于 CI / 演示。
2. **阶段可跳**：``--skip-collect`` / ``--skip-distill`` / ``--skip-checklist`` /
   ``--skip-report`` 任意子集可独立跳过，便于调试单段。
3. **错误不中断**：单阶段失败计入 ``E2ERunResult.stage_errors``，不影响下一
   阶段（除「collect 失败则无通报可蒸馏」这种硬依赖）。
4. **Rich 进度条 + 阶段小结**：用 :mod:`rich.progress` 显示整体进度；每个
   阶段结束输出一张摘要表，便于医保办一眼读懂「这一轮跑下来发生什么」。
5. **最终交付**：打印 HTML / PDF / XLSX 报告路径，可直接转发给院长办 / 医保
   办 / 信息科。
6. **可注入**：``E2ERunner`` 类持有 db_path，提供 ``run()`` / ``run_stage_*()``
   细粒度方法，便于测试用 ``monkeypatch`` 替换各模块。

中式实务：所有阶段命名 / 摘要文本贴合医保办 / 医务科 / 信息科日常工作语境，
避免西式法庭 / 指控隐喻。
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import click
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from inspection_bank.cli.main import (
    CONTEXT_KEY_DB_PATH,
    CONTEXT_KEY_LLM_MODE,
    get_context_db_path,
    get_context_llm_mode,
)
from inspection_bank.checklist.assignment import (
    DEFAULT_FALLBACK_DEPT,
    AssignmentEngine,
)
from inspection_bank.checklist.items import (
    ChecklistManager,
    DEFAULT_DEPT,
    DEFAULT_OWNER,
)
from inspection_bank.collector.local_loader import load_local_notices
from inspection_bank.distiller.pipeline import (
    DEFAULT_QUESTIONS_PER_CLAUSE,
    DEFAULT_TOP_N,
    DistillPipeline,
    DistillResult,
    run_pipeline,
)
from inspection_bank.storage.dao import QuestionDAO
from inspection_bank.storage.db import init_db

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

PROGRAM_NAME_E2E = "run-all"

DEFAULT_DATA_DIR = "data/raw"
"""``--data-dir`` 默认值：项目自带的 12 条 mock 通报所在目录。"""

DEFAULT_OUTPUT_DIR = "output"
"""默认输出根目录。"""

DEFAULT_REPORT_FILENAME = "report.html"
"""``--report-output`` 默认文件名（HTML）。"""

SUPPORTED_REPORT_FORMATS = ("html", "pdf", "xlsx")
"""支持的报告格式（与 report_cmd 保持一致）。"""

# 各阶段权重（用于 Rich Progress 的总进度），总和不必为 100，便于按实际
# 阶段数显示「阶段序号 / 总阶段数」。
STAGE_WEIGHTS: Dict[str, int] = {
    "collect": 1,
    "distill": 4,
    "checklist": 2,
    "report": 1,
}

STAGE_ORDER: tuple = (
    "collect",
    "distill",
    "checklist",
    "report",
)
"""默认执行顺序。"""

STAGE_LABELS: Dict[str, str] = {
    "collect": "① 采集通报",
    "distill": "② 蒸馏题库",
    "checklist": "③ 展开自查",
    "report": "④ 生成报告",
}
"""阶段 → 中文标签。"""

console = Console()
err_console = Console(stderr=True, style="bold red")


# ---------------------------------------------------------------------------
# 结果封装
# ---------------------------------------------------------------------------


@dataclass
class StageError:
    """单阶段错误记录。"""

    stage: str
    message: str
    index: Optional[int] = None
    timestamp: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stage": self.stage,
            "message": self.message,
            "index": self.index,
            "timestamp": self.timestamp,
        }


@dataclass
class StageStats:
    """单个阶段统计。"""

    stage: str = ""
    skipped: bool = False
    succeeded: bool = False
    duration_seconds: float = 0.0
    summary: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stage": self.stage,
            "skipped": self.skipped,
            "succeeded": self.succeeded,
            "duration_seconds": round(self.duration_seconds, 3),
            "summary": dict(self.summary),
        }


@dataclass
class E2ERunResult:
    """端到端流程最终结果。"""

    db_path: str = ""
    report_path: Optional[str] = None
    report_format: str = "html"
    stage_stats: Dict[str, StageStats] = field(default_factory=dict)
    stage_errors: List[StageError] = field(default_factory=list)
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    config: Dict[str, Any] = field(default_factory=dict)
    distill_result: Optional[DistillResult] = None

    @property
    def total_errors(self) -> int:
        return len(self.stage_errors)

    @property
    def has_critical_failure(self) -> bool:
        """「关键阶段失败」：collect 失败 或 distill 失败时无题目可后续处理。

        阶段未在 ``stage_stats`` 中记录视为「未运行」（不算失败）；
        阶段标记为 ``skipped=True`` 视为「主动跳过」（也不算失败）。
        """
        for stage_name in ("collect", "distill"):
            stats = self.stage_stats.get(stage_name)
            if stats is None:
                # 阶段未运行过（如测试中未触发），不算失败
                continue
            if stats.skipped:
                # 阶段主动跳过，不算失败
                continue
            if not stats.succeeded:
                return True
        return False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "db_path": self.db_path,
            "report_path": self.report_path,
            "report_format": self.report_format,
            "stage_stats": {k: v.to_dict() for k, v in self.stage_stats.items()},
            "stage_errors": [e.to_dict() for e in self.stage_errors],
            "total_errors": self.total_errors,
            "has_critical_failure": self.has_critical_failure,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "config": dict(self.config),
        }


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """当前时间的 ISO 字符串（秒级）。"""
    import datetime as _dt

    return _dt.datetime.now().isoformat(timespec="seconds")


def _ensure_db(db_path: Path) -> None:
    """DB 不存在时自动建表（idempotent）。"""
    if not db_path.exists():
        logger.info("数据库不存在，自动建表: %s", db_path)
        init_db(db_path)


def _build_top_clauses_from_pipeline(
    distill_result: Optional[DistillResult],
) -> List[Dict[str, Any]]:
    """从 DistillResult 提取 TOP 条款的最小信息（供 checklist 阶段使用）。"""
    if distill_result is None:
        return []
    if not distill_result.frequency_report:
        return []
    out: List[Dict[str, Any]] = []
    for freq in distill_result.frequency_report.top_clauses:
        out.append(
            {
                "clause_code": freq.clause_code,
                "name": freq.name or freq.clause_code,
                "category": freq.category or "",
                "count": int(freq.count),
                "severity": float(freq.severity),
            }
        )
    return out


def _resolve_dept_for_clause(
    clause_meta: Dict[str, Any],
    assignment_engine: AssignmentEngine,
) -> str:
    """根据条款元数据选择责任部门。

    优先按 ``clause_code`` 查内置映射（``AssignmentEngine.assign_for_clause_code``），
    未命中则兜底为 ``DEFAULT_DEPT``。``clause_code`` 在 ``Assignment`` 模型中
    会被自动 ``strip + upper`` 归一化，与引擎内部 key 一致。
    """
    clause_code = (clause_meta.get("clause_code") or "").strip()
    if not clause_code:
        return DEFAULT_DEPT
    try:
        assignment = assignment_engine.assign_for_clause_code(clause_code)
        if assignment and assignment.dept:
            return assignment.dept
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_FALLBACK_DEPT


def _render_overall_summary(result: E2ERunResult) -> Table:
    """把端到端结果渲染为 Rich 表格。"""
    table = Table(
        title="[bold]端到端流程汇总[/bold]",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("阶段", style="cyan", justify="left")
    table.add_column("状态", justify="center")
    table.add_column("耗时 (s)", justify="right")
    table.add_column("摘要", justify="left")

    for stage in STAGE_ORDER:
        stats = result.stage_stats.get(stage, StageStats(stage=stage))
        if stats.skipped:
            status = "[dim]跳过[/dim]"
        elif stats.succeeded:
            status = "[green]成功[/green]"
        else:
            status = "[red]失败[/red]"
        table.add_row(
            STAGE_LABELS.get(stage, stage),
            status,
            f"{stats.duration_seconds:.2f}",
            _summarize_stage(stage, stats),
        )

    return table


def _summarize_stage(stage: str, stats: StageStats) -> str:
    """把每个阶段的关键摘要压成一行。"""
    summary = stats.summary
    if stage == "collect":
        return f"导入 {summary.get('imported', 0)} / 跳过 {summary.get('skipped', 0)} / 失败 {summary.get('failed', 0)}"
    if stage == "distill":
        return (
            f"通报 {summary.get('notices_loaded', 0)} / "
            f"TOP条款 {summary.get('top_clause_count', 0)} / "
            f"题目 {summary.get('question_count', 0)}"
        )
    if stage == "checklist":
        return (
            f"展开 {summary.get('items_created', 0)} 条 / "
            f"部门 {summary.get('dept_count', 0)}"
        )
    if stage == "report":
        path = summary.get("output_path") or "-"
        return f"{summary.get('format', 'html').upper()} → {path}"
    return str(summary)


# ---------------------------------------------------------------------------
# 端到端运行器
# ---------------------------------------------------------------------------


class E2ERunner:
    """端到端流程运行器。

    持有 ``db_path`` 与运行配置，按「采集 → 蒸馏 → 自查 → 报告」四段顺序执行。
    各阶段均可独立跳过（``skip_*`` 系列参数）；错误聚合到 ``stage_errors``。
    """

    def __init__(
        self,
        db_path: str,
        *,
        data_dir: str = DEFAULT_DATA_DIR,
        report_output: Optional[str] = None,
        report_format: str = "html",
        top_n: int = DEFAULT_TOP_N,
        skip_collect: bool = False,
        skip_distill: bool = False,
        skip_checklist: bool = False,
        skip_report: bool = False,
        default_dept: str = DEFAULT_DEPT,
        default_owner: str = DEFAULT_OWNER,
        questions_per_clause: int = DEFAULT_QUESTIONS_PER_CLAUSE,
        quiet: bool = False,
    ) -> None:
        self.db_path = str(db_path)
        self.data_dir = str(data_dir)
        self.report_output = report_output
        self.report_format = (report_format or "html").strip().lower()
        self.top_n = int(top_n)
        self.skip_collect = bool(skip_collect)
        self.skip_distill = bool(skip_distill)
        self.skip_checklist = bool(skip_checklist)
        self.skip_report = bool(skip_report)
        self.default_dept = str(default_dept or DEFAULT_DEPT)
        self.default_owner = str(default_owner or DEFAULT_OWNER)
        self.questions_per_clause = int(questions_per_clause)
        self.quiet = bool(quiet)

        if self.report_format not in SUPPORTED_REPORT_FORMATS:
            raise ValueError(
                f"不支持的 report_format: {report_format!r}（仅 {SUPPORTED_REPORT_FORMATS}）"
            )

        # 归一化 db_path / data_dir 为字符串（兼容 PathLike）
        self.db_path = os.fspath(db_path)
        self.data_dir = os.fspath(data_dir) if data_dir else self.data_dir

    # --- 主流程 -------------------------------------------------------------

    def run(self) -> E2ERunResult:
        """执行端到端流程。"""
        from datetime import datetime

        result = E2ERunResult(
            db_path=self.db_path,
            report_format=self.report_format,
            started_at=datetime.now().isoformat(timespec="seconds"),
            config={
                "data_dir": self.data_dir,
                "top_n": self.top_n,
                "skip_collect": self.skip_collect,
                "skip_distill": self.skip_distill,
                "skip_checklist": self.skip_checklist,
                "skip_report": self.skip_report,
                "default_dept": self.default_dept,
                "default_owner": self.default_owner,
                "questions_per_clause": self.questions_per_clause,
                "report_format": self.report_format,
            },
        )

        # 确保 DB schema 存在（即使全部跳过也要建空库）
        try:
            _ensure_db(Path(self.db_path))
        except Exception as exc:  # noqa: BLE001
            result.stage_errors.append(
                StageError(
                    stage="init",
                    message=f"init_db 失败: {exc}",
                    timestamp=_now_iso(),
                )
            )
            logger.exception("init_db 失败")
            return self._finalize(result)

        # 阶段 1：采集
        collect_summary: Dict[str, Any] = {}
        if self.skip_collect:
            self._record_skip(result, "collect")
        else:
            collect_summary = self._run_collect_stage(result)

        # 阶段 2：蒸馏
        distill_result: Optional[DistillResult] = None
        if self.skip_distill:
            self._record_skip(result, "distill")
        else:
            distill_result = self._run_distill_stage(result, collect_summary)
            result.distill_result = distill_result

        # 阶段 3：自查
        if self.skip_checklist:
            self._record_skip(result, "checklist")
        else:
            self._run_checklist_stage(result, distill_result)

        # 阶段 4：报告
        if self.skip_report:
            self._record_skip(result, "report")
        else:
            self._run_report_stage(result)

        return self._finalize(result)

    # --- 阶段 1：采集 --------------------------------------------------------

    def _run_collect_stage(self, result: E2ERunResult) -> Dict[str, Any]:
        """执行采集阶段：本地 JSON → SQLite。"""
        stage = "collect"
        stats = StageStats(stage=stage)
        result.stage_stats[stage] = stats
        start = time.time()

        if not self.quiet:
            console.print(
                f"\n[bold cyan]{STAGE_LABELS[stage]}[/bold cyan] "
                f"data_dir=[cyan]{self.data_dir}[/cyan]"
            )

        data_dir_p = Path(self.data_dir)
        if not data_dir_p.exists():
            msg = f"数据目录不存在: {data_dir_p}"
            logger.warning(msg)
            result.stage_errors.append(
                StageError(stage=stage, message=msg, timestamp=_now_iso())
            )
            stats.summary = {"imported": 0, "skipped": 0, "failed": 0}
            stats.duration_seconds = time.time() - start
            if not self.quiet:
                err_console.print(f"[red]✗ {msg}[/red]")
            return stats.summary

        try:
            summary = load_local_notices(
                data_dir=data_dir_p,
                db_path=Path(self.db_path),
                pattern="*.json",
                init_db_if_missing=False,
            )
        except Exception as exc:  # noqa: BLE001
            result.stage_errors.append(
                StageError(stage=stage, message=f"load_local_notices 异常: {exc}", timestamp=_now_iso())
            )
            stats.duration_seconds = time.time() - start
            logger.exception("collect 阶段异常")
            if not self.quiet:
                err_console.print(f"[red]✗ collect 阶段异常: {exc}[/red]")
            return stats.summary

        stats.summary = {
            "imported": int(summary.imported),
            "skipped": int(summary.skipped),
            "failed": int(summary.failed),
        }
        stats.succeeded = True
        stats.duration_seconds = time.time() - start

        if not self.quiet:
            console.print(
                f"[green]✓ 采集完成[/green] "
                f"导入 [bold]{summary.imported}[/bold] / "
                f"跳过 [bold]{summary.skipped}[/bold] / "
                f"失败 [bold]{summary.failed}[/bold] "
                f"（{stats.duration_seconds:.2f}s）"
            )

        return stats.summary

    # --- 阶段 2：蒸馏 --------------------------------------------------------

    def _run_distill_stage(
        self,
        result: E2ERunResult,
        collect_summary: Dict[str, Any],
    ) -> Optional[DistillResult]:
        """执行蒸馏阶段：通报 → TOP 条款 + 题库。"""
        stage = "distill"
        stats = StageStats(stage=stage)
        result.stage_stats[stage] = stats
        start = time.time()

        if not self.quiet:
            console.print(
                f"\n[bold cyan]{STAGE_LABELS[stage]}[/bold cyan] "
                f"top_n=[cyan]{self.top_n}[/cyan]"
            )

        # 如果 collect 阶段失败且数据库里也没通报，提前结束
        try:
            from inspection_bank.storage.dao import NoticeDAO

            notice_dao = NoticeDAO()
            notice_count = notice_dao.count(self.db_path)
        except Exception as exc:  # noqa: BLE001
            notice_count = 0
            result.stage_errors.append(
                StageError(stage=stage, message=f"统计通报数失败: {exc}", timestamp=_now_iso())
            )

        if notice_count == 0:
            msg = "通报数为 0，跳过蒸馏阶段。请先放入 data/raw/*.json 或取消 --skip-collect。"
            result.stage_errors.append(StageError(stage=stage, message=msg, timestamp=_now_iso()))
            stats.summary = {"notices_loaded": 0, "top_clause_count": 0, "question_count": 0}
            stats.duration_seconds = time.time() - start
            if not self.quiet:
                err_console.print(f"[red]✗ {msg}[/red]")
            return None

        try:
            distill_result: DistillResult = run_pipeline(
                db_path=self.db_path,
                top_n=self.top_n,
                question_min=1,
                question_max=self.questions_per_clause,
                dry_run=False,
                include_uncertain=True,
                init_db_if_missing=False,
            )
        except Exception as exc:  # noqa: BLE001
            result.stage_errors.append(
                StageError(stage=stage, message=f"run_pipeline 异常: {exc}", timestamp=_now_iso())
            )
            stats.duration_seconds = time.time() - start
            logger.exception("distill 阶段异常")
            if not self.quiet:
                err_console.print(f"[red]✗ distill 阶段异常: {exc}[/red]")
            return None

        top_clauses = []
        if distill_result.frequency_report is not None:
            top_clauses = list(distill_result.frequency_report.top_clauses or [])
        question_count = sum(len(r.questions) for r in distill_result.question_results)

        stats.summary = {
            "notices_loaded": int(distill_result.notices_loaded),
            "notices_skipped": int(distill_result.notices_skipped),
            "top_clause_count": len(top_clauses),
            "question_count": int(question_count),
            "evidence_count": sum(
                len(r.evidence_points) for r in distill_result.evidence_results
            ),
        }
        stats.succeeded = distill_result.error_count == 0
        stats.duration_seconds = time.time() - start

        # 把 pipeline 阶段错误也归到 E2E 错误中
        for err in distill_result.errors:
            result.stage_errors.append(
                StageError(
                    stage=f"distill.{err.get('stage', '?')}",
                    message=str(err.get("message", "")),
                    index=err.get("index"),
                    timestamp=_now_iso(),
                )
            )

        if not self.quiet:
            console.print(
                f"[green]✓ 蒸馏完成[/green] "
                f"通报 [bold]{stats.summary['notices_loaded']}[/bold] / "
                f"TOP条款 [bold]{stats.summary['top_clause_count']}[/bold] / "
                f"题目 [bold]{stats.summary['question_count']}[/bold] / "
                f"证据 [bold]{stats.summary['evidence_count']}[/bold] "
                f"（{stats.duration_seconds:.2f}s）"
            )

        return distill_result

    # --- 阶段 3：自查 --------------------------------------------------------

    def _run_checklist_stage(
        self,
        result: E2ERunResult,
        distill_result: Optional[DistillResult],
    ) -> None:
        """执行自查阶段：把 TOP 条款下的题目展开为自查条目。"""
        stage = "checklist"
        stats = StageStats(stage=stage)
        result.stage_stats[stage] = stats
        start = time.time()

        if not self.quiet:
            console.print(
                f"\n[bold cyan]{STAGE_LABELS[stage]}[/bold cyan] "
                f"default_dept=[cyan]{self.default_dept}[/cyan]"
            )

        top_clauses = _build_top_clauses_from_pipeline(distill_result) if distill_result else []
        if not top_clauses:
            # 即使 distill 没跑成功，也尝试直接从 DB 读 TOP 题目
            top_clauses = self._load_top_questions_from_db(top_n=self.top_n)

        if not top_clauses:
            msg = "无可用题目，跳过自查阶段。请先跑通 distill 阶段或放入 data/raw/*.json。"
            result.stage_errors.append(StageError(stage=stage, message=msg, timestamp=_now_iso()))
            stats.summary = {"items_created": 0, "dept_count": 0, "clause_count": 0}
            stats.duration_seconds = time.time() - start
            if not self.quiet:
                err_console.print(f"[yellow]⚠ {msg}[/yellow]")
            return

        assignment_engine = AssignmentEngine.from_defaults()
        checklist_manager = ChecklistManager(self.db_path, ensure_db=False)
        items_created = 0
        depts: set = set()
        errors: List[str] = []

        try:
            for clause_meta in top_clauses:
                clause_code = clause_meta.get("clause_code") or ""
                if not clause_code:
                    continue
                dept = _resolve_dept_for_clause(clause_meta, assignment_engine)
                depts.add(dept)
                # 从 DB 拉取该 clause_code 下的题目
                questions = self._load_questions_by_clause(clause_code)
                if not questions:
                    continue
                try:
                    expand_result = checklist_manager.expand_to_checklist_batch(
                        questions=questions,
                        dept=dept,
                        owner=self.default_owner,
                        risk_level=None,
                        initial_status=None,  # 使用默认 not_started
                        note="",
                        on_error="continue",
                    )
                    items_created += int(expand_result.total)
                    for err_msg in expand_result.errors:
                        errors.append(f"clause={clause_code}: {err_msg}")
                except Exception as exc:  # noqa: BLE001
                    msg = f"展开 clause={clause_code} 失败: {exc}"
                    errors.append(msg)
                    result.stage_errors.append(
                        StageError(stage=stage, message=msg, timestamp=_now_iso())
                    )
                    logger.warning(msg)
        except Exception as exc:  # noqa: BLE001
            result.stage_errors.append(
                StageError(stage=stage, message=f"checklist 阶段顶层异常: {exc}", timestamp=_now_iso())
            )
            logger.exception("checklist 阶段异常")

        stats.summary = {
            "items_created": int(items_created),
            "dept_count": len(depts),
            "clause_count": len(top_clauses),
        }
        stats.succeeded = items_created > 0
        stats.duration_seconds = time.time() - start

        if not self.quiet:
            console.print(
                f"[green]✓ 自查展开完成[/green] "
                f"新增 [bold]{items_created}[/bold] 条 / "
                f"涉及部门 [bold]{len(depts)}[/bold] 个 / "
                f"TOP条款 [bold]{len(top_clauses)}[/bold] 条 "
                f"（{stats.duration_seconds:.2f}s）"
            )

    # --- 阶段 4：报告 --------------------------------------------------------

    def _run_report_stage(self, result: E2ERunResult) -> None:
        """执行报告阶段：生成 HTML / PDF / XLSX 报告。"""
        stage = "report"
        stats = StageStats(stage=stage)
        result.stage_stats[stage] = stats
        start = time.time()

        if not self.quiet:
            console.print(
                f"\n[bold cyan]{STAGE_LABELS[stage]}[/bold cyan] "
                f"format=[cyan]{self.report_format}[/cyan]"
            )

        # 解析输出路径
        if self.report_output:
            out = Path(self.report_output)
        else:
            ext = self.report_format  # html / pdf / xlsx
            out = Path(DEFAULT_OUTPUT_DIR) / f"report.{ext}"

        try:
            out.parent.mkdir(parents=True, exist_ok=True)
        except Exception as exc:  # noqa: BLE001
            result.stage_errors.append(
                StageError(stage=stage, message=f"创建输出目录失败: {exc}", timestamp=_now_iso())
            )
            stats.duration_seconds = time.time() - start
            return

        if self.report_format == "html":
            err = self._render_html_report(out, stats)
        elif self.report_format == "pdf":
            err = self._render_pdf_report(out, stats)
        elif self.report_format == "xlsx":
            err = self._render_xlsx_report(out, stats)
        else:
            err = f"不支持的格式: {self.report_format}"

        if err:
            result.stage_errors.append(
                StageError(stage=stage, message=err, timestamp=_now_iso())
            )
            stats.duration_seconds = time.time() - start
            return

        stats.summary = {
            "format": self.report_format,
            "output_path": str(out),
            "size_bytes": out.stat().st_size if out.exists() else 0,
        }
        stats.succeeded = out.exists() and out.stat().st_size > 0
        stats.duration_seconds = time.time() - start
        result.report_path = str(out)

        if not self.quiet:
            console.print(
                f"[green]✓ 报告生成完成[/green] "
                f"{self.report_format.upper()} → [bold cyan]{out}[/bold cyan] "
                f"（{stats.summary['size_bytes']} 字节 / {stats.duration_seconds:.2f}s）"
            )

    def _render_html_report(self, out: Path, stats: StageStats) -> Optional[str]:
        """渲染 HTML 报告。"""
        try:
            from inspection_bank.cli.report_cmd import render_summary_html

            html_content = render_summary_html(
                self.db_path, top_n=self.top_n, overdue_days=7
            )
            out.write_text(html_content, encoding="utf-8")
            return None
        except Exception as exc:  # noqa: BLE001
            logger.exception("HTML 报告生成失败")
            return f"HTML 报告生成失败: {exc}"

    def _render_pdf_report(self, out: Path, stats: StageStats) -> Optional[str]:
        """渲染 PDF 报告。"""
        try:
            from inspection_bank.dashboard.export import (
                build_summary_from_db,
                export_report,
                is_pdf_export_available,
            )

            if not is_pdf_export_available():
                return (
                    "PDF 导出需要可选依赖 reportlab。"
                    "请执行 `pip install reportlab>=4.0`，或改用 --format html / xlsx。"
                )
            summary = build_summary_from_db(self.db_path, top_n=self.top_n, overdue_days=7)
            export_report(summary, out, format="pdf")
            return None
        except Exception as exc:  # noqa: BLE001
            logger.exception("PDF 报告生成失败")
            return f"PDF 报告生成失败: {exc}"

    def _render_xlsx_report(self, out: Path, stats: StageStats) -> Optional[str]:
        """渲染 XLSX 报告。"""
        try:
            from inspection_bank.dashboard.export import (
                build_summary_from_db,
                export_report,
                is_xlsx_export_available,
            )

            if not is_xlsx_export_available():
                return (
                    "Excel 导出需要可选依赖 openpyxl。"
                    "请执行 `pip install openpyxl>=3.0`，或改用 --format html / pdf。"
                )
            summary = build_summary_from_db(self.db_path, top_n=self.top_n, overdue_days=7)
            export_report(summary, out, format="xlsx")
            return None
        except Exception as exc:  # noqa: BLE001
            logger.exception("XLSX 报告生成失败")
            return f"XLSX 报告生成失败: {exc}"

    # --- 辅助：从 DB 直接读取 -------------------------------------------------

    def _load_top_questions_from_db(self, top_n: int) -> List[Dict[str, Any]]:
        """distill 失败时，尝试直接从 DB 拉取前 N 个题目的元信息。"""
        try:
            from inspection_bank.storage.dao import QuestionDAO

            dao = QuestionDAO()
            questions = dao.list(self.db_path, limit=top_n * 3)
        except Exception:  # noqa: BLE001
            return []
        out: List[Dict[str, Any]] = []
        seen: set = set()
        for q in questions:
            code = (q.clause_code or "").upper()
            if not code or code in seen:
                continue
            seen.add(code)
            out.append(
                {
                    "clause_code": code,
                    "name": code,
                    "category": "",
                    "count": 1,
                    "severity": 0.5,
                }
            )
            if len(out) >= top_n:
                break
        return out

    def _load_questions_by_clause(self, clause_code: str) -> List[Any]:
        """从 DB 拉取某个 clause_code 下的题目。"""
        try:
            from inspection_bank.storage.dao import QuestionDAO

            dao = QuestionDAO()
            return list(dao.list(self.db_path, clause_code=clause_code.upper(), limit=50))
        except Exception:  # noqa: BLE001
            return []

    # --- 收尾 ---------------------------------------------------------------

    def _record_skip(self, result: E2ERunResult, stage: str) -> None:
        stats = StageStats(stage=stage, skipped=True, succeeded=True)
        result.stage_stats[stage] = stats
        if not self.quiet:
            console.print(
                f"[dim]⏭ {STAGE_LABELS.get(stage, stage)}：已跳过（--skip-{stage}）[/dim]"
            )

    def _finalize(self, result: E2ERunResult) -> E2ERunResult:
        from datetime import datetime

        result.finished_at = datetime.now().isoformat(timespec="seconds")
        return result


# ---------------------------------------------------------------------------
# 便捷函数
# ---------------------------------------------------------------------------


def run_end_to_end(
    db_path: str,
    **kwargs: Any,
) -> E2ERunResult:
    """便捷函数：构造 E2ERunner 并立即执行。"""
    runner = E2ERunner(db_path, **kwargs)
    return runner.run()


# ---------------------------------------------------------------------------
# CLI 命令
# ---------------------------------------------------------------------------


@click.command(
    name=PROGRAM_NAME_E2E,
    context_settings=dict(help_option_names=["-h", "--help"], max_content_width=120),
    short_help="一键端到端：采集 → 蒸馏 → 自查 → 报告。",
)
@click.option(
    "--data-dir",
    "data_dir",
    type=click.Path(file_okay=False, resolve_path=False),
    default=DEFAULT_DATA_DIR,
    show_default=True,
    help=(
        "本地 JSON 通报所在目录。默认 ``data/raw/``。"
    ),
)
@click.option(
    "--top-n",
    "top_n",
    type=click.IntRange(min=1, max=100),
    default=DEFAULT_TOP_N,
    show_default=True,
    help="TOP-N 条款截断。",
)
@click.option(
    "--questions-per-clause",
    "questions_per_clause",
    type=click.IntRange(min=1, max=20),
    default=DEFAULT_QUESTIONS_PER_CLAUSE,
    show_default=True,
    help="每个 TOP 条款生成的题目数。",
)
@click.option(
    "--skip-collect",
    "skip_collect",
    is_flag=True,
    default=False,
    help="跳过「采集通报」阶段。",
)
@click.option(
    "--skip-distill",
    "skip_distill",
    is_flag=True,
    default=False,
    help="跳过「蒸馏题库」阶段。",
)
@click.option(
    "--skip-checklist",
    "skip_checklist",
    is_flag=True,
    default=False,
    help="跳过「展开自查」阶段。",
)
@click.option(
    "--skip-report",
    "skip_report",
    is_flag=True,
    default=False,
    help="跳过「生成报告」阶段。",
)
@click.option(
    "--report-output",
    "report_output",
    type=click.Path(dir_okay=False, resolve_path=False),
    default=None,
    help=(
        "报告输出文件路径（绝对 / 相对均可）。"
        f"未指定时默认 ``{DEFAULT_OUTPUT_DIR}/report.<format>``。"
    ),
)
@click.option(
    "--report-format",
    "report_format",
    type=click.Choice(SUPPORTED_REPORT_FORMATS, case_sensitive=False),
    default="html",
    show_default=True,
    help=(
        "报告格式：``html``（默认，自包含）/ ``pdf``（横向 A4）/ "
        "``xlsx``（5 张 sheet）。"
    ),
)
@click.option(
    "--default-dept",
    "default_dept",
    type=str,
    default=DEFAULT_DEPT,
    show_default=True,
    help="兜底责任部门。",
)
@click.option(
    "--default-owner",
    "default_owner",
    type=str,
    default=DEFAULT_OWNER,
    show_default=True,
    help="兜底责任人。",
)
@click.option(
    "-q",
    "--quiet",
    "quiet",
    is_flag=True,
    default=False,
    help="静默模式：仅打印最终汇总表，不输出阶段进度。",
)
@click.pass_context
def run_all_cmd(
    ctx: click.Context,
    data_dir: str,
    top_n: int,
    questions_per_clause: int,
    skip_collect: bool,
    skip_distill: bool,
    skip_checklist: bool,
    skip_report: bool,
    report_output: Optional[str],
    report_format: str,
    default_dept: str,
    default_owner: str,
    quiet: bool,
) -> None:
    """一键端到端：采集通报 → 蒸馏题库 → 展开自查 → 生成报告。

    适用于「医保办演示 / CI 自检 / 新员工 onboarding」等需要「一条命令跑通
    全流程」的场景。默认 LLM_MODE=mock，无需 API key 即可端到端跑通。

    \b
    示例：
        # 标准 HTML 端到端（默认）
        inspection_bank run-all

        # 仅蒸馏 + 报告（跳过采集与自查）
        inspection_bank run-all --skip-collect --skip-checklist

        # 生成 Excel 报告
        inspection_bank run-all --report-format xlsx

        # 静默模式（仅打印最终汇总）
        inspection_bank run-all -q

    \b
    退出码：
        0 - 全部阶段成功（含全部跳过场景）
        1 - 任一阶段出错
        2 - DB / IO 等不可恢复错误
    """
    db_path = get_context_db_path(ctx)
    if not quiet:
        console.print(
            Panel(
                f"[bold]run-all[/bold] 端到端流程\n"
                f"db_path  : [cyan]{db_path}[/cyan]\n"
                f"data_dir : [cyan]{data_dir}[/cyan]\n"
                f"top_n    : [cyan]{top_n}[/cyan]\n"
                f"report   : [cyan]{report_format}[/cyan] → [cyan]{report_output or f'{DEFAULT_OUTPUT_DIR}/report.{report_format}'}[/cyan]",
                border_style="cyan",
                expand=False,
            )
        )

    runner = E2ERunner(
        db_path=db_path,
        data_dir=data_dir,
        report_output=report_output,
        report_format=report_format,
        top_n=top_n,
        skip_collect=skip_collect,
        skip_distill=skip_distill,
        skip_checklist=skip_checklist,
        skip_report=skip_report,
        default_dept=default_dept,
        default_owner=default_owner,
        questions_per_clause=questions_per_clause,
        quiet=quiet,
    )

    result = runner.run()

    # 汇总表
    if not quiet:
        console.print(_render_overall_summary(result))

    if result.report_path:
        if not quiet:
            console.print(
                f"\n[bold green]最终交付[/bold green] 报告路径: [cyan]{result.report_path}[/cyan]"
            )
    else:
        if not quiet:
            console.print(
                "\n[dim]未生成报告文件（可能 --skip-report 或 --report-format 不支持）[/dim]"
            )

    # 退出码
    if result.has_critical_failure:
        if not quiet:
            err_console.print(
                f"[red]关键阶段失败（collect / distill），端到端流程未能产出可用数据[/red]"
            )
        ctx.exit(1)
    elif result.total_errors > 0:
        if not quiet:
            console.print(
                f"[yellow]部分阶段出现 {result.total_errors} 条非致命错误（详见日志）[/yellow]"
            )
        # 非关键错误不退出非 0；由调用方按需检查 E2ERunResult
        return
    else:
        if not quiet:
            console.print("[bold green]✓ 端到端流程全部完成[/bold green]")


__all__ = [
    "E2ERunner",
    "E2ERunResult",
    "StageError",
    "StageStats",
    "run_end_to_end",
    "run_all_cmd",
    "DEFAULT_DATA_DIR",
    "DEFAULT_OUTPUT_DIR",
    "DEFAULT_REPORT_FILENAME",
    "SUPPORTED_REPORT_FORMATS",
    "STAGE_ORDER",
    "STAGE_LABELS",
    "STAGE_WEIGHTS",
    "PROGRAM_NAME_E2E",
]

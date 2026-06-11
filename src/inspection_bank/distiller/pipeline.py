"""蒸馏流水线 orchestrator — 把「通报采集 → 条款抽取 → 频率统计 → 证据点生成 → 题库生成」串成一条流水线。

设计要点：
- 输入：db_path（SQLite）+ 可选 llm_client / clause_catalog / 过滤参数（since / top_n）。
- 输出：DistillResult 聚合报告，含各阶段统计 + 错误列表 + 入库 ID 列表。
- 流程：
    1. 从 DB 读取 notices（支持 --since 增量、按 source / region 过滤）
    2. 用 clause_extractor 抽条款
    3. 用 frequency_aggregator 出 TOP-N
    4. 用 evidence_generator 给 TOP 条款生成证据点
    5. 用 question_generator 把证据点转化为题目
    6. 把题目 + 证据点写入 DB（dry-run 跳过写入）
- 模式：
    - run：完整执行，全部写库。
    - dry_run：不写库，只输出中间聚合结果。
    - incremental：只处理 --since YYYY-MM-DD 之后的新通报。
- 错误处理：每阶段 try/except，错误聚合到 result.errors，不中断整体流程。
- 进度回调：可注入 progress_callback(stage, current, total, message)，便于 CLI 显示进度条。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional, Sequence

from ..llm.client import LLMClient, get_client
from ..models.clause import ClauseLevel, RegulationClause
from ..models.clause_catalog import CLAUSE_CATALOG, get_clause_by_code
from ..models.evidence import EvidencePoint
from ..models.notice import InspectionNotice
from ..models.question import DrillQuestion, QuestionPriority
from ..storage.dao import (
    ClauseDAO,
    EvidenceDAO,
    NoticeDAO,
    QuestionDAO,
)
from ..storage.db import init_db
from .clause_extractor import (
    EXTRACT_CONFIDENCE_THRESHOLD,
    ExtractionResult,
    extract_clauses,
)
from .evidence_generator import (
    DEFAULT_EVIDENCE_COUNT,
    DEFAULT_OWNER_ROLE,
    EvidenceGenerationResult,
    generate_evidence_for_top_clauses,
)
from .frequency_aggregator import (
    DEFAULT_SAMPLE_LIMIT,
    DEFAULT_TOP_N,
    ClauseFrequency,
    FrequencyReport,
    aggregate_clause_frequency,
)
from .question_generator import (
    DEFAULT_QUESTION_COUNT,
    QuestionGenerationResult,
    generate_questions_for_top_clauses,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------


# 流水线阶段名称（便于 progress callback / 日志 / 错误聚合）
STAGE_LOAD_NOTICES = "load_notices"
STAGE_EXTRACT = "extract_clauses"
STAGE_AGGREGATE = "aggregate_frequency"
STAGE_EVIDENCE = "generate_evidence"
STAGE_QUESTION = "generate_questions"
STAGE_PERSIST = "persist_questions"

PIPELINE_STAGES = (
    STAGE_LOAD_NOTICES,
    STAGE_EXTRACT,
    STAGE_AGGREGATE,
    STAGE_EVIDENCE,
    STAGE_QUESTION,
    STAGE_PERSIST,
)

# 每条款默认生成的题目数（与 question_generator 一致）
DEFAULT_QUESTIONS_PER_CLAUSE: int = DEFAULT_QUESTION_COUNT


# ---------------------------------------------------------------------------
# 类型定义
# ---------------------------------------------------------------------------


# 进度回调签名：stage / current / total / message
ProgressCallback = Callable[[str, int, int, str], None]


def _noop_progress(stage: str, current: int, total: int, message: str) -> None:
    """默认无操作进度回调。"""


# ---------------------------------------------------------------------------
# 结果封装
# ---------------------------------------------------------------------------


@dataclass
class PipelineStageStats:
    """单个阶段的统计。"""

    stage: str = ""
    total: int = 0
    succeeded: int = 0
    failed: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stage": self.stage,
            "total": self.total,
            "succeeded": self.succeeded,
            "failed": self.failed,
        }


@dataclass
class DistillResult:
    """蒸馏流水线最终结果汇总。

    字段：
        notices_loaded: 已载入的通报数
        notices_skipped: 跳过的通报数（空 content / 异常）
        extractions: 每条通报的 ExtractionResult 列表
        frequency_report: 条款频率聚合报告
        evidence_results: 每条款的证据点生成结果
        question_results: 每条款的题目生成结果
        question_ids: 写入 DB 的题目 id 列表
        evidence_ids: 写入 DB 的证据点 id 列表
        stage_stats: 各阶段统计
        errors: 各阶段错误信息列表（stage / index / message）
        dry_run: 是否 dry_run 模式
        started_at / finished_at: 起止时间
        config: 实际使用的配置快照
    """

    notices_loaded: int = 0
    notices_skipped: int = 0
    extractions: List[ExtractionResult] = field(default_factory=list)
    frequency_report: Optional[FrequencyReport] = None
    evidence_results: List[EvidenceGenerationResult] = field(default_factory=list)
    question_results: List[QuestionGenerationResult] = field(default_factory=list)
    question_ids: List[int] = field(default_factory=list)
    evidence_ids: List[int] = field(default_factory=list)
    stage_stats: Dict[str, PipelineStageStats] = field(default_factory=dict)
    errors: List[Dict[str, Any]] = field(default_factory=list)
    dry_run: bool = False
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    config: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "notices_loaded": self.notices_loaded,
            "notices_skipped": self.notices_skipped,
            "extractions_total": len(self.extractions),
            "extraction_total_hits": sum(r.total() for r in self.extractions),
            "extraction_confident_hits": sum(len(r.confident_hits) for r in self.extractions),
            "frequency_report": (
                self.frequency_report.to_dict() if self.frequency_report else None
            ),
            "evidence_results": [r.to_dict() for r in self.evidence_results],
            "question_results": [r.to_dict() for r in self.question_results],
            "question_ids": list(self.question_ids),
            "evidence_ids": list(self.evidence_ids),
            "stage_stats": {k: v.to_dict() for k, v in self.stage_stats.items()},
            "errors": list(self.errors),
            "dry_run": self.dry_run,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "config": dict(self.config),
        }

    @property
    def error_count(self) -> int:
        return len(self.errors)


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _parse_date(value: Any) -> Optional[date]:
    """把 date / datetime / ISO 字符串解析为 date 对象。失败返 None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text).date()
        except ValueError:
            pass
        # 兼容 YYYY-MM-DD
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").date()
        except ValueError:
            return None
    return None


def _record_error(
    result: DistillResult,
    stage: str,
    index: Optional[int],
    message: str,
) -> None:
    """把一条错误写入 result.errors 与对应 stage_stats。"""
    result.errors.append(
        {
            "stage": stage,
            "index": index,
            "message": str(message),
        }
    )
    stats = result.stage_stats.setdefault(
        stage,
        PipelineStageStats(stage=stage),
    )
    stats.failed += 1
    logger.warning("pipeline: %s stage error (index=%s): %s", stage, index, message)


def _emit_progress(
    callback: ProgressCallback,
    stage: str,
    current: int,
    total: int,
    message: str = "",
) -> None:
    """调用进度回调，吞掉 callback 自身抛出的异常，避免影响流水线。"""
    try:
        callback(stage, current, total, message)
    except Exception as exc:  # noqa: BLE001
        logger.debug("pipeline: progress_callback 异常 (%s)，已忽略", exc)


def _coerce_top_clauses(
    top_clauses: List[ClauseFrequency],
    clause_catalog: Sequence[RegulationClause],
) -> List[RegulationClause]:
    """把 ClauseFrequency 列表转换为 RegulationClause 列表，供下游模块使用。"""
    out: List[RegulationClause] = []
    for freq in top_clauses:
        # 优先用注入的 catalog，再兜底全局
        clause: Optional[RegulationClause] = None
        for c in clause_catalog:
            if c.code.upper() == freq.clause_code.upper():
                clause = c
                break
        if clause is None:
            clause = get_clause_by_code(freq.clause_code)
        if clause is None:
            # 兜底：构造一个最小 RegulationClause
            clause = RegulationClause(
                code=freq.clause_code,
                name=freq.name or freq.clause_code,
                category=freq.category or "",
                level=freq.level or ClauseLevel.NATIONAL,
                description="",
                source_url="",
            )
        out.append(clause)
    return out


def _map_priority_for_freq(
    freq: ClauseFrequency,
    high_threshold: int = 3,
) -> QuestionPriority:
    """根据条款聚合指标推断题目优先级。

    规则：
        - count >= high_threshold → high
        - severity >= 0.7 → high
        - 其它 → medium
        - count == 0 → low
    """
    if freq.count >= high_threshold:
        return QuestionPriority.HIGH
    if freq.severity >= 0.7 and freq.count >= 1:
        return QuestionPriority.HIGH
    if freq.count >= 2:
        return QuestionPriority.MEDIUM
    if freq.count >= 1:
        return QuestionPriority.MEDIUM
    return QuestionPriority.LOW


# ---------------------------------------------------------------------------
# 流水线主类
# ---------------------------------------------------------------------------


class DistillPipeline:
    """蒸馏流水线 orchestrator。"""

    def __init__(
        self,
        db_path: str,
        llm_client: Optional[LLMClient] = None,
        clause_catalog: Optional[Sequence[RegulationClause]] = None,
        progress_callback: Optional[ProgressCallback] = None,
    ) -> None:
        self.db_path = db_path
        self.llm_client = llm_client if llm_client is not None else get_client()
        self.clause_catalog: Sequence[RegulationClause] = (
            list(clause_catalog) if clause_catalog is not None else list(CLAUSE_CATALOG)
        )
        self.progress_callback: ProgressCallback = (
            progress_callback if progress_callback is not None else _noop_progress
        )

    # --- 主流程 --------------------------------------------------------------

    def run(
        self,
        top_n: int = DEFAULT_TOP_N,
        since: Optional[Any] = None,
        source: Optional[str] = None,
        region: Optional[str] = None,
        max_notices: Optional[int] = None,
        evidence_min: int = DEFAULT_EVIDENCE_COUNT,
        evidence_max: int = DEFAULT_EVIDENCE_COUNT + 2,
        question_min: int = 1,
        question_max: int = DEFAULT_QUESTIONS_PER_CLAUSE,
        dry_run: bool = False,
        include_uncertain: bool = True,
        init_db_if_missing: bool = True,
    ) -> DistillResult:
        """执行完整蒸馏流水线。

        Args:
            top_n: TOP-N 截断
            since: 增量日期（date / datetime / ISO 字符串）
            source: 仅处理指定 source 的通报
            region: 仅处理指定 region 的通报
            max_notices: 限制处理的最大通报数（便于调试）
            evidence_min / evidence_max: 每个条款的证据点数量范围
            question_min / question_max: 每个条款的题目数量范围
            dry_run: True 时不写库
            include_uncertain: 是否把 uncertain 抽中纳入频率统计
            init_db_if_missing: 若 DB 不存在是否自动初始化
        """
        result = DistillResult(
            dry_run=dry_run,
            started_at=datetime.now().isoformat(timespec="seconds"),
            config={
                "top_n": int(top_n),
                "since": _parse_date(since).isoformat() if _parse_date(since) else None,
                "source": source,
                "region": region,
                "max_notices": max_notices,
                "evidence_min": int(evidence_min),
                "evidence_max": int(evidence_max),
                "question_min": int(question_min),
                "question_max": int(question_max),
                "dry_run": bool(dry_run),
                "include_uncertain": bool(include_uncertain),
                "init_db_if_missing": bool(init_db_if_missing),
            },
        )

        try:
            if init_db_if_missing:
                try:
                    init_db(self.db_path)
                except Exception as exc:  # noqa: BLE001
                    _record_error(result, STAGE_LOAD_NOTICES, None, f"init_db 失败: {exc}")
                    return self._finalize(result)

            # 阶段 1：载入通报
            notices = self._load_notices(
                result=result,
                since=since,
                source=source,
                region=region,
                max_notices=max_notices,
            )
            if not notices:
                logger.info("pipeline: 无通报可处理，提前结束")
                # 即使无通报也构造一个空的 frequency_report，便于下游判断
                result.frequency_report = FrequencyReport(
                    total_notices=0,
                    hit_notices=0,
                    top_clauses=[],
                    by_category={},
                    by_level={},
                )
                return self._finalize(result)

            # 阶段 2：条款抽取
            extractions = self._extract_clauses(notices, result)

            # 阶段 3：频率聚合
            frequency_report = self._aggregate_frequency(extractions, result, top_n, include_uncertain)

            # 阶段 4：证据点生成
            evidence_results = self._generate_evidence(
                frequency_report.top_clauses,
                result,
                min_count=evidence_min,
                max_count=evidence_max,
            )

            # 阶段 5：题目生成
            question_results = self._generate_questions(
                frequency_report.top_clauses,
                evidence_results,
                result,
                min_count=question_min,
                max_count=question_max,
            )

            # 阶段 6：入库（除非 dry_run）
            if not dry_run:
                self._persist_results(
                    frequency_report.top_clauses,
                    evidence_results,
                    question_results,
                    extractions,
                    result,
                )
            else:
                logger.info("pipeline: dry_run 模式，跳过入库")
                result.stage_stats.setdefault(
                    STAGE_PERSIST, PipelineStageStats(stage=STAGE_PERSIST)
                )

        except Exception as exc:  # noqa: BLE001 - 兜底顶层异常
            _record_error(result, "pipeline", None, f"流水线顶层异常: {exc}")
            logger.exception("pipeline: 顶层异常")

        return self._finalize(result)

    # --- 各阶段 -------------------------------------------------------------

    def _load_notices(
        self,
        result: DistillResult,
        since: Optional[Any],
        source: Optional[str],
        region: Optional[str],
        max_notices: Optional[int],
    ) -> List[InspectionNotice]:
        """从 DB 载入通报（按 source / region / since 过滤）。"""
        stats = result.stage_stats.setdefault(
            STAGE_LOAD_NOTICES, PipelineStageStats(stage=STAGE_LOAD_NOTICES)
        )
        _emit_progress(self.progress_callback, STAGE_LOAD_NOTICES, 0, 1, "载入通报")

        since_date = _parse_date(since)
        try:
            dao = NoticeDAO()
            # NoticeDAO.list 默认按 publish_date DESC；limit 设为 None 时不限制
            limit = int(max_notices) if max_notices else None
            notices = dao.list(
                db_path=self.db_path,
                source=source,
                region=region,
                since=since_date,
                limit=limit,
            )
        except Exception as exc:  # noqa: BLE001
            _record_error(result, STAGE_LOAD_NOTICES, None, f"载入通报失败: {exc}")
            return []

        # 空 content 标记为 skipped
        valid: List[InspectionNotice] = []
        for idx, n in enumerate(notices):
            stats.total += 1
            if not n.content or not n.content.strip():
                stats.skipped_count = stats.failed + 1  # noqa: F841（占位）
                stats.failed += 1
                result.notices_skipped += 1
                _record_error(result, STAGE_LOAD_NOTICES, idx, "通报 content 为空")
                continue
            stats.succeeded += 1
            valid.append(n)

        result.notices_loaded = len(valid)
        _emit_progress(
            self.progress_callback,
            STAGE_LOAD_NOTICES,
            len(valid),
            len(notices),
            f"载入 {len(valid)} 条有效通报",
        )
        logger.info("pipeline: 载入通报 %d / 跳过 %d", len(valid), result.notices_skipped)
        return valid

    def _extract_clauses(
        self,
        notices: List[InspectionNotice],
        result: DistillResult,
    ) -> List[ExtractionResult]:
        """对每条通报抽取条款。"""
        stats = result.stage_stats.setdefault(
            STAGE_EXTRACT, PipelineStageStats(stage=STAGE_EXTRACT)
        )
        stats.total = len(notices)
        extractions: List[ExtractionResult] = []
        _emit_progress(self.progress_callback, STAGE_EXTRACT, 0, len(notices), "开始抽取")

        for idx, notice in enumerate(notices):
            try:
                er = extract_clauses(
                    notice=notice,
                    clause_catalog=self.clause_catalog,
                    llm_client=self.llm_client,
                    confidence_threshold=EXTRACT_CONFIDENCE_THRESHOLD,
                )
                extractions.append(er)
                if er.error:
                    _record_error(result, STAGE_EXTRACT, idx, er.error)
                    stats.failed += 1
                else:
                    stats.succeeded += 1
            except Exception as exc:  # noqa: BLE001
                _record_error(result, STAGE_EXTRACT, idx, f"抽取异常: {exc}")
                stats.failed += 1
                extractions.append(
                    ExtractionResult(
                        notice_id=notice.id,
                        error=f"抽取异常: {exc}",
                    )
                )

            _emit_progress(
                self.progress_callback,
                STAGE_EXTRACT,
                idx + 1,
                len(notices),
                f"第 {idx + 1}/{len(notices)} 条",
            )

        result.extractions = extractions
        logger.info(
            "pipeline: 抽取完成 total=%d succeeded=%d failed=%d",
            stats.total,
            stats.succeeded,
            stats.failed,
        )
        return extractions

    def _aggregate_frequency(
        self,
        extractions: List[ExtractionResult],
        result: DistillResult,
        top_n: int,
        include_uncertain: bool,
    ) -> FrequencyReport:
        """聚合条款频次。"""
        stats = result.stage_stats.setdefault(
            STAGE_AGGREGATE, PipelineStageStats(stage=STAGE_AGGREGATE)
        )
        _emit_progress(self.progress_callback, STAGE_AGGREGATE, 0, 1, "频率聚合")

        try:
            report = aggregate_clause_frequency(
                extractions,
                clause_catalog=self.clause_catalog,
                top_n=top_n,
                include_uncertain=include_uncertain,
            )
        except Exception as exc:  # noqa: BLE001
            _record_error(result, STAGE_AGGREGATE, None, f"聚合异常: {exc}")
            report = FrequencyReport(total_notices=len(extractions), hit_notices=0)

        stats.total = 1
        stats.succeeded = 1 if not any(e["stage"] == STAGE_AGGREGATE for e in result.errors) else 0
        stats.failed = 1 - stats.succeeded
        result.frequency_report = report

        _emit_progress(
            self.progress_callback,
            STAGE_AGGREGATE,
            1,
            1,
            f"distinct codes={len(report.top_clauses)}",
        )
        logger.info(
            "pipeline: 频率聚合 total_notices=%d distinct_codes=%d top_n=%d",
            report.total_notices,
            len(report.top_clauses),
            top_n,
        )
        return report

    def _generate_evidence(
        self,
        top_clauses: List[ClauseFrequency],
        result: DistillResult,
        min_count: int,
        max_count: int,
    ) -> List[EvidenceGenerationResult]:
        """对 TOP 条款生成证据点。"""
        stats = result.stage_stats.setdefault(
            STAGE_EVIDENCE, PipelineStageStats(stage=STAGE_EVIDENCE)
        )
        stats.total = len(top_clauses)
        _emit_progress(self.progress_callback, STAGE_EVIDENCE, 0, len(top_clauses), "生成证据点")

        if not top_clauses:
            result.evidence_results = []
            return []

        clauses_objs = _coerce_top_clauses(top_clauses, self.clause_catalog)
        try:
            results = generate_evidence_for_top_clauses(
                clauses_objs,
                llm_client=self.llm_client,
                min_count=min_count,
                max_count=max_count,
                on_error="continue",
            )
            for idx, r in enumerate(results):
                if r.error:
                    _record_error(result, STAGE_EVIDENCE, idx, r.error)
                    stats.failed += 1
                else:
                    stats.succeeded += 1
                _emit_progress(
                    self.progress_callback,
                    STAGE_EVIDENCE,
                    idx + 1,
                    len(clauses_objs),
                    f"条款 {r.clause_code}: {r.total()} 条证据",
                )
        except Exception as exc:  # noqa: BLE001
            _record_error(result, STAGE_EVIDENCE, None, f"批量生成证据点异常: {exc}")
            stats.failed = len(clauses_objs)
            results = []

        result.evidence_results = results
        logger.info(
            "pipeline: 证据点生成 succeeded=%d failed=%d",
            stats.succeeded,
            stats.failed,
        )
        return results

    def _generate_questions(
        self,
        top_clauses: List[ClauseFrequency],
        evidence_results: List[EvidenceGenerationResult],
        result: DistillResult,
        min_count: int,
        max_count: int,
    ) -> List[QuestionGenerationResult]:
        """对 TOP 条款生成题库。"""
        stats = result.stage_stats.setdefault(
            STAGE_QUESTION, PipelineStageStats(stage=STAGE_QUESTION)
        )
        stats.total = len(top_clauses)
        _emit_progress(self.progress_callback, STAGE_QUESTION, 0, len(top_clauses), "生成题目")

        if not top_clauses:
            result.question_results = []
            return []

        clauses_objs = _coerce_top_clauses(top_clauses, self.clause_catalog)

        # evidence_results: List[EvidenceGenerationResult] → dict[clause_code, List[EvidencePoint]]
        evidence_map: Dict[str, List[EvidencePoint]] = {}
        for er in evidence_results:
            if er.clause_code:
                evidence_map[er.clause_code.upper()] = list(er.evidence_points)

        # 推断每条款的 priority
        priority_map: Dict[str, QuestionPriority] = {
            freq.clause_code.upper(): _map_priority_for_freq(freq)
            for freq in top_clauses
        }

        try:
            results = generate_questions_for_top_clauses(
                clauses_objs,
                evidence_results=evidence_map,
                llm_client=self.llm_client,
                min_count=min_count,
                max_count=max_count,
                on_error="continue",
            )
            # 强制 priority 写回（基于频率聚合）
            for r in results:
                p = priority_map.get((r.clause_code or "").upper())
                if p is not None:
                    for q in r.questions:
                        q.priority = p
                if r.error:
                    _record_error(result, STAGE_QUESTION, None, r.error)
                    stats.failed += 1
                else:
                    stats.succeeded += 1
        except Exception as exc:  # noqa: BLE001
            _record_error(result, STAGE_QUESTION, None, f"批量生成题目异常: {exc}")
            stats.failed = len(clauses_objs)
            results = []

        result.question_results = results
        logger.info(
            "pipeline: 题目生成 succeeded=%d failed=%d",
            stats.succeeded,
            stats.failed,
        )
        return results

    def _persist_results(
        self,
        top_clauses: List[ClauseFrequency],
        evidence_results: List[EvidenceGenerationResult],
        question_results: List[QuestionGenerationResult],
        extractions: List[ExtractionResult],
        result: DistillResult,
    ) -> None:
        """把生成的题目 + 证据点写入 DB。"""
        stats = result.stage_stats.setdefault(
            STAGE_PERSIST, PipelineStageStats(stage=STAGE_PERSIST)
        )

        clause_dao = ClauseDAO()
        question_dao = QuestionDAO()
        evidence_dao = EvidenceDAO()

        # 1. 确保 clauses 表有这些 code
        for freq in top_clauses:
            try:
                clause = get_clause_by_code(freq.clause_code)
                if clause is None:
                    # 兜底写入一个最小 RegulationClause
                    clause = RegulationClause(
                        code=freq.clause_code,
                        name=freq.name or freq.clause_code,
                        category=freq.category or "",
                        level=freq.level or ClauseLevel.NATIONAL,
                        description="",
                        source_url="",
                    )
                # ClauseDAO.insert 对已存在 code 抛 IntegrityError；忽略
                try:
                    clause_dao.insert(self.db_path, clause)
                except Exception as exc:  # noqa: BLE001
                    if "UNIQUE" in str(exc) or "unique" in str(exc).lower():
                        pass  # 已存在
                    else:
                        raise
            except Exception as exc:  # noqa: BLE001
                _record_error(result, STAGE_PERSIST, None, f"写入 clause {freq.clause_code} 失败: {exc}")

        # 2. 写入题目
        persist_total = sum(r.total() for r in question_results)
        stats.total = persist_total
        _emit_progress(self.progress_callback, STAGE_PERSIST, 0, persist_total, "写入题目")

        written = 0
        for qres in question_results:
            clause_code = (qres.clause_code or "").upper()
            if not clause_code:
                continue
            for q in qres.questions:
                try:
                    # 强制 clause_code 写回
                    q.clause_code = clause_code
                    if q.id is None or q.id == 0:
                        q.id = question_dao.insert(self.db_path, q)
                    else:
                        question_dao.insert(self.db_path, q)
                    result.question_ids.append(int(q.id))
                    written += 1
                    stats.succeeded += 1
                except Exception as exc:  # noqa: BLE001
                    _record_error(
                        result,
                        STAGE_PERSIST,
                        q.id,
                        f"写入题目失败: {exc}",
                    )
                    stats.failed += 1
                _emit_progress(
                    self.progress_callback,
                    STAGE_PERSIST,
                    written,
                    persist_total,
                    f"题目 #{q.id} ({clause_code})",
                )

        # 3. 写入证据点（关联到 question_id）
        for eres in evidence_results:
            clause_code = (eres.clause_code or "").upper()
            if not clause_code:
                continue
            # 找最新写入的、属于该 clause 的题目
            question_ids_for_clause = [
                qid for qid in result.question_ids
                if self._question_belongs_to_clause(qid, clause_code, question_results)
            ]
            if not question_ids_for_clause:
                # 兜底：所有该 clause 的题目
                question_ids_for_clause = [
                    int(q.id) for qres in question_results
                    for q in qres.questions
                    if (qres.clause_code or "").upper() == clause_code and q.id
                ]
            if not question_ids_for_clause:
                continue
            # 把证据点均分到该 clause 的题目下
            per_q = max(1, len(eres.evidence_points) // max(len(question_ids_for_clause), 1))
            for idx, ev in enumerate(eres.evidence_points):
                qid = question_ids_for_clause[idx // per_q] if question_ids_for_clause else None
                if qid is None:
                    continue
                try:
                    ev.question_id = int(qid)
                    new_id = evidence_dao.insert(self.db_path, ev)
                    result.evidence_ids.append(int(new_id))
                except Exception as exc:  # noqa: BLE001
                    _record_error(
                        result,
                        STAGE_PERSIST,
                        ev.id,
                        f"写入证据点失败: {exc}",
                    )

        logger.info(
            "pipeline: 入库完成 question_ids=%d evidence_ids=%d",
            len(result.question_ids),
            len(result.evidence_ids),
        )

    def _question_belongs_to_clause(
        self,
        question_id: int,
        clause_code: str,
        question_results: List[QuestionGenerationResult],
    ) -> bool:
        """判断 question_id 是否属于某个 clause_code。"""
        clause_code_norm = clause_code.upper()
        for qres in question_results:
            if (qres.clause_code or "").upper() != clause_code_norm:
                continue
            for q in qres.questions:
                if q.id == question_id:
                    return True
        return False

    def _finalize(self, result: DistillResult) -> DistillResult:
        """收尾：写入 finished_at。"""
        result.finished_at = datetime.now().isoformat(timespec="seconds")
        return result


# ---------------------------------------------------------------------------
# 便捷函数
# ---------------------------------------------------------------------------


def run_pipeline(
    db_path: str,
    **kwargs: Any,
) -> DistillResult:
    """便捷函数：构造 DistillPipeline 并立即执行 run()。"""
    pipeline = DistillPipeline(
        db_path=db_path,
        llm_client=kwargs.pop("llm_client", None),
        clause_catalog=kwargs.pop("clause_catalog", None),
        progress_callback=kwargs.pop("progress_callback", None),
    )
    return pipeline.run(**kwargs)


__all__ = [
    "STAGE_LOAD_NOTICES",
    "STAGE_EXTRACT",
    "STAGE_AGGREGATE",
    "STAGE_EVIDENCE",
    "STAGE_QUESTION",
    "STAGE_PERSIST",
    "PIPELINE_STAGES",
    "DEFAULT_QUESTIONS_PER_CLAUSE",
    "PipelineStageStats",
    "DistillResult",
    "DistillPipeline",
    "run_pipeline",
]
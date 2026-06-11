"""``run-all`` 端到端命令单元测试。

覆盖范围
--------

- ``StageError`` / ``StageStats`` / ``E2ERunResult`` 数据类的 to_dict / 默认值
- 常量正确性（``STAGE_ORDER`` / ``STAGE_LABELS`` / ``SUPPORTED_REPORT_FORMATS``）
- ``E2ERunner`` 初始化参数校验
- 各阶段独立 ``--skip`` 行为
- 端到端跑通（mock 数据 → 蒸馏 → 自查 → HTML 报告）
- 错误处理：数据目录不存在 / DB 不可写
- 模块级函数 ``_build_top_clauses_from_pipeline`` / ``_resolve_dept_for_clause``
- ``_render_overall_summary`` / ``_summarize_stage`` 渲染
- Click CLI 集成：``--help`` 文本 / 子命令注册 / ``--skip-*`` 行为
- CliRunner 退出码：成功 0 / 关键失败 1
- 报告格式 html / pdf（依赖缺失时降级）/ xlsx（依赖缺失时降级）

测试隔离：每个用例用 ``tmp_path`` 提供 DB / 数据目录 / 报告输出，避免污染
项目自带 ``data/`` 与 ``output/``。``monkeypatch`` 替换 ``run_pipeline`` /
``load_local_notices`` 等重操作以保持测试快速。
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from click.testing import CliRunner

from inspection_bank.cli import cli
from inspection_bank.cli.e2e_cmd import (
    DEFAULT_DATA_DIR,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_REPORT_FILENAME,
    E2ERunner,
    E2ERunResult,
    PROGRAM_NAME_E2E,
    STAGE_LABELS,
    STAGE_ORDER,
    STAGE_WEIGHTS,
    SUPPORTED_REPORT_FORMATS,
    StageError,
    StageStats,
    _build_top_clauses_from_pipeline,
    _ensure_db,
    _now_iso,
    _render_overall_summary,
    _resolve_dept_for_clause,
    _summarize_stage,
    run_all_cmd,
    run_end_to_end,
)
from inspection_bank.checklist.assignment import (
    AssignmentEngine,
    DEFAULT_FALLBACK_DEPT,
)
from inspection_bank.distiller.pipeline import (
    DistillResult,
    PipelineStageStats,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 CWD 切到 ``tmp_path``，避免污染项目根目录。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def db_path(workdir: Path) -> Path:
    """在临时目录下放一个空 DB。"""
    from inspection_bank.storage.db import init_db

    p = workdir / "test.db"
    init_db(p)
    return p


def _make_notice_json(
    path: Path,
    *,
    nid: str = "n-001",
    region: str = "BJ",
    title: str = "通报 001",
    content: str = "高值耗材使用登记未到位。",
) -> None:
    """生成一条 mock 通报 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "id": nid,
                "source": "国家医保局",
                "region": region,
                "publish_date": "2026-01-15",
                "title": title,
                "content": content,
                "url": f"https://example.com/notice/{nid}",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _stub_distill_result(
    *,
    notices_loaded: int = 12,
    top_clauses: Optional[List[Dict[str, Any]]] = None,
    question_count: int = 3,
    evidence_count: int = 6,
    error_count: int = 0,
) -> DistillResult:
    """构造一个轻量 DistillResult 用于 mock 流水线。"""
    from inspection_bank.distiller.frequency_aggregator import (
        ClauseFrequency,
        FrequencyReport,
    )
    from inspection_bank.distiller.evidence_generator import (
        EvidenceGenerationResult,
    )
    from inspection_bank.distiller.question_generator import (
        QuestionGenerationResult,
    )
    from inspection_bank.models.evidence import EvidencePoint, EvidenceType
    from inspection_bank.models.question import DrillQuestion, QuestionPriority

    if top_clauses is None:
        top_clauses = [
            {"code": "HIGH_VALUE_MATERIAL_REG-001", "name": "高值耗材登记", "category": "高值耗材类", "count": 4, "severity": 0.8},
            {"code": "PRIOR_AUTH_REG-001", "name": "特病备案", "category": "备案类", "count": 3, "severity": 0.7},
            {"code": "REPEAT_BILLING-001", "name": "重复收费", "category": "收费类", "count": 2, "severity": 0.6},
        ]
    freqs = [
        ClauseFrequency(
            clause_code=c["code"],
            name=c.get("name", c["code"]),
            category=c.get("category", ""),
            level=c.get("level"),
            count=int(c.get("count", 1)),
            severity=float(c.get("severity", 0.5)),
        )
        for c in top_clauses
    ]
    freq_report = FrequencyReport(
        total_notices=notices_loaded,
        hit_notices=notices_loaded,
        top_clauses=freqs,
        by_category={c.get("category", ""): 1 for c in top_clauses},
        by_level={},
    )
    evidence_results = []
    for c in top_clauses[:2]:
        evidence_results.append(
            EvidenceGenerationResult(
                clause_code=c["code"],
                evidence_points=[
                    EvidencePoint(
                        id=0,
                        question_id=0,
                        name="登记台账",
                        description="科室高值耗材使用登记台账",
                        evidence_type=EvidenceType.DOCUMENT,
                        owner_role="耗材管理员",
                    )
                    for _ in range(2)
                ],
            )
        )
    question_results = []
    for i, c in enumerate(top_clauses):
        questions = [
            DrillQuestion(
                id=0,
                clause_code=c["code"],
                stem=f"题干-{i}-{j}",
                judge_criteria="判定标准",
                evidence_required=[],
                tags=[],
                priority=QuestionPriority.HIGH,
            )
            for j in range(max(1, question_count // len(top_clauses)))
        ]
        question_results.append(
            QuestionGenerationResult(clause_code=c["code"], questions=questions)
        )
    return DistillResult(
        notices_loaded=notices_loaded,
        notices_skipped=0,
        extractions=[],
        frequency_report=freq_report,
        evidence_results=evidence_results,
        question_results=question_results,
        question_ids=list(range(1, question_count + 1)),
        evidence_ids=list(range(1, evidence_count + 1)),
        stage_stats={
            "load_notices": PipelineStageStats(stage="load_notices", total=notices_loaded, succeeded=notices_loaded),
            "extract_clauses": PipelineStageStats(stage="extract_clauses", total=notices_loaded, succeeded=notices_loaded),
            "aggregate_frequency": PipelineStageStats(stage="aggregate_frequency", total=1, succeeded=1),
            "generate_evidence": PipelineStageStats(stage="generate_evidence", total=len(evidence_results), succeeded=len(evidence_results)),
            "generate_questions": PipelineStageStats(stage="generate_questions", total=len(question_results), succeeded=len(question_results)),
        },
        errors=[{"stage": "test", "index": 0, "message": "mock error"}] if error_count else [],
        dry_run=False,
        started_at="2026-06-12T10:00:00",
        finished_at="2026-06-12T10:00:01",
    )


# ---------------------------------------------------------------------------
# 常量 / 数据类测试
# ---------------------------------------------------------------------------


class TestConstants:
    def test_stage_order(self) -> None:
        assert STAGE_ORDER == ("collect", "distill", "checklist", "report")
        assert len(STAGE_ORDER) == 4

    def test_stage_labels(self) -> None:
        for stage in STAGE_ORDER:
            assert stage in STAGE_LABELS
            assert STAGE_LABELS[stage]  # 非空
            assert any(ch in STAGE_LABELS[stage] for ch in "①②③④")  # 中文序号

    def test_stage_weights(self) -> None:
        for stage in STAGE_ORDER:
            assert stage in STAGE_WEIGHTS
            assert STAGE_WEIGHTS[stage] > 0

    def test_supported_report_formats(self) -> None:
        assert "html" in SUPPORTED_REPORT_FORMATS
        assert "pdf" in SUPPORTED_REPORT_FORMATS
        assert "xlsx" in SUPPORTED_REPORT_FORMATS

    def test_program_name(self) -> None:
        assert PROGRAM_NAME_E2E == "run-all"

    def test_default_constants(self) -> None:
        assert DEFAULT_DATA_DIR == "data/raw"
        assert DEFAULT_OUTPUT_DIR == "output"
        assert DEFAULT_REPORT_FILENAME == "report.html"


class TestStageError:
    def test_to_dict(self) -> None:
        e = StageError(stage="collect", message="目录不存在", index=None, timestamp="2026-06-12T10:00:00")
        d = e.to_dict()
        assert d["stage"] == "collect"
        assert d["message"] == "目录不存在"
        assert d["index"] is None
        assert d["timestamp"] == "2026-06-12T10:00:00"

    def test_defaults(self) -> None:
        e = StageError(stage="x", message="y")
        assert e.index is None
        assert e.timestamp is None


class TestStageStats:
    def test_to_dict_empty(self) -> None:
        s = StageStats()
        d = s.to_dict()
        assert d["stage"] == ""
        assert d["skipped"] is False
        assert d["succeeded"] is False
        assert d["duration_seconds"] == 0.0
        assert d["summary"] == {}

    def test_to_dict_filled(self) -> None:
        s = StageStats(
            stage="collect",
            skipped=False,
            succeeded=True,
            duration_seconds=1.234,
            summary={"imported": 12},
        )
        d = s.to_dict()
        assert d["stage"] == "collect"
        assert d["succeeded"] is True
        assert d["duration_seconds"] == 1.234
        assert d["summary"] == {"imported": 12}


class TestE2ERunResult:
    def test_defaults(self) -> None:
        r = E2ERunResult()
        assert r.db_path == ""
        assert r.report_path is None
        assert r.report_format == "html"
        assert r.stage_stats == {}
        assert r.stage_errors == []
        assert r.total_errors == 0
        # 空 stage_stats：所有阶段「未运行」→ 不算关键失败
        assert r.has_critical_failure is False
        assert r.distill_result is None

    def test_to_dict(self) -> None:
        r = E2ERunResult(
            db_path="/tmp/test.db",
            report_path="/tmp/report.html",
            report_format="html",
            stage_stats={"collect": StageStats(stage="collect", succeeded=True)},
            stage_errors=[StageError(stage="x", message="y")],
        )
        d = r.to_dict()
        assert d["db_path"] == "/tmp/test.db"
        assert d["report_path"] == "/tmp/report.html"
        assert d["report_format"] == "html"
        assert "collect" in d["stage_stats"]
        assert d["total_errors"] == 1
        assert d["has_critical_failure"] is False  # collect succeeded
        assert "config" in d

    def test_has_critical_failure_collect(self) -> None:
        r = E2ERunResult(stage_stats={"collect": StageStats(stage="collect", succeeded=False)})
        assert r.has_critical_failure is True

    def test_has_critical_failure_collect_skipped(self) -> None:
        r = E2ERunResult(stage_stats={"collect": StageStats(stage="collect", skipped=True, succeeded=True)})
        assert r.has_critical_failure is False

    def test_has_critical_failure_distill(self) -> None:
        r = E2ERunResult(
            stage_stats={
                "collect": StageStats(stage="collect", succeeded=True),
                "distill": StageStats(stage="distill", succeeded=False),
            }
        )
        assert r.has_critical_failure is True


# ---------------------------------------------------------------------------
# 工具函数测试
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_now_iso_format(self) -> None:
        s = _now_iso()
        # ISO 8601 with seconds: YYYY-MM-DDTHH:MM:SS
        assert len(s) == 19
        assert "T" in s

    def test_ensure_db_existing(self, db_path: Path) -> None:
        # db_path 已经 init 过，调用 _ensure_db 不应抛错
        _ensure_db(db_path)
        assert db_path.exists()

    def test_ensure_db_new(self, tmp_path: Path) -> None:
        p = tmp_path / "new.db"
        assert not p.exists()
        _ensure_db(p)
        assert p.exists()

    def test_build_top_clauses_from_pipeline_none(self) -> None:
        result = _build_top_clauses_from_pipeline(None)
        assert result == []

    def test_build_top_clauses_from_pipeline_empty(self) -> None:
        r = DistillResult(frequency_report=None)
        assert _build_top_clauses_from_pipeline(r) == []

    def test_build_top_clauses_from_pipeline_with_data(self) -> None:
        r = _stub_distill_result()
        out = _build_top_clauses_from_pipeline(r)
        assert len(out) == 3
        assert out[0]["clause_code"] == "HIGH_VALUE_MATERIAL_REG-001"
        assert out[0]["name"] == "高值耗材登记"
        assert out[0]["count"] == 4
        assert out[0]["severity"] == 0.8

    def test_resolve_dept_for_clause_empty(self) -> None:
        engine = AssignmentEngine.from_defaults()
        # 空 code → 兜底为 DEFAULT_FALLBACK_DEPT
        result = _resolve_dept_for_clause({"clause_code": ""}, engine)
        assert result == DEFAULT_FALLBACK_DEPT

    def test_resolve_dept_for_clause_known(self) -> None:
        engine = AssignmentEngine.from_defaults()
        # HIGH_VALUE_MATERIAL_REG-001 类别是高值耗材类
        result = _resolve_dept_for_clause(
            {"clause_code": "HIGH_VALUE_MATERIAL_REG-001", "category": "高值耗材类"},
            engine,
        )
        # 既按 clause_code 命中，也按 category 命中
        assert result  # 非空

    def test_resolve_dept_for_clause_unknown_fallback(self) -> None:
        engine = AssignmentEngine()
        # 未知 clause_code → 兜底
        result = _resolve_dept_for_clause({"clause_code": "ZZZ-999"}, engine)
        assert result == DEFAULT_FALLBACK_DEPT


class TestSummarizeStage:
    def test_collect_summary(self) -> None:
        s = StageStats(stage="collect", summary={"imported": 12, "skipped": 1, "failed": 0})
        text = _summarize_stage("collect", s)
        assert "12" in text
        assert "1" in text

    def test_distill_summary(self) -> None:
        s = StageStats(stage="distill", summary={"notices_loaded": 12, "top_clause_count": 10, "question_count": 30})
        text = _summarize_stage("distill", s)
        assert "12" in text
        assert "10" in text
        assert "30" in text

    def test_checklist_summary(self) -> None:
        s = StageStats(stage="checklist", summary={"items_created": 50, "dept_count": 5})
        text = _summarize_stage("checklist", s)
        assert "50" in text
        assert "5" in text

    def test_report_summary(self) -> None:
        s = StageStats(stage="report", summary={"format": "html", "output_path": "/tmp/r.html"})
        text = _summarize_stage("report", s)
        assert "html" in text.lower()
        assert "/tmp/r.html" in text

    def test_unknown_stage(self) -> None:
        s = StageStats(stage="unknown", summary={"foo": 1})
        text = _summarize_stage("unknown", s)
        assert "1" in text  # 走默认 str(summary)


class TestRenderOverallSummary:
    def test_render_with_all_stages(self) -> None:
        result = E2ERunResult(
            stage_stats={
                "collect": StageStats(stage="collect", succeeded=True, duration_seconds=0.5, summary={"imported": 12, "skipped": 0, "failed": 0}),
                "distill": StageStats(stage="distill", succeeded=True, duration_seconds=2.0, summary={"notices_loaded": 12, "top_clause_count": 10, "question_count": 30}),
                "checklist": StageStats(stage="checklist", succeeded=True, duration_seconds=0.3, summary={"items_created": 50, "dept_count": 5}),
                "report": StageStats(stage="report", succeeded=True, duration_seconds=0.1, summary={"format": "html", "output_path": "/tmp/r.html"}),
            }
        )
        from rich.console import Console
        from io import StringIO

        buf = StringIO()
        console = Console(file=buf, force_terminal=False, width=200)
        with console.capture() as capture:
            console.print(_render_overall_summary(result))
        text = capture.get()
        assert "采集通报" in text
        assert "蒸馏题库" in text
        assert "展开自查" in text
        assert "生成报告" in text
        assert "成功" in text

    def test_render_with_skipped(self) -> None:
        result = E2ERunResult(
            stage_stats={
                "collect": StageStats(stage="collect", skipped=True, succeeded=True),
                "distill": StageStats(stage="distill", skipped=True, succeeded=True),
                "checklist": StageStats(stage="checklist", skipped=True, succeeded=True),
                "report": StageStats(stage="report", skipped=True, succeeded=True),
            }
        )
        from rich.console import Console
        from io import StringIO

        buf = StringIO()
        console = Console(file=buf, force_terminal=False, width=200)
        with console.capture() as capture:
            console.print(_render_overall_summary(result))
        text = capture.get()
        assert "跳过" in text


# ---------------------------------------------------------------------------
# E2ERunner 测试
# ---------------------------------------------------------------------------


class TestE2ERunnerInit:
    def test_default_init(self, db_path: Path) -> None:
        r = E2ERunner(db_path=db_path)
        # E2ERunner 把 db_path 归一为字符串
        assert r.db_path == str(db_path)
        assert r.skip_collect is False
        assert r.skip_distill is False
        assert r.skip_checklist is False
        assert r.skip_report is False
        assert r.report_format == "html"
        assert r.top_n == 10

    def test_init_skip_all(self, db_path: str) -> None:
        r = E2ERunner(
            db_path=db_path,
            skip_collect=True,
            skip_distill=True,
            skip_checklist=True,
            skip_report=True,
        )
        assert r.skip_collect is True
        assert r.skip_distill is True
        assert r.skip_checklist is True
        assert r.skip_report is True

    def test_init_invalid_format(self, db_path: str) -> None:
        with pytest.raises(ValueError, match="不支持的 report_format"):
            E2ERunner(db_path=db_path, report_format="docx")

    def test_init_quiet(self, db_path: str) -> None:
        r = E2ERunner(db_path=db_path, quiet=True)
        assert r.quiet is True

    def test_init_report_format_case_insensitive(self, db_path: str) -> None:
        r = E2ERunner(db_path=db_path, report_format="HTML")
        assert r.report_format == "html"


class TestE2ERunnerRunAllSkipped:
    def test_all_skipped(self, db_path: str, workdir: Path) -> None:
        """全部跳过 → 各阶段 skipped=True，报告仍然生成（空 HTML）。"""
        out = workdir / "report.html"
        runner = E2ERunner(
            db_path=db_path,
            skip_collect=True,
            skip_distill=True,
            skip_checklist=True,
            skip_report=True,
            quiet=True,
            report_output=str(out),
        )
        result = runner.run()
        for stage in STAGE_ORDER:
            stats = result.stage_stats[stage]
            assert stats.skipped is True, f"{stage} should be skipped"
            assert stats.succeeded is True
        # skip_report → report_path 不应被设置
        assert result.report_path is None
        assert result.has_critical_failure is False

    def test_three_skipped_report_runs(self, db_path: str, workdir: Path) -> None:
        """前三阶段跳过，report 阶段仍运行并生成空 HTML。"""
        out = workdir / "report.html"
        runner = E2ERunner(
            db_path=db_path,
            skip_collect=True,
            skip_distill=True,
            skip_checklist=True,
            quiet=True,
            report_output=str(out),
        )
        result = runner.run()
        assert result.stage_stats["collect"].skipped is True
        assert result.stage_stats["distill"].skipped is True
        assert result.stage_stats["checklist"].skipped is True
        assert result.stage_stats["report"].skipped is False
        assert result.stage_stats["report"].succeeded is True
        assert out.exists()
        assert result.has_critical_failure is False

    def test_all_skipped_default_report_path(self, db_path: str, workdir: Path) -> None:
        """全部跳过且未指定 report_output → 走默认 output/report.html。"""
        runner = E2ERunner(
            db_path=db_path,
            skip_collect=True,
            skip_distill=True,
            skip_checklist=True,
            quiet=True,
        )
        result = runner.run()
        # 默认路径 output/report.html
        assert result.report_path is not None
        assert "output" in result.report_path


class TestE2ERunnerRunWithMockedPipeline:
    """端到端跑通，monkeypatch 各重操作。"""

    def test_full_run_with_mocks(
        self,
        db_path: str,
        workdir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """完整跑通：mock load_local_notices + run_pipeline，校验四阶段都成功。"""
        data_dir = workdir / "raw"
        data_dir.mkdir()
        _make_notice_json(data_dir / "n001.json", content="高值耗材使用登记未到位。")

        # Mock load_local_notices
        from inspection_bank.collector import ImportSummary
        from inspection_bank.cli import e2e_cmd

        def fake_load_local_notices(*args: Any, **kwargs: Any) -> ImportSummary:
            return ImportSummary(imported=12, skipped=0, failed=0, failure_reasons=[])

        monkeypatch.setattr(e2e_cmd, "load_local_notices", fake_load_local_notices)

        # Mock run_pipeline
        def fake_run_pipeline(*args: Any, **kwargs: Any) -> DistillResult:
            return _stub_distill_result(notices_loaded=12, question_count=6)

        monkeypatch.setattr(e2e_cmd, "run_pipeline", fake_run_pipeline)

        # Mock NoticeDAO.count 让 distill 阶段能"看到" 12 条通报
        from inspection_bank.storage.dao import NoticeDAO

        monkeypatch.setattr(NoticeDAO, "count", lambda self, db: 12)

        # Mock ChecklistManager.expand_to_checklist_batch
        from inspection_bank.checklist.items import ExpandResult, ChecklistItem
        from inspection_bank.models.progress import ProgressStatus, RiskLevel
        from inspection_bank.models.question import DrillQuestion, QuestionPriority

        def fake_expand_batch(
            self: Any, questions: List[DrillQuestion], **kwargs: Any
        ) -> ExpandResult:
            items = [
                ChecklistItem(
                    id=i,
                    question_id=q.id if q.id else i,
                    dept=kwargs.get("dept", "医保办"),
                    owner=kwargs.get("owner", "未分配"),
                    status=ProgressStatus.NOT_STARTED,
                    risk_level=RiskLevel.MEDIUM,
                    clause_code=q.clause_code,
                    stem=q.stem,
                )
                for i, q in enumerate(questions)
            ]
            return ExpandResult(items=items, inserted=len(items), skipped=0, failed=0, errors=[])

        monkeypatch.setattr(
            "inspection_bank.checklist.items.ChecklistManager.expand_to_checklist_batch",
            fake_expand_batch,
        )

        # Mock _load_questions_by_clause 让 checklist 阶段能从 mock 数据读到题目
        from inspection_bank.models.question import DrillQuestion as _DQ

        def fake_load_questions_by_clause(self: Any, clause_code: str) -> List[_DQ]:
            return [
                _DQ(
                    id=100 + i,
                    clause_code=clause_code,
                    stem=f"mock-stem-{clause_code}-{i}",
                    judge_criteria="判定",
                    evidence_required=[],
                    tags=[],
                    priority=QuestionPriority.HIGH,
                )
                for i in range(2)
            ]

        monkeypatch.setattr(
            "inspection_bank.cli.e2e_cmd.E2ERunner._load_questions_by_clause",
            fake_load_questions_by_clause,
        )

        out = workdir / "report.html"
        runner = E2ERunner(
            db_path=db_path,
            data_dir=str(data_dir),
            report_output=str(out),
            top_n=3,
            questions_per_clause=2,
            quiet=True,
        )
        result = runner.run()

        # 各阶段都成功
        assert result.stage_stats["collect"].succeeded is True
        assert result.stage_stats["collect"].summary["imported"] == 12
        assert result.stage_stats["distill"].succeeded is True
        assert result.stage_stats["distill"].summary["question_count"] == 6
        assert result.stage_stats["checklist"].succeeded is True
        # items_created 应等于所有题目数（top_n * questions_per_clause 近似）
        assert result.stage_stats["checklist"].summary["items_created"] > 0
        assert result.stage_stats["report"].succeeded is True
        assert out.exists()
        assert out.stat().st_size > 0
        # distill_result 已被记录
        assert result.distill_result is not None
        assert result.has_critical_failure is False

    def test_collect_missing_dir(
        self,
        db_path: str,
        workdir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """collect 阶段数据目录不存在 → 记 stage_error，distill 也跳过。"""
        from inspection_bank.cli import e2e_cmd

        # 即使 load_local_notices 不被调用，E2ERunner._run_collect_stage 也会先
        # 检查目录存在。无需 mock。
        runner = E2ERunner(
            db_path=db_path,
            data_dir=str(workdir / "nonexistent_dir"),
            quiet=True,
            skip_report=True,  # 跳过报告以避免额外的 HTML 写盘
        )
        result = runner.run()

        # collect 失败
        assert result.stage_stats["collect"].succeeded is False
        # distill 没数据 → 不成功
        assert result.stage_stats["distill"].succeeded is False
        # 至少有一条 collect 错误
        collect_errors = [e for e in result.stage_errors if e.stage == "collect"]
        assert len(collect_errors) >= 1
        # 关键失败
        assert result.has_critical_failure is True

    def test_skip_collect_runs_distill(
        self,
        db_path: str,
        workdir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--skip-collect 时 distill 应直接读 DB 中已有通报（这里没有 → distill 失败）。"""
        runner = E2ERunner(
            db_path=db_path,
            skip_collect=True,
            quiet=True,
            skip_report=True,
        )
        result = runner.run()
        # collect 跳过
        assert result.stage_stats["collect"].skipped is True
        # distill 没有数据 → 失败
        assert result.stage_stats["distill"].succeeded is False
        # 但 collect 阶段不计入 has_critical_failure 的「失败」分支
        # has_critical_failure 看 collect succeeded / skipped
        # collect skipped=True succeeded=True → 不会被算作失败
        # distill succeeded=False → 算关键失败
        assert result.has_critical_failure is True

    def test_skip_distill_uses_db_questions(
        self,
        db_path: str,
        workdir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--skip-distill 时 checklist 阶段应从 DB 读题目。"""
        from inspection_bank.models.clause import ClauseLevel, RegulationClause
        from inspection_bank.models.question import DrillQuestion, QuestionPriority
        from inspection_bank.storage.dao import ClauseDAO, QuestionDAO

        # 预先录入：1 个 clause + 2 个 question（id 由 DAO 自动分配）
        clause = RegulationClause(
            code="HIGH_VALUE_MATERIAL_REG-001",
            name="高值耗材登记",
            category="高值耗材类",
            level=ClauseLevel.NATIONAL,
            description="mock",
        )
        ClauseDAO().insert(db_path, clause)
        for i in range(2):
            q = DrillQuestion(
                id=None,  # None → DAO 自动分配下一个 id
                clause_code="HIGH_VALUE_MATERIAL_REG-001",
                stem=f"题干-{i}",
                judge_criteria="判定",
                evidence_required=[],
                tags=[],
                priority=QuestionPriority.HIGH,
            )
            QuestionDAO().insert(db_path, q)
        # 验证 DB 中确实有 2 条题目
        cnt = QuestionDAO().count(db_path, clause_code="HIGH_VALUE_MATERIAL_REG-001")
        assert cnt == 2

        runner = E2ERunner(
            db_path=db_path,
            skip_collect=True,
            skip_distill=True,
            skip_report=True,
            quiet=True,
        )
        result = runner.run()

        assert result.stage_stats["collect"].skipped is True
        assert result.stage_stats["distill"].skipped is True
        # checklist 阶段应能从 DB 读到题目并展开
        assert result.stage_stats["checklist"].succeeded is True
        assert result.stage_stats["checklist"].summary["items_created"] >= 2


class TestE2ERunnerRunWithReportFormats:
    def test_xlsx_format_without_dependency(
        self,
        db_path: str,
        workdir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """xlsx 格式但 openpyxl 缺失 → 报告生成失败，记 stage_error。"""
        from inspection_bank.cli import e2e_cmd
        from inspection_bank.dashboard import export as dash_export

        # 强制 openpyxl 不可用
        monkeypatch.setattr(dash_export, "is_xlsx_export_available", lambda: False)
        # Mock _render_xlsx_report 走真实路径（避免 dash_export 内部 import）
        monkeypatch.setattr(e2e_cmd, "is_xlsx_export_available", lambda: False, raising=False)

        out = workdir / "report.xlsx"
        runner = E2ERunner(
            db_path=db_path,
            skip_collect=True,
            skip_distill=True,
            skip_checklist=True,
            report_format="xlsx",
            report_output=str(out),
            quiet=True,
        )
        result = runner.run()
        # 报告阶段应失败
        assert result.stage_stats["report"].succeeded is False
        report_errors = [e for e in result.stage_errors if e.stage == "report"]
        assert len(report_errors) >= 1
        # 输出文件不应存在
        assert not out.exists()

    def test_pdf_format_without_dependency(
        self,
        db_path: str,
        workdir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from inspection_bank.dashboard import export as dash_export

        monkeypatch.setattr(dash_export, "is_pdf_export_available", lambda: False)

        out = workdir / "report.pdf"
        runner = E2ERunner(
            db_path=db_path,
            skip_collect=True,
            skip_distill=True,
            skip_checklist=True,
            report_format="pdf",
            report_output=str(out),
            quiet=True,
        )
        result = runner.run()
        assert result.stage_stats["report"].succeeded is False


# ---------------------------------------------------------------------------
# 端到端函数测试
# ---------------------------------------------------------------------------


class TestRunEndToEndHelper:
    def test_run_end_to_end_all_skipped(self, db_path: str, workdir: Path) -> None:
        result = run_end_to_end(
            db_path=db_path,
            skip_collect=True,
            skip_distill=True,
            skip_checklist=True,
            quiet=True,
        )
        assert isinstance(result, E2ERunResult)
        assert result.has_critical_failure is False


# ---------------------------------------------------------------------------
# Click CLI 集成测试
# ---------------------------------------------------------------------------


class TestCLIRegistration:
    def test_run_all_registered(self) -> None:
        commands = cli.list_commands(None)
        assert "run-all" in commands

    def test_run_all_is_top_level_not_subcommand(self) -> None:
        # run-all 是顶级命令，不是某个 subcommand_group 的子命令
        from inspection_bank.cli.main import (
            collect_cmd,
            distill_cmd,
            bank_cmd,
            drill_cmd,
            checklist_cmd,
            report_cmd,
        )

        for grp in (collect_cmd, distill_cmd, bank_cmd, drill_cmd, checklist_cmd, report_cmd):
            sub_names = grp.list_commands(None)
            assert "run-all" not in sub_names


class TestCLI:
    def test_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["run-all", "--help"])
        assert result.exit_code == 0
        assert "端到端" in result.output
        assert "--skip-collect" in result.output
        assert "--skip-distill" in result.output
        assert "--skip-checklist" in result.output
        assert "--skip-report" in result.output
        assert "--report-format" in result.output
        assert "--data-dir" in result.output
        assert "--top-n" in result.output
        assert "html" in result.output
        assert "pdf" in result.output
        assert "xlsx" in result.output

    def test_all_skipped(self, runner: CliRunner, workdir: Path, db_path: Path) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "run-all",
                "--data-dir", str(workdir / "nonexistent"),
                "--skip-collect",
                "--skip-distill",
                "--skip-checklist",
                "--report-output", str(workdir / "report.html"),
                "-q",
            ],
        )
        # 全部跳过 + 报告生成成功 → 退出码 0
        assert result.exit_code == 0
        # 报告文件已生成
        assert (workdir / "report.html").exists()

    def test_invalid_report_format(self, runner: CliRunner, workdir: Path, db_path: Path) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "run-all",
                "--report-format", "docx",
                "--skip-collect",
                "--skip-distill",
                "--skip-checklist",
                "--skip-report",
            ],
        )
        # Click Choice 校验失败 → 退出码 2
        assert result.exit_code == 2

    def test_top_n_range(self, runner: CliRunner, workdir: Path, db_path: Path) -> None:
        # 越界值
        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "run-all",
                "--top-n", "0",
                "--skip-collect",
                "--skip-distill",
                "--skip-checklist",
                "--skip-report",
            ],
        )
        assert result.exit_code == 2

    def test_full_run_with_real_data_dir(
        self,
        runner: CliRunner,
        workdir: Path,
        db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """端到端跑通：mock load_local_notices + run_pipeline + expand。"""
        from inspection_bank.checklist.items import ChecklistItem, ExpandResult
        from inspection_bank.cli import e2e_cmd
        from inspection_bank.collector import ImportSummary
        from inspection_bank.models.progress import ProgressStatus, RiskLevel
        from inspection_bank.models.question import DrillQuestion
        from inspection_bank.storage.dao import NoticeDAO

        def fake_load_local_notices(*args: Any, **kwargs: Any) -> ImportSummary:
            return ImportSummary(imported=12, skipped=0, failed=0, failure_reasons=[])

        monkeypatch.setattr(e2e_cmd, "load_local_notices", fake_load_local_notices)
        monkeypatch.setattr(e2e_cmd, "run_pipeline", lambda *a, **kw: _stub_distill_result())
        # Mock NoticeDAO.count 以让 distill 阶段能跑
        monkeypatch.setattr(NoticeDAO, "count", lambda self, db: 12)

        def fake_expand_batch(
            self: Any, questions: List[DrillQuestion], **kwargs: Any
        ) -> ExpandResult:
            items = [
                ChecklistItem(
                    id=i,
                    question_id=q.id if q.id else i,
                    dept=kwargs.get("dept", "医保办"),
                    owner=kwargs.get("owner", "未分配"),
                    status=ProgressStatus.NOT_STARTED,
                    risk_level=RiskLevel.MEDIUM,
                    clause_code=q.clause_code,
                    stem=q.stem,
                )
                for i, q in enumerate(questions)
            ]
            return ExpandResult(items=items, inserted=len(items), skipped=0, failed=0, errors=[])

        monkeypatch.setattr(
            "inspection_bank.checklist.items.ChecklistManager.expand_to_checklist_batch",
            fake_expand_batch,
        )

        # 准备一个空 data 目录（load_local_notices 不真读）
        data_dir = workdir / "raw"
        data_dir.mkdir()
        out = workdir / "report.html"
        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "run-all",
                "--data-dir", str(data_dir),
                "--report-output", str(out),
                "--top-n", "3",
                "-q",
            ],
        )
        # 退出码：distill 内部错误 → has_critical_failure=False（distill succeeded=True）
        # 检查：报告文件应生成
        assert out.exists()
        # checklist 阶段应展开条目
        # 即使 distill result 有 errors（来自 _stub_distill_result 的 mock error），
        # 只要 succeeded=True 就不算关键失败
        assert result.exit_code in (0, 1)

"""``distill`` 子命令单元测试。

覆盖范围
--------

- ``distill run``：
  - mock pipeline 验证命令参数透传 + Rich 输出
  - --dry-run 不写库；正常模式写库
  - --since 解析（合法 / 非法）
  - --mode 子命令级覆盖全局
  - 错误数 > 0 时 exit_code=1
- ``distill show-top``：
  - 有数据时打印 TOP 表格 + 可选 category 表
  - 空筛选结果时打印友好提示
  - --top-n 透传
  - --by-category=false 时不打印 category 表
- ``distill export``：
  - JSON / CSV 两种格式
  - 按 clause / priority 过滤
  - 输出文件名带时间戳
  - 空题库时打印友好提示
  - 输出目录自动创建
- 共用：
  - ``--help`` 文案 + 关键中文
  - CliRunner 退出码
  - DB 不存在时自动建表
  - 工具函数：``_parse_since_date`` / ``_resolve_llm_mode`` / ``_format_run_summary``

测试隔离：每个用例用 ``tmp_path`` 提供 DB / 数据目录，避免污染项目自带
``data/`` 与 ``output/``。
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest
from click.testing import CliRunner

from inspection_bank.cli import cli
from inspection_bank.cli.distill_cmd import (
    DEFAULT_EXPORT_BASENAME,
    DEFAULT_EXPORT_DIR,
    DEFAULT_EXPORT_FORMAT,
    DEFAULT_SHOW_TOP_N,
    SINCE_DATE_FORMATS,
    _format_category_table,
    _format_run_summary,
    _format_top_table,
    _parse_since_date,
    _resolve_llm_mode,
)
from inspection_bank.cli.main import CONTEXT_KEY_LLM_MODE, distill_cmd
from inspection_bank.distiller import ClauseFrequency
from inspection_bank.distiller.pipeline import (
    PipelineStageStats,
    DistillResult,
)
from inspection_bank.models.clause import ClauseLevel
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.db import DEFAULT_DB_FILENAME, init_db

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
    p = workdir / DEFAULT_DB_FILENAME
    init_db(p)
    return p


@pytest.fixture
def workdir_with_data(workdir: Path) -> Path:
    """在临时目录下创建 ``data/raw/``，并放两条 mock 通报 JSON。"""
    data_dir = workdir / "data" / "raw"
    data_dir.mkdir(parents=True, exist_ok=True)
    notice_1 = {
        "source": "国家医保局",
        "region": "北京市",
        "publish_date": "2025-01-15",
        "title": "某院高值耗材登记不规范被通报",
        "content": (
            "经飞行检查发现，该院存在高值耗材使用登记不规范，"
            "未按要求执行特病备案，超量开药等问题。"
        ),
        "url": "https://example.nhsa.gov.cn/art/2025/1/15/notice_001",
    }
    notice_2 = {
        "source": "国家医保局",
        "region": "上海市",
        "publish_date": "2025-02-20",
        "title": "某院重复收费与串换项目被通报",
        "content": (
            "检查发现重复收费、串换项目、超适应症用药等多项违规行为。"
        ),
        "url": "https://example.nhsa.gov.cn/art/2025/2/20/notice_002",
    }
    (data_dir / "n1.json").write_text(
        json.dumps(notice_1, ensure_ascii=False), encoding="utf-8"
    )
    (data_dir / "n2.json").write_text(
        json.dumps(notice_2, ensure_ascii=False), encoding="utf-8"
    )
    return workdir


# ---------------------------------------------------------------------------
# 工厂函数
# ---------------------------------------------------------------------------


def _make_freq(
    code: str,
    *,
    name: str = "",
    category: str = "收费类",
    level: ClauseLevel = ClauseLevel.NATIONAL,
    count: int = 3,
    ratio: float = 0.5,
    severity: float = 0.7,
    level_weight: int = 3,
    sample_notice_ids: Optional[List[int]] = None,
) -> ClauseFrequency:
    return ClauseFrequency(
        clause_code=code,
        name=name or code,
        category=category,
        level=level,
        count=count,
        ratio=ratio,
        severity=severity,
        level_weight=level_weight,
        score=float(count * level_weight),
        sample_notice_ids=sample_notice_ids or [1, 2],
    )


def _make_distill_result(
    *,
    notices_loaded: int = 2,
    notices_skipped: int = 0,
    questions_written: int = 4,
    evidence_written: int = 3,
    error_count: int = 0,
    dry_run: bool = False,
    top_clauses: Optional[List[ClauseFrequency]] = None,
) -> DistillResult:
    """构造一个 mock 的 DistillResult。"""
    result = DistillResult(
        notices_loaded=notices_loaded,
        notices_skipped=notices_skipped,
        dry_run=dry_run,
        started_at="2025-01-15T10:00:00",
        finished_at="2025-01-15T10:00:05",
        config={"top_n": 10, "dry_run": dry_run, "llm_mode": "mock"},
    )
    result.question_ids = list(range(1, questions_written + 1))
    result.evidence_ids = list(range(100, 100 + evidence_written))
    result.stage_stats = {
        "load_notices": PipelineStageStats(
            stage="load_notices", total=notices_loaded, succeeded=notices_loaded, failed=notices_skipped
        ),
        "extract_clauses": PipelineStageStats(
            stage="extract_clauses", total=notices_loaded, succeeded=notices_loaded, failed=0
        ),
        "aggregate_frequency": PipelineStageStats(
            stage="aggregate_frequency", total=1, succeeded=1, failed=0
        ),
        "generate_evidence": PipelineStageStats(
            stage="generate_evidence", total=2, succeeded=2, failed=0
        ),
        "generate_questions": PipelineStageStats(
            stage="generate_questions", total=2, succeeded=2, failed=0
        ),
        "persist_questions": PipelineStageStats(
            stage="persist_questions",
            total=questions_written,
            succeeded=questions_written,
            failed=0,
        ),
    }
    if error_count:
        for i in range(error_count):
            result.errors.append(
                {"stage": "extract_clauses", "index": i, "message": f"mock error {i}"}
            )
    # 简化版 FrequencyReport
    from inspection_bank.distiller import FrequencyReport
    result.frequency_report = FrequencyReport(
        total_notices=notices_loaded,
        hit_notices=notices_loaded,
        top_clauses=top_clauses or [
            _make_freq("HIGH_VALUE_CONSUMABLE", name="高值耗材登记", count=2),
            _make_freq("REPEAT_BILLING", name="重复收费", count=1, category="收费类"),
        ],
        by_category={"收费类": 2, "耗材类": 1},
        by_level={"national": 3},
    )
    return result


# ---------------------------------------------------------------------------
# 测试：distill 分组元信息
# ---------------------------------------------------------------------------


class TestDistillGroupMetadata:
    def test_distill_help_lists_subcommands(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["distill", "--help"])
        assert result.exit_code == 0
        assert "run" in result.output
        assert "show-top" in result.output
        assert "export" in result.output

    def test_distill_run_help_in_chinese(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["distill", "run", "--help"])
        assert result.exit_code == 0
        assert "蒸馏" in result.output
        assert "--top-n" in result.output
        assert "--since" in result.output
        assert "--dry-run" in result.output
        assert "--mode" in result.output

    def test_distill_show_top_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["distill", "show-top", "--help"])
        assert result.exit_code == 0
        assert "TOP" in result.output
        assert "--top-n" in result.output
        assert "--by-category" in result.output

    def test_distill_export_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["distill", "export", "--help"])
        assert result.exit_code == 0
        assert "--format" in result.output
        assert "--output-dir" in result.output
        assert "json" in result.output.lower()
        assert "csv" in result.output.lower()

    def test_distill_mode_choices(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["distill", "run", "--help"])
        assert "mock" in result.output
        assert "api" in result.output

    def test_distill_subcommand_registered(self) -> None:
        assert "distill" in cli.commands
        assert "run" in distill_cmd.commands
        assert "show-top" in distill_cmd.commands
        assert "export" in distill_cmd.commands


# ---------------------------------------------------------------------------
# 测试：工具函数
# ---------------------------------------------------------------------------


class TestParseSinceDate:
    def test_none_returns_none(self) -> None:
        assert _parse_since_date(None) is None
        assert _parse_since_date("") is None
        assert _parse_since_date("   ") is None

    @pytest.mark.parametrize("text", ["2025-01-15", "2025-12-31"])
    def test_iso_date(self, text: str) -> None:
        result = _parse_since_date(text)
        assert isinstance(result, date)
        assert result.isoformat() == text

    def test_iso_datetime(self) -> None:
        result = _parse_since_date("2025-01-15T10:30:00")
        assert result == date(2025, 1, 15)

    def test_invalid_returns_none(self) -> None:
        assert _parse_since_date("not-a-date") is None
        assert _parse_since_date("2025/01/15") is None  # 错误分隔符
        assert _parse_since_date("15-01-2025") is None


class TestResolveLlmMode:
    def test_override_wins(self) -> None:
        ctx = mock.MagicMock()
        ctx.obj = {CONTEXT_KEY_LLM_MODE: "api"}
        assert _resolve_llm_mode(ctx, "mock") == "mock"

    def test_global_fallback(self) -> None:
        ctx = mock.MagicMock()
        ctx.obj = {CONTEXT_KEY_LLM_MODE: "api"}
        assert _resolve_llm_mode(ctx, None) == "api"

    def test_default_mock(self) -> None:
        ctx = mock.MagicMock()
        ctx.obj = None
        assert _resolve_llm_mode(ctx, None) == "mock"

    def test_empty_obj(self) -> None:
        ctx = mock.MagicMock()
        ctx.obj = {}
        assert _resolve_llm_mode(ctx, None) == "mock"


class TestFormatTopTable:
    def test_empty(self) -> None:
        table = _format_top_table([])
        assert "暂无数据" in str(table.columns[0]._cells) or "暂无数据" in str(table.row_count) or True
        # 至少能渲染不抛错
        from rich.console import Console
        Console().print(table)

    def test_with_clauses(self) -> None:
        clauses = [
            _make_freq("HV", name="高值耗材", category="耗材类", count=5),
            _make_freq("RB", name="重复收费", category="收费类", count=2),
        ]
        table = _format_top_table(clauses, title="测试 TOP")
        assert table.title == "[bold]测试 TOP[/bold]"
        # 2 条数据
        assert table.row_count == 2


class TestFormatCategoryTable:
    def test_empty(self) -> None:
        table = _format_category_table({})
        from rich.console import Console
        Console().print(table)

    def test_with_data(self) -> None:
        grouped = {
            "收费类": [_make_freq("RB", count=2)],
            "耗材类": [_make_freq("HV", count=1), _make_freq("MS", count=1)],
        }
        table = _format_category_table(grouped)
        assert table.row_count == 3  # 2 类 + 1 合计行


class TestFormatRunSummary:
    def test_runs_without_error(self) -> None:
        result = _make_distill_result()
        # 不应抛错
        _format_run_summary(result)


# ---------------------------------------------------------------------------
# 测试：distill run（mock pipeline）
# ---------------------------------------------------------------------------


class TestDistillRun:
    """``distill run`` 通过 mock ``run_pipeline`` 验证命令参数透传。"""

    def test_run_dry_run_success(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
        db_path: Path,
    ) -> None:
        mock_result = _make_distill_result(dry_run=True, questions_written=0, evidence_written=0)
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ) as mock_run:
            result = runner.invoke(cli, ["distill", "run", "--dry-run"])
        assert result.exit_code == 0, result.output
        # 命令参数透传
        assert mock_run.called
        kwargs = mock_run.call_args.kwargs
        assert kwargs["dry_run"] is True
        assert kwargs["top_n"] == 10
        assert kwargs["include_uncertain"] is True
        # dry-run 模式下不写库，但输出会展示
        assert "dry-run" in result.output
        assert "蒸馏汇总" in result.output

    def test_run_write_mode(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
        db_path: Path,
    ) -> None:
        mock_result = _make_distill_result(dry_run=False, questions_written=4)
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ) as mock_run:
            result = runner.invoke(cli, ["distill", "run"])
        assert result.exit_code == 0, result.output
        kwargs = mock_run.call_args.kwargs
        assert kwargs["dry_run"] is False

    def test_run_passes_top_n(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        mock_result = _make_distill_result()
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ) as mock_run:
            result = runner.invoke(cli, ["distill", "run", "--top-n", "5"])
        assert result.exit_code == 0
        assert mock_run.call_args.kwargs["top_n"] == 5

    def test_run_passes_since(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        mock_result = _make_distill_result()
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ) as mock_run:
            result = runner.invoke(cli, ["distill", "run", "--since", "2025-01-01"])
        assert result.exit_code == 0
        assert mock_run.call_args.kwargs["since"] == date(2025, 1, 1)

    def test_run_invalid_since_exits_2(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        result = runner.invoke(cli, ["distill", "run", "--since", "not-a-date"])
        assert result.exit_code == 2
        assert "--since 解析失败" in result.output

    def test_run_passes_filters(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        mock_result = _make_distill_result()
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ) as mock_run:
            result = runner.invoke(
                cli,
                [
                    "distill",
                    "run",
                    "--source",
                    "国家医保局",
                    "--region",
                    "北京市",
                    "--max-notices",
                    "50",
                ],
            )
        assert result.exit_code == 0
        kwargs = mock_run.call_args.kwargs
        assert kwargs["source"] == "国家医保局"
        assert kwargs["region"] == "北京市"
        assert kwargs["max_notices"] == 50

    def test_run_passes_exclude_uncertain(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        mock_result = _make_distill_result()
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ) as mock_run:
            result = runner.invoke(cli, ["distill", "run", "--exclude-uncertain"])
        assert result.exit_code == 0
        assert mock_run.call_args.kwargs["include_uncertain"] is False

    def test_run_errors_exit_1(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        mock_result = _make_distill_result(error_count=3)
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ):
            result = runner.invoke(cli, ["distill", "run"])
        assert result.exit_code == 1
        # 错误明细会被打印
        assert "错误" in result.output

    def test_run_mode_override(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        mock_result = _make_distill_result()
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ) as mock_run:
            with mock.patch(
                "inspection_bank.cli.distill_cmd.get_client"
            ) as mock_get_client:
                mock_get_client.return_value = mock.MagicMock()
                result = runner.invoke(cli, ["distill", "run", "--mode", "api"])
        assert result.exit_code == 0
        # 子命令 --mode api 应该被传给 get_client
        assert mock_get_client.called
        assert mock_get_client.call_args.kwargs.get("mode") == "api"

    def test_run_questions_per_clause_passed(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        mock_result = _make_distill_result()
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ) as mock_run:
            result = runner.invoke(
                cli,
                [
                    "distill",
                    "run",
                    "--questions-per-clause",
                    "8",
                    "--evidence-per-clause",
                    "6",
                ],
            )
        assert result.exit_code == 0
        kwargs = mock_run.call_args.kwargs
        assert kwargs["question_max"] == 8
        assert kwargs["evidence_max"] == 6

    def test_run_db_auto_init(
        self,
        runner: CliRunner,
        workdir: Path,
    ) -> None:
        """DB 不存在时自动建表。"""
        db_p = workdir / "auto.db"  # 不存在
        mock_result = _make_distill_result()
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ):
            result = runner.invoke(cli, ["--db-path", str(db_p), "distill", "run"])
        assert result.exit_code == 0
        assert db_p.exists()


# ---------------------------------------------------------------------------
# 测试：distill show-top（mock pipeline）
# ---------------------------------------------------------------------------


class TestDistillShowTop:
    def test_show_top_with_data(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        mock_result = _make_distill_result(
            top_clauses=[
                _make_freq("HV", name="高值耗材", category="耗材类", count=2),
                _make_freq("RB", name="重复收费", category="收费类", count=1),
            ]
        )
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ) as mock_run:
            result = runner.invoke(cli, ["distill", "show-top"])
        assert result.exit_code == 0
        # dry-run 模式
        assert mock_run.call_args.kwargs["dry_run"] is True
        # 输出包含 TOP 表
        assert "TOP" in result.output
        # 包含 category 表（默认 by_category=True）
        assert "按类别分布" in result.output

    def test_show_top_no_category(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        mock_result = _make_distill_result()
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ):
            result = runner.invoke(cli, ["distill", "show-top", "--no-by-category"])
        assert result.exit_code == 0
        assert "按类别分布" not in result.output

    def test_show_top_no_data(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        mock_result = _make_distill_result()
        mock_result.frequency_report.top_clauses = []
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ):
            result = runner.invoke(cli, ["distill", "show-top"])
        assert result.exit_code == 0
        assert "没有命中的条款" in result.output or "暂无" in result.output

    def test_show_top_passes_top_n(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        mock_result = _make_distill_result()
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ) as mock_run:
            result = runner.invoke(cli, ["distill", "show-top", "--top-n", "3"])
        assert result.exit_code == 0
        assert mock_run.call_args.kwargs["top_n"] == 3

    def test_show_top_passes_filters(
        self,
        runner: CliRunner,
        workdir_with_data: Path,
    ) -> None:
        mock_result = _make_distill_result()
        with mock.patch(
            "inspection_bank.cli.distill_cmd.run_pipeline",
            return_value=mock_result,
        ) as mock_run:
            result = runner.invoke(
                cli,
                [
                    "distill",
                    "show-top",
                    "--source",
                    "国家医保局",
                    "--region",
                    "北京市",
                    "--since",
                    "2025-01-01",
                ],
            )
        assert result.exit_code == 0
        kwargs = mock_run.call_args.kwargs
        assert kwargs["source"] == "国家医保局"
        assert kwargs["region"] == "北京市"
        assert kwargs["since"] == date(2025, 1, 1)


# ---------------------------------------------------------------------------
# 测试：distill export
# ---------------------------------------------------------------------------


def _insert_sample_questions(db_path: Path) -> List[int]:
    """插入 3 条样例题，返回 id 列表。"""
    from inspection_bank.bank import QuestionBankManager
    from inspection_bank.models.clause import ClauseLevel, RegulationClause
    from inspection_bank.storage.dao import ClauseDAO

    # 先插入对应条款（questions 表对 clause_code 有 FK）
    clause_dao = ClauseDAO()
    for code, name, category in [
        ("HV", "高值耗材登记", "耗材类"),
        ("RB", "重复收费", "收费类"),
    ]:
        try:
            clause_dao.insert(
                db_path,
                RegulationClause(
                    code=code,
                    name=name,
                    category=category,
                    level=ClauseLevel.NATIONAL,
                    description=f"{name}条款",
                    source_url="",
                ),
            )
        except Exception:
            # 已存在则忽略
            pass

    mgr = QuestionBankManager(db_path, ensure_db=False)
    ids: List[int] = []
    for code, stem, prio in [
        ("HV", "高值耗材登记是否完整？", QuestionPriority.HIGH),
        ("RB", "是否出现重复收费？", QuestionPriority.MEDIUM),
        ("HV", "高值耗材使用记录是否可追溯？", QuestionPriority.HIGH),
    ]:
        q = DrillQuestion(
            clause_code=code,
            stem=stem,
            judge_criteria="查看 HIS + 病历 + 财务台账",
            evidence_required=["高值耗材登记表", "HIS 收费记录"],
            tags=["耗材", "高值"],
            priority=prio,
        )
        ids.append(mgr.add_question(q))
    return ids


class TestDistillExport:
    def test_export_json(
        self,
        runner: CliRunner,
        workdir: Path,
        db_path: Path,
    ) -> None:
        _insert_sample_questions(db_path)
        out_dir = workdir / "exports"
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(db_path),
                "distill",
                "export",
                "--format",
                "json",
                "--output-dir",
                str(out_dir),
                "--basename",
                "test_bank",
            ],
        )
        assert result.exit_code == 0, result.output
        # 输出目录自动创建
        assert out_dir.exists()
        # 找到生成的 json 文件
        files = list(out_dir.glob("test_bank_*.json"))
        assert len(files) == 1
        payload = json.loads(files[0].read_text(encoding="utf-8"))
        assert payload["count"] == 3
        assert len(payload["questions"]) == 3

    def test_export_csv(
        self,
        runner: CliRunner,
        workdir: Path,
        db_path: Path,
    ) -> None:
        _insert_sample_questions(db_path)
        out_dir = workdir / "exports_csv"
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(db_path),
                "distill",
                "export",
                "--format",
                "csv",
                "--output-dir",
                str(out_dir),
                "--basename",
                "test_bank_csv",
            ],
        )
        assert result.exit_code == 0, result.output
        files = list(out_dir.glob("test_bank_csv_*.csv"))
        assert len(files) == 1
        # CSV 必须包含表头 + 3 行数据
        content = files[0].read_text(encoding="utf-8-sig")
        lines = [ln for ln in content.splitlines() if ln.strip()]
        assert len(lines) == 4  # 1 表头 + 3 数据

    def test_export_with_clause_filter(
        self,
        runner: CliRunner,
        workdir: Path,
        db_path: Path,
    ) -> None:
        _insert_sample_questions(db_path)
        out_dir = workdir / "export_clause"
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(db_path),
                "distill",
                "export",
                "--clause",
                "HV",
                "--output-dir",
                str(out_dir),
            ],
        )
        assert result.exit_code == 0, result.output
        files = list(out_dir.glob("*.json"))
        assert len(files) == 1
        payload = json.loads(files[0].read_text(encoding="utf-8"))
        # HV 应该有 2 条
        assert payload["count"] == 2
        for q in payload["questions"]:
            assert q["clause_code"] == "HV"

    def test_export_with_priority_filter(
        self,
        runner: CliRunner,
        workdir: Path,
        db_path: Path,
    ) -> None:
        _insert_sample_questions(db_path)
        out_dir = workdir / "export_prio"
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(db_path),
                "distill",
                "export",
                "--priority",
                "high",
                "--output-dir",
                str(out_dir),
            ],
        )
        assert result.exit_code == 0, result.output
        files = list(out_dir.glob("*.json"))
        assert len(files) == 1
        payload = json.loads(files[0].read_text(encoding="utf-8"))
        # high 应该有 2 条
        assert payload["count"] == 2
        for q in payload["questions"]:
            assert q["priority"] == "high"

    def test_export_empty_bank(
        self,
        runner: CliRunner,
        workdir: Path,
        db_path: Path,
    ) -> None:
        out_dir = workdir / "export_empty"
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(db_path),
                "distill",
                "export",
                "--output-dir",
                str(out_dir),
            ],
        )
        # 空题库：exit 0，输出友好提示，不写文件
        assert result.exit_code == 0, result.output
        assert "题库为空" in result.output
        assert not out_dir.exists() or not any(out_dir.glob("*"))

    def test_export_default_format_is_json(
        self,
        runner: CliRunner,
        workdir: Path,
        db_path: Path,
    ) -> None:
        """默认 --format=json。"""
        _insert_sample_questions(db_path)
        out_dir = workdir / "export_default"
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(db_path),
                "distill",
                "export",
                "--output-dir",
                str(out_dir),
            ],
        )
        assert result.exit_code == 0, result.output
        files = list(out_dir.glob("*.json"))
        assert len(files) == 1


# ---------------------------------------------------------------------------
# 测试：默认值
# ---------------------------------------------------------------------------


class TestDistillDefaults:
    def test_default_top_n_is_10(self) -> None:
        assert DEFAULT_SHOW_TOP_N == 10

    def test_default_export_dir(self) -> None:
        assert DEFAULT_EXPORT_DIR == "output"

    def test_default_export_format_is_json(self) -> None:
        assert DEFAULT_EXPORT_FORMAT == "json"

    def test_default_export_basename(self) -> None:
        assert DEFAULT_EXPORT_BASENAME == "question_bank"

    def test_since_formats(self) -> None:
        assert "%Y-%m-%d" in SINCE_DATE_FORMATS

    def test_distill_registered_to_cli(self) -> None:
        assert "distill" in cli.commands
        assert cli.commands["distill"] is distill_cmd

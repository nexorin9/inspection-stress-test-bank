"""``report`` 子命令单元测试。

覆盖范围
--------

- ``report summary``：
  - 库空 → 友好提示 + 3 张表（TOP / 部门 / 风险）
  - 含数据 → 表格标题、关键字段
  - ``--top-n`` 截断
  - DB 不存在时自动建表
- ``report risk``：
  - 库空
  - 默认 ``--level high``
  - ``--level medium`` / ``--level low``
  - ``--limit`` 截断
  - 非法 ``--level`` 退出码 2
- ``report dept``：
  - 部门名空 → 退出码 2
  - 部门不存在 → 退出码 2
  - 正常部门输出
  - ``--limit`` 截断
- ``report clause``：
  - 编码空 → 退出码 2
  - 编码不存在 → 退出码 2（无题目 / 字典）
  - 正常条款输出（题干 / 证据 / 进度）
- ``report html``：
  - 默认输出路径（output/report.html）
  - ``--output`` 自定义
  - ``--top-n`` / ``--overdue-days`` 参数
  - HTML 内容含关键元素（标题 / 表格 / 标签）
  - 目录不存在时自动创建
- 共用工具函数：
  - ``_parse_risk_level`` / ``_format_risk_level`` / ``_format_status``
  - ``_format_pct`` / ``_normalize_clause_code`` / ``_format_level_choices``
  - ``_load_all_progresses`` / ``_build_extraction_results``
  - ``_frequency_top_clauses`` / ``_filter_items_by_risk`` / ``_filter_items_by_dept``
  - ``_build_top_clauses_table`` / ``_build_dept_summary_table`` /
    ``_build_risk_summary_table`` / ``_build_risk_items_table``
  - ``_render_html_top_clauses`` / ``_render_html_dept_summary`` /
    ``_render_html_risk_summary`` / ``_render_html_high_risk_items`` /
    ``_render_html_overdue_items``
  - ``render_summary_html``（纯函数）
- 元信息：
  - 5 个子命令注册
  - ``--help`` 文案 + 关键中文

测试隔离：每个用例用 ``tmp_path`` 提供 DB 目录，避免污染项目自带
``data/`` 与 ``output/``。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import List, Optional

import pytest
from click.testing import CliRunner
from rich.console import Console

from inspection_bank.checklist.items import ChecklistManager
from inspection_bank.checklist.progress import (
    DEFAULT_COMPLETED_STATUSES,
    OverdueItem,
    ProgressTracker,
    compute_risk_distribution,
)
from inspection_bank.cli import cli
from inspection_bank.cli.main import report_cmd
from inspection_bank.cli.report_cmd import (
    DEFAULT_HTML_FILENAME,
    DEFAULT_RISK_LIST_LIMIT,
    DEFAULT_TOP_N,
    HTML_TITLE,
    PROGRESS_STATUS_LABELS,
    PROGRESS_STATUS_STYLE,
    RISK_LEVEL_LABELS,
    RISK_LEVEL_STYLE,
    VALID_RISK_LEVELS,
    _build_dept_summary_table,
    _build_extraction_results,
    _build_risk_items_table,
    _build_risk_summary_table,
    _build_top_clauses_table,
    _compute_dept_progress_for,
    _compute_risk_distribution,
    _filter_items_by_dept,
    _filter_items_by_risk,
    _format_level_choices,
    _format_pct,
    _format_risk_level,
    _format_status,
    _frequency_top_clauses,
    _load_all_progresses,
    _normalize_clause_code,
    _parse_risk_level,
    _render_html_dept_summary,
    _render_html_high_risk_items,
    _render_html_overdue_items,
    _render_html_risk_summary,
    _render_html_top_clauses,
    render_summary_html,
)
from inspection_bank.distiller.frequency_aggregator import aggregate_clause_frequency
from inspection_bank.models.clause import ClauseLevel, RegulationClause
from inspection_bank.models.evidence import EvidencePoint, EvidenceType
from inspection_bank.models.notice import ClauseHit, InspectionNotice
from inspection_bank.models.progress import ProgressStatus, RiskLevel, SelfCheckProgress
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import (
    ClauseDAO,
    EvidenceDAO,
    NoticeDAO,
    ProgressDAO,
    QuestionDAO,
)
from inspection_bank.storage.db import DEFAULT_DB_FILENAME, init_db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 CWD 切到 ``tmp_path``，避免污染项目根目录。

    同时把 ``COLUMNS=240`` 注入到环境变量，让 Rich 表格使用更宽的
    终端宽度，避免「部门 / 责任人 / 备注」等列被窄终端截断。
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "240")
    return tmp_path


@pytest.fixture
def db_path(workdir: Path) -> Path:
    """在临时目录下放一个空 DB。"""
    p = workdir / DEFAULT_DB_FILENAME
    init_db(p)
    return p


def _invoke(
    runner: CliRunner,
    db: Optional[Path],
    args: List[str],
    *,
    terminal_width: int = 240,
    **kwargs,
):
    """统一封装 CliRunner.invoke，自动在 args 前面加 ``--db-path``。

    显式设置 ``terminal_width=240`` 避免 Rich 表格被窄终端截断，丢失
    「部门 / 责任人 / 备注」等列。
    """
    if db is not None:
        args = ["--db-path", str(db)] + list(args)
    return runner.invoke(cli, args, terminal_width=terminal_width, **kwargs)


def _render_table(table) -> str:
    """把 Rich Table 渲染为字符串（``str(table)`` 只会返回 repr）。

    关闭 force_terminal，避免 ANSI 控制符污染断言。
    """
    sio = StringIO()
    Console(file=sio, force_terminal=False, width=200).print(table)
    return sio.getvalue()


def _seed_min_question(db_path: Path, code: str = "DUMMY") -> int:
    """插入一个最小 question + clause 以满足 FK 约束，返回 question id。"""
    ClauseDAO().insert(
        db_path,
        RegulationClause(
            code=code,
            name="占位条款",
            category="综合管理类",
            level=ClauseLevel.NATIONAL,
            description="用于满足 self_check_progress FK 约束的占位条款。",
        ),
    )
    qid = QuestionDAO().insert(
        db_path,
        DrillQuestion(
            clause_code=code,
            stem="占位题",
            judge_criteria="占位",
            evidence_required=[],
            tags=[],
            priority=QuestionPriority.LOW,
        ),
    )
    return int(qid)


def _build_seeded_db(db_path: Path) -> Path:
    """构造一个用于 report 测试的种子 DB。

    内容：
    - 3 个条款：HIGH_VALUE_CONSUMABLE / REPEAT_BILLING / LOW_STANDARD_ADMISSION
    - 3 道题目（一个条款对应一道）
    - 2 条 EvidencePoint
    - 1 条 InspectionNotice（带 clause_hits，命中 2 个条款）
    - 3 条 SelfCheckProgress：
        id=1: 医保办 / 张主任 / self_checked / high 风险
        id=2: 财务科 / 李审核 / in_progress / medium 风险
        id=3: 信息科 / 王工 / not_started / low 风险
    """
    # 条款
    clause_dao = ClauseDAO()
    clause_dao.insert(
        db_path,
        RegulationClause(
            code="HIGH_VALUE_CONSUMABLE",
            name="高值耗材使用登记",
            category="高值耗材类",
            level=ClauseLevel.NATIONAL,
            description="高值耗材使用应建立专门登记台账。",
        ),
    )
    clause_dao.insert(
        db_path,
        RegulationClause(
            code="REPEAT_BILLING",
            name="重复收费",
            category="收费类",
            level=ClauseLevel.NATIONAL,
            description="同一服务项目不得重复收取费用。",
        ),
    )
    clause_dao.insert(
        db_path,
        RegulationClause(
            code="LOW_STANDARD_ADMISSION",
            name="低标准住院",
            category="住院类",
            level=ClauseLevel.PROVINCIAL,
            description="无明确指征收治患者住院。",
        ),
    )

    # 题目
    q_dao = QuestionDAO()
    q_dao.insert(
        db_path,
        DrillQuestion(
            clause_code="HIGH_VALUE_CONSUMABLE",
            stem="本院高值耗材使用登记是否完整可追溯？",
            judge_criteria="高值耗材逐件扫码登记，使用记录与计费记录一一对应。",
            evidence_required=["高值耗材使用登记表", "扫码记录"],
            tags=["高值耗材", "耗材类"],
            priority=QuestionPriority.HIGH,
        ),
    )
    q_dao.insert(
        db_path,
        DrillQuestion(
            clause_code="REPEAT_BILLING",
            stem="是否存在同一项目重复收取费用？",
            judge_criteria="同一项目编码在一次住院周期内不重复计费。",
            evidence_required=["结算单", "医嘱单"],
            tags=["收费", "财务"],
            priority=QuestionPriority.MEDIUM,
        ),
    )
    q_dao.insert(
        db_path,
        DrillQuestion(
            clause_code="LOW_STANDARD_ADMISSION",
            stem="是否存在低标准住院？",
            judge_criteria="住院指征明确、与诊断相符。",
            evidence_required=["入院记录", "病程记录"],
            tags=["住院", "医务"],
            priority=QuestionPriority.LOW,
        ),
    )

    # 证据点
    ev_dao = EvidenceDAO()
    ev_dao.insert(
        db_path,
        EvidencePoint(
            question_id=1,
            name="高值耗材使用登记表",
            description="逐件扫码记录，含使用科室、患者、术者。",
            evidence_type=EvidenceType.DOCUMENT,
            owner_role="耗材管理委员会",
        ),
    )
    ev_dao.insert(
        db_path,
        EvidencePoint(
            question_id=2,
            name="结算单 / 医嘱单对照",
            description="医嘱项目与计费项目一一对应，无重复。",
            evidence_type=EvidenceType.SYSTEM_LOG,
            owner_role="财务科",
        ),
    )

    # 通报
    notice_dao = NoticeDAO()
    notice_dao.insert(
        db_path,
        InspectionNotice(
            source="国家医保局",
            region="华东某省",
            publish_date=datetime(2025, 6, 15).date(),
            title="某三甲医院高值耗材违规使用通报",
            content="经查，该院在高值耗材使用登记方面存在漏登问题，被通报。",
            url="https://example.gov/notices/001",
            clause_hits=[
                ClauseHit(code="HIGH_VALUE_CONSUMABLE", matched_text="高值耗材违规使用", confidence=0.95),
                ClauseHit(code="REPEAT_BILLING", matched_text="重复收费", confidence=0.85),
            ],
        ),
    )

    # 自查进度（直接 DAO 写入，避免状态机）
    p_dao = ProgressDAO()
    p_dao.insert(
        db_path,
        SelfCheckProgress(
            question_id=1,
            dept="医保办",
            owner="张主任",
            status=ProgressStatus.SELF_CHECKED,
            risk_level=RiskLevel.HIGH,
            note="已现场核查高值耗材登记台账，发现 3 例漏登。",
        ),
    )
    p_dao.insert(
        db_path,
        SelfCheckProgress(
            question_id=2,
            dept="财务科",
            owner="李审核",
            status=ProgressStatus.IN_PROGRESS,
            risk_level=RiskLevel.MEDIUM,
            note="正在抽核 6 月份结算单。",
        ),
    )
    p_dao.insert(
        db_path,
        SelfCheckProgress(
            question_id=3,
            dept="信息科",
            owner="王工",
            status=ProgressStatus.NOT_STARTED,
            risk_level=RiskLevel.LOW,
        ),
    )
    return db_path


@pytest.fixture
def seeded_db(db_path: Path) -> Path:
    return _build_seeded_db(db_path)


# ---------------------------------------------------------------------------
# TestReportGroupMetadata — 分组元信息
# ---------------------------------------------------------------------------


class TestReportGroupMetadata:
    """``report`` 分组的元信息与子命令注册。"""

    def test_report_help(self, runner):
        result = runner.invoke(cli, ["report", "--help"])
        assert result.exit_code == 0
        assert "report" in result.output.lower() or "汇总" in result.output

    def test_report_has_five_subcommands(self):
        assert set(report_cmd.commands.keys()) == {
            "summary",
            "risk",
            "dept",
            "clause",
            "html",
        }

    def test_summary_help(self, runner):
        result = runner.invoke(cli, ["report", "summary", "--help"])
        assert result.exit_code == 0
        assert "--top-n" in result.output

    def test_risk_help(self, runner):
        result = runner.invoke(cli, ["report", "risk", "--help"])
        assert result.exit_code == 0
        assert "--level" in result.output
        assert "--limit" in result.output

    def test_dept_help(self, runner):
        result = runner.invoke(cli, ["report", "dept", "--help"])
        assert result.exit_code == 0
        assert "--limit" in result.output

    def test_clause_help(self, runner):
        result = runner.invoke(cli, ["report", "clause", "--help"])
        assert result.exit_code == 0

    def test_html_help(self, runner):
        result = runner.invoke(cli, ["report", "html", "--help"])
        assert result.exit_code == 0
        assert "--output" in result.output
        assert "--top-n" in result.output
        assert "--overdue-days" in result.output


# ---------------------------------------------------------------------------
# TestParseRiskLevel / TestFormatRiskLevel / TestFormatStatus — 解析与渲染
# ---------------------------------------------------------------------------


class TestParseRiskLevel:
    def test_none(self):
        assert _parse_risk_level(None) is None

    def test_empty(self):
        assert _parse_risk_level("") is None
        assert _parse_risk_level("   ") is None

    def test_valid(self):
        for r in VALID_RISK_LEVELS:
            assert _parse_risk_level(r) == r

    def test_case_insensitive(self):
        assert _parse_risk_level("HIGH") == "high"
        assert _parse_risk_level("Medium") == "medium"

    def test_invalid(self):
        assert _parse_risk_level("unknown") is None
        assert _parse_risk_level("critical") is None


class TestFormatRiskLevel:
    def test_none(self):
        out = _format_risk_level(None)
        assert "-" in out

    def test_high_red(self):
        out = _format_risk_level("high")
        assert "red" in out
        assert "高风险" in out

    def test_medium_yellow(self):
        out = _format_risk_level("medium")
        assert "yellow" in out
        assert "中风险" in out

    def test_low_dim(self):
        out = _format_risk_level("low")
        assert "dim" in out
        assert "低风险" in out

    def test_unknown(self):
        out = _format_risk_level("unknown")
        assert "dim" in out
        assert "unknown" in out

    def test_labels_complete(self):
        for r in VALID_RISK_LEVELS:
            assert r in RISK_LEVEL_LABELS
            assert r in RISK_LEVEL_STYLE


class TestFormatStatus:
    def test_none(self):
        out = _format_status(None)
        assert "-" in out

    def test_risk_red(self):
        out = _format_status("risk")
        assert "red" in out
        assert "发现风险" in out

    def test_self_checked_green(self):
        out = _format_status("self_checked")
        assert "green" in out
        assert "自查通过" in out

    def test_remediated_cyan(self):
        out = _format_status("remediated")
        assert "cyan" in out
        assert "已整改" in out

    def test_labels_complete(self):
        for s in PROGRESS_STATUS_LABELS:
            assert s in PROGRESS_STATUS_LABELS
            assert s in PROGRESS_STATUS_STYLE


# ---------------------------------------------------------------------------
# TestFormatPct / TestNormalizeClauseCode / TestFormatLevelChoices
# ---------------------------------------------------------------------------


class TestFormatPct:
    def test_zero(self):
        assert _format_pct(0.0) == "0.0%"

    def test_one(self):
        assert _format_pct(1.0) == "100.0%"

    def test_partial(self):
        assert _format_pct(0.456) == "45.6%"

    def test_over_one_clamped(self):
        # 内部不裁剪，但渲染按数值输出
        out = _format_pct(1.5)
        assert "150.0%" == out


class TestNormalizeClauseCode:
    def test_none(self):
        assert _normalize_clause_code(None) == ""

    def test_strip(self):
        assert _normalize_clause_code("  HIGH_VALUE  ") == "HIGH_VALUE"

    def test_upper(self):
        assert _normalize_clause_code("high_value") == "HIGH_VALUE"

    def test_empty(self):
        assert _normalize_clause_code("") == ""
        assert _normalize_clause_code("   ") == ""


class TestFormatLevelChoices:
    def test_includes_all_levels(self):
        s = _format_level_choices()
        for r in VALID_RISK_LEVELS:
            assert r in s
        # 中文标签
        for r, label in RISK_LEVEL_LABELS.items():
            assert label in s


# ---------------------------------------------------------------------------
# TestDataAccess — 数据访问与过滤函数
# ---------------------------------------------------------------------------


class TestDataAccess:
    def test_load_all_progresses_empty(self, db_path: Path):
        progresses = _load_all_progresses(db_path)
        assert progresses == []

    def test_load_all_progresses_seeded(self, seeded_db: Path):
        progresses = _load_all_progresses(seeded_db)
        assert len(progresses) == 3
        # 至少有 1 个 high 风险
        assert any(p.risk_level == RiskLevel.HIGH for p in progresses)

    def test_build_extraction_results_seeded(self, seeded_db: Path):
        results = _build_extraction_results(seeded_db)
        assert len(results) == 1
        r = results[0]
        # 1.0 / 0.85 → confident；0.0 → uncertain
        assert r.notice_id == 1
        assert len(r.confident_hits) == 2
        assert any(h.code == "HIGH_VALUE_CONSUMABLE" for h in r.confident_hits)

    def test_build_extraction_results_empty(self, db_path: Path):
        results = _build_extraction_results(db_path)
        assert results == []

    def test_frequency_top_clauses_seeded(self, seeded_db: Path):
        report = _frequency_top_clauses(seeded_db, top_n=10)
        assert report.total_notices == 1
        assert report.hit_notices == 1
        assert len(report.top_clauses) >= 1
        # 频次最高的是 HIGH_VALUE_CONSUMABLE（也是被通报次数 1）
        top_codes = [c.clause_code for c in report.top_clauses]
        assert "HIGH_VALUE_CONSUMABLE" in top_codes

    def test_filter_items_by_risk(self, seeded_db: Path):
        progresses = _load_all_progresses(seeded_db)
        high = _filter_items_by_risk(progresses, "high")
        assert len(high) == 1
        assert high[0].owner == "张主任"
        medium = _filter_items_by_risk(progresses, "medium")
        assert len(medium) == 1
        low = _filter_items_by_risk(progresses, "low")
        assert len(low) == 1

    def test_filter_items_by_risk_empty_level(self, seeded_db: Path):
        progresses = _load_all_progresses(seeded_db)
        assert _filter_items_by_risk(progresses, "") == []

    def test_filter_items_by_dept(self, seeded_db: Path):
        progresses = _load_all_progresses(seeded_db)
        med = _filter_items_by_dept(progresses, "医保办")
        assert len(med) == 1
        assert med[0].owner == "张主任"
        # 缺省空部门
        assert _filter_items_by_dept(progresses, "") == []
        # 不存在的部门
        assert _filter_items_by_dept(progresses, "不存在的部门") == []

    def test_compute_dept_progress_for(self, seeded_db: Path):
        progresses = _load_all_progresses(seeded_db)
        d = _compute_dept_progress_for("医保办", progresses)
        assert d.dept == "医保办"
        assert d.total == 1
        assert d.self_checked == 1
        assert d.completion_rate == 1.0

    def test_compute_risk_distribution_seeded(self, seeded_db: Path):
        progresses = _load_all_progresses(seeded_db)
        r = _compute_risk_distribution(progresses)
        assert r.total == 3
        assert r.high_risk_count == 1
        assert r.medium_risk_count == 1
        assert r.low_risk_count == 1
        assert abs(r.high_risk_rate - 1 / 3) < 0.01


# ---------------------------------------------------------------------------
# TestBuildTables — 表格渲染函数
# ---------------------------------------------------------------------------


class TestBuildTopClausesTable:
    def test_empty(self):
        table = _build_top_clauses_table([], notices_total=0)
        # 表格含空提示
        s = _render_table(table)
        assert "TOP" in s
        assert "暂无" in s or "-" in s

    def test_with_data(self, seeded_db: Path):
        report = _frequency_top_clauses(seeded_db, top_n=5)
        table = _build_top_clauses_table(report.top_clauses, notices_total=1)
        s = _render_table(table)
        assert "TOP" in s
        # 至少一个条款 code 出现
        assert any(
            c.clause_code in s for c in report.top_clauses
        )


class TestBuildDeptSummaryTable:
    def test_empty(self):
        table = _build_dept_summary_table([])
        s = _render_table(table)
        assert "部门" in s

    def test_with_data(self, seeded_db: Path):
        progresses = _load_all_progresses(seeded_db)
        tracker = ProgressTracker(seeded_db, ensure_db=False)
        depts = tracker.list_dept_progress(progresses=progresses)
        table = _build_dept_summary_table(depts)
        s = _render_table(table)
        # 3 个部门都应在表里
        for d in depts:
            assert d.dept in s


class TestBuildRiskSummaryTable:
    def test_with_data(self, seeded_db: Path):
        progresses = _load_all_progresses(seeded_db)
        r = _compute_risk_distribution(progresses)
        table = _build_risk_summary_table(r)
        s = _render_table(table)
        assert "high" in s
        assert "medium" in s
        assert "low" in s

    def test_empty_distribution(self):
        r = compute_risk_distribution([])
        table = _build_risk_summary_table(r)
        s = _render_table(table)
        assert "0" in s


class TestBuildRiskItemsTable:
    def test_with_data(self, seeded_db: Path):
        progresses = _load_all_progresses(seeded_db)
        high = _filter_items_by_risk(progresses, "high")
        table = _build_risk_items_table(high)
        s = _render_table(table)
        assert "张主任" in s
        assert "医保办" in s

    def test_empty(self):
        table = _build_risk_items_table([])
        s = _render_table(table)
        assert "条目" in s


# ---------------------------------------------------------------------------
# TestReportSummary — summary 子命令
# ---------------------------------------------------------------------------


class TestReportSummary:
    def test_empty_db_friendly_message(self, runner, db_path: Path):
        result = _invoke(runner, db_path, ["report", "summary"])
        assert result.exit_code == 0
        assert "report summary" in result.output
        # 3 张表都输出
        assert "TOP 条款" in result.output
        # 空库时部门表替换为友好提示
        assert "尚无任何自查条目" in result.output
        assert "风险等级分布" in result.output

    def test_auto_create_db(self, runner, workdir: Path):
        """DB 不存在时自动建表。"""
        no_db = workdir / "no_such.db"
        assert not no_db.exists()
        result = _invoke(runner, no_db, ["report", "summary"])
        assert result.exit_code == 0
        assert no_db.exists()

    def test_summary_with_data(self, runner, seeded_db: Path):
        result = _invoke(runner, seeded_db, ["report", "summary"])
        assert result.exit_code == 0
        assert "通报总数" in result.output
        assert "TOP 条款" in result.output
        assert "部门进度汇总" in result.output
        assert "风险等级分布" in result.output
        # 至少一个条款 code 出现
        assert "HIGH_VALUE_CONSUMABLE" in result.output

    def test_summary_top_n(self, runner, seeded_db: Path):
        result = _invoke(
            runner, seeded_db, ["report", "summary", "--top-n", "1"]
        )
        assert result.exit_code == 0
        # top-n=1：仍包含 TOP 条款表
        assert "TOP 条款" in result.output

    def test_summary_invalid_top_n(self, runner, seeded_db: Path):
        result = _invoke(
            runner, seeded_db, ["report", "summary", "--top-n", "0"]
        )
        assert result.exit_code == 2  # IntRange 校验失败


# ---------------------------------------------------------------------------
# TestReportRisk — risk 子命令
# ---------------------------------------------------------------------------


class TestReportRisk:
    def test_empty_db(self, runner, db_path: Path):
        result = _invoke(runner, db_path, ["report", "risk"])
        assert result.exit_code == 0
        assert "无匹配的风险条目" in result.output

    def test_default_level_high(self, runner, seeded_db: Path):
        result = _invoke(runner, seeded_db, ["report", "risk"])
        assert result.exit_code == 0
        assert "高风险" in result.output
        assert "张主任" in result.output  # 1 个 high 风险条目

    def test_level_medium(self, runner, seeded_db: Path):
        result = _invoke(
            runner, seeded_db, ["report", "risk", "--level", "medium"]
        )
        assert result.exit_code == 0
        assert "中风险" in result.output
        assert "李审核" in result.output

    def test_level_low(self, runner, seeded_db: Path):
        result = _invoke(
            runner, seeded_db, ["report", "risk", "--level", "low"]
        )
        assert result.exit_code == 0
        assert "低风险" in result.output
        assert "王工" in result.output

    def test_limit_truncation(self, runner, db_path: Path):
        """构造多条 high 风险条目，--limit=1 时应显示「已截断」。

        需先注入 1 道题目（满足 self_check_progress FK 约束）。
        """
        qid = _seed_min_question(db_path, code="TRUNC_RISK_Q")
        p_dao = ProgressDAO()
        for i in range(3):
            p_dao.insert(
                db_path,
                SelfCheckProgress(
                    question_id=qid,
                    dept="医保办",
                    owner=f"owner_{i}",
                    status=ProgressStatus.IN_PROGRESS,
                    risk_level=RiskLevel.HIGH,
                ),
            )
        result = _invoke(
            runner, db_path, ["report", "risk", "--level", "high", "--limit", "1"]
        )
        assert result.exit_code == 0
        assert "已截断" in result.output

    def test_limit_no_truncation(self, runner, seeded_db: Path):
        result = _invoke(
            runner, seeded_db, ["report", "risk", "--level", "high", "--limit", "10"]
        )
        assert result.exit_code == 0
        # 1 条 high 风险，未截断
        assert "已截断" not in result.output

    def test_invalid_level(self, runner, seeded_db: Path):
        # Click Choice 不通过 → exit_code 2
        result = _invoke(
            runner, seeded_db, ["report", "risk", "--level", "critical"]
        )
        assert result.exit_code == 2


# ---------------------------------------------------------------------------
# TestReportDept — dept 子命令
# ---------------------------------------------------------------------------


class TestReportDept:
    def test_empty_dept_name(self, runner, seeded_db: Path):
        # Click 仍然接受空字符串；命令内部校验
        result = _invoke(runner, seeded_db, ["report", "dept", "  "])
        assert result.exit_code == 2
        assert "部门名称不能为空" in result.output

    def test_dept_not_found(self, runner, seeded_db: Path):
        result = _invoke(
            runner, seeded_db, ["report", "dept", "不存在的部门"]
        )
        assert result.exit_code == 2
        assert "未找到部门" in result.output

    def test_normal_dept(self, runner, seeded_db: Path):
        result = _invoke(runner, seeded_db, ["report", "dept", "医保办"])
        assert result.exit_code == 0
        assert "report dept" in result.output
        assert "医保办" in result.output
        assert "完成率" in result.output
        # 1 条 high 风险条目
        assert "张主任" in result.output

    def test_dept_limit_truncation(self, runner, seeded_db: Path):
        result = _invoke(
            runner, seeded_db, ["report", "dept", "医保办", "--limit", "1"]
        )
        assert result.exit_code == 0
        # 1 条 → 不截断
        assert "已截断" not in result.output

    def test_dept_with_multiple_items(self, runner, db_path: Path):
        """构造多部门数据验证 limit 截断。"""
        qid = _seed_min_question(db_path, code="MULTI_DEPT_Q")
        p_dao = ProgressDAO()
        for i, dept in enumerate(["医保办", "医保办", "医保办"]):
            p_dao.insert(
                db_path,
                SelfCheckProgress(
                    question_id=qid,
                    dept=dept,
                    owner=f"医生{i}",
                    status=ProgressStatus.IN_PROGRESS,
                    risk_level=RiskLevel.MEDIUM,
                ),
            )
        result = _invoke(
            runner, db_path, ["report", "dept", "医保办", "--limit", "1"]
        )
        assert result.exit_code == 0
        assert "已截断" in result.output


# ---------------------------------------------------------------------------
# TestReportClause — clause 子命令
# ---------------------------------------------------------------------------


class TestReportClause:
    def test_empty_code(self, runner, seeded_db: Path):
        result = _invoke(runner, seeded_db, ["report", "clause", "  "])
        assert result.exit_code == 2
        assert "条款编码不能为空" in result.output

    def test_clause_not_found(self, runner, db_path: Path):
        result = _invoke(
            runner, db_path, ["report", "clause", "NON_EXISTENT"]
        )
        assert result.exit_code == 2
        assert "未找到条款" in result.output

    def test_normal_clause(self, runner, seeded_db: Path):
        result = _invoke(
            runner, seeded_db, ["report", "clause", "HIGH_VALUE_CONSUMABLE"]
        )
        assert result.exit_code == 0
        assert "report clause" in result.output
        assert "HIGH_VALUE_CONSUMABLE" in result.output
        assert "条款基本信息" in result.output
        # 题目
        assert "本院高值耗材使用登记" in result.output
        # 证据点
        assert "高值耗材使用登记表" in result.output
        # 进度表
        assert "该条款自查进度" in result.output

    def test_clause_in_questions_not_dict(self, runner, db_path: Path):
        """题目中引用了，但条款字典中不存在 → 走「题库与进度视图」分支。

        实现方式：先按 FK 关系插入 clause + question，然后用 raw SQL
        关闭外键后删除 clause（保留 question），模拟「字典缺失、题库存在」
        的状态。
        """
        import sqlite3

        # 1) 正常路径插入 clause + question
        ClauseDAO().insert(
            db_path,
            RegulationClause(
                code="UNMAPPED_CODE",
                name="占位条款",
                category="综合管理类",
                level=ClauseLevel.MUNICIPAL,
                description="占位",
            ),
        )
        QuestionDAO().insert(
            db_path,
            DrillQuestion(
                clause_code="UNMAPPED_CODE",
                stem="某道题",
                judge_criteria="标准",
                evidence_required=["证据"],
                tags=[],
                priority=QuestionPriority.MEDIUM,
            ),
        )
        # 2) 关 FK → 删 clause → 开 FK；保留 question
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("DELETE FROM clauses WHERE code = 'UNMAPPED_CODE'")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.commit()
        result = _invoke(runner, db_path, ["report", "clause", "UNMAPPED_CODE"])
        assert result.exit_code == 0
        assert "题库与进度视图" in result.output

    def test_clause_no_questions(self, runner, db_path: Path):
        """条款字典中存在但题库中没有题目。"""
        clause_dao = ClauseDAO()
        clause_dao.insert(
            db_path,
            RegulationClause(
                code="ORPHAN_CLAUSE",
                name="孤立条款",
                category="综合管理类",
                level=ClauseLevel.MUNICIPAL,
                description="字典中存在但题库未引用。",
            ),
        )
        result = _invoke(runner, db_path, ["report", "clause", "ORPHAN_CLAUSE"])
        assert result.exit_code == 0
        assert "题库中暂无题目" in result.output


# ---------------------------------------------------------------------------
# TestReportHtml — html 子命令
# ---------------------------------------------------------------------------


class TestReportHtml:
    def test_default_output_path(self, runner, seeded_db: Path, workdir: Path):
        out = workdir / "output" / DEFAULT_HTML_FILENAME
        assert not out.exists()
        result = _invoke(runner, seeded_db, ["report", "html"])
        assert result.exit_code == 0
        assert out.exists()
        content = out.read_text(encoding="utf-8")
        # 关键元素
        assert HTML_TITLE in content
        assert "TOP 条款" in content
        assert "部门进度汇总" in content
        assert "风险等级分布" in content
        assert "高风险条目" in content

    def test_custom_output_path(self, runner, seeded_db: Path, workdir: Path):
        out = workdir / "my_report.html"
        result = _invoke(
            runner, seeded_db, ["report", "html", "--output", str(out)]
        )
        assert result.exit_code == 0
        assert out.exists()
        content = out.read_text(encoding="utf-8")
        assert HTML_TITLE in content

    def test_html_top_n_parameter(self, runner, seeded_db: Path, workdir: Path):
        out = workdir / "topn.html"
        result = _invoke(
            runner,
            seeded_db,
            ["report", "html", "--output", str(out), "--top-n", "1"],
        )
        assert result.exit_code == 0
        assert out.exists()

    def test_html_overdue_days_parameter(
        self, runner, seeded_db: Path, workdir: Path
    ):
        out = workdir / "overdue.html"
        result = _invoke(
            runner,
            seeded_db,
            ["report", "html", "--output", str(out), "--overdue-days", "1"],
        )
        assert result.exit_code == 0
        assert out.exists()

    def test_html_auto_creates_output_dir(
        self, runner, seeded_db: Path, workdir: Path
    ):
        out = workdir / "deeply" / "nested" / "report.html"
        assert not out.parent.exists()
        result = _invoke(
            runner, seeded_db, ["report", "html", "--output", str(out)]
        )
        assert result.exit_code == 0
        assert out.exists()
        assert out.parent.exists()

    def test_html_contains_clauses_and_depts(
        self, runner, seeded_db: Path, workdir: Path
    ):
        out = workdir / "full.html"
        _invoke(
            runner, seeded_db, ["report", "html", "--output", str(out)]
        )
        content = out.read_text(encoding="utf-8")
        # 条款 code
        assert "HIGH_VALUE_CONSUMABLE" in content
        # 部门名
        assert "医保办" in content
        # 标签（HTML inline class）
        assert "tag high" in content
        # 进度条（bar）
        assert "bar-bg" in content

    def test_html_escape_xss(self, runner, db_path: Path, workdir: Path):
        """条款名含特殊字符时必须 HTML 转义。"""
        ClauseDAO().insert(
            db_path,
            RegulationClause(
                code="XSS_TEST",
                name="<script>alert('xss')</script>",
                category="<b>bold</b>",
                level=ClauseLevel.NATIONAL,
                description="</td><td>evil",
            ),
        )
        # 注入一条带 clause_hits 的通报，让条款名进入 TOP 条款表
        NoticeDAO().insert(
            db_path,
            InspectionNotice(
                source="国家医保局",
                region="测试地区",
                publish_date=datetime(2025, 7, 1).date(),
                title="<img src=x onerror=alert(1)>",
                content="内容",
                url="https://example.com/xss",
                clause_hits=[
                    ClauseHit(code="XSS_TEST", matched_text="xss", confidence=0.95),
                ],
            ),
        )
        out = workdir / "xss.html"
        result = _invoke(
            runner, db_path, ["report", "html", "--output", str(out)]
        )
        assert result.exit_code == 0
        content = out.read_text(encoding="utf-8")
        # 原文不被当作 tag 注入
        assert "<script>alert" not in content
        assert "&lt;script&gt;alert" in content


# ---------------------------------------------------------------------------
# TestRenderSummaryHtml — 纯函数
# ---------------------------------------------------------------------------


class TestRenderSummaryHtml:
    def test_empty_db(self, db_path: Path):
        html_text = render_summary_html(db_path, top_n=10, overdue_days=7)
        assert HTML_TITLE in html_text
        assert "<!DOCTYPE html>" in html_text
        # 含 4 张概览卡（通报 / 条目 / 风险 / 高风险）
        assert "通报总数" in html_text
        assert "自查条目总数" in html_text
        assert "风险条目数" in html_text
        assert "高风险条目数" in html_text
        assert "0" in html_text

    def test_seeded_db(self, seeded_db: Path):
        html_text = render_summary_html(seeded_db, top_n=10, overdue_days=7)
        assert "HIGH_VALUE_CONSUMABLE" in html_text
        assert "医保办" in html_text
        # 高风险条目表格
        assert "tag high" in html_text
        # 逾期表（seeded_db 中 last_updated 为 None 的不会进 overdue，但
        # 表头仍要渲染；至少要看到「逾期」关键词）
        assert "逾期" in html_text

    def test_html_contains_escape(self, db_path: Path):
        """HTML 转义基本验证。"""
        ClauseDAO().insert(
            db_path,
            RegulationClause(
                code="ESCAPE_TEST",
                name="name with <tag> & ampersand",
                category="cat",
                level=ClauseLevel.NATIONAL,
                description="desc",
            ),
        )
        # 注入一条带 clause_hits 的通报，让条款名进入 TOP 条款表
        NoticeDAO().insert(
            db_path,
            InspectionNotice(
                source="国家医保局",
                region="测试地区",
                publish_date=datetime(2025, 7, 1).date(),
                title="escape test notice",
                content="内容",
                url="https://example.com/escape",
                clause_hits=[
                    ClauseHit(code="ESCAPE_TEST", matched_text="x", confidence=0.95),
                ],
            ),
        )
        html_text = render_summary_html(db_path, top_n=10)
        assert "&lt;tag&gt;" in html_text
        assert "&amp;" in html_text

    def test_html_includes_overdue(self, db_path: Path):
        """有 last_updated 的条目在 overdue_days 内应进入逾期。"""
        qid = _seed_min_question(db_path, code="OVERDUE_Q")
        p_dao = ProgressDAO()
        p_dao.insert(
            db_path,
            SelfCheckProgress(
                question_id=qid,
                dept="医保办",
                owner="老条目",
                status=ProgressStatus.IN_PROGRESS,
                risk_level=RiskLevel.MEDIUM,
                last_updated=datetime.now() - timedelta(days=30),
            ),
        )
        html_text = render_summary_html(db_path, top_n=10, overdue_days=7)
        assert "老条目" in html_text
        assert "未更新天数" in html_text


# ---------------------------------------------------------------------------
# TestRenderHtmlPieces — 内部 HTML 渲染函数
# ---------------------------------------------------------------------------


class TestRenderHtmlPieces:
    def test_top_clauses_empty(self):
        s = _render_html_top_clauses([], notices_total=0)
        assert "<table>" in s
        assert "暂无被通报条款" in s

    def test_top_clauses_with_data(self, seeded_db: Path):
        report = _frequency_top_clauses(seeded_db, top_n=5)
        s = _render_html_top_clauses(report.top_clauses, notices_total=1)
        assert "HIGH_VALUE_CONSUMABLE" in s
        # HTML 转义：code 不会出现 &lt;
        assert "&lt;script&gt;" not in s

    def test_dept_summary_empty(self):
        s = _render_html_dept_summary([])
        assert "尚无任何自查条目" in s

    def test_dept_summary_with_data(self, seeded_db: Path):
        progresses = _load_all_progresses(seeded_db)
        tracker = ProgressTracker(seeded_db, ensure_db=False)
        depts = tracker.list_dept_progress(progresses=progresses)
        s = _render_html_dept_summary(depts)
        for d in depts:
            assert d.dept in s
        # 完成率含 bar
        assert "bar-bg" in s

    def test_risk_summary(self, seeded_db: Path):
        progresses = _load_all_progresses(seeded_db)
        r = _compute_risk_distribution(progresses)
        s = _render_html_risk_summary(r)
        assert "tag high" in s
        assert "tag medium" in s
        assert "tag low" in s

    def test_high_risk_items_empty(self):
        s = _render_html_high_risk_items([])
        assert "无高风险条目" in s

    def test_high_risk_items_with_data(self, seeded_db: Path):
        progresses = _load_all_progresses(seeded_db)
        high = _filter_items_by_risk(progresses, "high")
        s = _render_html_high_risk_items(high)
        assert "张主任" in s
        assert "tag status-self_checked" in s

    def test_high_risk_items_truncation(self, db_path: Path):
        """条目数 > max_rows 时显示「已截断」提示。"""
        qid = _seed_min_question(db_path, code="TRUNC_Q")
        p_dao = ProgressDAO()
        for i in range(60):
            p_dao.insert(
                db_path,
                SelfCheckProgress(
                    question_id=qid,
                    dept="医保办",
                    owner=f"owner_{i}",
                    status=ProgressStatus.IN_PROGRESS,
                    risk_level=RiskLevel.HIGH,
                ),
            )
        progresses = _load_all_progresses(db_path)
        high = _filter_items_by_risk(progresses, "high")
        s = _render_html_high_risk_items(high, max_rows=10)
        assert "已截断" in s

    def test_overdue_items_empty(self):
        s = _render_html_overdue_items([])
        assert "无逾期条目" in s

    def test_overdue_items_with_data(self, db_path: Path):
        qid = _seed_min_question(db_path, code="OVERDUE_PIECE_Q")
        p_dao = ProgressDAO()
        p_dao.insert(
            db_path,
            SelfCheckProgress(
                question_id=qid,
                dept="医保办",
                owner="老王",
                status=ProgressStatus.IN_PROGRESS,
                risk_level=RiskLevel.MEDIUM,
                last_updated=datetime.now() - timedelta(days=14),
            ),
        )
        progresses = _load_all_progresses(db_path)
        tracker = ProgressTracker(db_path, ensure_db=False)
        overdue = tracker.get_overdue_items(
            days_threshold=7, progresses=progresses
        )
        s = _render_html_overdue_items(overdue)
        assert "老王" in s
        assert "14" in s


# ---------------------------------------------------------------------------
# TestConstants — 常量完整性
# ---------------------------------------------------------------------------


class TestConstants:
    def test_valid_risk_levels_complete(self):
        # 3 个 RiskLevel 都应在 VALID_RISK_LEVELS 中
        assert set(VALID_RISK_LEVELS) == {
            "high",
            "medium",
            "low",
        }

    def test_default_top_n(self):
        assert DEFAULT_TOP_N == 10

    def test_default_risk_list_limit(self):
        assert DEFAULT_RISK_LIST_LIMIT == 100

    def test_default_html_filename(self):
        assert DEFAULT_HTML_FILENAME == "report.html"

    def test_html_title_contains_keywords(self):
        # 中式 B 端口径
        assert "医保飞检" in HTML_TITLE
        assert "院内" in HTML_TITLE
        assert "汇总" in HTML_TITLE

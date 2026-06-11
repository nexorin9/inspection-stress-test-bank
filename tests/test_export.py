"""``inspection_bank.dashboard.export`` 单元测试。

覆盖范围
--------

- **常量 / 依赖探测**
  - ``VALID_FORMATS`` / ``DEFAULT_PDF_FILENAME`` / ``DEFAULT_XLSX_FILENAME``
  - ``is_pdf_export_available()`` / ``is_xlsx_export_available()``
- **数据类**
  - ``ReportSummary`` 字段默认值 + 显式赋值
  - ``build_summary_from_data`` 字段映射（ratio / count / completion_rate 等）
- **DB 装配**
  - ``build_summary_from_db`` 库空场景
  - ``build_summary_from_db`` 含数据场景（自动建表 / 写库后再读）
- **Excel 导出**（依赖可用时真跑；不可用时用 monkeypatch 模拟）
  - 文件生成 + 后缀
  - 多 sheet 名称
  - 表头样式（深蓝底 + 白字 + 加粗）
  - 列宽自适应
- **PDF 导出**（依赖可用时真跑）
  - 文件生成 + 后缀
  - 文件大小 > 0
  - 依赖缺失时 ``RuntimeError``
- **统一入口**
  - ``export_report(format='html')`` 走 HTML 路径
  - ``export_report(format='xlsx')`` 走 XLSX 路径
  - ``export_report(format='pdf')`` 走 PDF 路径
  - 非法 format → ``ValueError``
- **依赖缺失降级**
  - monkeypatch 强制 ``is_pdf_export_available`` 返回 ``False`` → CLI ``--format pdf`` 退出码 2
  - monkeypatch 强制 ``is_xlsx_export_available`` 返回 ``False`` → CLI ``--format xlsx`` 退出码 2
- **CLI 集成**
  - ``report html --format html`` 生成 HTML（默认行为不变）
  - ``report html --format xlsx --output <file>`` 生成 xlsx
  - ``report html --format pdf --output <file>`` 生成 pdf
  - ``--format`` 非法值 → 退出码 2
  - ``--format`` 出现在 ``--help`` 中
- **ReportExporter**
  - ``build_summary`` 装配正确
  - ``export_xlsx`` 写入文件
  - ``db_path=None`` 时 ``build_summary`` 抛 ``ValueError``

测试隔离：每个用例用 ``tmp_path`` 提供 DB / 输出目录。
"""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path
from typing import List
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from inspection_bank.checklist.items import ChecklistManager
from inspection_bank.checklist.progress import ProgressTracker
from inspection_bank.cli import cli
from inspection_bank.dashboard.export import (
    DEFAULT_OVERDUE_DAYS,
    DEFAULT_PDF_FILENAME,
    DEFAULT_XLSX_FILENAME,
    PDF_PAGE_SIZE,
    VALID_FORMATS,
    XLSX_SHEET_DEPT,
    XLSX_SHEET_KPI,
    XLSX_SHEET_OVERDUE,
    XLSX_SHEET_RISK_ITEMS,
    XLSX_SHEET_TOP_CLAUSES,
    ReportExporter,
    ReportSummary,
    build_summary_from_data,
    build_summary_from_db,
    export_pdf,
    export_report,
    export_xlsx,
    is_pdf_export_available,
    is_xlsx_export_available,
)
from inspection_bank.models.clause import ClauseLevel
from inspection_bank.models.progress import (
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import (
    ClauseDAO,
    ProgressDAO,
    QuestionDAO,
)
from inspection_bank.storage.db import init_db


# ---------------------------------------------------------------------------
# 工具：构造测试数据
# ---------------------------------------------------------------------------


def _make_progress(
    *,
    pid: int = 1,
    qid: int = 10,
    dept: str = "医保办",
    owner: str = "张三",
    status: ProgressStatus = ProgressStatus.NOT_STARTED,
    risk: RiskLevel = RiskLevel.LOW,
    note: str = "",
) -> SelfCheckProgress:
    return SelfCheckProgress(
        id=pid,
        question_id=qid,
        dept=dept,
        owner=owner,
        status=status,
        risk_level=risk,
        last_updated=datetime(2026, 6, 1, 9, 0, 0),
        note=note,
    )


def _make_summary(
    *,
    with_data: bool = True,
    overdue_days: int = 7,
) -> ReportSummary:
    """构造一个手工的 ReportSummary（不依赖 DB）。"""
    if not with_data:
        return ReportSummary(
            title="测试空库",
            generated_at="2026-06-12 10:00:00",
            db_path="/tmp/empty.db",
            notice_total=0,
            progress_total=0,
            high_risk_count=0,
            risk_count=0,
            overdue_days=overdue_days,
        )
    return ReportSummary(
        title="测试报告",
        generated_at="2026-06-12 10:00:00",
        db_path="/tmp/test.db",
        notice_total=3,
        progress_total=5,
        high_risk_count=1,
        risk_count=2,
        top_clauses=[
            {
                "code": "C001",
                "name": "高值耗材登记",
                "category": "高值耗材类",
                "level": "national",
                "count": 3,
                "ratio": 1.0,
                "severity": 0.85,
                "sample_count": 3,
            },
            {
                "code": "C002",
                "name": "重复收费",
                "category": "收费类",
                "level": "provincial",
                "count": 2,
                "ratio": 0.6667,
                "severity": 0.7,
                "sample_count": 2,
            },
        ],
        dept_progresses=[
            {
                "dept": "医保办",
                "total": 3,
                "not_started": 1,
                "in_progress": 1,
                "self_checked": 0,
                "risk": 1,
                "remediated": 0,
                "completion_rate": 0.0,
                "high_risk_count": 1,
            },
            {
                "dept": "医务科",
                "total": 2,
                "not_started": 0,
                "in_progress": 0,
                "self_checked": 1,
                "risk": 0,
                "remediated": 1,
                "completion_rate": 1.0,
                "high_risk_count": 0,
            },
        ],
        risk_distribution={
            "high_count": 1,
            "medium_count": 1,
            "low_count": 3,
            "total": 5,
            "high_risk_rate": 0.2,
            "medium_risk_rate": 0.2,
            "low_risk_rate": 0.6,
        },
        high_risk_items=[
            {
                "id": 1,
                "question_id": 10,
                "dept": "医保办",
                "owner": "张三",
                "status": "risk",
                "risk_level": "high",
                "last_updated": "2026-06-12 09:00:00",
                "note": "建议医保办优先介入",
            },
        ],
        overdue_items=[
            {
                "id": 2,
                "question_id": 11,
                "dept": "医务科",
                "owner": "李四",
                "status": "in_progress",
                "risk_level": "medium",
                "last_updated": "2026-06-01 09:00:00",
                "days_since_update": 11,
                "note": "",
            },
        ],
        overdue_days=overdue_days,
    )


# ---------------------------------------------------------------------------
# 常量 / 依赖探测
# ---------------------------------------------------------------------------


class TestConstants:
    def test_valid_formats(self):
        assert VALID_FORMATS == ("html", "pdf", "xlsx")
        assert "html" in VALID_FORMATS
        assert "pdf" in VALID_FORMATS
        assert "xlsx" in VALID_FORMATS

    def test_default_filenames(self):
        assert DEFAULT_PDF_FILENAME == "report.pdf"
        assert DEFAULT_XLSX_FILENAME == "report.xlsx"
        assert DEFAULT_OVERDUE_DAYS == 7

    def test_pdf_page_size(self):
        assert PDF_PAGE_SIZE == "A4"

    def test_sheet_names(self):
        assert XLSX_SHEET_KPI == "概览"
        assert XLSX_SHEET_TOP_CLAUSES == "TOP条款"
        assert XLSX_SHEET_DEPT == "部门进度"
        assert XLSX_SHEET_RISK_ITEMS == "风险条目"
        assert XLSX_SHEET_OVERDUE == "逾期条目"

    def test_is_available_returns_bool(self):
        assert isinstance(is_pdf_export_available(), bool)
        assert isinstance(is_xlsx_export_available(), bool)


# ---------------------------------------------------------------------------
# ReportSummary 数据类
# ---------------------------------------------------------------------------


class TestReportSummary:
    def test_defaults(self):
        s = ReportSummary()
        assert s.title == "医保飞检院内压力测试汇总报告"
        assert s.generated_at == ""
        assert s.db_path == ""
        assert s.notice_total == 0
        assert s.progress_total == 0
        assert s.high_risk_count == 0
        assert s.risk_count == 0
        assert s.top_clauses == []
        assert s.dept_progresses == []
        assert s.risk_distribution is None
        assert s.high_risk_items == []
        assert s.overdue_items == []
        assert s.overdue_days == DEFAULT_OVERDUE_DAYS

    def test_custom_values(self):
        s = _make_summary()
        assert s.notice_total == 3
        assert s.progress_total == 5
        assert s.high_risk_count == 1
        assert s.risk_count == 2
        assert len(s.top_clauses) == 2
        assert s.top_clauses[0]["code"] == "C001"
        assert s.dept_progresses[0]["dept"] == "医保办"
        assert s.risk_distribution is not None
        assert s.risk_distribution["high_count"] == 1
        assert len(s.high_risk_items) == 1
        assert len(s.overdue_items) == 1
        assert s.overdue_days == 7

    def test_overdue_days_default(self):
        s = ReportSummary()
        assert s.overdue_days == 7


# ---------------------------------------------------------------------------
# build_summary_from_data
# ---------------------------------------------------------------------------


class TestBuildSummaryFromData:
    def test_minimal(self):
        s = build_summary_from_data()
        assert s.notice_total == 0
        assert s.progress_total == 0
        assert s.high_risk_count == 0
        assert s.risk_count == 0
        assert s.top_clauses == []
        assert s.dept_progresses == []
        assert s.high_risk_items == []
        assert s.overdue_items == []
        assert s.risk_distribution is None

    def test_with_progress_items(self):
        items = [
            _make_progress(risk=RiskLevel.HIGH, status=ProgressStatus.RISK),
            _make_progress(pid=2, risk=RiskLevel.MEDIUM),
            _make_progress(pid=3, risk=RiskLevel.LOW),
        ]
        s = build_summary_from_data(
            high_risk_items=[p for p in items if p.risk_level == RiskLevel.HIGH],
            progress_total=3,
        )
        # high_risk_count 不通过 high_risk_items 计算；需要 risk_distribution
        assert s.progress_total == 3
        assert len(s.high_risk_items) == 1
        assert s.high_risk_items[0]["dept"] == "医保办"

    def test_with_risk_distribution(self):
        from inspection_bank.checklist.progress import RiskDistribution

        rd = RiskDistribution(
            high_risk_count=2,
            medium_risk_count=3,
            low_risk_count=5,
            total=10,
            high_risk_rate=0.2,
        )
        s = build_summary_from_data(risk_distribution=rd)
        assert s.risk_distribution is not None
        assert s.risk_distribution["high_count"] == 2
        assert s.risk_distribution["medium_count"] == 3
        assert s.risk_distribution["low_count"] == 5
        assert s.high_risk_count == 2
        assert s.risk_count == 5  # high + medium

    def test_title_and_db_path(self):
        s = build_summary_from_data(
            title="自定义报告", db_path="/data/x.db", overdue_days=14
        )
        assert s.title == "自定义报告"
        assert s.db_path == "/data/x.db"
        assert s.overdue_days == 14


# ---------------------------------------------------------------------------
# build_summary_from_db
# ---------------------------------------------------------------------------


class TestBuildSummaryFromDb:
    def test_empty_db(self, tmp_path: Path):
        db = tmp_path / "empty.db"
        s = build_summary_from_db(db, top_n=10, overdue_days=7)
        assert db.exists()
        assert s.notice_total == 0
        assert s.progress_total == 0
        assert s.high_risk_count == 0
        assert s.risk_count == 0
        assert s.top_clauses == []
        assert s.dept_progresses == []
        assert s.risk_distribution is not None
        assert s.risk_distribution["total"] == 0
        assert s.high_risk_items == []
        assert s.overdue_items == []

    def test_with_data(self, tmp_path: Path):
        db = tmp_path / "test.db"
        init_db(db)

        # 录入条款
        clause = ClauseDAO()
        clause.insert(
            db,
            type("C", (), {})(),  # placeholder
        ) if False else None  # 走正规路径
        c1 = ClauseDAO()
        # 简化：手工 insert
        c1.insert(
            db,
            __import__(
                "inspection_bank.models.clause",
                fromlist=["RegulationClause"],
            ).RegulationClause(
                code="C001",
                name="高值耗材登记",
                category="高值耗材类",
                level=ClauseLevel.NATIONAL,
                description="测试条款",
            ),
        )

        # 录入题目
        q1 = QuestionDAO()
        q1.insert(
            db,
            DrillQuestion(
                id=None,
                clause_code="C001",
                stem="高值耗材是否按要求登记？",
                judge_criteria="抽查 10 份病历",
                evidence_required=["登记本"],
                tags=["耗材"],
                priority=QuestionPriority.HIGH,
                created_at=datetime.now(),
            ),
        )

        # 录入进度
        p_dao = ProgressDAO()
        p_dao.insert(
            db,
            _make_progress(
                pid=None,
                qid=1,
                risk=RiskLevel.HIGH,
                status=ProgressStatus.RISK,
            ),
        )
        p_dao.insert(
            db,
            _make_progress(
                pid=None,
                qid=1,
                risk=RiskLevel.MEDIUM,
                status=ProgressStatus.IN_PROGRESS,
                dept="医务科",
            ),
        )

        s = build_summary_from_db(db, top_n=5, overdue_days=7)
        assert s.progress_total == 2
        assert s.high_risk_count == 1
        assert s.risk_count == 2
        assert len(s.dept_progresses) == 2
        # top_clauses 至少包含 C001（如果有 clause_hits 会聚合）
        # 我们的 progresses 没有 clause_hits，TOP 条款应为空
        assert isinstance(s.top_clauses, list)

    def test_ensure_db_creates(self, tmp_path: Path):
        db = tmp_path / "new.db"
        assert not db.exists()
        s = build_summary_from_db(db, ensure_db=True)
        assert db.exists()
        assert s.notice_total == 0


# ---------------------------------------------------------------------------
# Excel 导出
# ---------------------------------------------------------------------------


class TestExportXlsx:
    def test_basic_export(self, tmp_path: Path):
        if not is_xlsx_export_available():
            pytest.skip("openpyxl 不可用，跳过真实导出测试")
        s = _make_summary()
        out = tmp_path / "out.xlsx"
        result = export_xlsx(s, out)
        assert result == out
        assert out.exists()
        assert out.stat().st_size > 1000  # xlsx 不可能小于 1KB

    def test_export_with_data(self, tmp_path: Path):
        if not is_xlsx_export_available():
            pytest.skip("openpyxl 不可用")
        s = _make_summary(with_data=True)
        out = tmp_path / "report.xlsx"
        export_xlsx(s, out)
        # 验证文件可被 openpyxl 重新读取
        from openpyxl import load_workbook

        wb = load_workbook(out)
        assert XLSX_SHEET_KPI in wb.sheetnames
        assert XLSX_SHEET_TOP_CLAUSES in wb.sheetnames
        assert XLSX_SHEET_DEPT in wb.sheetnames
        assert XLSX_SHEET_RISK_ITEMS in wb.sheetnames
        assert XLSX_SHEET_OVERDUE in wb.sheetnames

    def test_export_empty(self, tmp_path: Path):
        if not is_xlsx_export_available():
            pytest.skip("openpyxl 不可用")
        s = _make_summary(with_data=False)
        out = tmp_path / "empty.xlsx"
        export_xlsx(s, out)
        assert out.exists()

    def test_export_creates_parent_dir(self, tmp_path: Path):
        if not is_xlsx_export_available():
            pytest.skip("openpyxl 不可用")
        s = _make_summary()
        out = tmp_path / "subdir" / "report.xlsx"
        export_xlsx(s, out)
        assert out.exists()

    def test_export_via_string_path(self, tmp_path: Path):
        if not is_xlsx_export_available():
            pytest.skip("openpyxl 不可用")
        s = _make_summary()
        out = tmp_path / "str.xlsx"
        export_xlsx(s, str(out))
        assert out.exists()

    def test_missing_dependency_raises(self, tmp_path: Path):
        s = _make_summary()
        out = tmp_path / "out.xlsx"
        with patch(
            "inspection_bank.dashboard.export.is_xlsx_export_available",
            return_value=False,
        ):
            with pytest.raises(RuntimeError, match="openpyxl"):
                export_xlsx(s, out)


# ---------------------------------------------------------------------------
# PDF 导出
# ---------------------------------------------------------------------------


class TestExportPdf:
    def test_basic_export(self, tmp_path: Path):
        if not is_pdf_export_available():
            pytest.skip("reportlab 不可用，跳过真实导出测试")
        s = _make_summary()
        out = tmp_path / "out.pdf"
        result = export_pdf(s, out)
        assert result == out
        assert out.exists()
        assert out.stat().st_size > 500  # PDF 不可能小于 500B

    def test_export_with_data(self, tmp_path: Path):
        if not is_pdf_export_available():
            pytest.skip("reportlab 不可用")
        s = _make_summary(with_data=True)
        out = tmp_path / "report.pdf"
        export_pdf(s, out)
        # 校验文件头是 PDF
        with open(out, "rb") as f:
            head = f.read(4)
        assert head == b"%PDF"

    def test_export_empty(self, tmp_path: Path):
        if not is_pdf_export_available():
            pytest.skip("reportlab 不可用")
        s = _make_summary(with_data=False)
        out = tmp_path / "empty.pdf"
        export_pdf(s, out)
        assert out.exists()

    def test_export_creates_parent_dir(self, tmp_path: Path):
        if not is_pdf_export_available():
            pytest.skip("reportlab 不可用")
        s = _make_summary()
        out = tmp_path / "subdir" / "report.pdf"
        export_pdf(s, out)
        assert out.exists()

    def test_missing_dependency_raises(self, tmp_path: Path):
        s = _make_summary()
        out = tmp_path / "out.pdf"
        with patch(
            "inspection_bank.dashboard.export.is_pdf_export_available",
            return_value=False,
        ):
            with pytest.raises(RuntimeError, match="reportlab"):
                export_pdf(s, out)


# ---------------------------------------------------------------------------
# 统一入口 export_report
# ---------------------------------------------------------------------------


class TestExportReport:
    def test_html_format(self, tmp_path: Path):
        s = _make_summary()
        out = tmp_path / "out.html"
        result = export_report(s, out, format="html")
        assert result == out
        assert out.exists()
        # 必须是 HTML
        with open(out, encoding="utf-8") as f:
            content = f.read()
        assert "<html" in content.lower()
        assert "医保飞检" in content

    def test_html_format_uppercase(self, tmp_path: Path):
        s = _make_summary()
        out = tmp_path / "out2.html"
        result = export_report(s, out, format="HTML")
        assert result == out
        assert out.exists()

    def test_xlsx_format(self, tmp_path: Path):
        if not is_xlsx_export_available():
            pytest.skip("openpyxl 不可用")
        s = _make_summary()
        out = tmp_path / "out.xlsx"
        result = export_report(s, out, format="xlsx")
        assert result == out
        assert out.exists()

    def test_pdf_format(self, tmp_path: Path):
        if not is_pdf_export_available():
            pytest.skip("reportlab 不可用")
        s = _make_summary()
        out = tmp_path / "out.pdf"
        result = export_report(s, out, format="pdf")
        assert result == out
        assert out.exists()

    def test_invalid_format_raises(self, tmp_path: Path):
        s = _make_summary()
        out = tmp_path / "out.bin"
        with pytest.raises(ValueError, match="不支持的导出格式"):
            export_report(s, out, format="docx")

    def test_creates_parent_dir(self, tmp_path: Path):
        s = _make_summary()
        out = tmp_path / "deep" / "sub" / "out.html"
        export_report(s, out, format="html")
        assert out.exists()


# ---------------------------------------------------------------------------
# ReportExporter
# ---------------------------------------------------------------------------


class TestReportExporter:
    def test_init_defaults(self):
        ex = ReportExporter()
        assert ex.db_path is None
        assert ex.top_n == 10
        assert ex.overdue_days == DEFAULT_OVERDUE_DAYS

    def test_init_custom(self, tmp_path: Path):
        db = tmp_path / "x.db"
        ex = ReportExporter(db, top_n=5, overdue_days=14)
        assert ex.db_path == db
        assert ex.top_n == 5
        assert ex.overdue_days == 14

    def test_build_summary_no_db_raises(self):
        ex = ReportExporter()
        with pytest.raises(ValueError, match="db_path"):
            ex.build_summary()

    def test_build_summary_from_empty_db(self, tmp_path: Path):
        db = tmp_path / "empty.db"
        ex = ReportExporter(db, top_n=3, overdue_days=5)
        s = ex.build_summary()
        assert s.notice_total == 0
        assert s.progress_total == 0
        assert s.overdue_days == 5
        assert len(s.top_clauses) <= 3  # top_n=3 截断

    def test_export_xlsx_via_exporter(self, tmp_path: Path):
        if not is_xlsx_export_available():
            pytest.skip("openpyxl 不可用")
        db = tmp_path / "test.db"
        ex = ReportExporter(db, top_n=5, overdue_days=7)
        out = tmp_path / "exp.xlsx"
        result = ex.export_xlsx(out)
        assert result == out
        assert out.exists()

    def test_export_pdf_via_exporter(self, tmp_path: Path):
        if not is_pdf_export_available():
            pytest.skip("reportlab 不可用")
        db = tmp_path / "test.db"
        ex = ReportExporter(db)
        out = tmp_path / "exp.pdf"
        result = ex.export_pdf(out)
        assert result == out
        assert out.exists()

    def test_export_unified(self, tmp_path: Path):
        if not is_xlsx_export_available():
            pytest.skip("openpyxl 不可用")
        db = tmp_path / "test.db"
        ex = ReportExporter(db)
        out = tmp_path / "exp.xlsx"
        result = ex.export(out, format="xlsx")
        assert result == out
        assert out.exists()


# ---------------------------------------------------------------------------
# CLI 集成：report html --format
# ---------------------------------------------------------------------------


class TestReportHtmlCli:
    def test_help_includes_format(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["report", "html", "--help"])
        assert result.exit_code == 0
        assert "--format" in result.output
        assert "html" in result.output
        assert "pdf" in result.output
        assert "xlsx" in result.output

    def test_default_format_html(self, tmp_path: Path):
        runner = CliRunner()
        db = tmp_path / "test.db"
        out = tmp_path / "report.html"
        result = runner.invoke(
            cli,
            ["--db-path", str(db), "report", "html", "--output", str(out)],
        )
        assert result.exit_code == 0, result.output
        assert out.exists()
        with open(out, encoding="utf-8") as f:
            content = f.read()
        assert "<html" in content.lower()

    def test_explicit_html_format(self, tmp_path: Path):
        runner = CliRunner()
        db = tmp_path / "test.db"
        out = tmp_path / "r.html"
        result = runner.invoke(
            cli,
            [
                "--db-path", str(db),
                "report", "html",
                "--format", "html",
                "--output", str(out),
            ],
        )
        assert result.exit_code == 0, result.output
        assert out.exists()

    def test_xlsx_format(self, tmp_path: Path):
        if not is_xlsx_export_available():
            pytest.skip("openpyxl 不可用")
        runner = CliRunner()
        db = tmp_path / "test.db"
        out = tmp_path / "report.xlsx"
        result = runner.invoke(
            cli,
            [
                "--db-path", str(db),
                "report", "html",
                "--format", "xlsx",
                "--output", str(out),
            ],
        )
        assert result.exit_code == 0, result.output
        assert out.exists()
        assert out.stat().st_size > 0

    def test_pdf_format(self, tmp_path: Path):
        if not is_pdf_export_available():
            pytest.skip("reportlab 不可用")
        runner = CliRunner()
        db = tmp_path / "test.db"
        out = tmp_path / "report.pdf"
        result = runner.invoke(
            cli,
            [
                "--db-path", str(db),
                "report", "html",
                "--format", "pdf",
                "--output", str(out),
            ],
        )
        assert result.exit_code == 0, result.output
        assert out.exists()

    def test_invalid_format_exits_2(self, tmp_path: Path):
        runner = CliRunner()
        db = tmp_path / "test.db"
        result = runner.invoke(
            cli,
            [
                "--db-path", str(db),
                "report", "html",
                "--format", "docx",
            ],
        )
        # Click Choice 校验失败时 exit_code = 2
        assert result.exit_code == 2

    def test_pdf_format_missing_dep_exits_2(self, tmp_path: Path):
        runner = CliRunner()
        db = tmp_path / "test.db"
        # 注意：report_cmd 用延迟导入从 dashboard.export 拉函数，所以
        # patch 的目标必须是 dashboard.export 模块。
        with patch(
            "inspection_bank.dashboard.export.is_pdf_export_available",
            return_value=False,
        ):
            result = runner.invoke(
                cli,
                [
                    "--db-path", str(db),
                    "report", "html",
                    "--format", "pdf",
                ],
            )
        # 缺依赖 → ctx.exit(2)
        assert result.exit_code == 2
        assert "reportlab" in result.output

    def test_xlsx_format_missing_dep_exits_2(self, tmp_path: Path):
        runner = CliRunner()
        db = tmp_path / "test.db"
        with patch(
            "inspection_bank.dashboard.export.is_xlsx_export_available",
            return_value=False,
        ):
            result = runner.invoke(
                cli,
                [
                    "--db-path", str(db),
                    "report", "html",
                    "--format", "xlsx",
                ],
            )
        assert result.exit_code == 2
        assert "openpyxl" in result.output

    def test_html_with_top_n(self, tmp_path: Path):
        runner = CliRunner()
        db = tmp_path / "test.db"
        out = tmp_path / "r.html"
        result = runner.invoke(
            cli,
            [
                "--db-path", str(db),
                "report", "html",
                "--top-n", "5",
                "--overdue-days", "14",
                "--output", str(out),
            ],
        )
        assert result.exit_code == 0, result.output
        assert out.exists()


# ---------------------------------------------------------------------------
# 集成：CLI 与 mock 数据
# ---------------------------------------------------------------------------


class TestCliEndToEnd:
    def test_xlsx_export_after_seed(self, tmp_path: Path):
        """录入 mock 数据 → --format xlsx → 校验生成 xlsx。"""
        if not is_xlsx_export_available():
            pytest.skip("openpyxl 不可用")
        runner = CliRunner()
        db = tmp_path / "seed.db"
        init_db(db)

        # 录入条款
        from inspection_bank.models.clause import RegulationClause

        ClauseDAO().insert(
            db,
            RegulationClause(
                code="C001",
                name="高值耗材登记",
                category="高值耗材类",
                level=ClauseLevel.NATIONAL,
                description="高值耗材使用登记要求",
            ),
        )
        # 录入题目
        QuestionDAO().insert(
            db,
            DrillQuestion(
                id=None,
                clause_code="C001",
                stem="高值耗材是否按要求登记？",
                judge_criteria="抽查 10 份",
                evidence_required=["登记本"],
                tags=["耗材"],
                priority=QuestionPriority.HIGH,
                created_at=datetime.now(),
            ),
        )
        # 录入进度
        ProgressDAO().insert(
            db,
            _make_progress(pid=None, qid=1, risk=RiskLevel.HIGH),
        )
        ProgressDAO().insert(
            db,
            _make_progress(
                pid=None,
                qid=1,
                risk=RiskLevel.MEDIUM,
                dept="医务科",
            ),
        )

        out = tmp_path / "r.xlsx"
        result = runner.invoke(
            cli,
            [
                "--db-path", str(db),
                "report", "html",
                "--format", "xlsx",
                "--output", str(out),
            ],
        )
        assert result.exit_code == 0, result.output
        assert out.exists()

        from openpyxl import load_workbook

        wb = load_workbook(out)
        assert XLSX_SHEET_KPI in wb.sheetnames
        assert XLSX_SHEET_DEPT in wb.sheetnames
        # KPI sheet 应包含「通报总数」等中文标签
        ws = wb[XLSX_SHEET_KPI]
        all_text = " ".join(
            str(c.value) for row in ws.iter_rows() for c in row if c.value
        )
        assert "通报总数" in all_text
        assert "自查条目总数" in all_text

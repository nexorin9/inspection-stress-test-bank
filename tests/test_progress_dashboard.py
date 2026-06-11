"""Unit tests for the progress dashboard (ProgressDashboard + helpers)."""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from inspection_bank.checklist.progress import (
    ClauseProgress,
    DeptProgress,
    OverdueItem,
    ProgressTracker,
    RiskDistribution,
)
from inspection_bank.dashboard.progress_dashboard import (
    DEFAULT_OVERDUE_DAYS,
    PROGRESS_TEMPLATE_NAME,
    ProgressDashboard,
    ProgressDashboardConfig,
    RISK_LEVEL_CSS_CLASSES,
    RISK_LEVEL_LABELS,
    export_progress_html,
    render_progress_html,
)
from inspection_bank.models.clause import ClauseLevel, RegulationClause
from inspection_bank.models.progress import (
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import ClauseDAO, ProgressDAO, QuestionDAO
from inspection_bank.storage.db import init_db


# ---- 共享 fixture ----

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"


@pytest.fixture
def templates_dir() -> Path:
    return TEMPLATES_DIR


@pytest.fixture
def db_path(tmp_path) -> Path:
    p = tmp_path / "inspection_dashboard.db"
    init_db(p)
    return p


def _make_dept(dept: str, total: int, completed: int, risk: int = 0) -> DeptProgress:
    """构造测试用 DeptProgress（按测试需求填字段）。"""
    not_started = max(total - completed - risk, 0)
    in_progress = 0
    self_checked = max(completed - risk, 0)
    remediated = max(completed - self_checked, 0)
    high_risk = risk
    return DeptProgress(
        dept=dept,
        total=total,
        not_started=not_started,
        in_progress=in_progress,
        self_checked=self_checked,
        risk=risk,
        remediated=remediated,
        completion_rate=(completed / total) if total else 0.0,
        risk_rate=(risk / total) if total else 0.0,
        high_risk_count=high_risk,
    )


def _make_clause(code: str, total: int, completed: int) -> ClauseProgress:
    not_started = max(total - completed, 0)
    return ClauseProgress(
        clause_code=code,
        total=total,
        not_started=not_started,
        in_progress=0,
        self_checked=completed,
        risk=0,
        remediated=0,
        completion_rate=(completed / total) if total else 0.0,
        dept_count=2,
        risk_count=0,
    )


def _make_risk(high: int, medium: int, low: int) -> RiskDistribution:
    total = high + medium + low
    return RiskDistribution(
        high_risk_count=high,
        medium_risk_count=medium,
        low_risk_count=low,
        total=total,
        high_risk_rate=(high / total) if total else 0.0,
    )


def _make_overdue(
    item_id: int,
    dept: str,
    owner: str,
    days: int,
    status: ProgressStatus = ProgressStatus.IN_PROGRESS,
) -> OverdueItem:
    last = datetime.now() - timedelta(days=days)
    return OverdueItem(
        id=item_id,
        question_id=item_id,
        dept=dept,
        owner=owner,
        status=status,
        risk_level=RiskLevel.MEDIUM,
        last_updated=last,
        days_since_update=days,
        note="",
    )


# ---- TestProgressDashboardConfig ----


class TestProgressDashboardConfig:
    """默认配置：阈值 / 包含项 / 标题。"""

    def test_defaults(self):
        cfg = ProgressDashboardConfig()
        assert cfg.overdue_days == DEFAULT_OVERDUE_DAYS
        assert cfg.include_clauses is True
        assert cfg.include_overdue is True
        assert cfg.include_risk is True
        assert cfg.include_dept is True
        assert cfg.max_clauses == 0
        assert cfg.html_title == "自查进度看板"
        assert "dashboard" in cfg.nav_links

    def test_override(self):
        cfg = ProgressDashboardConfig(
            overdue_days=14,
            include_clauses=False,
            html_title="医保办专版",
        )
        assert cfg.overdue_days == 14
        assert cfg.include_clauses is False
        assert cfg.html_title == "医保办专版"


# ---- TestStaticHelpers ----


class TestStaticHelpers:
    """覆盖 _status_label / _status_css_class / _risk_label 等内嵌辅助。"""
    # 由于 helper 是模块内下划线函数，需要从模块导入
    pass


# ---- TestRenderProgressHtml (空数据 / 完整数据) ----


class TestRenderProgressHtml:
    """render_progress_html 直接渲染测试。"""

    def test_empty_inputs(self, templates_dir):
        html_text = render_progress_html(
            dept_progresses=[],
            risk_distribution=None,
            clause_progresses=[],
            overdue_items=[],
            templates_dir=templates_dir,
        )
        assert isinstance(html_text, str)
        assert "自查进度看板" in html_text
        assert "<html" in html_text.lower()
        # KPI 默认值
        assert "总条目数" in html_text
        assert "0" in html_text

    def test_full_data(self, templates_dir):
        depts = [
            _make_dept("医保办", 10, 8, risk=1),
            _make_dept("医务科", 6, 3, risk=2),
        ]
        risk = _make_risk(high=3, medium=5, low=4)
        clauses = [
            _make_clause("REPEAT_BILLING-001", 5, 4),
            _make_clause("HIGH_VALUE_MATERIAL_REG-001", 3, 1),
        ]
        overdue = [
            _make_overdue(101, "医保办", "张主任", 12),
            _make_overdue(102, "信息科", "李工", 20),
        ]
        clause_name_lookup = {
            "REPEAT_BILLING-001": "重复收费",
            "HIGH_VALUE_MATERIAL_REG-001": "高值耗材登记不全",
        }
        html_text = render_progress_html(
            dept_progresses=depts,
            risk_distribution=risk,
            clause_progresses=clauses,
            overdue_items=overdue,
            templates_dir=templates_dir,
            clause_name_lookup=clause_name_lookup,
        )
        # KPI
        assert "总条目数" in html_text
        assert "16" in html_text  # total 10+6
        # 部门表
        assert "医保办" in html_text
        assert "医务科" in html_text
        # 风险分布
        assert "高" in html_text
        assert "中" in html_text
        assert "低" in html_text
        # 条款表（包含名称）
        assert "重复收费" in html_text
        assert "高值耗材登记不全" in html_text
        assert "REPEAT_BILLING-001" in html_text
        # 逾期
        assert "张主任" in html_text
        assert "李工" in html_text
        # 进度条 class
        assert "progress-bar-" in html_text

    def test_config_overrides(self, templates_dir):
        cfg = ProgressDashboardConfig(
            overdue_days=14,
            include_clauses=False,
            include_risk=False,
            include_overdue=False,
            include_dept=False,
            html_title="空跑测试",
        )
        html_text = render_progress_html(
            dept_progresses=[_make_dept("医保办", 5, 2)],
            risk_distribution=_make_risk(1, 2, 3),
            clause_progresses=[_make_clause("X-001", 3, 2)],
            overdue_items=[],
            templates_dir=templates_dir,
            config=cfg,
        )
        # 所有维度被关掉时，仍能渲染（空表格）
        assert "空跑测试" in html_text
        # 至少包含 KPI + 4 个空 panel
        assert "尚无部门进度数据" in html_text
        assert "尚无风险分布数据" in html_text
        assert "尚无条款维度数据" in html_text
        assert "无逾期条目" in html_text

    def test_max_clauses_limit(self, templates_dir):
        clauses = [
            _make_clause(f"CODE-{i:03d}", 5, i) for i in range(20)
        ]
        cfg = ProgressDashboardConfig(max_clauses=5)
        html_text = render_progress_html(
            dept_progresses=[],
            risk_distribution=None,
            clause_progresses=clauses,
            overdue_items=[],
            templates_dir=templates_dir,
            config=cfg,
        )
        # 渲染的条款 ≤ 5
        for i in range(5):
            assert f"CODE-{i:03d}" in html_text
        # 第 6 个及之后不应在表格中出现
        assert "CODE-005" not in html_text
        assert "CODE-019" not in html_text


# ---- TestExportProgressHtml ----


class TestExportProgressHtml:
    """export_progress_html 写入文件测试。"""

    def test_export_creates_file(self, templates_dir, tmp_path):
        out = tmp_path / "progress.html"
        result = export_progress_html(
            output_path=out,
            dept_progresses=[_make_dept("医保办", 3, 1)],
            risk_distribution=_make_risk(1, 0, 0),
            clause_progresses=[_make_clause("X-001", 2, 1)],
            overdue_items=[],
            templates_dir=templates_dir,
        )
        assert result == out
        assert out.exists()
        content = out.read_text(encoding="utf-8")
        assert "医保办" in content
        assert "X-001" in content

    def test_export_creates_parent_dirs(self, templates_dir, tmp_path):
        out = tmp_path / "subdir" / "deeper" / "progress.html"
        export_progress_html(
            output_path=out,
            dept_progresses=[],
            risk_distribution=None,
            clause_progresses=[],
            overdue_items=[],
            templates_dir=templates_dir,
        )
        assert out.exists()


# ---- TestProgressDashboardInit ----


class TestProgressDashboardInit:
    """ProgressDashboard 构造与模板目录解析。"""

    def test_init_with_db_path(self, db_path):
        dash = ProgressDashboard(db_path=db_path)
        assert dash.db_path == db_path
        assert dash.templates_dir.exists()
        assert dash.templates_dir.name == "templates"

    def test_init_explicit_templates_dir(self, db_path, tmp_path):
        custom = tmp_path / "my_templates"
        custom.mkdir()
        dash = ProgressDashboard(
            db_path=db_path,
            templates_dir=custom,
        )
        assert dash.templates_dir == custom

    def test_init_explicit_tracker(self, db_path):
        tracker = ProgressTracker(db_path=db_path)
        dash = ProgressDashboard(progress_tracker=tracker)
        # tracker 模式
        assert dash.tracker() is tracker

    def test_tracker_without_db_path_raises(self):
        dash = ProgressDashboard()  # 都没传
        with pytest.raises(ValueError):
            dash.tracker()


# ---- TestProgressDashboardE2E ----


class TestProgressDashboardE2E:
    """ProgressDashboard 端到端：写入 DB → 渲染 → 输出 HTML。"""

    def _seed_db(self, db_path: Path) -> None:
        """在 DB 中种入：3 个部门条目 + 2 个 clause + 1 个 overdue。"""
        progress_dao = ProgressDAO()
        question_dao = QuestionDAO()
        clause_dao = ClauseDAO()
        # 种入 1 个 clause 用于「条款名称查找」
        clause_dao.insert(
            db_path,
            RegulationClause(
                code="REPEAT_BILLING-001",
                name="重复收费",
                category="收费类",
                level=ClauseLevel.NATIONAL,
                description="重复收取已包含的服务费用",
                source_url="",
            ),
        )
        # 种入 2 个 question（满足 self_check_progress.question_id 的外键约束）
        question_dao.insert(
            db_path,
            DrillQuestion(
                id=1,
                clause_code="REPEAT_BILLING-001",
                stem="高值耗材条码一致性检查",
                judge_criteria="抽查 5 份高值耗材病历",
                evidence_required=["条码登记本", "系统日志"],
                tags=["高值耗材"],
                priority=QuestionPriority.HIGH,
            ),
        )
        question_dao.insert(
            db_path,
            DrillQuestion(
                id=2,
                clause_code="REPEAT_BILLING-001",
                stem="重复收费自查",
                judge_criteria="比对收费明细与医嘱",
                evidence_required=["收费明细表"],
                tags=["收费"],
                priority=QuestionPriority.MEDIUM,
            ),
        )
        # 进度条目
        items = [
            SelfCheckProgress(
                id=1, question_id=1, dept="医保办", owner="张主任",
                status=ProgressStatus.SELF_CHECKED, risk_level=RiskLevel.LOW,
                last_updated=datetime.now() - timedelta(days=3), note="",
            ),
            SelfCheckProgress(
                id=2, question_id=1, dept="医保办", owner="张主任",
                status=ProgressStatus.RISK, risk_level=RiskLevel.HIGH,
                last_updated=datetime.now() - timedelta(days=20), note="高风险",
            ),
            SelfCheckProgress(
                id=3, question_id=2, dept="信息科", owner="李工",
                status=ProgressStatus.IN_PROGRESS, risk_level=RiskLevel.MEDIUM,
                last_updated=datetime.now() - timedelta(days=10), note="",
            ),
        ]
        for it in items:
            progress_dao.insert(db_path, it)

    def test_render_by_dept_e2e(self, db_path, tmp_path):
        self._seed_db(db_path)
        dash = ProgressDashboard(db_path=db_path)
        html_text = dash.render_by_dept()
        assert "医保办" in html_text
        assert "信息科" in html_text
        # 风险分布块（即使 dept_list 是从 DB 取，也应渲染）
        assert "高" in html_text

    def test_render_by_risk_e2e(self, db_path):
        self._seed_db(db_path)
        dash = ProgressDashboard(db_path=db_path)
        risk = _make_risk(high=1, medium=1, low=1)
        html_text = dash.render_by_risk(risk_distribution=risk)
        assert "高" in html_text
        assert "中" in html_text
        assert "低" in html_text

    def test_render_by_clause_e2e(self, db_path):
        self._seed_db(db_path)
        dash = ProgressDashboard(db_path=db_path)
        clauses = [_make_clause("REPEAT_BILLING-001", 3, 2)]
        html_text = dash.render_by_clause(top_clauses=clauses)
        assert "REPEAT_BILLING-001" in html_text
        # 条款名称查找来自 DB 中的 clause_dao
        assert "重复收费" in html_text

    def test_export_html_e2e(self, db_path, tmp_path):
        self._seed_db(db_path)
        dash = ProgressDashboard(db_path=db_path)
        out = tmp_path / "progress_dashboard.html"
        result = dash.export_html(out)
        assert result == out
        assert out.exists()
        content = out.read_text(encoding="utf-8")
        # 关键元素
        assert "医保办" in content
        assert "信息科" in content
        assert "重复收费" in content
        # KPI 数字
        assert "总条目数" in content
        # 进度条 CSS class
        assert "progress-bar-" in content
        # 逾期条目（种入的 2 天 / 20 天 → 20 天算逾期）
        assert "张主任" in content

    def test_clause_name_lookup(self, db_path):
        self._seed_db(db_path)
        dash = ProgressDashboard(db_path=db_path)
        lookup = dash.clause_name_lookup()
        assert "REPEAT_BILLING-001" in lookup
        assert lookup["REPEAT_BILLING-001"] == "重复收费"

    def test_clause_name_lookup_no_db(self):
        dash = ProgressDashboard()  # 无 db_path
        assert dash.clause_name_lookup() == {}


# ---- TestProgressDashboardEdgeCases ----


class TestProgressDashboardEdgeCases:
    """边界 / 错误处理。"""

    def test_render_with_none_clauses_and_risk(self, templates_dir):
        html_text = render_progress_html(
            dept_progresses=[_make_dept("医保办", 2, 1)],
            risk_distribution=None,
            clause_progresses=[],
            overdue_items=[],
            templates_dir=templates_dir,
        )
        # 风险空时显示「尚无风险分布数据」
        assert "尚无风险分布数据" in html_text

    def test_render_with_zero_dept(self, templates_dir):
        depts = [_make_dept("空部门", 0, 0)]
        html_text = render_progress_html(
            dept_progresses=depts,
            risk_distribution=_make_risk(0, 0, 0),
            clause_progresses=[],
            overdue_items=[],
            templates_dir=templates_dir,
        )
        # 不应抛错；总条目数 = 0
        assert "总条目数" in html_text
        assert "空部门" in html_text

    def test_overdue_item_uses_iso_format(self, templates_dir):
        item = OverdueItem(
            id=99,
            question_id=1,
            dept="医保办",
            owner="测试",
            status=ProgressStatus.RISK,
            risk_level=RiskLevel.HIGH,
            last_updated=datetime(2026, 6, 1, 9, 30, 0),
            days_since_update=11,
            note="测试备注",
        )
        html_text = render_progress_html(
            dept_progresses=[],
            risk_distribution=None,
            clause_progresses=[],
            overdue_items=[item],
            templates_dir=templates_dir,
        )
        assert "2026-06-01" in html_text
        assert "测试备注" in html_text or "测试" in html_text
        assert "11" in html_text  # overdue_days

    def test_status_and_risk_label_maps(self):
        # 兜底：未知 value 也返回字符串
        from inspection_bank.dashboard.progress_dashboard import (
            PROGRESS_STATUS_CSS_CLASSES,
            PROGRESS_STATUS_LABELS,
            _risk_css_class,
            _risk_label,
            _status_css_class,
            _status_label,
        )
        assert _status_label("not_started") == "未开始"
        assert _status_label("UNKNOWN") == "UNKNOWN"
        assert _status_label(None) == "—"
        assert _status_css_class("remediated") == "primary"
        assert _status_css_class(None) == "default"
        assert _risk_label("high") == "高"
        assert _risk_label("weird") == "weird"
        assert _risk_css_class(None) == "low"
        # 静态字典包含期望 key
        assert "not_started" in PROGRESS_STATUS_LABELS
        assert "high" in RISK_LEVEL_LABELS
        assert "high" in RISK_LEVEL_CSS_CLASSES

    def test_dept_progress_to_ctx(self):
        from inspection_bank.dashboard.progress_dashboard import (
            _dept_progress_to_ctx,
        )

        d = _make_dept("医保办", 10, 8, risk=1)
        ctx = _dept_progress_to_ctx(d)
        assert ctx["dept"] == "医保办"
        assert ctx["total"] == 10
        assert ctx["completion_rate"] == pytest.approx(0.8)
        assert ctx["completion_rate_class"] == "high"  # >= 0.8

    def test_completion_rate_class_boundaries(self):
        from inspection_bank.dashboard.progress_dashboard import (
            _completion_rate_class,
        )

        assert _completion_rate_class(0.95) == "high"
        assert _completion_rate_class(0.8) == "high"
        assert _completion_rate_class(0.79) == "medium"
        assert _completion_rate_class(0.5) == "medium"
        assert _completion_rate_class(0.49) == "low"
        assert _completion_rate_class(0.0) == "low"

    def test_template_name_constant(self):
        # 确保 dashboard 用的模板名是 progress.html
        assert PROGRESS_TEMPLATE_NAME == "progress.html"


# ---- TestIntegrationWithTracker ----


class TestIntegrationWithTracker:
    """ProgressDashboard 与 ProgressTracker 的集成（无需 mock）。"""

    def test_dashboard_uses_tracker_results(self, db_path):
        # 准备：种入 1 个 clause（满足外键约束）+ 1 个 question + 5 个条目
        clause_dao = ClauseDAO()
        clause_dao.insert(
            db_path,
            RegulationClause(
                code="REPEAT_BILLING-001",
                name="重复收费",
                category="收费类",
                level=ClauseLevel.NATIONAL,
                description="重复收取",
                source_url="",
            ),
        )
        question_dao = QuestionDAO()
        question_dao.insert(
            db_path,
            DrillQuestion(
                id=1,
                clause_code="REPEAT_BILLING-001",
                stem="重复收费自查",
                judge_criteria="比对收费明细",
                evidence_required=["收费明细"],
                tags=["收费"],
                priority=QuestionPriority.MEDIUM,
            ),
        )
        progress_dao = ProgressDAO()
        for i in range(5):
            progress_dao.insert(
                db_path,
                SelfCheckProgress(
                    id=i + 1,
                    question_id=1,
                    dept="医保办" if i % 2 == 0 else "信息科",
                    owner=f"owner-{i}",
                    status=(
                        ProgressStatus.SELF_CHECKED if i < 3
                        else ProgressStatus.NOT_STARTED
                    ),
                    risk_level=RiskLevel.LOW,
                    last_updated=datetime.now() - timedelta(days=2),
                    note="",
                ),
            )

        dash = ProgressDashboard(db_path=db_path)
        depts = dash.build_dept_progresses()
        assert len(depts) == 2  # 医保办 + 信息科
        # 各部门 total 加和 = 5
        assert sum(d.total for d in depts) == 5

        risk = dash.build_risk_distribution()
        assert risk is not None
        assert risk.total == 5
        # 全部 LOW
        assert risk.high_risk_count == 0
        assert risk.low_risk_count == 5

    def test_export_html_with_real_tracker(self, db_path, tmp_path):
        # 先种 clause（满足 question 外键约束）
        clause_dao = ClauseDAO()
        clause_dao.insert(
            db_path,
            RegulationClause(
                code="REPEAT_BILLING-001",
                name="重复收费",
                category="收费类",
                level=ClauseLevel.NATIONAL,
                description="重复收取",
                source_url="",
            ),
        )
        # 再种 question（满足 progress 外键约束）
        question_dao = QuestionDAO()
        question_dao.insert(
            db_path,
            DrillQuestion(
                id=1,
                clause_code="REPEAT_BILLING-001",
                stem="重复收费自查",
                judge_criteria="比对收费明细",
                evidence_required=["收费明细"],
                tags=["收费"],
                priority=QuestionPriority.MEDIUM,
            ),
        )
        progress_dao = ProgressDAO()
        # 种一个高风险 + 逾期
        progress_dao.insert(
            db_path,
            SelfCheckProgress(
                id=1, question_id=1, dept="医保办", owner="张主任",
                status=ProgressStatus.RISK, risk_level=RiskLevel.HIGH,
                last_updated=datetime.now() - timedelta(days=15), note="风险",
            ),
        )
        dash = ProgressDashboard(db_path=db_path)
        out = tmp_path / "out.html"
        dash.export_html(out)
        content = out.read_text(encoding="utf-8")
        assert "医保办" in content
        assert "高" in content  # 风险分布中应有「高」一栏
        # 逾期（默认 7 天阈值，15 天 > 7 → 计入）
        assert "张主任" in content


# ---- 入口 ----


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

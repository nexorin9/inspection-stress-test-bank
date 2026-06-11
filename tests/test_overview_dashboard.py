"""Unit tests for the overview dashboard (OverviewDashboard + helpers)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from inspection_bank.checklist.progress import (
    DeptProgress,
    ProgressTracker,
    RiskDistribution,
)
from inspection_bank.dashboard.overview_dashboard import (
    DEFAULT_DRILL_HISTORY_LIMIT,
    DEFAULT_RISK_ALERT_LIMIT,
    DEFAULT_TOP_N,
    HEATMAP_DAY_KEYS,
    OVERVIEW_TEMPLATE_NAME,
    OverviewDashboard,
    OverviewDashboardConfig,
    RecentDrill,
    SEVERITY_CSS_CLASSES,
    SEVERITY_LABELS,
    export_overview_html,
    render_overview_html,
)
from inspection_bank.distiller.frequency_aggregator import (
    ClauseFrequency,
    aggregate_clause_frequency,
)
from inspection_bank.distiller.clause_extractor import ExtractionResult
from inspection_bank.models.clause import ClauseLevel, RegulationClause
from inspection_bank.models.progress import (
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import ClauseDAO, ProgressDAO, QuestionDAO
from inspection_bank.storage.db import init_db, get_connection


# ---- 共享 fixture ----

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"


@pytest.fixture
def templates_dir() -> Path:
    return TEMPLATES_DIR


@pytest.fixture
def db_path(tmp_path) -> Path:
    p = tmp_path / "inspection_overview.db"
    init_db(p)
    return p


def _make_clause_freq(
    code: str,
    name: str = "",
    count: int = 1,
    ratio: float = 0.1,
    severity: float = 0.6,
    level: ClauseLevel = ClauseLevel.NATIONAL,
    category: str = "通用",
) -> ClauseFrequency:
    return ClauseFrequency(
        clause_code=code,
        name=name or code,
        category=category,
        level=level,
        count=count,
        ratio=ratio,
        severity=severity,
        level_weight=3,
        score=count * severity,
        sample_notice_ids=[],
    )


def _make_dept(
    dept: str, total: int, completed: int, risk: int = 0
) -> DeptProgress:
    not_started = max(total - completed - risk, 0)
    self_checked = max(completed - risk, 0)
    remediated = max(completed - self_checked, 0)
    return DeptProgress(
        dept=dept,
        total=total,
        not_started=not_started,
        in_progress=0,
        self_checked=self_checked,
        risk=risk,
        remediated=remediated,
        completion_rate=(completed / total) if total else 0.0,
        risk_rate=(risk / total) if total else 0.0,
        high_risk_count=risk,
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


# ---- TestOverviewDashboardConfig ----


class TestOverviewDashboardConfig:
    """默认配置：top_n / 阈值 / 标题。"""

    def test_defaults(self):
        cfg = OverviewDashboardConfig()
        assert cfg.top_n == DEFAULT_TOP_N
        assert cfg.heatmap_dept_limit == 0
        assert cfg.risk_alert_limit == DEFAULT_RISK_ALERT_LIMIT
        assert cfg.drill_history_limit == DEFAULT_DRILL_HISTORY_LIMIT
        assert cfg.stem_max_length == 24
        assert cfg.html_title == "总览看板"
        assert "dashboard" in cfg.nav_links
        assert cfg.include_drill_history is True

    def test_override(self):
        cfg = OverviewDashboardConfig(
            top_n=5,
            heatmap_dept_limit=3,
            html_title="医保办专版",
            include_drill_history=False,
        )
        assert cfg.top_n == 5
        assert cfg.heatmap_dept_limit == 3
        assert cfg.html_title == "医保办专版"
        assert cfg.include_drill_history is False


# ---- TestConstants ----


class TestConstants:
    """覆盖模块常量。"""

    def test_template_name(self):
        assert OVERVIEW_TEMPLATE_NAME == "dashboard.html"

    def test_severity_maps(self):
        assert "high" in SEVERITY_LABELS
        assert "high" in SEVERITY_CSS_CLASSES
        assert SEVERITY_LABELS["high"] == "高"
        assert SEVERITY_CSS_CLASSES["high"] == "high"

    def test_heatmap_day_keys(self):
        assert "high" in HEATMAP_DAY_KEYS
        assert "medium" in HEATMAP_DAY_KEYS
        assert "low" in HEATMAP_DAY_KEYS
        assert "total" in HEATMAP_DAY_KEYS


# ---- TestRecentDrill ----


class TestRecentDrill:
    """RecentDrill 序列化。"""

    def test_to_dict_full(self):
        rd = RecentDrill(
            id=1, question_id=10, dept="医保办", owner="张主任",
            drill_date=datetime(2026, 6, 12, 9, 0, 0),
            answer_status="pass", answer_note="通过", duration_sec=60,
            stem="高值耗材登记自查",
        )
        # stem 长度 8；用 stem_max_length=6 强制截断
        ctx = rd.to_dict(stem_max_length=6)
        assert ctx["dept"] == "医保办"
        assert ctx["owner"] == "张主任"
        assert ctx["status_label"] == "通过"
        assert ctx["status_class"] == "success"
        assert "2026-06-12" in ctx["drill_date"]
        assert ctx["stem_short"].endswith("…")  # 截断
        assert len(ctx["stem_short"]) == 6  # 5 字符 + "…"

    def test_to_dict_unknown_status(self):
        rd = RecentDrill(
            id=None, question_id=None, dept="", owner="",
            drill_date=None, answer_status="weird", answer_note="",
            duration_sec=None, stem="",
        )
        ctx = rd.to_dict()
        assert ctx["dept"] == "—"
        assert ctx["owner"] == "—"
        assert ctx["status_class"] == "default"
        assert ctx["stem_short"] == ""

    def test_to_dict_no_stem_truncation(self):
        rd = RecentDrill(
            id=1, question_id=1, dept="d", owner="o",
            drill_date=None, answer_status="pass", answer_note="",
            duration_sec=None, stem="短题干",
        )
        ctx = rd.to_dict(stem_max_length=0)
        assert ctx["stem_short"] == "短题干"


# ---- TestRenderOverviewHtml ----


class TestRenderOverviewHtml:
    """render_overview_html 直接渲染测试。"""

    def test_empty_inputs(self, templates_dir):
        html_text = render_overview_html(
            top_clauses=[],
            dept_progresses=[],
            risk_distribution=None,
            high_risk_items=[],
            kpi={},
            recent_drills=[],
            templates_dir=templates_dir,
        )
        assert isinstance(html_text, str)
        assert "总览看板" in html_text
        # KPI 默认值 0
        assert "已采集通报" in html_text
        assert "尚无 TOP 条款数据" in html_text
        assert "尚无自查条目" in html_text
        assert "暂无高风险条目" in html_text

    def test_full_data(self, templates_dir):
        top_clauses = [
            _make_clause_freq("REPEAT_BILLING-001", "重复收费", count=8, severity=0.8),
            _make_clause_freq("HIGH_VALUE_MATERIAL_REG-001", "高值耗材登记", count=5, severity=0.6),
        ]
        depts = [
            _make_dept("医保办", 10, 8, risk=1),
            _make_dept("信息科", 6, 3, risk=2),
        ]
        risk = _make_risk(high=3, medium=5, low=4)
        high_risk_items = [
            {
                "dept": "医保办",
                "owner": "张主任",
                "stem_short": "高值耗材登记",
                "note": "建议优先",
            },
        ]
        kpi = {
            "notice_count": 12,
            "region_count": 5,
            "top_clause_count": 10,
            "question_count": 32,
            "high_risk_count": 3,
        }
        drills = [
            RecentDrill(
                id=1, question_id=10, dept="医保办", owner="张主任",
                drill_date=datetime(2026, 6, 12, 9, 0, 0),
                answer_status="pass", answer_note="通过", duration_sec=60,
                stem="高值耗材登记自查",
            ),
        ]
        html_text = render_overview_html(
            top_clauses=top_clauses,
            dept_progresses=depts,
            risk_distribution=risk,
            high_risk_items=high_risk_items,
            kpi=kpi,
            recent_drills=drills,
            templates_dir=templates_dir,
        )
        # KPI
        assert "12" in html_text  # notice_count
        assert "5" in html_text  # region_count
        assert "32" in html_text  # question_count
        # TOP 条款
        assert "重复收费" in html_text
        assert "高值耗材登记" in html_text
        assert "REPEAT_BILLING-001" in html_text
        # 部门
        assert "医保办" in html_text
        assert "信息科" in html_text
        # 风险分布
        assert "高风险" in html_text
        assert "中风险" in html_text
        assert "低风险" in html_text
        # 高风险预警
        assert "张主任" in html_text
        # 演练记录
        assert "2026-06-12" in html_text
        assert "高值耗材登记自查" in html_text

    def test_top_n_limit(self, templates_dir):
        clauses = [
            _make_clause_freq(f"CODE-{i:03d}", count=20 - i, severity=0.5 + i * 0.01)
            for i in range(15)
        ]
        cfg = OverviewDashboardConfig(top_n=5)
        html_text = render_overview_html(
            top_clauses=clauses,
            dept_progresses=[],
            risk_distribution=None,
            high_risk_items=[],
            kpi={},
            recent_drills=[],
            templates_dir=templates_dir,
            config=cfg,
        )
        # 前 5 个 code 应在表格中
        for i in range(5):
            assert f"CODE-{i:03d}" in html_text
        # 第 6 个及之后不应出现
        assert "CODE-005" not in html_text
        assert "CODE-014" not in html_text

    def test_severity_classification(self):
        # 验证 _clause_frequency_to_ctx 内 severity → class 映射
        from inspection_bank.dashboard.overview_dashboard import (
            _clause_frequency_to_ctx,
        )

        ctx_high = _clause_frequency_to_ctx(_make_clause_freq("X", severity=0.9))
        assert ctx_high["severity_class"] == "high"
        ctx_med = _clause_frequency_to_ctx(_make_clause_freq("X", severity=0.6))
        assert ctx_med["severity_class"] == "medium"
        ctx_low = _clause_frequency_to_ctx(_make_clause_freq("X", severity=0.3))
        assert ctx_low["severity_class"] == "low"

    def test_no_drills_when_disabled(self, templates_dir):
        cfg = OverviewDashboardConfig(include_drill_history=False)
        drills = [
            RecentDrill(
                id=1, question_id=1, dept="d", owner="o",
                drill_date=datetime.now(), answer_status="pass",
                answer_note="", duration_sec=None, stem="UNIQUE_DRILL_STEM_9999",
            ),
        ]
        html_text = render_overview_html(
            top_clauses=[],
            dept_progresses=[],
            risk_distribution=None,
            high_risk_items=[],
            kpi={},
            recent_drills=drills,
            templates_dir=templates_dir,
            config=cfg,
        )
        # include_drill_history=False 时不应渲染最近演练表
        assert "UNIQUE_DRILL_STEM_9999" not in html_text
        # 但应渲染顶部 KPI 等
        assert "总览看板" in html_text


# ---- TestExportOverviewHtml ----


class TestExportOverviewHtml:
    """export_overview_html 写入文件测试。"""

    def test_export_creates_file(self, templates_dir, tmp_path):
        out = tmp_path / "overview.html"
        result = export_overview_html(
            output_path=out,
            top_clauses=[_make_clause_freq("X-001", count=3)],
            dept_progresses=[_make_dept("医保办", 5, 3)],
            risk_distribution=_make_risk(1, 1, 1),
            high_risk_items=[],
            kpi={"notice_count": 5, "high_risk_count": 1},
            recent_drills=[],
            templates_dir=templates_dir,
        )
        assert result == out
        assert out.exists()
        content = out.read_text(encoding="utf-8")
        assert "医保办" in content
        assert "X-001" in content
        assert "总览看板" in content

    def test_export_creates_parent_dirs(self, templates_dir, tmp_path):
        out = tmp_path / "sub" / "deeper" / "overview.html"
        export_overview_html(
            output_path=out,
            top_clauses=[],
            dept_progresses=[],
            risk_distribution=None,
            high_risk_items=[],
            kpi={},
            recent_drills=[],
            templates_dir=templates_dir,
        )
        assert out.exists()


# ---- TestOverviewDashboardInit ----


class TestOverviewDashboardInit:
    """OverviewDashboard 构造与模板目录解析。"""

    def test_init_with_db_path(self, db_path):
        dash = OverviewDashboard(db_path=db_path)
        assert dash.db_path == db_path
        assert dash.templates_dir.exists()
        assert dash.templates_dir.name == "templates"

    def test_init_explicit_templates_dir(self, db_path, tmp_path):
        custom = tmp_path / "my_templates"
        custom.mkdir()
        dash = OverviewDashboard(db_path=db_path, templates_dir=custom)
        assert dash.templates_dir == custom

    def test_init_explicit_tracker(self, db_path):
        tracker = ProgressTracker(db_path=db_path)
        dash = OverviewDashboard(progress_tracker=tracker)
        # tracker 模式
        assert dash.tracker() is tracker

    def test_init_with_daos(self, db_path):
        # 注入 DAO
        clause_dao = ClauseDAO()
        dash = OverviewDashboard(
            db_path=db_path, clause_dao=clause_dao
        )
        assert dash._clause_dao is clause_dao

    def test_tracker_without_db_path_raises(self):
        dash = OverviewDashboard()  # 都没传
        with pytest.raises(ValueError):
            dash.tracker()


# ---- TestOverviewDashboardE2E ----


class TestOverviewDashboardE2E:
    """OverviewDashboard 端到端：写入 DB → 渲染 → 输出 HTML。"""

    def _seed_db(self, db_path: Path) -> None:
        """种入：1 clause + 2 questions + 4 progresses + 2 drill records。"""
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
        clause_dao.insert(
            db_path,
            RegulationClause(
                code="HIGH_VALUE_MATERIAL_REG-001",
                name="高值耗材登记",
                category="耗材类",
                level=ClauseLevel.NATIONAL,
                description="高值耗材使用登记",
                source_url="",
            ),
        )
        question_dao = QuestionDAO()
        question_dao.insert(
            db_path,
            DrillQuestion(
                id=1, clause_code="REPEAT_BILLING-001",
                stem="重复收费自查", judge_criteria="比对收费明细",
                evidence_required=["收费明细"], tags=["收费"],
                priority=QuestionPriority.HIGH,
            ),
        )
        question_dao.insert(
            db_path,
            DrillQuestion(
                id=2, clause_code="HIGH_VALUE_MATERIAL_REG-001",
                stem="高值耗材条码一致性检查", judge_criteria="抽查 5 份",
                evidence_required=["条码登记本"], tags=["高值耗材"],
                priority=QuestionPriority.HIGH,
            ),
        )
        progress_dao = ProgressDAO()
        progresses = [
            SelfCheckProgress(
                id=1, question_id=1, dept="医保办", owner="张主任",
                status=ProgressStatus.RISK, risk_level=RiskLevel.HIGH,
                last_updated=datetime.now() - timedelta(days=2),
                note="重复收费发现",
            ),
            SelfCheckProgress(
                id=2, question_id=1, dept="医保办", owner="张主任",
                status=ProgressStatus.SELF_CHECKED, risk_level=RiskLevel.LOW,
                last_updated=datetime.now() - timedelta(days=3), note="",
            ),
            SelfCheckProgress(
                id=3, question_id=2, dept="信息科", owner="李工",
                status=ProgressStatus.IN_PROGRESS, risk_level=RiskLevel.MEDIUM,
                last_updated=datetime.now() - timedelta(days=10), note="",
            ),
            SelfCheckProgress(
                id=4, question_id=2, dept="信息科", owner="李工",
                status=ProgressStatus.RISK, risk_level=RiskLevel.HIGH,
                last_updated=datetime.now() - timedelta(days=15), note="高风险",
            ),
        ]
        for p in progresses:
            progress_dao.insert(db_path, p)
        # 直接种 drill_records（无 DAO）
        with get_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO drill_records (id, question_id, drill_date, answer_status, answer_note, owner, duration_sec) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("1", "1", "2026-06-12T09:00:00", "pass", "通过", "张主任", 60),
            )
            conn.execute(
                "INSERT INTO drill_records (id, question_id, drill_date, answer_status, answer_note, owner, duration_sec) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("2", "2", "2026-06-11T15:30:00", "fail", "未通过", "李工", 90),
            )

    def test_render_top_clauses_e2e(self, db_path, tmp_path):
        self._seed_db(db_path)
        dash = OverviewDashboard(db_path=db_path)
        # 直接调用 _render_full 走完整流程
        html_text = dash.render_top_clauses(top_n=5)
        assert "总览看板" in html_text
        # KPI 数字：DB 里有 2 个 clause 字典；notices 表空所以 0
        assert "已采集通报" in html_text

    def test_render_heatmap_e2e(self, db_path):
        self._seed_db(db_path)
        dash = OverviewDashboard(db_path=db_path)
        html_text = dash.render_heatmap(dept_limit=5)
        # 部门名应出现
        assert "医保办" in html_text
        assert "信息科" in html_text

    def test_render_risk_alerts_e2e(self, db_path):
        self._seed_db(db_path)
        dash = OverviewDashboard(db_path=db_path)
        html_text = dash.render_risk_alerts(limit=5)
        # 张主任有 1 个高风险条目（id=1）
        assert "张主任" in html_text
        # 李工有 1 个高风险条目（id=4）
        assert "李工" in html_text

    def test_render_recent_drill_history_e2e(self, db_path):
        self._seed_db(db_path)
        dash = OverviewDashboard(db_path=db_path)
        html_text = dash.render_recent_drill_history(limit=10)
        # 2 条演练记录
        assert "张主任" in html_text
        assert "李工" in html_text
        # 状态标签
        assert "通过" in html_text
        assert "未通过" in html_text

    def test_export_overview_html_e2e(self, db_path, tmp_path):
        self._seed_db(db_path)
        dash = OverviewDashboard(db_path=db_path)
        out = tmp_path / "overview_dashboard.html"
        result = dash.export_overview_html(out)
        assert result == out
        assert out.exists()
        content = out.read_text(encoding="utf-8")
        # 关键元素
        assert "总览看板" in content
        assert "医保办" in content
        assert "信息科" in content
        assert "已采集通报" in content
        assert "高风险条目预警" in content
        assert "最近演练记录" in content

    def test_build_kpi_includes_counts(self, db_path):
        self._seed_db(db_path)
        dash = OverviewDashboard(db_path=db_path)
        kpi = dash.build_kpi()
        # 至少应有 question_count
        assert "question_count" in kpi
        assert kpi["question_count"] >= 2
        assert "high_risk_count" in kpi
        # 2 个高风险条目（id=1, id=4）
        assert kpi["high_risk_count"] == 2

    def test_clause_name_lookup(self, db_path):
        self._seed_db(db_path)
        dash = OverviewDashboard(db_path=db_path)
        lookup = dash.clause_name_lookup()
        assert "REPEAT_BILLING-001" in lookup
        assert lookup["REPEAT_BILLING-001"] == "重复收费"
        assert "HIGH_VALUE_MATERIAL_REG-001" in lookup

    def test_clause_name_lookup_no_db(self):
        dash = OverviewDashboard()  # 无 db_path
        assert dash.clause_name_lookup() == {}


# ---- TestComputeTopClausesFromDB ----


class TestComputeTopClausesFromDB:
    """_compute_top_clauses_from_db：从 notices.clause_hits 聚合 TOP。"""

    def test_with_clause_hits(self, db_path):
        # 写入 notice 与 clause_hits
        with get_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO notices (id, source, region, publish_date, title, content, url, clause_hits) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "1", "国家医保局", "北京", "2026-06-01",
                    "通报1", "正文", "http://example.com/1",
                    json.dumps([
                        {"code": "REPEAT_BILLING-001", "confidence": 0.9, "matched_text": "重复收费"},
                        {"code": "HIGH_VALUE_MATERIAL_REG-001", "confidence": 0.7, "matched_text": "高值耗材"},
                    ]),
                ),
            )
            conn.execute(
                "INSERT INTO notices (id, source, region, publish_date, title, content, url, clause_hits) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "2", "省医保局", "上海", "2026-05-01",
                    "通报2", "正文", "http://example.com/2",
                    json.dumps([
                        {"code": "REPEAT_BILLING-001", "confidence": 0.85, "matched_text": "重复收费"},
                    ]),
                ),
            )
        dash = OverviewDashboard(db_path=db_path)
        top = dash._compute_top_clauses_from_db()
        # 至少 2 个 code
        codes = {t.clause_code for t in top}
        assert "REPEAT_BILLING-001" in codes
        assert "HIGH_VALUE_MATERIAL_REG-001" in codes
        # REPEAT_BILLING-001 出现在 2 条通报中（count=2）
        repeat = next(t for t in top if t.clause_code == "REPEAT_BILLING-001")
        assert int(repeat.count) == 2

    def test_no_clause_hits(self, db_path):
        dash = OverviewDashboard(db_path=db_path)
        top = dash._compute_top_clauses_from_db()
        assert top == []

    def test_no_db_path(self):
        dash = OverviewDashboard()
        assert dash._compute_top_clauses_from_db() == []


# ---- TestOverviewDashboardEdgeCases ----


class TestOverviewDashboardEdgeCases:
    """边界 / 错误处理。"""

    def test_render_with_no_drills(self, db_path):
        dash = OverviewDashboard(db_path=db_path)
        html_text = dash.render_recent_drill_history(limit=0)
        # limit=0 不查表
        assert "总览看板" in html_text
        # 没有演练数据时表格不出现
        assert "尚无" not in html_text or "尚无 TOP" in html_text

    def test_render_with_none_risk(self, templates_dir):
        html_text = render_overview_html(
            top_clauses=[],
            dept_progresses=[_make_dept("医保办", 2, 1)],
            risk_distribution=None,
            high_risk_items=[],
            kpi={},
            recent_drills=[],
            templates_dir=templates_dir,
        )
        # 风险空时显示「尚无风险条目」
        assert "尚无风险条目" in html_text

    def test_render_with_zero_dept(self, templates_dir):
        depts = [_make_dept("空部门", 0, 0)]
        html_text = render_overview_html(
            top_clauses=[],
            dept_progresses=depts,
            risk_distribution=_make_risk(0, 0, 0),
            high_risk_items=[],
            kpi={},
            recent_drills=[],
            templates_dir=templates_dir,
        )
        # 不应抛错；总条目数 = 0
        assert "总条目数" in html_text or "总数" in html_text
        assert "空部门" in html_text

    def test_format_dt_handles_various(self):
        from inspection_bank.dashboard.overview_dashboard import _format_dt
        assert _format_dt(None) == "—"
        assert _format_dt("") == "—"
        assert _format_dt("2026-06-12") == "2026-06-12"
        assert _format_dt(datetime(2026, 6, 12, 9, 0, 0)) == "2026-06-12 09:00"

    def test_severity_label_and_class(self):
        from inspection_bank.dashboard.overview_dashboard import (
            _severity_label, _severity_css_class, _risk_level_norm,
        )
        assert _severity_label("high") == "高"
        assert _severity_label("UNKNOWN") == "UNKNOWN"
        assert _severity_label(None) == "—"
        assert _severity_css_class("high") == "high"
        assert _severity_css_class(None) == "low"
        assert _risk_level_norm("high") == "high"
        assert _risk_level_norm("HIGH") == "high"
        assert _risk_level_norm("weird") == "low"
        assert _risk_level_norm(None) == "low"

    def test_dept_progress_to_ctx_class(self):
        from inspection_bank.dashboard.overview_dashboard import _dept_progress_to_ctx
        d = _make_dept("医保办", 10, 8)
        ctx = _dept_progress_to_ctx(d)
        assert ctx["dept"] == "医保办"
        assert ctx["total"] == 10
        assert ctx["completion_rate_class"] == "high"  # 0.8
        # 边界
        d_low = _make_dept("X", 10, 3)
        assert _dept_progress_to_ctx(d_low)["completion_rate_class"] == "low"
        d_med = _make_dept("X", 10, 6)
        assert _dept_progress_to_ctx(d_med)["completion_rate_class"] == "medium"


# ---- TestLoadRecentDrills ----


class TestLoadRecentDrills:
    """_load_recent_drills：直接查 drill_records 表。"""

    def test_no_db_path(self):
        from inspection_bank.dashboard.overview_dashboard import _load_recent_drills
        assert _load_recent_drills(None, None, 10) == []

    def test_limit_zero(self, db_path):
        from inspection_bank.dashboard.overview_dashboard import _load_recent_drills
        # 先种 clause（满足 question 的外键）
        ClauseDAO().insert(
            db_path,
            RegulationClause(
                code="X-001", name="测试条款", category="通用",
                level=ClauseLevel.NATIONAL, description="", source_url="",
            ),
        )
        # 再种 question（满足 drill_records 的外键）
        QuestionDAO().insert(
            db_path,
            DrillQuestion(
                id=1, clause_code="X-001",
                stem="x", judge_criteria="",
                evidence_required=[], tags=[],
                priority=QuestionPriority.HIGH,
            ),
        )
        # 写一条记录
        with get_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO drill_records (id, question_id, drill_date, answer_status, answer_note, owner, duration_sec) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("1", "1", "2026-06-12T09:00:00", "pass", "通过", "x", 60),
            )
        assert _load_recent_drills(db_path, None, 0) == []

    def test_with_real_records(self, db_path):
        # 先种 clause（满足 question 外键）
        ClauseDAO().insert(
            db_path,
            RegulationClause(
                code="X-001", name="测试条款", category="通用",
                level=ClauseLevel.NATIONAL, description="", source_url="",
            ),
        )
        # 再种 question（满足 drill_records 外键）
        QuestionDAO().insert(
            db_path,
            DrillQuestion(
                id=1, clause_code="X-001",
                stem="高值耗材登记", judge_criteria="",
                evidence_required=[], tags=[],
                priority=QuestionPriority.HIGH,
            ),
        )
        with get_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO drill_records (id, question_id, drill_date, answer_status, answer_note, owner, duration_sec) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("1", "1", "2026-06-12T09:00:00", "pass", "通过", "张主任", 60),
            )
        from inspection_bank.dashboard.overview_dashboard import _load_recent_drills
        records = _load_recent_drills(db_path, None, 10)
        assert len(records) == 1
        assert records[0].owner == "张主任"
        assert records[0].stem == "高值耗材登记"
        assert records[0].answer_status == "pass"

    def test_invalid_drill_date_falls_back(self, db_path):
        # 先种 clause（满足 question 外键）
        ClauseDAO().insert(
            db_path,
            RegulationClause(
                code="X-001", name="测试条款", category="通用",
                level=ClauseLevel.NATIONAL, description="", source_url="",
            ),
        )
        # 再种 question（满足 drill_records 外键）
        QuestionDAO().insert(
            db_path,
            DrillQuestion(
                id=1, clause_code="X-001",
                stem="x", judge_criteria="",
                evidence_required=[], tags=[],
                priority=QuestionPriority.HIGH,
            ),
        )
        with get_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO drill_records (id, question_id, drill_date, answer_status, answer_note, owner, duration_sec) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("1", "1", "not-a-date", "pass", "", "o", None),
            )
        from inspection_bank.dashboard.overview_dashboard import _load_recent_drills
        records = _load_recent_drills(db_path, None, 10)
        assert len(records) == 1
        assert records[0].drill_date is None


# ---- TestIntegrationWithFrequencyAggregator ----


class TestIntegrationWithFrequencyAggregator:
    """OverviewDashboard 与 aggregate_clause_frequency 集成。"""

    def test_aggregate_then_dashboard(self, templates_dir):
        from inspection_bank.models.notice import ClauseHit
        ers = [
            ExtractionResult(
                notice_id=1,
                confident_hits=[ClauseHit(code="REPEAT_BILLING-001", matched_text="重复收费", confidence=0.9)],
            ),
            ExtractionResult(
                notice_id=2,
                confident_hits=[ClauseHit(code="REPEAT_BILLING-001", matched_text="重复收费", confidence=0.85)],
            ),
            ExtractionResult(
                notice_id=3,
                confident_hits=[ClauseHit(code="HIGH_VALUE_MATERIAL_REG-001", matched_text="高值耗材", confidence=0.7)],
            ),
        ]
        report = aggregate_clause_frequency(ers, top_n=0)
        # 验证 report 已被 dashboard 直接使用
        html_text = render_overview_html(
            top_clauses=report.top_clauses,
            dept_progresses=[],
            risk_distribution=None,
            high_risk_items=[],
            kpi={},
            recent_drills=[],
            templates_dir=templates_dir,
        )
        assert "REPEAT_BILLING-001" in html_text
        # 排第一的 code 应有 rank-1 class
        assert "rank-1" in html_text


# ---- 入口 ----


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

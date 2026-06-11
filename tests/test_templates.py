"""Smoke tests for the dashboard HTML templates.

Verify:
- All 5 templates can be loaded by Jinja2 without error
- All 5 templates render to valid HTML structure
- All 5 templates render correctly with mock data
- Empty / minimal contexts render without exceptions
- XSS escaping works (no raw <script> in output)
- CSS and JS files exist and have balanced braces
- Required sections (KPI, table, panel) appear in expected templates
- data-table columns and risk-pill classes are used consistently
"""
import os
import re
import shutil
import tempfile
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

# Locate templates directory relative to this test file
TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"


# ---------- Fixtures ----------

@pytest.fixture(scope="module")
def jinja_env() -> Environment:
    """Shared Jinja2 environment pointing at the templates/ dir."""
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )


@pytest.fixture
def base_ctx() -> dict:
    """Base context every template relies on."""
    return {
        "html_title": "医保飞检院内压力测试汇总报告",
        "generated_at": "2026-06-12 11:00:00",
        "static_prefix": "static",
        "nav_links": {
            "dashboard": "dashboard.html",
            "progress": "progress.html",
            "risk": "risk_list.html",
            "clauses": "clause_detail.html",
        },
    }


@pytest.fixture
def full_dashboard_ctx(base_ctx) -> dict:
    return dict(base_ctx, **{
        "kpi": {
            "notice_count": 12,
            "region_count": 5,
            "top_clause_count": 10,
            "question_count": 25,
            "high_risk_count": 3,
        },
        "top_clauses": [
            {"code": "REPEAT_BILLING-001", "name": "重复收费", "count": 8, "ratio": 0.32, "severity": "high", "severity_label": "高"},
            {"code": "HIGH_VALUE_MATERIAL_REG-001", "name": "高值耗材登记不全", "count": 6, "ratio": 0.24, "severity": "high", "severity_label": "高"},
            {"code": "OFF_LABEL_DRUG-001", "name": "超适应症用药", "count": 4, "ratio": 0.16, "severity": "medium", "severity_label": "中"},
        ],
        "dept_progresses": [
            {"dept": "医保办", "total": 12, "completion_rate": 0.75, "completion_rate_class": "high", "high_risk_count": 2},
            {"dept": "信息科", "total": 8, "completion_rate": 0.50, "completion_rate_class": "medium", "high_risk_count": 1},
        ],
        "risk_summary": {"high": 3, "medium": 5, "low": 8},
        "high_risk_items": [
            {"dept": "医保办", "stem_short": "高值耗材条码一致性", "owner": "张主任", "stem": "高值耗材条码一致性检查"},
        ],
    })


@pytest.fixture
def full_clause_ctx(base_ctx) -> dict:
    return dict(base_ctx, **{
        "clause": {
            "code": "REPEAT_BILLING-001",
            "name": "重复收费",
            "category": "收费类",
            "level": "national",
            "level_label": "国家级",
            "count": 8,
            "ratio": 0.32,
            "severity": "high",
            "severity_label": "高",
            "description": "同一服务项目或诊疗行为被分解/重复计费",
            "source_url": "https://example.com/c1",
        },
        "questions": [
            {"stem": "本月是否存在重复收取护理费的条目？", "judge_criteria": "随机抽查 10 份住院病历", "evidence_required": ["护理记录清单"], "tags": ["收费"], "priority": "high", "priority_label": "高"},
        ],
        "evidence_points": [
            {"name": "重复项目对照清单", "description": "近 3 个月 HIS 重复项目汇总表", "evidence_type": "document", "evidence_type_label": "文档", "owner_role": "信息科"},
        ],
        "notices": [
            {"title": "某院重复收费通报", "region": "北京市", "publish_date": "2026-05-12", "source": "国家医保局", "url": "https://example.com/n1"},
        ],
        "clause_progress": [
            {"dept": "医保办", "total": 4, "completed": 3, "completion_rate": 0.75, "completion_rate_class": "high"},
        ],
    })


@pytest.fixture
def full_progress_ctx(base_ctx) -> dict:
    return dict(base_ctx, **{
        "summary": {"total": 25, "completed": 8, "in_progress": 10, "high_risk": 3, "overdue": 2},
        "overdue_days": 7,
        "dept_progresses": [
            {"dept": "医保办", "total": 12, "not_started": 2, "in_progress": 4, "self_checked": 4, "remediated": 2, "high_risk_count": 2, "completion_rate": 0.50, "completion_rate_class": "medium"},
        ],
        "risk_distribution": [
            {"level": "high", "label": "高风险", "count": 3, "ratio": 0.12},
            {"level": "medium", "label": "中风险", "count": 5, "ratio": 0.20},
            {"level": "low", "label": "低风险", "count": 17, "ratio": 0.68},
        ],
        "clause_progresses": [
            {"clause_code": "REPEAT_BILLING-001", "clause_name": "重复收费", "total": 5, "completed": 2, "completion_rate": 0.40, "completion_rate_class": "low"},
        ],
        "overdue_items": [
            {"id": 7, "dept": "医保办", "owner": "张主任", "status_label": "进行中", "status_class": "in_progress", "last_updated": "2026-05-30", "overdue_days": 12},
        ],
    })


@pytest.fixture
def full_risk_ctx(base_ctx) -> dict:
    return dict(base_ctx, **{
        "filter_options": {
            "level": [{"value": "high", "label": "高"}, {"value": "medium", "label": "中"}, {"value": "low", "label": "低"}],
            "dept": [{"value": "医保办", "label": "医保办"}],
            "status": [{"value": "in_progress", "label": "进行中"}],
        },
        "current_filter": {"level": "high", "dept": "", "status": "", "limit": 100},
        "has_active_filter": True,
        "summary": {"high": 3, "medium": 5, "low": 8},
        "items": [
            {"id": 7, "dept": "医保办", "owner": "张主任", "clause_code": "REPEAT_BILLING-001", "stem_short": "重复收费筛查", "stem": "重复收费筛查", "note": "本月新发现 2 例", "risk_level": "high", "risk_label": "高", "status_label": "进行中", "status_class": "in_progress", "last_updated_short": "2026-05-30"},
        ],
        "total": 3,
    })


# ---------- TestTemplateFilesExist ----------

class TestTemplateFilesExist:
    def test_templates_dir_exists(self):
        assert TEMPLATES_DIR.is_dir(), f"templates/ not found at {TEMPLATES_DIR}"

    def test_base_html_exists(self):
        assert (TEMPLATES_DIR / "base.html").is_file()

    def test_dashboard_html_exists(self):
        assert (TEMPLATES_DIR / "dashboard.html").is_file()

    def test_clause_detail_html_exists(self):
        assert (TEMPLATES_DIR / "clause_detail.html").is_file()

    def test_progress_html_exists(self):
        assert (TEMPLATES_DIR / "progress.html").is_file()

    def test_risk_list_html_exists(self):
        assert (TEMPLATES_DIR / "risk_list.html").is_file()

    def test_static_dir_exists(self):
        assert (TEMPLATES_DIR / "static").is_dir()

    def test_style_css_exists(self):
        assert (TEMPLATES_DIR / "static" / "style.css").is_file()

    def test_main_js_exists(self):
        assert (TEMPLATES_DIR / "static" / "main.js").is_file()


# ---------- TestBaseTemplate ----------

class TestBaseTemplate:
    def test_base_renders(self, jinja_env, base_ctx):
        out = jinja_env.get_template("base.html").render(**base_ctx)
        assert isinstance(out, str)
        assert len(out) > 0

    def test_base_has_doctype(self, jinja_env, base_ctx):
        out = jinja_env.get_template("base.html").render(**base_ctx)
        assert "<!DOCTYPE html>" in out
        assert '<html lang="zh-CN">' in out

    def test_base_has_charset(self, jinja_env, base_ctx):
        out = jinja_env.get_template("base.html").render(**base_ctx)
        assert 'charset="UTF-8"' in out

    def test_base_links_stylesheet(self, jinja_env, base_ctx):
        out = jinja_env.get_template("base.html").render(**base_ctx)
        assert 'href="static/style.css"' in out
        assert 'rel="stylesheet"' in out

    def test_base_loads_main_js(self, jinja_env, base_ctx):
        out = jinja_env.get_template("base.html").render(**base_ctx)
        assert 'src="static/main.js"' in out

    def test_base_has_topbar_and_footer(self, jinja_env, base_ctx):
        out = jinja_env.get_template("base.html").render(**base_ctx)
        assert "topbar" in out
        assert "footer" in out

    def test_base_has_brand_mark(self, jinja_env, base_ctx):
        out = jinja_env.get_template("base.html").render(**base_ctx)
        assert "brand-mark" in out
        assert "飞检" in out

    def test_base_renders_title_block(self, jinja_env, base_ctx):
        out = jinja_env.get_template("base.html").render(
            **dict(base_ctx, html_title="测试标题")
        )
        assert "<title>测试标题</title>" in out

    def test_base_falls_back_to_default_title(self, jinja_env):
        # No html_title in context — should fall back to default
        out = jinja_env.get_template("base.html").render(
            generated_at="2026-06-12", static_prefix="static",
            nav_links={"dashboard": "x.html", "progress": "x.html", "risk": "x.html", "clauses": "x.html"},
        )
        assert "医保飞检院内压力测试看板" in out

    def test_base_has_all_four_nav_links(self, jinja_env, base_ctx):
        out = jinja_env.get_template("base.html").render(**base_ctx)
        for label in ["总览看板", "自查进度", "风险条目", "条款详情"]:
            assert label in out


# ---------- TestDashboardTemplate ----------

class TestDashboardTemplate:
    def test_renders_full(self, jinja_env, full_dashboard_ctx):
        out = jinja_env.get_template("dashboard.html").render(**full_dashboard_ctx)
        assert len(out) > 1000
        assert "<!DOCTYPE html>" in out
        assert "kpi-row" in out
        assert "TOP 高频被通报条款" in out
        assert "全院自查进度" in out

    def test_kpi_cards_present(self, jinja_env, full_dashboard_ctx):
        out = jinja_env.get_template("dashboard.html").render(**full_dashboard_ctx)
        # 4 KPI cards
        assert out.count("kpi-card ") == 4
        # Numbers rendered (no Jinja syntax leakage)
        assert "12" in out  # notice_count
        assert "25" in out  # question_count
        assert "3" in out   # high_risk_count

    def test_top_clauses_table(self, jinja_env, full_dashboard_ctx):
        out = jinja_env.get_template("dashboard.html").render(**full_dashboard_ctx)
        assert "data-table-rank" in out
        assert "REPEAT_BILLING-001" in out
        assert "高值耗材登记不全" in out
        # rank badges
        assert "rank-1" in out
        assert "rank-2" in out
        assert "rank-3" in out

    def test_progress_bars_have_width(self, jinja_env, full_dashboard_ctx):
        out = jinja_env.get_template("dashboard.html").render(**full_dashboard_ctx)
        # Each progress bar should have inline width style
        assert 'width: 75.0%' in out
        assert 'width: 50.0%' in out

    def test_risk_summary(self, jinja_env, full_dashboard_ctx):
        out = jinja_env.get_template("dashboard.html").render(**full_dashboard_ctx)
        assert "高风险" in out
        assert "中风险" in out
        assert "低风险" in out
        assert "risk-summary-grid" in out

    def test_renders_with_empty_data(self, jinja_env, base_ctx):
        # Empty lists should still render
        ctx = dict(base_ctx, **{
            "kpi": {"notice_count": 0, "region_count": 0, "top_clause_count": 0, "question_count": 0, "high_risk_count": 0},
            "top_clauses": [],
            "dept_progresses": [],
            "risk_summary": {"high": 0, "medium": 0, "low": 0},
            "high_risk_items": [],
        })
        out = jinja_env.get_template("dashboard.html").render(**ctx)
        assert "尚无 TOP 条款数据" in out
        assert "尚无自查条目" in out
        assert "暂无高风险条目" in out


# ---------- TestClauseDetailTemplate ----------

class TestClauseDetailTemplate:
    def test_renders_full(self, jinja_env, full_clause_ctx):
        out = jinja_env.get_template("clause_detail.html").render(**full_clause_ctx)
        assert "<!DOCTYPE html>" in out
        assert "重复收费" in out
        assert "REPEAT_BILLING-001" in out
        assert "国家级" in out
        assert "panel-info" in out

    def test_clause_info_grid(self, jinja_env, full_clause_ctx):
        out = jinja_env.get_template("clause_detail.html").render(**full_clause_ctx)
        assert "条款基本信息" in out
        assert "info-grid" in out
        assert "8 次" in out  # count
        assert "32.0%" in out  # ratio

    def test_questions_collapsible(self, jinja_env, full_clause_ctx):
        out = jinja_env.get_template("clause_detail.html").render(**full_clause_ctx)
        assert "question-item" in out
        assert "data-collapsible" in out
        assert "collapse-toggle" in out
        assert "本月是否存在重复收取护理费" in out

    def test_evidence_points(self, jinja_env, full_clause_ctx):
        out = jinja_env.get_template("clause_detail.html").render(**full_clause_ctx)
        assert "evidence-list" in out
        assert "重复项目对照清单" in out
        assert "责任角色 · 信息科" in out

    def test_associated_notices(self, jinja_env, full_clause_ctx):
        out = jinja_env.get_template("clause_detail.html").render(**full_clause_ctx)
        assert "notice-list" in out
        assert "某院重复收费通报" in out
        assert "国家医保局" in out

    def test_breadcrumb_present(self, jinja_env, full_clause_ctx):
        out = jinja_env.get_template("clause_detail.html").render(**full_clause_ctx)
        assert "breadcrumb" in out
        assert "条款详情" in out

    def test_renders_with_no_questions(self, jinja_env, full_clause_ctx):
        ctx = dict(full_clause_ctx)
        ctx["questions"] = []
        out = jinja_env.get_template("clause_detail.html").render(**ctx)
        assert "尚无题目" in out

    def test_renders_with_no_notices(self, jinja_env, full_clause_ctx):
        ctx = dict(full_clause_ctx)
        ctx["notices"] = []
        out = jinja_env.get_template("clause_detail.html").render(**ctx)
        assert "尚无关联通报" in out


# ---------- TestProgressTemplate ----------

class TestProgressTemplate:
    def test_renders_full(self, jinja_env, full_progress_ctx):
        out = jinja_env.get_template("progress.html").render(**full_progress_ctx)
        assert "<!DOCTYPE html>" in out
        assert "自查进度看板" in out
        assert "按部门进度" in out
        assert "按风险等级" in out
        assert "按条款进度" in out
        assert "逾期条目" in out

    def test_kpi_cards_full_set(self, jinja_env, full_progress_ctx):
        out = jinja_env.get_template("progress.html").render(**full_progress_ctx)
        # 5 KPI cards in compact mode
        assert "总条目数" in out
        assert "已完成" in out
        assert "进行中" in out
        assert "高风险" in out
        assert "逾期" in out

    def test_tabbar_with_4_anchors(self, jinja_env, full_progress_ctx):
        out = jinja_env.get_template("progress.html").render(**full_progress_ctx)
        for anchor in ["#dim-dept", "#dim-risk", "#dim-clause", "#dim-overdue"]:
            assert anchor in out

    def test_progress_bars_have_inline_width(self, jinja_env, full_progress_ctx):
        out = jinja_env.get_template("progress.html").render(**full_progress_ctx)
        # completion_rate 0.50 → 50.0%
        assert "width: 50.0%" in out

    def test_overdue_section_with_items(self, jinja_env, full_progress_ctx):
        out = jinja_env.get_template("progress.html").render(**full_progress_ctx)
        assert "overdue-badge" in out
        assert "12 天" in out

    def test_overdue_empty_shows_good_state(self, jinja_env, base_ctx):
        ctx = dict(base_ctx, **{
            "summary": {"total": 0, "completed": 0, "in_progress": 0, "high_risk": 0, "overdue": 0},
            "overdue_days": 7,
            "dept_progresses": [],
            "risk_distribution": [],
            "clause_progresses": [],
            "overdue_items": [],
        })
        out = jinja_env.get_template("progress.html").render(**ctx)
        assert "无逾期条目" in out


# ---------- TestRiskListTemplate ----------

class TestRiskListTemplate:
    def test_renders_full(self, jinja_env, full_risk_ctx):
        out = jinja_env.get_template("risk_list.html").render(**full_risk_ctx)
        assert "<!DOCTYPE html>" in out
        assert "高风险条目" in out
        assert "filter-bar" in out
        assert "filter-form" in out

    def test_filter_options(self, jinja_env, full_risk_ctx):
        out = jinja_env.get_template("risk_list.html").render(**full_risk_ctx)
        assert 'id="filter-level"' in out
        assert 'id="filter-dept"' in out
        assert 'id="filter-status"' in out
        # Preselected option for level=high
        assert 'value="high" selected' in out

    def test_risk_items_table(self, jinja_env, full_risk_ctx):
        out = jinja_env.get_template("risk_list.html").render(**full_risk_ctx)
        assert "data-table-alert" in out
        assert "risk-row-high" in out
        assert "risk-pill-high" in out
        assert "本月新发现 2 例" in out

    def test_empty_state_with_filter(self, jinja_env, base_ctx):
        ctx = dict(base_ctx, **{
            "filter_options": {"level": [], "dept": [], "status": []},
            "current_filter": {"level": "high", "dept": "", "status": "", "limit": 100},
            "has_active_filter": True,
            "summary": {"high": 0, "medium": 0, "low": 0},
            "items": [],
            "total": 0,
        })
        out = jinja_env.get_template("risk_list.html").render(**ctx)
        assert "当前筛选条件下无风险条目" in out

    def test_empty_state_no_filter(self, jinja_env, base_ctx):
        ctx = dict(base_ctx, **{
            "filter_options": {"level": [], "dept": [], "status": []},
            "current_filter": {"level": "", "dept": "", "status": "", "limit": 100},
            "has_active_filter": False,
            "summary": {"high": 0, "medium": 0, "low": 0},
            "items": [],
            "total": 0,
        })
        out = jinja_env.get_template("risk_list.html").render(**ctx)
        assert "暂无风险条目" in out


# ---------- TestXSSEscaping ----------

class TestXSSEscaping:
    """Verify Jinja2 autoescape handles potentially dangerous content."""

    def test_dashboard_xss_in_top_clauses(self, jinja_env, base_ctx):
        ctx = dict(base_ctx, **{
            "kpi": {"notice_count": 0, "region_count": 0, "top_clause_count": 0, "question_count": 0, "high_risk_count": 0},
            "top_clauses": [
                {"code": "<script>alert(1)</script>", "name": "恶意<img src=x onerror=alert(1)>", "count": 0, "ratio": 0, "severity": "high", "severity_label": "高"},
            ],
            "dept_progresses": [],
            "risk_summary": {"high": 0, "medium": 0, "low": 0},
            "high_risk_items": [],
        })
        out = jinja_env.get_template("dashboard.html").render(**ctx)
        # Raw <script> tag should NOT appear
        assert "<script>alert(1)</script>" not in out
        # Escaped version should appear
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in out
        # Raw <img onerror=...> tag should NOT appear (would be executable)
        # Note: "onerror=alert" as a substring of the *escaped* content is harmless;
        # the browser will not parse it as an event handler when the angle brackets are escaped.
        assert "<img src=x onerror=alert" not in out
        # Escaped img tag should appear
        assert "&lt;img src=x onerror=alert(1)&gt;" in out

    def test_clause_xss_in_stem(self, jinja_env, full_clause_ctx):
        ctx = dict(full_clause_ctx)
        ctx["questions"] = [
            {"stem": "恶意题干<script>alert('x')</script>", "judge_criteria": "<b>粗体注入</b>", "evidence_required": ["<i>斜体</i>"], "tags": ["<x>"], "priority": "high", "priority_label": "<高>"},
        ]
        out = jinja_env.get_template("clause_detail.html").render(**ctx)
        assert "<script>alert('x')</script>" not in out
        assert "&lt;script&gt;alert(&#39;x&#39;)&lt;/script&gt;" in out
        assert "<b>粗体注入</b>" not in out
        assert "&lt;b&gt;粗体注入&lt;/b&gt;" in out


# ---------- TestStaticAssets ----------

class TestStyleCSS:
    def test_css_exists(self):
        css_path = TEMPLATES_DIR / "static" / "style.css"
        assert css_path.is_file()

    def test_css_has_balanced_braces(self):
        css_path = TEMPLATES_DIR / "static" / "style.css"
        css = css_path.read_text(encoding="utf-8")
        # Allow {} inside strings/comments — but for a quick sanity check, balance must match
        assert css.count("{") == css.count("}")

    def test_css_has_chinese_b_end_palette(self):
        css = (TEMPLATES_DIR / "static" / "style.css").read_text(encoding="utf-8")
        # Brand color (deep blue)
        assert "#0f2a4a" in css.lower() or "#1f4173" in css.lower() or "#2f5e9e" in css.lower()
        # Warm orange
        assert "#e58a2a" in css.lower() or "orange-500" in css

    def test_css_defines_required_classes(self):
        css = (TEMPLATES_DIR / "static" / "style.css").read_text(encoding="utf-8")
        for cls in [
            ".topbar", ".topnav", ".breadcrumb", ".main", ".kpi-card",
            ".panel", ".data-table", ".risk-pill", ".status-pill",
            ".progress-bar", ".collapse-toggle", ".empty-state",
        ]:
            assert cls in css, f"CSS missing class {cls}"

    def test_css_uses_chinese_font_stack(self):
        css = (TEMPLATES_DIR / "static" / "style.css").read_text(encoding="utf-8")
        # Should include Chinese system fonts
        assert "PingFang SC" in css or "Microsoft YaHei" in css or "Source Han Sans SC" in css


class TestMainJS:
    def test_js_exists(self):
        js_path = TEMPLATES_DIR / "static" / "main.js"
        assert js_path.is_file()

    def test_js_has_balanced_braces(self):
        js = (TEMPLATES_DIR / "static" / "main.js").read_text(encoding="utf-8")
        assert js.count("{") == js.count("}")

    def test_js_has_balanced_parens(self):
        js = (TEMPLATES_DIR / "static" / "main.js").read_text(encoding="utf-8")
        assert js.count("(") == js.count(")")

    def test_js_uses_iife_wrapper(self):
        js = (TEMPLATES_DIR / "static" / "main.js").read_text(encoding="utf-8")
        # IIFE pattern
        assert "(function ()" in js
        assert '"use strict"' in js

    def test_js_implements_required_features(self):
        js = (TEMPLATES_DIR / "static" / "main.js").read_text(encoding="utf-8")
        for feature in [
            "initCollapsibles",  # 折叠面板
            "initTableSort",     # 表格排序
            "initTabs",          # tab 切换
            "data-collapsible",  # 折叠标识
        ]:
            assert feature in js, f"JS missing feature {feature}"

    def test_js_uses_vanilla_only(self):
        js = (TEMPLATES_DIR / "static" / "main.js").read_text(encoding="utf-8")
        # No jQuery / React / Vue
        for banned in ["jQuery", "React", "Vue", "angular", "$("]:
            assert banned not in js, f"JS should not use {banned}"


# ---------- TestRenderingPerformance ----------

class TestRendering:
    def test_all_templates_render_quickly(self, jinja_env, base_ctx, full_dashboard_ctx,
                                            full_clause_ctx, full_progress_ctx, full_risk_ctx):
        """Sanity: rendering each template should be fast (< 200ms)."""
        import time
        for name, ctx in [
            ("base.html", base_ctx),
            ("dashboard.html", full_dashboard_ctx),
            ("clause_detail.html", full_clause_ctx),
            ("progress.html", full_progress_ctx),
            ("risk_list.html", full_risk_ctx),
        ]:
            start = time.perf_counter()
            jinja_env.get_template(name).render(**ctx)
            elapsed = time.perf_counter() - start
            assert elapsed < 0.2, f"{name} took {elapsed:.3f}s"

    def test_templates_total_html_size_reasonable(self, jinja_env, full_dashboard_ctx):
        """Total rendered HTML should be < 50KB for the dashboard (B-end)."""
        out = jinja_env.get_template("dashboard.html").render(**full_dashboard_ctx)
        assert len(out) < 50_000

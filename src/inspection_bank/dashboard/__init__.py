"""HTML 看板与报表导出模块 — 渲染自查进度 / 风险分布 / 条款进度等看板。

设计原则
--------

- 全部基于 **Jinja2 模板**（``templates/``）渲染，HTML 输出符合中式 B 端风格：
  无游戏化、无西式法庭/指控隐喻。
- **数据源可注入**：dashboard 同时支持从 DB 实时读（构造时绑定 ``db_path``）
  与外部传入的纯数据（便于测试 / 离线计算 / 复用 pipeline 已聚合的结果）。
- **职责单一**：本模块只负责「数据 → 看板 HTML」的渲染；统计 / 聚合仍由
  ``checklist.progress`` 等模块负责，避免循环依赖。
- **离线可运行**：无外部资源依赖（不拉 CDN / 字体），所有 CSS / JS 已落盘
  在 ``templates/static/``，HTML 报告可直接邮件转发 / 飞书直发。

子模块
------

- ``progress_dashboard`` — 进度看板（部门 / 风险 / 条款 三维度）
- ``overview_dashboard`` — 压力测试概览看板（TOP10 条款 + 进度热力图）
- ``export``             — PDF / Excel 报表导出（依赖缺失时降级为 HTML）

中式实务
--------

- 所有标题 / 标签 / 提示语贴合医保办、医务科、信息科日常工作语境
  （自查 / 备检 / 整改 / 进度），避免「起诉 / 定罪 / 审判」等西式法庭隐喻。
- 高风险条目用「建议医保办优先介入」等务实措辞，不用「有罪 / 判决」式表达。
"""

from __future__ import annotations

from .export import (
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
from .overview_dashboard import (
    DEFAULT_DRILL_HISTORY_LIMIT,
    DEFAULT_RISK_ALERT_LIMIT,
    DEFAULT_TOP_N,
    OVERVIEW_TEMPLATE_NAME,
    OverviewDashboard,
    OverviewDashboardConfig,
    RecentDrill,
    export_overview_html,
    render_overview_html,
)
from .progress_dashboard import (
    DEFAULT_OVERDUE_DAYS,
    PROGRESS_TEMPLATE_NAME,
    ProgressDashboard,
    ProgressDashboardConfig,
    export_progress_html,
    render_progress_html,
)

__all__ = [
    "DEFAULT_OVERDUE_DAYS",
    "DEFAULT_TOP_N",
    "DEFAULT_RISK_ALERT_LIMIT",
    "DEFAULT_DRILL_HISTORY_LIMIT",
    "PROGRESS_TEMPLATE_NAME",
    "OVERVIEW_TEMPLATE_NAME",
    "ProgressDashboard",
    "ProgressDashboardConfig",
    "OverviewDashboard",
    "OverviewDashboardConfig",
    "RecentDrill",
    "export_progress_html",
    "render_progress_html",
    "export_overview_html",
    "render_overview_html",
    # report export
    "VALID_FORMATS",
    "DEFAULT_PDF_FILENAME",
    "DEFAULT_XLSX_FILENAME",
    "PDF_PAGE_SIZE",
    "XLSX_SHEET_KPI",
    "XLSX_SHEET_TOP_CLAUSES",
    "XLSX_SHEET_DEPT",
    "XLSX_SHEET_RISK_ITEMS",
    "XLSX_SHEET_OVERDUE",
    "is_pdf_export_available",
    "is_xlsx_export_available",
    "ReportSummary",
    "build_summary_from_db",
    "build_summary_from_data",
    "export_pdf",
    "export_xlsx",
    "export_report",
    "ReportExporter",
]

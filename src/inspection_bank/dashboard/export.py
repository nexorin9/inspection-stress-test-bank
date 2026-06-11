"""报表导出 — 把汇总报告导出为 PDF / Excel（可选依赖，缺失时降级为 HTML）。

设计原则
--------

1. **可选依赖**：``reportlab`` (PDF) / ``openpyxl`` (Excel) 均为可选依赖；
   缺失时自动降级为 HTML 输出并给出明确提示，避免强制安装第三方库。
2. **数据源可注入**：``ReportExporter`` 接受预先聚合好的
   ``ReportSummary`` 对象；纯函数 :func:`build_summary_from_db` /
   :func:`build_summary_from_data` 负责数据装配，便于测试和复用。
3. **职责单一**：本模块只负责「数据 → 表格文件」的渲染；统计 / 聚合仍由
   ``checklist.progress`` / ``distiller.frequency_aggregator`` 等模块负责。
4. **离线可运行**：无外部资源依赖；生成的 PDF / Excel 文件自包含。
5. **中式 B 端风格**：列名 / 表头中文表达贴合医保办工作语境；
   高风险条目用「建议医保办优先介入」措辞，避免西式法庭隐喻。

模块结构
--------

- :class:`ReportSummary`         — 装配好的导出数据（dataclass）
- :class:`ReportExporter`        — 高级 API（接受 summary，导出 PDF / XLSX）
- :func:`build_summary_from_db`  — 从 DB 装配 summary
- :func:`build_summary_from_data`— 从外部数据装配 summary
- :func:`export_pdf`             — 纯函数：summary → PDF 文件
- :func:`export_xlsx`            — 纯函数：summary → XLSX 文件
- :func:`export_report`          — 统一入口：按 format 参数路由到 PDF/XLSX/HTML
"""

from __future__ import annotations

import html
import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from inspection_bank.checklist.progress import (
    DeptProgress,
    OverdueItem,
    ProgressTracker,
    RiskDistribution,
)
from inspection_bank.cli.report_cmd import (
    _build_extraction_results,
    _frequency_top_clauses,
    _load_all_progresses,
)
from inspection_bank.distiller.clause_extractor import ExtractionResult
from inspection_bank.distiller.frequency_aggregator import (
    ClauseFrequency,
    FrequencyReport,
)
from inspection_bank.models.clause import ClauseLevel
from inspection_bank.models.progress import (
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.storage.dao import (
    ClauseDAO,
    DBPathLike,
    NoticeDAO,
    ProgressDAO,
    QuestionDAO,
)
from inspection_bank.storage.db import init_db

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

VALID_FORMATS: Tuple[str, ...] = ("html", "pdf", "xlsx")
"""支持的全部导出格式。"""

DEFAULT_PDF_FILENAME: str = "report.pdf"
"""``--format pdf`` 默认输出文件名。"""

DEFAULT_XLSX_FILENAME: str = "report.xlsx"
"""``--format xlsx`` 默认输出文件名。"""

DEFAULT_OVERDUE_DAYS: int = 7
"""逾期阈值默认值（与 ProgressDashboard 保持一致）。"""

PDF_PAGE_SIZE: str = "A4"
"""PDF 默认页面大小。"""

XLSX_SHEET_KPI: str = "概览"
"""XLSX 概览 sheet 名。"""

XLSX_SHEET_TOP_CLAUSES: str = "TOP条款"
"""XLSX TOP 条款 sheet 名。"""

XLSX_SHEET_DEPT: str = "部门进度"
"""XLSX 部门进度 sheet 名。"""

XLSX_SHEET_RISK_ITEMS: str = "风险条目"
"""XLSX 风险条目 sheet 名。"""

XLSX_SHEET_OVERDUE: str = "逾期条目"
"""XLSX 逾期条目 sheet 名。"""

# 可选依赖的导入状态（运行时探测）
_REPORTLAB_AVAILABLE: bool = False
_OPENPYXL_AVAILABLE: bool = False
try:  # pragma: no cover - 由 import 失败时回退
    from reportlab.lib import colors  # type: ignore
    from reportlab.lib.pagesizes import A4, landscape  # type: ignore
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet  # type: ignore
    from reportlab.lib.units import cm  # type: ignore
    from reportlab.pdfbase import pdfmetrics  # type: ignore
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont  # type: ignore
    from reportlab.platypus import (  # type: ignore
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    # 注册支持中文的内置 CID 字体（reportlab 自带，无需外部 ttf）
    try:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        _CN_FONT_NAME = "STSong-Light"
    except Exception:  # pragma: no cover - 极端环境下退化
        _CN_FONT_NAME = "Helvetica"

    _REPORTLAB_AVAILABLE = True
except Exception:  # pragma: no cover
    _REPORTLAB_AVAILABLE = False

try:  # pragma: no cover
    from openpyxl import Workbook  # type: ignore
    from openpyxl.styles import Alignment, Font, PatternFill  # type: ignore
    from openpyxl.utils import get_column_letter  # type: ignore

    _OPENPYXL_AVAILABLE = True
except Exception:  # pragma: no cover
    _OPENPYXL_AVAILABLE = False


def is_pdf_export_available() -> bool:
    """PDF 导出是否可用（reportlab 是否安装）。"""
    return _REPORTLAB_AVAILABLE


def is_xlsx_export_available() -> bool:
    """Excel 导出是否可用（openpyxl 是否安装）。"""
    return _OPENPYXL_AVAILABLE


# ---------------------------------------------------------------------------
# 数据类：ReportSummary
# ---------------------------------------------------------------------------


@dataclass
class ReportSummary:
    """装配好的导出数据 — PDF / Excel 渲染的唯一输入。

    所有字段均可为空（空库 / 部门无 / 风险零 等场景），渲染层负责兜底。
    """

    title: str = "医保飞检院内压力测试汇总报告"
    """报告标题。"""

    generated_at: str = ""
    """生成时间（ISO 字符串）。空值时取 ``datetime.now()``。"""

    db_path: str = ""
    """数据源 DB 路径（仅用于展示）。"""

    notice_total: int = 0
    """通报总数。"""

    progress_total: int = 0
    """自查条目总数。"""

    high_risk_count: int = 0
    """高风险条目数。"""

    risk_count: int = 0
    """风险条目数（高 + 中）。"""

    top_clauses: List[Dict[str, Any]] = field(default_factory=list)
    """TOP-N 条款（list[dict]），每条字段：
    code / name / category / level / count / ratio / severity / sample_count。
    """

    dept_progresses: List[Dict[str, Any]] = field(default_factory=list)
    """部门进度（list[dict]），每条字段：
    dept / total / not_started / in_progress / self_checked / risk /
    remediated / completion_rate / high_risk_count。
    """

    risk_distribution: Optional[Dict[str, Any]] = None
    """全院风险分布（dict）：high_count / medium_count / low_count / total /
    high_risk_rate / medium_risk_rate / low_risk_rate。
    """

    high_risk_items: List[Dict[str, Any]] = field(default_factory=list)
    """高风险条目（list[dict]），每条字段：
    id / question_id / dept / owner / status / risk_level / last_updated / note。
    """

    overdue_items: List[Dict[str, Any]] = field(default_factory=list)
    """逾期条目（list[dict]），字段同 high_risk_items 加 days_since_update。"""

    overdue_days: int = DEFAULT_OVERDUE_DAYS
    """逾期阈值（天）。"""


# ---------------------------------------------------------------------------
# 数据装配
# ---------------------------------------------------------------------------


def _clause_freq_to_dict(c: ClauseFrequency) -> Dict[str, Any]:
    """``ClauseFrequency`` → 纯 dict（便于序列化 / 跨模块传递）。"""
    level = c.level.value if isinstance(c.level, ClauseLevel) else str(c.level or "")
    return {
        "code": c.clause_code or "",
        "name": c.name or "(未命名)",
        "category": c.category or "",
        "level": level,
        "count": int(c.count),
        "ratio": float(c.ratio),
        "severity": float(c.severity),
        "sample_count": len(c.sample_notice_ids or []),
    }


def _dept_progress_to_dict(d: DeptProgress) -> Dict[str, Any]:
    """``DeptProgress`` → 纯 dict。"""
    return {
        "dept": d.dept or "",
        "total": int(d.total),
        "not_started": int(d.not_started),
        "in_progress": int(d.in_progress),
        "self_checked": int(d.self_checked),
        "risk": int(d.risk),
        "remediated": int(d.remediated),
        "completion_rate": float(d.completion_rate),
        "high_risk_count": int(d.high_risk_count),
    }


def _risk_dist_to_dict(r: RiskDistribution) -> Dict[str, Any]:
    """``RiskDistribution`` → 纯 dict。"""
    total = max(int(r.total), 1)
    return {
        "high_count": int(r.high_risk_count),
        "medium_count": int(r.medium_risk_count),
        "low_count": int(r.low_risk_count),
        "total": int(r.total),
        "high_risk_rate": (
            float(r.high_risk_count) / total if total > 0 else 0.0
        ),
        "medium_risk_rate": (
            float(r.medium_risk_count) / total if total > 0 else 0.0
        ),
        "low_risk_rate": (
            float(r.low_risk_count) / total if total > 0 else 0.0
        ),
    }


def _progress_to_dict(p: SelfCheckProgress) -> Dict[str, Any]:
    """``SelfCheckProgress`` → 纯 dict。"""
    last_updated = (
        p.last_updated.isoformat(timespec="seconds")
        if p.last_updated
        else ""
    )
    return {
        "id": p.id if p.id is not None else None,
        "question_id": p.question_id if p.question_id is not None else None,
        "dept": p.dept or "",
        "owner": p.owner or "",
        "status": p.status.value if p.status else "",
        "risk_level": p.risk_level.value if p.risk_level else "",
        "last_updated": last_updated,
        "note": p.note or "",
    }


def _overdue_to_dict(o: OverdueItem) -> Dict[str, Any]:
    """``OverdueItem`` → 纯 dict。"""
    last_updated = (
        o.last_updated.isoformat(timespec="seconds")
        if o.last_updated
        else ""
    )
    return {
        "id": o.id if o.id is not None else None,
        "question_id": o.question_id if o.question_id is not None else None,
        "dept": o.dept or "",
        "owner": o.owner or "",
        "status": o.status.value if o.status else "",
        "risk_level": o.risk_level.value if o.risk_level else "",
        "last_updated": last_updated,
        "days_since_update": (
            int(o.days_since_update)
            if o.days_since_update is not None
            else None
        ),
        "note": o.note or "",
    }


def build_summary_from_db(
    db_path: DBPathLike,
    *,
    top_n: int = 10,
    overdue_days: int = DEFAULT_OVERDUE_DAYS,
    title: str = "医保飞检院内压力测试汇总报告",
    ensure_db: bool = True,
) -> ReportSummary:
    """从 SQLite DB 装配 ReportSummary。

    参数
    ----
    db_path : str | Path
        SQLite 数据库路径。
    top_n : int
        TOP-N 条款最多取多少条。
    overdue_days : int
        逾期阈值（天）。
    title : str
        报告标题。
    ensure_db : bool
        DB 不存在时是否自动建表（默认 True）。
    """
    db_path = Path(db_path)
    if ensure_db and not db_path.exists():
        logger.info("数据库不存在，自动建表: %s", db_path)
        init_db(db_path)

    progresses = _load_all_progresses(db_path)
    notice_count = NoticeDAO().count(db_path)
    freq_report = _frequency_top_clauses(db_path, top_n=top_n)
    tracker = ProgressTracker(db_path, ensure_db=False)
    dept_progresses = tracker.list_dept_progress(progresses=progresses)
    risk_dist = tracker.compute_risk_distribution(progresses)
    high_items = [p for p in progresses if p.risk_level == RiskLevel.HIGH]
    overdue = tracker.get_overdue_items(
        days_threshold=overdue_days, progresses=progresses
    )

    return ReportSummary(
        title=title,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        db_path=str(db_path),
        notice_total=int(notice_count),
        progress_total=len(progresses),
        high_risk_count=int(risk_dist.high_risk_count),
        risk_count=int(risk_dist.high_risk_count + risk_dist.medium_risk_count),
        top_clauses=[_clause_freq_to_dict(c) for c in freq_report.top_clauses],
        dept_progresses=[_dept_progress_to_dict(d) for d in dept_progresses],
        risk_distribution=_risk_dist_to_dict(risk_dist),
        high_risk_items=[_progress_to_dict(p) for p in high_items],
        overdue_items=[_overdue_to_dict(o) for o in overdue],
        overdue_days=int(overdue_days),
    )


def build_summary_from_data(
    *,
    top_clauses: Sequence[ClauseFrequency] = (),
    dept_progresses: Sequence[DeptProgress] = (),
    risk_distribution: Optional[RiskDistribution] = None,
    high_risk_items: Sequence[SelfCheckProgress] = (),
    overdue_items: Sequence[OverdueItem] = (),
    notice_total: int = 0,
    progress_total: int = 0,
    overdue_days: int = DEFAULT_OVERDUE_DAYS,
    title: str = "医保飞检院内压力测试汇总报告",
    db_path: str = "",
) -> ReportSummary:
    """从外部已聚合的数据装配 ReportSummary（便于测试 / 离线复用）。"""
    high = int(risk_distribution.high_risk_count) if risk_distribution else 0
    medium = (
        int(risk_distribution.medium_risk_count) if risk_distribution else 0
    )
    return ReportSummary(
        title=title,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        db_path=db_path,
        notice_total=int(notice_total),
        progress_total=int(progress_total),
        high_risk_count=high,
        risk_count=high + medium,
        top_clauses=[_clause_freq_to_dict(c) for c in top_clauses],
        dept_progresses=[_dept_progress_to_dict(d) for d in dept_progresses],
        risk_distribution=(
            _risk_dist_to_dict(risk_distribution)
            if risk_distribution is not None
            else None
        ),
        high_risk_items=[_progress_to_dict(p) for p in high_risk_items],
        overdue_items=[_overdue_to_dict(o) for o in overdue_items],
        overdue_days=int(overdue_days),
    )


# ---------------------------------------------------------------------------
# PDF 导出
# ---------------------------------------------------------------------------


def _ensure_pdf_dependencies() -> None:
    """PDF 导出前校验：reportlab 是否已安装。"""
    if not is_pdf_export_available():
        raise RuntimeError(
            "PDF 导出需要可选依赖 reportlab。"
            "请执行 `pip install reportlab>=4.0` 后重试，"
            "或改用 `--format html` / `--format xlsx` 导出。"
        )


def _build_pdf_styles():  # pragma: no cover - 运行时依赖 reportlab
    """构造 PDF 中文字体样式集合。"""
    _ensure_pdf_dependencies()
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        name="IBTitle",
        parent=styles["Title"],
        fontName=_CN_FONT_NAME,
        fontSize=18,
        leading=22,
        spaceAfter=10,
    )
    h2_style = ParagraphStyle(
        name="IBH2",
        parent=styles["Heading2"],
        fontName=_CN_FONT_NAME,
        fontSize=13,
        leading=18,
        spaceBefore=10,
        spaceAfter=6,
        textColor=colors.HexColor("#1f3a5f"),
    )
    body_style = ParagraphStyle(
        name="IBBody",
        parent=styles["BodyText"],
        fontName=_CN_FONT_NAME,
        fontSize=9,
        leading=13,
    )
    cell_style = ParagraphStyle(
        name="IBCell",
        parent=body_style,
        fontSize=8,
        leading=11,
    )
    return title_style, h2_style, body_style, cell_style


def _pdf_table_style():  # pragma: no cover
    """统一的 PDF 表格样式（中式 B 端：深蓝表头 + 灰白底）。"""
    return TableStyle(
        [
            ("FONTNAME", (0, 0), (-1, -1), _CN_FONT_NAME),
            ("FONTSIZE", (0, 0), (-1, 0), 9),
            ("FONTSIZE", (0, 1), (-1, -1), 8),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f3a5f")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("ALIGN", (0, 0), (-1, 0), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d1d5db")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#fafafa")]),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]
    )


def _pdf_safe_cell(text: Any, style) -> str:  # pragma: no cover
    """构造 PDF 单元格（Paragraph）— 转义 + 多行。"""
    if text is None:
        return ""
    s = str(text)
    # reportlab 简易 XML 模式转义
    s = (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    s = s.replace("\n", "<br/>")
    return Paragraph(s, style)


def export_pdf(  # pragma: no cover - 大量 reportlab 路径
    summary: ReportSummary,
    output_path: Union[str, Path],
) -> Path:
    """把 ReportSummary 导出为 PDF 文件。

    返回
    ----
    Path
        写入的 PDF 文件路径。
    """
    _ensure_pdf_dependencies()
    out = Path(output_path)
    if out.parent and not out.parent.exists():
        out.parent.mkdir(parents=True, exist_ok=True)

    title_style, h2_style, body_style, cell_style = _build_pdf_styles()

    doc = SimpleDocTemplate(
        str(out),
        pagesize=landscape(A4),
        leftMargin=1.5 * cm,
        rightMargin=1.5 * cm,
        topMargin=1.2 * cm,
        bottomMargin=1.2 * cm,
        title=summary.title,
    )
    story: List[Any] = []

    # 标题 + 元信息
    story.append(Paragraph(summary.title, title_style))
    meta = (
        f"生成时间：{summary.generated_at or '-'}　|　"
        f"数据源：{summary.db_path or '-'}"
    )
    story.append(Paragraph(meta, body_style))
    story.append(Spacer(1, 6))

    # KPI 概览
    kpi_data = [
        ["通报总数", "自查条目总数", "风险条目数", "高风险条目数"],
        [
            str(summary.notice_total),
            str(summary.progress_total),
            str(summary.risk_count),
            str(summary.high_risk_count),
        ],
    ]
    kpi_table = Table(kpi_data, colWidths=[4 * cm] * 4)
    kpi_table.setStyle(_pdf_table_style())
    story.append(kpi_table)
    story.append(Spacer(1, 6))

    # TOP 条款
    story.append(Paragraph("TOP 条款（被通报频次）", h2_style))
    top_header = [
        "#", "条款编码", "条款名称", "类别", "级别",
        "频次", "占比", "严重度", "样例通报数",
    ]
    top_rows: List[List[Any]] = [top_header]
    for i, c in enumerate(summary.top_clauses, 1):
        ratio_text = (
            f"{c['ratio'] * 100:.1f}%"
            if summary.notice_total > 0
            else "-"
        )
        top_rows.append(
            [
                str(i),
                c["code"],
                c["name"],
                c["category"],
                c["level"],
                str(c["count"]),
                ratio_text,
                f"{c['severity']:.2f}",
                str(c["sample_count"]),
            ]
        )
    if len(top_rows) == 1:
        top_rows.append(["-", "-", "暂无数据", "-", "-", "-", "-", "-", "-"])
    top_table = Table(
        top_rows,
        colWidths=[1 * cm, 2.5 * cm, 4.5 * cm, 3 * cm, 2 * cm, 1.5 * cm, 1.8 * cm, 1.8 * cm, 2 * cm],
        repeatRows=1,
    )
    top_table.setStyle(_pdf_table_style())
    story.append(top_table)
    story.append(Spacer(1, 6))

    # 部门进度
    story.append(Paragraph("部门进度汇总", h2_style))
    dept_header = [
        "部门", "总数", "未开始", "进行中", "自查通过",
        "风险", "已整改", "完成率", "高风险数",
    ]
    dept_rows: List[List[Any]] = [dept_header]
    for d in summary.dept_progresses:
        dept_rows.append(
            [
                d["dept"],
                str(d["total"]),
                str(d["not_started"]),
                str(d["in_progress"]),
                str(d["self_checked"]),
                str(d["risk"]),
                str(d["remediated"]),
                f"{d['completion_rate'] * 100:.1f}%",
                str(d["high_risk_count"]),
            ]
        )
    if len(dept_rows) == 1:
        dept_rows.append(["-", "-", "-", "-", "-", "-", "-", "-", "-"])
    dept_table = Table(
        dept_rows,
        colWidths=[3 * cm, 1.5 * cm, 1.8 * cm, 1.8 * cm, 2 * cm, 1.5 * cm, 1.8 * cm, 2 * cm, 2 * cm],
        repeatRows=1,
    )
    dept_table.setStyle(_pdf_table_style())
    story.append(dept_table)
    story.append(Spacer(1, 6))

    # 风险分布
    story.append(Paragraph("风险等级分布", h2_style))
    risk = summary.risk_distribution or {
        "high_count": 0,
        "medium_count": 0,
        "low_count": 0,
        "total": 0,
        "high_risk_rate": 0.0,
        "medium_risk_rate": 0.0,
        "low_risk_rate": 0.0,
    }
    risk_total = max(int(risk["total"]), 1)
    risk_data = [
        ["等级", "条目数", "占比", "提示"],
        [
            "高风险",
            str(risk["high_count"]),
            f"{risk['high_risk_rate'] * 100:.1f}%" if risk_total > 0 else "-",
            "建议医保办优先介入",
        ],
        [
            "中风险",
            str(risk["medium_count"]),
            f"{risk['medium_risk_rate'] * 100:.1f}%" if risk_total > 0 else "-",
            "常规跟踪",
        ],
        [
            "低风险",
            str(risk["low_count"]),
            f"{risk['low_risk_rate'] * 100:.1f}%" if risk_total > 0 else "-",
            "维持现状",
        ],
        [
            "合计",
            str(risk["total"]),
            "100.0%" if risk_total > 0 else "-",
            "",
        ],
    ]
    risk_table = Table(
        risk_data,
        colWidths=[3 * cm, 2.5 * cm, 2.5 * cm, 8 * cm],
    )
    risk_table.setStyle(_pdf_table_style())
    story.append(risk_table)
    story.append(Spacer(1, 6))

    # 高风险条目
    story.append(
        Paragraph(
            f"高风险条目（{len(summary.high_risk_items)} 条）", h2_style
        )
    )
    items_header = [
        "条目ID", "题目ID", "部门", "责任人",
        "状态", "风险", "最近更新", "备注",
    ]
    items_rows: List[List[Any]] = [items_header]
    for p in summary.high_risk_items[:200]:  # PDF 限 200 行避免翻页过多
        items_rows.append(
            [
                str(p["id"]) if p["id"] is not None else "-",
                str(p["question_id"]) if p["question_id"] is not None else "-",
                p["dept"] or "-",
                p["owner"] or "-",
                p["status"] or "-",
                p["risk_level"] or "-",
                p["last_updated"] or "-",
                p["note"] or "-",
            ]
        )
    if len(items_rows) == 1:
        items_rows.append(["-"] * 8)
    items_table = Table(
        items_rows,
        colWidths=[
            1.5 * cm, 1.5 * cm, 2.5 * cm, 2 * cm,
            1.8 * cm, 1.5 * cm, 2.8 * cm, 4 * cm,
        ],
        repeatRows=1,
    )
    items_table.setStyle(_pdf_table_style())
    story.append(items_table)
    if len(summary.high_risk_items) > 200:
        story.append(
            Paragraph(
                f"<font color='#6b7280'>（已截断，仅显示前 200 条；"
                f"共 {len(summary.high_risk_items)} 条）</font>",
                body_style,
            )
        )
    story.append(Spacer(1, 6))

    # 逾期条目
    story.append(
        Paragraph(
            f"逾期条目（{summary.overdue_days} 天未更新，共 {len(summary.overdue_items)} 条）",
            h2_style,
        )
    )
    overdue_header = [
        "条目ID", "题目ID", "部门", "责任人",
        "状态", "风险", "最近更新", "未更新天数",
    ]
    overdue_rows: List[List[Any]] = [overdue_header]
    for o in summary.overdue_items[:100]:
        overdue_rows.append(
            [
                str(o["id"]) if o["id"] is not None else "-",
                str(o["question_id"]) if o["question_id"] is not None else "-",
                o["dept"] or "-",
                o["owner"] or "-",
                o["status"] or "-",
                o["risk_level"] or "-",
                o["last_updated"] or "-",
                (
                    str(o["days_since_update"])
                    if o["days_since_update"] is not None
                    else "-"
                ),
            ]
        )
    if len(overdue_rows) == 1:
        overdue_rows.append(["-"] * 8)
    overdue_table = Table(
        overdue_rows,
        colWidths=[
            1.5 * cm, 1.5 * cm, 2.5 * cm, 2 * cm,
            1.8 * cm, 1.5 * cm, 2.8 * cm, 2.5 * cm,
        ],
        repeatRows=1,
    )
    overdue_table.setStyle(_pdf_table_style())
    story.append(overdue_table)
    if len(summary.overdue_items) > 100:
        story.append(
            Paragraph(
                f"<font color='#6b7280'>（已截断，仅显示前 100 条）</font>",
                body_style,
            )
        )

    # 页脚
    story.append(Spacer(1, 12))
    story.append(
        Paragraph(
            "<font color='#6b7280'>医保飞检院内压力测试题库 · "
            "由 inspection_bank report html --format pdf 生成</font>",
            body_style,
        )
    )

    doc.build(story)
    logger.info("PDF 报告已写入：%s", out)
    return out


# ---------------------------------------------------------------------------
# Excel 导出
# ---------------------------------------------------------------------------


def _ensure_xlsx_dependencies() -> None:
    """Excel 导出前校验：openpyxl 是否已安装。"""
    if not is_xlsx_export_available():
        raise RuntimeError(
            "Excel 导出需要可选依赖 openpyxl。"
            "请执行 `pip install openpyxl>=3.0` 后重试，"
            "或改用 `--format html` / `--format pdf` 导出。"
        )


def _xlsx_header_style():  # pragma: no cover
    """Excel 表头样式：深蓝底 + 白字 + 加粗 + 居中。"""
    return {
        "font": Font(bold=True, color="FFFFFFFF", size=10),
        "fill": PatternFill("solid", fgColor="FF1F3A5F"),
        "alignment": Alignment(horizontal="center", vertical="center", wrap_text=True),
    }


def _xlsx_apply_header(ws, row: int, ncols: int) -> None:  # pragma: no cover
    """给 ws 第一行应用表头样式 + 设置行高。"""
    style = _xlsx_header_style()
    for col in range(1, ncols + 1):
        cell = ws.cell(row=row, column=col)
        cell.font = style["font"]
        cell.fill = style["fill"]
        cell.alignment = style["alignment"]
    ws.row_dimensions[row].height = 22


def _xlsx_auto_width(ws, min_width: int = 8, max_width: int = 40) -> None:  # pragma: no cover
    """根据列内容估算宽度。"""
    for col_cells in ws.columns:
        col_letter = None
        max_len = 0
        for cell in col_cells:
            # 跳过合并单元格（非锚点）
            if not hasattr(cell, "column_letter"):
                continue
            if col_letter is None:
                col_letter = cell.column_letter
            value = cell.value
            if value is None:
                continue
            s = str(value)
            # 中文字符按 2 个宽度估算
            length = sum(2 if ord(ch) > 127 else 1 for ch in s)
            if length > max_len:
                max_len = length
        if col_letter:
            width = min(max(max_len + 2, min_width), max_width)
            ws.column_dimensions[col_letter].width = width


def export_xlsx(
    summary: ReportSummary,
    output_path: Union[str, Path],
) -> Path:
    """把 ReportSummary 导出为 XLSX 文件（多 sheet）。

    返回
    ----
    Path
        写入的 XLSX 文件路径。
    """
    _ensure_xlsx_dependencies()
    out = Path(output_path)
    if out.parent and not out.parent.exists():
        out.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    # 默认 sheet → 概览
    ws_kpi = wb.active
    ws_kpi.title = XLSX_SHEET_KPI

    # ---- 概览 ----
    ws_kpi["A1"] = summary.title
    ws_kpi["A1"].font = Font(bold=True, size=14, color="FF1F3A5F")
    ws_kpi.merge_cells("A1:D1")
    ws_kpi["A2"] = f"生成时间：{summary.generated_at or '-'}"
    ws_kpi["A3"] = f"数据源：{summary.db_path or '-'}"

    kpi_rows = [
        ["通报总数", summary.notice_total],
        ["自查条目总数", summary.progress_total],
        ["风险条目数", summary.risk_count],
        ["高风险条目数", summary.high_risk_count],
    ]
    ws_kpi.append([])  # 空行
    ws_kpi.append(["指标", "数值"])
    _xlsx_apply_header(ws_kpi, ws_kpi.max_row, 2)
    for label, value in kpi_rows:
        ws_kpi.append([label, value])
    _xlsx_auto_width(ws_kpi)
    ws_kpi.column_dimensions["A"].width = 20
    ws_kpi.column_dimensions["B"].width = 16

    # ---- TOP 条款 ----
    ws_top = wb.create_sheet(XLSX_SHEET_TOP_CLAUSES)
    ws_top.append(
        [
            "#", "条款编码", "条款名称", "类别", "级别",
            "频次", "占比", "严重度", "样例通报数",
        ]
    )
    _xlsx_apply_header(ws_top, 1, 9)
    for i, c in enumerate(summary.top_clauses, 1):
        ratio_text = (
            f"{c['ratio'] * 100:.1f}%"
            if summary.notice_total > 0
            else "-"
        )
        ws_top.append(
            [
                i,
                c["code"],
                c["name"],
                c["category"],
                c["level"],
                c["count"],
                ratio_text,
                round(c["severity"], 4),
                c["sample_count"],
            ]
        )
    if len(summary.top_clauses) == 0:
        ws_top.append(["-", "-", "暂无数据", "-", "-", "-", "-", "-", "-"])
    _xlsx_auto_width(ws_top)

    # ---- 部门进度 ----
    ws_dept = wb.create_sheet(XLSX_SHEET_DEPT)
    ws_dept.append(
        [
            "部门", "总数", "未开始", "进行中", "自查通过",
            "风险", "已整改", "完成率", "高风险数",
        ]
    )
    _xlsx_apply_header(ws_dept, 1, 9)
    for d in summary.dept_progresses:
        ws_dept.append(
            [
                d["dept"],
                d["total"],
                d["not_started"],
                d["in_progress"],
                d["self_checked"],
                d["risk"],
                d["remediated"],
                round(d["completion_rate"], 4),
                d["high_risk_count"],
            ]
        )
    if len(summary.dept_progresses) == 0:
        ws_dept.append(["-", "-", "-", "-", "-", "-", "-", "-", "-"])
    _xlsx_auto_width(ws_dept)

    # ---- 风险条目 ----
    ws_risk = wb.create_sheet(XLSX_SHEET_RISK_ITEMS)
    ws_risk.append(
        [
            "条目ID", "题目ID", "部门", "责任人",
            "状态", "风险", "最近更新", "备注",
        ]
    )
    _xlsx_apply_header(ws_risk, 1, 8)
    for p in summary.high_risk_items:
        ws_risk.append(
            [
                p["id"],
                p["question_id"],
                p["dept"],
                p["owner"],
                p["status"],
                p["risk_level"],
                p["last_updated"],
                p["note"],
            ]
        )
    if len(summary.high_risk_items) == 0:
        ws_risk.append(["-", "-", "-", "-", "-", "-", "-", "-"])
    _xlsx_auto_width(ws_risk)

    # ---- 逾期条目 ----
    ws_over = wb.create_sheet(XLSX_SHEET_OVERDUE)
    ws_over.append(
        [
            "条目ID", "题目ID", "部门", "责任人",
            "状态", "风险", "最近更新", "未更新天数",
        ]
    )
    _xlsx_apply_header(ws_over, 1, 8)
    for o in summary.overdue_items:
        ws_over.append(
            [
                o["id"],
                o["question_id"],
                o["dept"],
                o["owner"],
                o["status"],
                o["risk_level"],
                o["last_updated"],
                o["days_since_update"],
            ]
        )
    if len(summary.overdue_items) == 0:
        ws_over.append(["-", "-", "-", "-", "-", "-", "-", "-"])
    _xlsx_auto_width(ws_over)

    wb.save(str(out))
    logger.info("XLSX 报告已写入：%s", out)
    return out


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------


def export_report(
    summary: ReportSummary,
    output_path: Union[str, Path],
    *,
    format: str = "html",
) -> Path:
    """按 ``format`` 参数路由到 PDF / XLSX / HTML 导出。

    参数
    ----
    summary : ReportSummary
        装配好的数据。
    output_path : str | Path
        输出文件路径。
    format : str
        ``"html"`` / ``"pdf"`` / ``"xlsx"``。大小写不敏感。

    返回
    ----
    Path
        写入的文件路径。

    异常
    ----
    ValueError
        format 非法时。
    RuntimeError
        format=pdf 但 reportlab 缺失；format=xlsx 但 openpyxl 缺失。
    """
    fmt = (format or "").strip().lower()
    if fmt not in VALID_FORMATS:
        raise ValueError(
            f"不支持的导出格式: '{format}'（合法值: "
            f"{'/'.join(VALID_FORMATS)}）"
        )

    if fmt == "html":
        html_text = _render_html_from_summary(summary)
        out = Path(output_path)
        if out.parent and not out.parent.exists():
            out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html_text, encoding="utf-8")
        return out

    if fmt == "pdf":
        return export_pdf(summary, output_path)

    if fmt == "xlsx":
        return export_xlsx(summary, output_path)

    raise ValueError(f"不支持的导出格式: {format}")  # pragma: no cover


# ---------------------------------------------------------------------------
# HTML 渲染（从 summary 装配，不依赖 DB）
# ---------------------------------------------------------------------------

_HTML_CSS_FOR_EXPORT = """
:root {
    --c-primary: #1f3a5f;
    --c-primary-light: #e8eef5;
    --c-accent: #d97706;
    --c-bg: #f5f5f5;
    --c-text: #1f2937;
    --c-muted: #6b7280;
    --c-success: #16a34a;
    --c-warn: #d97706;
    --c-danger: #dc2626;
    --c-table-border: #d1d5db;
    --c-table-header: #1f3a5f;
}
* { box-sizing: border-box; }
body {
    font-family: "Microsoft YaHei", "PingFang SC", "Hiragino Sans GB", "Source Han Sans CN", sans-serif;
    background: var(--c-bg);
    color: var(--c-text);
    margin: 0; padding: 24px; line-height: 1.5;
}
.container {
    max-width: 1180px; margin: 0 auto; background: #fff;
    border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,0.08);
    padding: 32px 36px;
}
h1 {
    color: var(--c-primary);
    border-bottom: 3px solid var(--c-primary);
    padding-bottom: 12px; margin: 0 0 8px 0; font-size: 24px;
}
h2 {
    color: var(--c-primary);
    border-left: 4px solid var(--c-primary);
    padding-left: 12px; margin: 28px 0 12px 0; font-size: 18px;
}
.meta { color: var(--c-muted); font-size: 13px; margin-bottom: 20px; }
.summary-cards {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
    gap: 12px; margin: 16px 0 24px 0;
}
.card {
    background: var(--c-primary-light);
    border-left: 4px solid var(--c-primary);
    padding: 14px 16px; border-radius: 4px;
}
.card .label { color: var(--c-muted); font-size: 12px; margin-bottom: 6px; letter-spacing: 0.5px; }
.card .value { color: var(--c-primary); font-size: 22px; font-weight: 600; }
.card.warn { background: #fef3c7; border-left-color: var(--c-accent); }
.card.warn .value { color: var(--c-accent); }
.card.danger { background: #fee2e2; border-left-color: var(--c-danger); }
.card.danger .value { color: var(--c-danger); }
table { width: 100%; border-collapse: collapse; margin: 12px 0 24px 0; font-size: 14px; }
th { background: var(--c-table-header); color: #fff; text-align: left; padding: 10px 12px; font-weight: 600; letter-spacing: 0.3px; }
td { padding: 9px 12px; border-bottom: 1px solid var(--c-table-border); }
tbody tr:hover { background: #f9fafb; }
tbody tr:nth-child(even) { background: #fafafa; }
.tag { display: inline-block; padding: 2px 8px; border-radius: 3px; font-size: 12px; margin-right: 4px; }
.tag.high { background: #fee2e2; color: var(--c-danger); }
.tag.medium { background: #fef3c7; color: var(--c-accent); }
.tag.low { background: #f3f4f6; color: var(--c-muted); }
.muted { color: var(--c-muted); font-size: 12px; }
.alert { background: #fef3c7; border-left: 4px solid var(--c-accent); padding: 12px 16px; border-radius: 4px; margin: 12px 0; color: #92400e; }
.footer { margin-top: 36px; padding-top: 16px; border-top: 1px solid var(--c-table-border); color: var(--c-muted); font-size: 12px; text-align: center; }
"""


def _html_escape_value(value: Any) -> str:
    """HTML 转义。"""
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def _render_html_top_clauses_from_summary(
    top_clauses: List[Dict[str, Any]],
    notices_total: int,
) -> str:
    """从 summary 渲染 TOP 条款 HTML 表。"""
    rows: List[str] = []
    for i, c in enumerate(top_clauses, 1):
        ratio_text = (
            f"{c.get('ratio', 0) * 100:.1f}%"
            if notices_total > 0
            else "-"
        )
        rows.append(
            "<tr>"
            f"<td>{i}</td>"
            f"<td><code>{_html_escape_value(c.get('code', ''))}</code></td>"
            f"<td>{_html_escape_value(c.get('name') or '(未命名)')}</td>"
            f"<td>{_html_escape_value(c.get('category') or '-')}</td>"
            f"<td>{_html_escape_value(c.get('level') or '-')}</td>"
            f"<td>{c.get('count', 0)}</td>"
            f"<td>{ratio_text}</td>"
            f"<td>{c.get('severity', 0):.2f}</td>"
            f"<td class='muted'>{c.get('sample_count', 0)}</td>"
            "</tr>"
        )
    if not rows:
        rows.append(
            "<tr><td colspan='9' class='muted'>"
            "暂无被通报条款数据；请先 `distill run` 蒸馏。"
            "</td></tr>"
        )
    return (
        "<table><thead><tr>"
        "<th>#</th><th>条款编码</th><th>条款名称</th><th>类别</th>"
        "<th>级别</th><th>频次</th><th>占比</th><th>严重度</th><th>样例通报数</th>"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _render_html_dept_from_summary(
    dept_progresses: List[Dict[str, Any]],
) -> str:
    """从 summary 渲染部门进度 HTML 表。"""
    if not dept_progresses:
        return "<p class='muted'>尚无任何自查条目。</p>"
    rows: List[str] = []
    for d in dept_progresses:
        completion_pct = d.get("completion_rate", 0) * 100
        bar_width = int(d.get("completion_rate", 0) * 120)
        rows.append(
            "<tr>"
            f"<td>{_html_escape_value(d.get('dept', ''))}</td>"
            f"<td>{d.get('total', 0)}</td>"
            f"<td class='muted'>{d.get('not_started', 0)}</td>"
            f"<td>{d.get('in_progress', 0)}</td>"
            f"<td>{d.get('self_checked', 0)}</td>"
            f"<td>{d.get('risk', 0)}</td>"
            f"<td>{d.get('remediated', 0)}</td>"
            f"<td>"
            f"<span class='bar-bg'><span class='bar' style='width:{bar_width}px'></span></span>"
            f"{completion_pct:.1f}%"
            "</td>"
            f"<td>{d.get('high_risk_count', 0)}</td>"
            "</tr>"
        )
    return (
        "<table><thead><tr>"
        "<th>部门</th><th>总数</th><th>未开始</th><th>进行中</th>"
        "<th>自查通过</th><th>风险</th><th>已整改</th><th>完成率</th><th>高风险数</th>"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _render_html_risk_from_summary(
    risk: Optional[Dict[str, Any]],
) -> str:
    """从 summary 渲染风险分布 HTML 表。"""
    if not risk:
        return "<p class='muted'>尚无风险数据。</p>"
    total = max(int(risk.get("total", 0)), 1)
    high = int(risk.get("high_count", 0))
    medium = int(risk.get("medium_count", 0))
    low = int(risk.get("low_count", 0))
    high_rate = high / total if total > 0 else 0
    medium_rate = medium / total if total > 0 else 0
    low_rate = low / total if total > 0 else 0
    return (
        "<table><thead><tr>"
        "<th>等级</th><th>条目数</th><th>占比</th><th>提示</th>"
        "</tr></thead><tbody>"
        f"<tr><td><span class='tag high'>high (高风险)</span></td>"
        f"<td>{high}</td><td>{high_rate * 100:.1f}%</td>"
        f"<td class='muted'>建议医保办优先介入</td></tr>"
        f"<tr><td><span class='tag medium'>medium (中风险)</span></td>"
        f"<td>{medium}</td><td>{medium_rate * 100:.1f}%</td>"
        f"<td class='muted'>常规跟踪</td></tr>"
        f"<tr><td><span class='tag low'>low (低风险)</span></td>"
        f"<td>{low}</td><td>{low_rate * 100:.1f}%</td>"
        f"<td class='muted'>维持现状</td></tr>"
        f"<tr><td><b>合计</b></td><td><b>{int(risk.get('total', 0))}</b></td>"
        f"<td>100.0%</td><td></td></tr>"
        "</tbody></table>"
    )


def _render_html_high_risk_from_summary(
    items: List[Dict[str, Any]], max_rows: int = 50
) -> str:
    """从 summary 渲染高风险条目 HTML 表。"""
    if not items:
        return "<p class='muted'>无高风险条目。</p>"
    rows: List[str] = []
    shown = items[:max_rows]
    for p in shown:
        rows.append(
            "<tr>"
            f"<td>{p.get('id') if p.get('id') is not None else '-'}</td>"
            f"<td>{p.get('question_id') if p.get('question_id') is not None else '-'}</td>"
            f"<td>{_html_escape_value(p.get('dept') or '-')}</td>"
            f"<td>{_html_escape_value(p.get('owner') or '-')}</td>"
            f"<td><span class='tag high'>{_html_escape_value(p.get('status') or '-')}</span></td>"
            f"<td><span class='tag high'>{_html_escape_value(p.get('risk_level') or '-')}</span></td>"
            f"<td class='muted'>{_html_escape_value(p.get('last_updated') or '-')}</td>"
            f"<td>{_html_escape_value(p.get('note') or '-')}</td>"
            "</tr>"
        )
    extra = (
        f"<p class='muted'>（已截断，仅显示前 {max_rows} 条）</p>"
        if len(items) > max_rows
        else ""
    )
    return (
        "<table><thead><tr>"
        "<th>条目ID</th><th>题目ID</th><th>部门</th><th>责任人</th>"
        "<th>状态</th><th>风险</th><th>最近更新</th><th>备注</th>"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
        + extra
    )


def _render_html_overdue_from_summary(
    overdue: List[Dict[str, Any]], max_rows: int = 30
) -> str:
    """从 summary 渲染逾期条目 HTML 表。"""
    if not overdue:
        return "<p class='muted'>无逾期条目。</p>"
    rows: List[str] = []
    shown = overdue[:max_rows]
    for o in shown:
        days = o.get("days_since_update")
        rows.append(
            "<tr>"
            f"<td>{o.get('id') if o.get('id') is not None else '-'}</td>"
            f"<td>{o.get('question_id') if o.get('question_id') is not None else '-'}</td>"
            f"<td>{_html_escape_value(o.get('dept') or '-')}</td>"
            f"<td>{_html_escape_value(o.get('owner') or '-')}</td>"
            f"<td><span class='tag medium'>{_html_escape_value(o.get('status') or '-')}</span></td>"
            f"<td><span class='tag medium'>{_html_escape_value(o.get('risk_level') or '-')}</span></td>"
            f"<td class='muted'>{_html_escape_value(o.get('last_updated') or '-')}</td>"
            f"<td><b>{days if days is not None else '-'}</b></td>"
            "</tr>"
        )
    extra = (
        f"<p class='muted'>（已截断，仅显示前 {max_rows} 条）</p>"
        if len(overdue) > max_rows
        else ""
    )
    return (
        "<table><thead><tr>"
        "<th>条目ID</th><th>题目ID</th><th>部门</th><th>责任人</th>"
        "<th>状态</th><th>风险</th><th>最近更新</th><th>未更新天数</th>"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
        + extra
    )


def _render_html_from_summary(summary: ReportSummary) -> str:
    """从 ``ReportSummary`` 渲染自包含 HTML 报告（不读 DB）。"""
    risk_dist = summary.risk_distribution
    high_items = summary.high_risk_items or []
    overdue = summary.overdue_items or []
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>{_html_escape_value(summary.title)}</title>
<style>{_HTML_CSS_FOR_EXPORT}</style>
</head>
<body>
<div class="container">
    <h1>{_html_escape_value(summary.title)}</h1>
    <div class="meta">生成时间：{_html_escape_value(summary.generated_at or '-')}　|　数据源：{_html_escape_value(summary.db_path or '-')}</div>

    <div class="summary-cards">
        <div class="card">
            <div class="label">通报总数</div>
            <div class="value">{summary.notice_total}</div>
        </div>
        <div class="card">
            <div class="label">自查条目总数</div>
            <div class="value">{summary.progress_total}</div>
        </div>
        <div class="card warn">
            <div class="label">风险条目数</div>
            <div class="value">{summary.risk_count}</div>
        </div>
        <div class="card danger">
            <div class="label">高风险条目数</div>
            <div class="value">{summary.high_risk_count}</div>
        </div>
    </div>

    <h2>TOP 条款（被通报频次）</h2>
    {_render_html_top_clauses_from_summary(summary.top_clauses, summary.notice_total)}

    <h2>部门进度汇总</h2>
    {_render_html_dept_from_summary(summary.dept_progresses)}

    <h2>风险等级分布</h2>
    {_render_html_risk_from_summary(risk_dist)}

    <h2>高风险条目（{len(high_items)} 条）</h2>
    {('<div class="alert">存在高风险条目，建议医保办 / 医务科优先介入。</div>' if high_items else '')}
    {_render_html_high_risk_from_summary(high_items)}

    <h2>逾期条目（{summary.overdue_days} 天未更新，共 {len(overdue)} 条）</h2>
    {_render_html_overdue_from_summary(overdue)}

    <div class="footer">
        医保飞检院内压力测试题库 · 自包含 HTML 报告 · 由
        <code>inspection_bank dashboard.export</code> 生成
    </div>
</div>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 高级 API：ReportExporter
# ---------------------------------------------------------------------------


class ReportExporter:
    """报表导出高级 API — 持有 ``db_path``，按方法名导出 PDF / XLSX / HTML。

    构造参数
    --------

    db_path : str | Path | None
        SQLite 数据库路径。``None`` 时仅可用 ``export_*`` 接受 summary 的版本。
    top_n : int
        TOP-N 条款默认上限（默认 10）。
    overdue_days : int
        逾期阈值（默认 7）。
    """

    def __init__(
        self,
        db_path: Optional[DBPathLike] = None,
        *,
        top_n: int = 10,
        overdue_days: int = DEFAULT_OVERDUE_DAYS,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else None
        self.top_n = int(top_n)
        self.overdue_days = int(overdue_days)

    def build_summary(
        self,
        *,
        top_n: Optional[int] = None,
        overdue_days: Optional[int] = None,
        title: str = "医保飞检院内压力测试汇总报告",
    ) -> ReportSummary:
        """从 ``self.db_path`` 装配 ReportSummary。"""
        if self.db_path is None:
            raise ValueError("必须先设置 db_path")
        return build_summary_from_db(
            self.db_path,
            top_n=int(top_n) if top_n is not None else self.top_n,
            overdue_days=(
                int(overdue_days) if overdue_days is not None else self.overdue_days
            ),
            title=title,
        )

    def export_pdf(  # pragma: no cover - 委派
        self,
        output_path: Union[str, Path],
        *,
        top_n: Optional[int] = None,
        overdue_days: Optional[int] = None,
    ) -> Path:
        """导出 PDF。"""
        summary = self.build_summary(top_n=top_n, overdue_days=overdue_days)
        return export_pdf(summary, output_path)

    def export_xlsx(
        self,
        output_path: Union[str, Path],
        *,
        top_n: Optional[int] = None,
        overdue_days: Optional[int] = None,
    ) -> Path:
        """导出 XLSX。"""
        summary = self.build_summary(top_n=top_n, overdue_days=overdue_days)
        return export_xlsx(summary, output_path)

    def export(
        self,
        output_path: Union[str, Path],
        *,
        format: str = "pdf",
        top_n: Optional[int] = None,
        overdue_days: Optional[int] = None,
    ) -> Path:
        """按 format 导出（pdf / xlsx / html）。"""
        summary = self.build_summary(top_n=top_n, overdue_days=overdue_days)
        return export_report(summary, output_path, format=format)


__all__ = [
    # 常量
    "VALID_FORMATS",
    "DEFAULT_PDF_FILENAME",
    "DEFAULT_XLSX_FILENAME",
    "DEFAULT_OVERDUE_DAYS",
    "PDF_PAGE_SIZE",
    "XLSX_SHEET_KPI",
    "XLSX_SHEET_TOP_CLAUSES",
    "XLSX_SHEET_DEPT",
    "XLSX_SHEET_RISK_ITEMS",
    "XLSX_SHEET_OVERDUE",
    # 依赖探测
    "is_pdf_export_available",
    "is_xlsx_export_available",
    # 数据
    "ReportSummary",
    "build_summary_from_db",
    "build_summary_from_data",
    # 导出
    "export_pdf",
    "export_xlsx",
    "export_report",
    # 高级 API
    "ReportExporter",
]

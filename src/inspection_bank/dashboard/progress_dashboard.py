"""进度看板 — 按部门 / 风险等级 / 条款 三维度渲染自查进度。

提供 ``ProgressDashboard`` 高级 API：

- ``render_by_dept(dept_list)``  — 按部门渲染 HTML 表格 + 进度条
- ``render_by_risk()``          — 按风险等级渲染 HTML 分布卡
- ``render_by_clause(top_clauses)`` — 按条款渲染 HTML 进度表
- ``export_html(output_path)``  — 导出完整 HTML 文件（含 KPI / 部门 / 风险 /
  条款 / 逾期 五块）

设计原则
--------

1. **数据源可注入**：既可以从 DB 实时读（构造时绑定 ``db_path``），
   也接受外部传入的 ``DeptProgress`` / ``RiskDistribution`` /
   ``ClauseProgress`` / ``OverdueItem`` 列表（便于测试 / 离线计算 /
   复用 pipeline 已聚合的结果）。
2. **模板优先**：HTML 渲染一律走 ``templates/progress.html``，CSS / JS
   由 ``base.html`` 加载；本模块只构造 Jinja2 上下文，不在 Python 中拼 HTML。
3. **空数据兜底**：库空 / 部门无 / 风险零时仍能渲染出友好提示，不抛异常。
4. **不引入外部资源**：HTML 自包含（CSS / JS 已落盘 ``templates/static/``），
   可邮件直发 / 飞书直发。

中式实务考量
-----------

- 部门名称自动 ``strip``，避免「医保办」vs「医保办 」产生两份。
- 逾期判定把 ``REMEDIATED`` 默认排除（已闭环不算逾期）。
- 高风险完成率用「暖橙提示」而非「红色警报」，避免给医保办造成「被问责」
  感受；所有措辞贴合「自查 / 备检 / 整改」语境。
"""

from __future__ import annotations

import html
import json
import logging
import shutil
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

from jinja2 import Environment, FileSystemLoader, select_autoescape

from inspection_bank.checklist.progress import (
    DEFAULT_COMPLETED_STATUSES,
    DEFAULT_EXCLUDED_OVERDUE_STATUSES,
    ClauseProgress,
    DeptProgress,
    OverdueItem,
    ProgressSummary,
    ProgressTracker,
    RiskDistribution,
)
from inspection_bank.models.progress import (
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.storage.dao import (
    ClauseDAO,
    DBPathLike,
    ProgressDAO,
    QuestionDAO,
)
from inspection_bank.storage.db import init_db

logger = logging.getLogger(__name__)


# ---- 常量 ----

DEFAULT_OVERDUE_DAYS: int = 7
PROGRESS_TEMPLATE_NAME: str = "progress.html"

# 风险等级到显示标签 / CSS class 的映射（与 templates/style.css 对齐）
RISK_LEVEL_LABELS: Dict[str, str] = {
    "high": "高",
    "medium": "中",
    "low": "低",
}
RISK_LEVEL_CSS_CLASSES: Dict[str, str] = {
    "high": "high",
    "medium": "medium",
    "low": "low",
}

# 状态 → 标签 / CSS class 映射（dashboard 渲染时复用）
PROGRESS_STATUS_LABELS: Dict[str, str] = {
    "not_started": "未开始",
    "in_progress": "进行中",
    "self_checked": "已自查",
    "risk": "发现风险",
    "remediated": "已整改",
}
PROGRESS_STATUS_CSS_CLASSES: Dict[str, str] = {
    "not_started": "default",
    "in_progress": "info",
    "self_checked": "success",
    "risk": "warning",
    "remediated": "primary",
}

# 完成率 → CSS class 映射（用于进度条配色）
def _completion_rate_class(rate: float) -> str:
    """完成率 → CSS class。

    - 高：``>= 0.8`` —— 进度条绿色
    - 中：``>= 0.5`` —— 进度条蓝色
    - 低：``<  0.5`` —— 进度条橙色
    """
    if rate >= 0.8:
        return "high"
    if rate >= 0.5:
        return "medium"
    return "low"


# ---- 数据类（dashboard 专用） ----


@dataclass
class ProgressDashboardConfig:
    """进度看板渲染配置。"""

    overdue_days: int = DEFAULT_OVERDUE_DAYS
    """逾期阈值（天）。"""

    include_clauses: bool = True
    """是否渲染条款维度。"""

    include_overdue: bool = True
    """是否渲染逾期条目块。"""

    include_risk: bool = True
    """是否渲染风险分布块。"""

    include_dept: bool = True
    """是否渲染部门维度。"""

    max_clauses: int = 0
    """条款维度最多渲染多少条（0 表示全部）。"""

    html_title: str = "自查进度看板"
    """HTML 页面标题。"""

    generated_at: str = ""
    """生成时间（ISO 字符串）。空值时取 ``datetime.now()``。"""

    static_prefix: str = "static"
    """静态资源前缀（模板内 ``link href`` / ``script src`` 使用）。"""

    nav_links: Dict[str, str] = field(
        default_factory=lambda: {
            "dashboard": "dashboard.html",
            "progress": "progress.html",
            "risk": "risk_list.html",
            "clauses": "clause_detail.html",
        }
    )
    """导航链接映射。"""


# ---- 工具函数 ----


def _status_label(status: Any) -> str:
    """状态枚举 → 中文标签。"""
    if status is None:
        return "—"
    value = getattr(status, "value", status)
    return PROGRESS_STATUS_LABELS.get(str(value), str(value))


def _status_css_class(status: Any) -> str:
    """状态枚举 → CSS class。"""
    if status is None:
        return "default"
    value = getattr(status, "value", status)
    return PROGRESS_STATUS_CSS_CLASSES.get(str(value), "default")


def _risk_label(risk: Any) -> str:
    """风险等级 → 中文标签。"""
    if risk is None:
        return "—"
    value = getattr(risk, "value", risk)
    return RISK_LEVEL_LABELS.get(str(value), str(value))


def _risk_css_class(risk: Any) -> str:
    """风险等级 → CSS class。"""
    if risk is None:
        return "low"
    value = getattr(risk, "value", risk)
    return RISK_LEVEL_CSS_CLASSES.get(str(value), "low")


def _normalize_dept(value: Any) -> str:
    """部门名称归一化。"""
    if value is None:
        return ""
    return str(value).strip()


def _format_dt(value: Any) -> str:
    """datetime → 友好字符串。空值返回 ``'—'``。"""
    if value is None:
        return "—"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    s = str(value).strip()
    return s or "—"


# ---- 数据 → 模板上下文转换 ----


def _dept_progress_to_ctx(
    d: DeptProgress,
) -> Dict[str, Any]:
    """``DeptProgress`` → 模板上下文字段。"""
    return {
        "dept": d.dept,
        "total": int(d.total),
        "not_started": int(d.not_started),
        "in_progress": int(d.in_progress),
        "self_checked": int(d.self_checked),
        "remediated": int(d.remediated),
        "risk": int(d.risk),
        "high_risk_count": int(d.high_risk_count),
        "completion_rate": round(float(d.completion_rate), 4),
        "completion_rate_class": _completion_rate_class(d.completion_rate),
    }


def _clause_progress_to_ctx(
    c: ClauseProgress,
    clause_name: str = "",
) -> Dict[str, Any]:
    """``ClauseProgress`` → 模板上下文字段。"""
    completed = int(c.self_checked) + int(c.remediated)
    return {
        "clause_code": c.clause_code,
        "clause_name": clause_name or c.clause_code,
        "total": int(c.total),
        "completed": completed,
        "not_started": int(c.not_started),
        "in_progress": int(c.in_progress),
        "self_checked": int(c.self_checked),
        "remediated": int(c.remediated),
        "dept_count": int(c.dept_count),
        "risk_count": int(c.risk_count),
        "completion_rate": round(float(c.completion_rate), 4),
        "completion_rate_class": _completion_rate_class(c.completion_rate),
    }


def _risk_distribution_to_cells(
    r: RiskDistribution,
) -> List[Dict[str, Any]]:
    """``RiskDistribution`` → 三段风险分布卡（高 / 中 / 低）。"""
    cells: List[Dict[str, Any]] = []
    total = max(int(r.total), 1)  # 避免分母 0
    for level_key in ("high", "medium", "low"):
        if level_key == "high":
            count = int(r.high_risk_count)
        elif level_key == "medium":
            count = int(r.medium_risk_count)
        else:
            count = int(r.low_risk_count)
        cells.append(
            {
                "level": level_key,
                "label": RISK_LEVEL_LABELS[level_key],
                "count": count,
                "ratio": round(count / total, 4) if total > 0 else 0.0,
            }
        )
    return cells


def _overdue_item_to_ctx(
    item: OverdueItem,
) -> Dict[str, Any]:
    """``OverdueItem`` → 模板上下文字段。"""
    return {
        "id": item.id,
        "dept": item.dept,
        "owner": item.owner,
        "status": getattr(item.status, "value", item.status),
        "status_label": _status_label(item.status),
        "status_class": _status_css_class(item.status),
        "last_updated": _format_dt(item.last_updated),
        "overdue_days": (
            item.days_since_update if item.days_since_update is not None else 0
        ),
        "note": item.note,
    }


# ---- 渲染入口 ----


def render_progress_html(
    dept_progresses: Sequence[DeptProgress],
    risk_distribution: Optional[RiskDistribution],
    clause_progresses: Sequence[ClauseProgress],
    overdue_items: Sequence[OverdueItem],
    *,
    templates_dir: Union[str, Path],
    config: Optional[ProgressDashboardConfig] = None,
    clause_name_lookup: Optional[Mapping[str, str]] = None,
) -> str:
    """渲染完整进度看板 HTML。

    参数
    ----
    dept_progresses : Sequence[DeptProgress]
        部门维度进度（来自 ``ProgressTracker.list_dept_progress`` 或外部注入）。
    risk_distribution : RiskDistribution | None
        全院风险分布（来自 ``ProgressTracker.compute_risk_distribution``）。
    clause_progresses : Sequence[ClauseProgress]
        条款维度进度（来自 ``ProgressTracker.list_clause_progress``）。
    overdue_items : Sequence[OverdueItem]
        逾期条目（来自 ``ProgressTracker.get_overdue_items``）。
    templates_dir : str | Path
        Jinja2 模板根目录（指向项目 ``templates/``）。
    config : ProgressDashboardConfig | None
        渲染配置；``None`` 时使用默认配置。
    clause_name_lookup : Mapping[str, str] | None
        条款编码 → 条款名称映射；用于条款表的「名称」列展示。

    返回
    ----
    str
        渲染后的 HTML 字符串。
    """
    cfg = config or ProgressDashboardConfig()
    generated_at = cfg.generated_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = env.get_template(PROGRESS_TEMPLATE_NAME)

    # 部门维度
    dept_rows: List[Dict[str, Any]] = []
    if cfg.include_dept:
        for d in dept_progresses:
            dept_rows.append(_dept_progress_to_ctx(d))

    # 风险分布
    risk_cells: List[Dict[str, Any]] = []
    if cfg.include_risk and risk_distribution is not None:
        risk_cells = _risk_distribution_to_cells(risk_distribution)

    # 条款维度
    clause_rows: List[Dict[str, Any]] = []
    if cfg.include_clauses:
        clauses_iter = list(clause_progresses)
        if cfg.max_clauses > 0:
            clauses_iter = clauses_iter[: cfg.max_clauses]
        for c in clauses_iter:
            name = ""
            if clause_name_lookup is not None:
                name = str(clause_name_lookup.get(c.clause_code) or "")
            clause_rows.append(_clause_progress_to_ctx(c, name))

    # 逾期条目
    overdue_rows: List[Dict[str, Any]] = []
    if cfg.include_overdue:
        for item in overdue_items:
            overdue_rows.append(_overdue_item_to_ctx(item))

    # 汇总 KPI
    total_items = sum(int(d.total) for d in dept_progresses)
    completed_items = sum(
        int(d.self_checked) + int(d.remediated) for d in dept_progresses
    )
    in_progress_items = sum(int(d.in_progress) for d in dept_progresses)
    high_risk_items = sum(int(d.high_risk_count) for d in dept_progresses)

    summary = {
        "total": total_items,
        "completed": completed_items,
        "in_progress": in_progress_items,
        "high_risk": high_risk_items,
        "overdue": len(overdue_rows),
    }

    context = {
        "html_title": cfg.html_title,
        "generated_at": generated_at,
        "static_prefix": cfg.static_prefix,
        "nav_links": dict(cfg.nav_links),
        "summary": summary,
        "overdue_days": int(cfg.overdue_days),
        "dept_progresses": dept_rows,
        "risk_distribution": risk_cells,
        "clause_progresses": clause_rows,
        "overdue_items": overdue_rows,
    }
    return template.render(**context)


def export_progress_html(
    output_path: Union[str, Path],
    dept_progresses: Sequence[DeptProgress],
    risk_distribution: Optional[RiskDistribution],
    clause_progresses: Sequence[ClauseProgress],
    overdue_items: Sequence[OverdueItem],
    *,
    templates_dir: Union[str, Path],
    config: Optional[ProgressDashboardConfig] = None,
    clause_name_lookup: Optional[Mapping[str, str]] = None,
) -> Path:
    """渲染并写入进度看板 HTML 到磁盘。

    返回
    ----
    Path
        写入的 HTML 文件路径。
    """
    out = Path(output_path)
    if out.parent and not out.parent.exists():
        out.parent.mkdir(parents=True, exist_ok=True)

    html_text = render_progress_html(
        dept_progresses=dept_progresses,
        risk_distribution=risk_distribution,
        clause_progresses=clause_progresses,
        overdue_items=overdue_items,
        templates_dir=templates_dir,
        config=config,
        clause_name_lookup=clause_name_lookup,
    )
    out.write_text(html_text, encoding="utf-8")
    logger.info("进度看板已写入：%s", out)
    return out


# ---- 高级 API：ProgressDashboard ----


class ProgressDashboard:
    """进度看板高级 API — 持有 ``db_path`` / Tracker，按方法名渲染各维度。

    构造参数
    --------

    db_path : DBPathLike
        SQLite 数据库路径。
    templates_dir : str | Path | None
        模板目录；``None`` 时按「项目根 / templates/」自动定位
        （``Path(__file__).resolve().parent.parent.parent.parent / "templates"``）。
    progress_tracker : ProgressTracker | None
        注入 tracker（便于测试 / 多 db 切换）。
    progress_dao : ProgressDAO | None
        注入 DAO。
    question_dao : QuestionDAO | None
        注入 DAO（用于条款维度反查）。
    clause_dao : ClauseDAO | None
        注入 DAO（用于条款名称查找）。
    ensure_db : bool
        构造时是否自动 ``init_db``（默认 True）。

    示例
    ----

    >>> dashboard = ProgressDashboard(db_path="data/inspection.db")
    >>> html_text = dashboard.render_by_dept(dashboard.tracker().list_dept_progress())
    >>> dashboard.export_html("output/progress.html")
    """

    def __init__(
        self,
        db_path: Optional[DBPathLike] = None,
        *,
        templates_dir: Optional[Union[str, Path]] = None,
        progress_tracker: Optional[ProgressTracker] = None,
        progress_dao: Optional[ProgressDAO] = None,
        question_dao: Optional[QuestionDAO] = None,
        clause_dao: Optional[ClauseDAO] = None,
        ensure_db: bool = True,
    ) -> None:
        self.db_path = db_path
        self.templates_dir = self._resolve_templates_dir(templates_dir)
        self._progress_dao = progress_dao or ProgressDAO()
        self._question_dao = question_dao or QuestionDAO()
        self._clause_dao = clause_dao or ClauseDAO()
        self._explicit_tracker = progress_tracker

        if ensure_db and db_path is not None:
            init_db(db_path)

    # ---- 工具 ----

    @staticmethod
    def _resolve_templates_dir(
        templates_dir: Optional[Union[str, Path]],
    ) -> Path:
        """定位模板目录。"""
        if templates_dir is not None:
            return Path(templates_dir)
        # 默认：src/inspection_bank/dashboard/progress_dashboard.py
        # → 项目根 / templates
        project_root = Path(__file__).resolve().parent.parent.parent.parent
        return project_root / "templates"

    def tracker(self) -> ProgressTracker:
        """获取 / 创建 ``ProgressTracker``。"""
        if self._explicit_tracker is not None:
            return self._explicit_tracker
        if self.db_path is None:
            raise ValueError("必须提供 db_path 或 progress_tracker 之一")
        return ProgressTracker(
            db_path=self.db_path,
            progress_dao=self._progress_dao,
            question_dao=self._question_dao,
        )

    def clause_name_lookup(self) -> Dict[str, str]:
        """条款编码 → 条款名称映射（用于条款表展示）。"""
        lookup: Dict[str, str] = {}
        if self.db_path is None:
            return lookup
        for c in self._clause_dao.list(self.db_path):
            if c.code and c.name:
                lookup[c.code] = c.name
        return lookup

    # ---- 数据装配（便于复用 / 测试） ----

    def build_dept_progresses(
        self,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> List[DeptProgress]:
        """获取部门维度进度列表。"""
        return self.tracker().list_dept_progress(progresses)

    def build_risk_distribution(
        self,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> Optional[RiskDistribution]:
        """获取全院风险分布。库空时返回 ``None``。"""
        data = progresses if progresses is not None else self.tracker()._load_all()
        if not data:
            return None
        return self.tracker().compute_risk_distribution(data)

    def build_clause_progresses(
        self,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> List[ClauseProgress]:
        """获取条款维度进度列表。"""
        return self.tracker().list_clause_progress(progresses)

    def build_overdue_items(
        self,
        days_threshold: int = DEFAULT_OVERDUE_DAYS,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> List[OverdueItem]:
        """获取逾期条目列表。"""
        return self.tracker().get_overdue_items(
            days_threshold=days_threshold,
            progresses=progresses,
        )

    # ---- 渲染各维度 ----

    def render_by_dept(
        self,
        dept_list: Optional[Sequence[DeptProgress]] = None,
        *,
        config: Optional[ProgressDashboardConfig] = None,
    ) -> str:
        """按部门渲染：返回完整 HTML 页面（内含 KPI / 部门表 / 其他块）。

        参数
        ----
        dept_list : Sequence[DeptProgress] | None
            ``None`` 时自动从 DB 读取。
        """
        depts = (
            list(dept_list)
            if dept_list is not None
            else self.build_dept_progresses()
        )
        risk = self.build_risk_distribution()
        clauses = self.build_clause_progresses()
        overdue = self.build_overdue_items(
            days_threshold=(config.overdue_days if config else DEFAULT_OVERDUE_DAYS)
        )
        return render_progress_html(
            dept_progresses=depts,
            risk_distribution=risk,
            clause_progresses=clauses,
            overdue_items=overdue,
            templates_dir=self.templates_dir,
            config=config,
            clause_name_lookup=self.clause_name_lookup(),
        )

    def render_by_risk(
        self,
        risk_distribution: Optional[RiskDistribution] = None,
        *,
        config: Optional[ProgressDashboardConfig] = None,
    ) -> str:
        """按风险等级渲染：返回完整 HTML 页面（与 ``render_by_dept`` 同模板）。"""
        depts = self.build_dept_progresses()
        risk = (
            risk_distribution
            if risk_distribution is not None
            else self.build_risk_distribution()
        )
        clauses = self.build_clause_progresses()
        overdue = self.build_overdue_items(
            days_threshold=(config.overdue_days if config else DEFAULT_OVERDUE_DAYS)
        )
        return render_progress_html(
            dept_progresses=depts,
            risk_distribution=risk,
            clause_progresses=clauses,
            overdue_items=overdue,
            templates_dir=self.templates_dir,
            config=config,
            clause_name_lookup=self.clause_name_lookup(),
        )

    def render_by_clause(
        self,
        top_clauses: Optional[Sequence[ClauseProgress]] = None,
        *,
        config: Optional[ProgressDashboardConfig] = None,
    ) -> str:
        """按条款渲染：返回完整 HTML 页面。"""
        depts = self.build_dept_progresses()
        risk = self.build_risk_distribution()
        clauses = (
            list(top_clauses)
            if top_clauses is not None
            else self.build_clause_progresses()
        )
        overdue = self.build_overdue_items(
            days_threshold=(config.overdue_days if config else DEFAULT_OVERDUE_DAYS)
        )
        return render_progress_html(
            dept_progresses=depts,
            risk_distribution=risk,
            clause_progresses=clauses,
            overdue_items=overdue,
            templates_dir=self.templates_dir,
            config=config,
            clause_name_lookup=self.clause_name_lookup(),
        )

    # ---- 整页导出 ----

    def export_html(
        self,
        output_path: Union[str, Path],
        *,
        config: Optional[ProgressDashboardConfig] = None,
    ) -> Path:
        """渲染并写入完整 HTML 文件。

        包含：KPI + 按部门 + 按风险 + 按条款 + 逾期条目 五块。
        """
        depts = self.build_dept_progresses()
        risk = self.build_risk_distribution()
        clauses = self.build_clause_progresses()
        overdue = self.build_overdue_items(
            days_threshold=(config.overdue_days if config else DEFAULT_OVERDUE_DAYS)
        )
        return export_progress_html(
            output_path=output_path,
            dept_progresses=depts,
            risk_distribution=risk,
            clause_progresses=clauses,
            overdue_items=overdue,
            templates_dir=self.templates_dir,
            config=config,
            clause_name_lookup=self.clause_name_lookup(),
        )


__all__ = [
    "DEFAULT_OVERDUE_DAYS",
    "PROGRESS_TEMPLATE_NAME",
    "ProgressDashboard",
    "ProgressDashboardConfig",
    "RISK_LEVEL_LABELS",
    "RISK_LEVEL_CSS_CLASSES",
    "PROGRESS_STATUS_LABELS",
    "PROGRESS_STATUS_CSS_CLASSES",
    "export_progress_html",
    "render_progress_html",
]

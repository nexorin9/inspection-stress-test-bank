"""压力测试概览看板 — TOP 飞检条款 + 自查进度热力图 + 风险预警 + 演练历史。

提供 ``OverviewDashboard`` 高级 API：

- ``render_top_clauses(top_n=10)``        — 公开通报中 TOP 高频被通报条款排行
- ``render_heatmap()``                    — 部门 × 风险等级 进度热力图（HTML SVG）
- ``render_risk_alerts()``                — 高风险条目预警卡（限前 N 条）
- ``render_recent_drill_history(limit)``  — 最近演练记录表
- ``export_overview_html(output_path)``   — 一键导出总览 HTML（dashboard.html）

设计原则
--------

1. **数据源可注入**：既可从 DB 实时读（构造时绑定 ``db_path``），也接受外部
   传入的 ``ClauseFrequency`` / ``DeptProgress`` / ``SelfCheckProgress`` 列表
   （便于测试 / 离线计算 / 复用 pipeline 已聚合的结果）。
2. **模板优先**：HTML 渲染一律走 ``templates/dashboard.html``；CSS / JS 由
   ``base.html`` 加载；本模块只构造 Jinja2 上下文，不在 Python 中拼 HTML。
3. **空数据兜底**：库空 / 无数据时仍能渲染出友好提示，不抛异常。
4. **不引入外部资源**：HTML 自包含（CSS / JS 已落盘 ``templates/static/``），
   可邮件直发 / 飞书直发。

中式实务考量
-----------

- TOP 条款排序严格按「频次 desc > 严重度 desc > 编码 asc」确定性排序，
  避免每次刷新跳动。
- 风险预警措辞用「建议医保办优先介入」/「请相关科室复核」等务实表达，
  避免「有罪推定 / 待审判」等西式法庭隐喻。
- 热力图配色采用「深蓝（完成）→ 暖橙（高风险）」中式 B 端渐变，避免
  西方「红/黄/绿」交通灯配色。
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

from jinja2 import Environment, FileSystemLoader, select_autoescape

from inspection_bank.checklist.progress import (
    DeptProgress,
    ProgressTracker,
    RiskDistribution,
)
from inspection_bank.distiller.clause_extractor import ExtractionResult
from inspection_bank.distiller.frequency_aggregator import (
    ClauseFrequency,
    FrequencyReport,
    aggregate_clause_frequency,
)
from inspection_bank.models.clause import ClauseLevel
from inspection_bank.models.notice import ClauseHit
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
from inspection_bank.storage.db import get_connection, init_db

logger = logging.getLogger(__name__)


# ---- 常量 ----

OVERVIEW_TEMPLATE_NAME: str = "dashboard.html"
DEFAULT_TOP_N: int = 10
DEFAULT_HEATMAP_COLS: int = 4
DEFAULT_RISK_ALERT_LIMIT: int = 5
DEFAULT_DRILL_HISTORY_LIMIT: int = 10
HEATMAP_DAY_KEYS: Tuple[str, ...] = ("high", "medium", "low", "total")
"""热力图列顺序：按风险等级（高 / 中 / 低 / 总数）。"""

# 严重度等级 → CSS class / 中文标签
SEVERITY_LEVELS: Tuple[str, ...] = ("high", "medium", "low")
SEVERITY_LABELS: Dict[str, str] = {
    "high": "高",
    "medium": "中",
    "low": "低",
}
SEVERITY_CSS_CLASSES: Dict[str, str] = {
    "high": "high",
    "medium": "medium",
    "low": "low",
}

# drill.answer_status → CSS class / 中文标签
DRILL_STATUS_LABELS: Dict[str, str] = {
    "pass": "通过",
    "fail": "未通过",
    "partial": "部分通过",
    "skip": "跳过",
    "pending": "待跟进",
    "n/a": "—",
}
DRILL_STATUS_CSS_CLASSES: Dict[str, str] = {
    "pass": "success",
    "fail": "warning",
    "partial": "info",
    "skip": "default",
    "pending": "info",
    "n/a": "default",
}

# ---- 数据类（overview 专用） ----


@dataclass
class OverviewDashboardConfig:
    """概览看板渲染配置。"""

    top_n: int = DEFAULT_TOP_N
    """TOP 条款数量。"""

    heatmap_dept_limit: int = 0
    """热力图最多渲染多少个部门（0 = 全部）。"""

    risk_alert_limit: int = DEFAULT_RISK_ALERT_LIMIT
    """风险预警条数。"""

    drill_history_limit: int = DEFAULT_DRILL_HISTORY_LIMIT
    """最近演练记录条数。"""

    stem_max_length: int = 24
    """题目题干在卡片中的最大显示长度（超出截断 + …）。"""

    html_title: str = "总览看板"
    """HTML 页面标题。"""

    generated_at: str = ""
    """生成时间（ISO 字符串）。空值时取 ``datetime.now()``。"""

    static_prefix: str = "static"
    """静态资源前缀。"""

    include_drill_history: bool = True
    """是否渲染最近演练记录块。"""

    nav_links: Dict[str, str] = field(
        default_factory=lambda: {
            "dashboard": "dashboard.html",
            "progress": "progress.html",
            "risk": "risk_list.html",
            "clauses": "clause_detail.html",
        }
    )
    """导航链接映射。"""


@dataclass
class RecentDrill:
    """最近演练记录（dashboard 渲染专用）。"""

    id: Optional[int]
    question_id: Optional[int]
    dept: str
    owner: str
    drill_date: Optional[datetime]
    answer_status: str
    answer_note: str
    duration_sec: Optional[int]
    stem: str = ""

    def to_dict(self, *, stem_max_length: int = 24) -> Dict[str, Any]:
        stem_display = self.stem or ""
        if stem_max_length > 0 and len(stem_display) > stem_max_length:
            stem_display = stem_display[: stem_max_length - 1] + "…"
        status_norm = (self.answer_status or "").strip().lower() or "n/a"
        return {
            "id": self.id,
            "question_id": self.question_id,
            "dept": self.dept or "—",
            "owner": self.owner or "—",
            "drill_date": _format_dt(self.drill_date),
            "answer_status": status_norm,
            "status_label": DRILL_STATUS_LABELS.get(status_norm, status_norm),
            "status_class": DRILL_STATUS_CSS_CLASSES.get(status_norm, "default"),
            "note": self.answer_note or "—",
            "stem": self.stem or "—",
            "stem_short": stem_display,
            "duration_sec": self.duration_sec,
        }


# ---- 工具函数 ----


def _format_dt(value: Any) -> str:
    """datetime → 友好字符串。空值返回 ``'—'``。"""
    if value is None:
        return "—"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    s = str(value).strip()
    return s or "—"


def _severity_label(level: Any) -> str:
    """severity → 中文标签。"""
    if level is None:
        return "—"
    value = getattr(level, "value", level)
    return SEVERITY_LABELS.get(str(value), str(value))


def _severity_css_class(level: Any) -> str:
    """severity → CSS class。"""
    if level is None:
        return "low"
    value = getattr(level, "value", level)
    return SEVERITY_CSS_CLASSES.get(str(value), "low")


def _risk_level_norm(level: Any) -> str:
    """归一化风险等级到 ``high / medium / low`` 之一。"""
    if level is None:
        return "low"
    value = getattr(level, "value", level)
    s = str(value).strip().lower()
    if s not in SEVERITY_LABELS:
        return "low"
    return s


def _clause_frequency_to_ctx(cf: ClauseFrequency) -> Dict[str, Any]:
    """``ClauseFrequency`` → 模板上下文字段。"""
    severity_norm = _severity_css_class(cf.severity)
    if not isinstance(cf.severity, (int, float)):
        severity_norm = "medium"
    elif cf.severity >= 0.75:
        severity_norm = "high"
    elif cf.severity >= 0.45:
        severity_norm = "medium"
    else:
        severity_norm = "low"
    return {
        "code": cf.clause_code,
        "name": cf.name or cf.clause_code,
        "category": cf.category or "",
        "level": getattr(cf.level, "value", cf.level),
        "count": int(cf.count),
        "ratio": round(float(cf.ratio), 4),
        "severity": round(float(cf.severity), 4),
        "severity_label": SEVERITY_LABELS.get(severity_norm, "中"),
        "severity_class": severity_norm,
        "level_weight": int(cf.level_weight),
    }


def _dept_progress_to_ctx(d: DeptProgress) -> Dict[str, Any]:
    """``DeptProgress`` → 模板上下文字段。"""
    rate = float(d.completion_rate)
    if rate >= 0.8:
        rate_class = "high"
    elif rate >= 0.5:
        rate_class = "medium"
    else:
        rate_class = "low"
    return {
        "dept": d.dept,
        "total": int(d.total),
        "not_started": int(d.not_started),
        "in_progress": int(d.in_progress),
        "self_checked": int(d.self_checked),
        "risk": int(d.risk),
        "remediated": int(d.remediated),
        "completion_rate": round(rate, 4),
        "completion_rate_class": rate_class,
        "high_risk_count": int(d.high_risk_count),
    }


def _build_top_clauses_ctx(
    top_clauses: Sequence[ClauseFrequency],
    top_n: int,
) -> List[Dict[str, Any]]:
    """按 ``top_n`` 截断 + 排序 + 转 ctx。"""
    # 输入已由 aggregate_clause_frequency 排好序；这里做兜底重排以保稳定
    sorted_list = sorted(
        top_clauses,
        key=lambda cf: (-int(cf.count), -float(cf.severity), str(cf.clause_code)),
    )
    if top_n and top_n > 0:
        sorted_list = sorted_list[: int(top_n)]
    return [_clause_frequency_to_ctx(cf) for cf in sorted_list]


def _build_dept_progresses_ctx(
    dept_progresses: Sequence[DeptProgress],
    limit: int,
) -> List[Dict[str, Any]]:
    """按 total desc 排序 + 截断。"""
    sorted_list = sorted(
        dept_progresses,
        key=lambda d: (-int(d.total), str(d.dept)),
    )
    if limit and limit > 0:
        sorted_list = sorted_list[: int(limit)]
    return [_dept_progress_to_ctx(d) for d in sorted_list]


def _compute_heatmap_grid(
    progresses: Sequence[SelfCheckProgress],
    dept_limit: int,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """计算部门 × 风险等级 热力图数据。

    返回
    ----
    depts : List[str]
        部门名称列表（按条目数 desc 排序，可被 ``dept_limit`` 截断）。
    grid : List[Dict]
        每部门一行，字段：``dept / high / medium / low / total / max_cell /
        high_ratio / intensity``。``intensity`` 0~1 表示整体风险强度。
    """
    by_dept: Dict[str, Dict[str, int]] = {}
    for p in progresses:
        dept = (p.dept or "").strip() or "未分配"
        bucket = by_dept.setdefault(
            dept, {"high": 0, "medium": 0, "low": 0, "total": 0}
        )
        level = _risk_level_norm(p.risk_level)
        bucket[level] = int(bucket.get(level, 0)) + 1
        bucket["total"] = int(bucket.get("total", 0)) + 1

    # 排序：total desc, dept asc
    sorted_depts = sorted(
        by_dept.items(),
        key=lambda kv: (-int(kv[1].get("total", 0)), str(kv[0])),
    )
    if dept_limit and dept_limit > 0:
        sorted_depts = sorted_depts[: int(dept_limit)]

    depts = [name for name, _ in sorted_depts]
    grid: List[Dict[str, Any]] = []
    for name, bucket in sorted_depts:
        total = int(bucket.get("total", 0))
        high = int(bucket.get("high", 0))
        medium = int(bucket.get("medium", 0))
        low = int(bucket.get("low", 0))
        high_ratio = (high / total) if total > 0 else 0.0
        # intensity: 高风险权重最大 (0.6) + 中 (0.3) + 低 (0.1)，归一到 [0, 1]
        weighted = high * 0.6 + medium * 0.3 + low * 0.1
        intensity = (weighted / total) if total > 0 else 0.0
        intensity = max(0.0, min(1.0, intensity))
        grid.append(
            {
                "dept": name,
                "high": high,
                "medium": medium,
                "low": low,
                "total": total,
                "high_ratio": round(high_ratio, 4),
                "intensity": round(intensity, 4),
            }
        )
    return depts, grid


def _risk_summary_to_ctx(risk: Optional[RiskDistribution]) -> Dict[str, int]:
    """``RiskDistribution`` → ``{high, medium, low}``。"""
    if risk is None:
        return {"high": 0, "medium": 0, "low": 0}
    return {
        "high": int(risk.high_risk_count),
        "medium": int(risk.medium_risk_count),
        "low": int(risk.low_risk_count),
    }


def _build_risk_alert_items(
    progresses: Sequence[SelfCheckProgress],
    question_stem_lookup: Mapping[int, str],
    limit: int,
    stem_max_length: int,
) -> List[Dict[str, Any]]:
    """高风险条目预警列表（按 risk_level = high 优先，再按 last_updated 升序）。"""
    RISK_ORDER = {RiskLevel.HIGH: 0, RiskLevel.MEDIUM: 1, RiskLevel.LOW: 2}
    items: List[Dict[str, Any]] = []
    sorted_items = sorted(
        progresses,
        key=lambda p: (
            RISK_ORDER.get(p.risk_level, 3),
            -(int(p.id) if p.id is not None else 0),
        ),
    )
    for p in sorted_items:
        if p.risk_level != RiskLevel.HIGH:
            continue
        stem = ""
        if p.question_id is not None:
            stem = str(question_stem_lookup.get(int(p.question_id)) or "")
        if not stem:
            stem = f"题目 #{p.question_id}" if p.question_id is not None else "—"
        if stem_max_length > 0 and len(stem) > stem_max_length:
            stem_display = stem[: stem_max_length - 1] + "…"
        else:
            stem_display = stem
        items.append(
            {
                "id": p.id,
                "question_id": p.question_id,
                "dept": (p.dept or "").strip() or "未分配",
                "owner": (p.owner or "").strip() or "—",
                "stem": stem,
                "stem_short": stem_display,
                "risk_level": "high",
                "last_updated": _format_dt(p.last_updated),
                "note": p.note or "",
            }
        )
        if limit and limit > 0 and len(items) >= int(limit):
            break
    return items


def _load_recent_drills(
    db_path: Optional[DBPathLike],
    question_dao: Optional[QuestionDAO],
    limit: int,
) -> List[RecentDrill]:
    """从 ``drill_records`` 表读最近演练记录（按 drill_date desc）。"""
    if db_path is None or limit is None or int(limit) <= 0:
        return []
    qdao = question_dao or QuestionDAO()
    records: List[RecentDrill] = []
    try:
        with get_connection(db_path) as conn:
            rows = conn.execute(
                """
                SELECT id, question_id, drill_date, answer_status, answer_note,
                       owner, duration_sec
                FROM drill_records
                ORDER BY datetime(drill_date) DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
    except sqlite3.OperationalError:
        # 表尚未创建时安全兜底
        return []

    for r in rows:
        try:
            qid = int(r["question_id"]) if r["question_id"] is not None else None
        except (TypeError, ValueError):
            qid = None
        try:
            record_id = int(r["id"]) if r["id"] is not None else None
        except (TypeError, ValueError):
            record_id = None
        try:
            dur = int(r["duration_sec"]) if r["duration_sec"] is not None else None
        except (TypeError, ValueError):
            dur = None
        # 反查题干
        stem = ""
        if qid is not None:
            try:
                q = qdao.get(db_path, qid)
                if q is not None:
                    stem = q.stem or ""
            except Exception:  # pragma: no cover - 异常时降级为空
                stem = ""
        # 解析演练日期
        dt: Optional[datetime] = None
        if r["drill_date"]:
            try:
                dt = datetime.fromisoformat(str(r["drill_date"]))
            except (TypeError, ValueError):
                dt = None
        records.append(
            RecentDrill(
                id=record_id,
                question_id=qid,
                dept="—",
                owner=str(r["owner"] or "—"),
                drill_date=dt,
                answer_status=str(r["answer_status"] or "n/a"),
                answer_note=str(r["answer_note"] or ""),
                duration_sec=dur,
                stem=stem,
            )
        )
    return records


# ---- 渲染主函数 ----


def _load_notice_stats(db_path: Optional[DBPathLike]) -> Dict[str, int]:
    """从 ``notices`` 表读出通报数 / 涉及地区数。"""
    if db_path is None:
        return {"notice_count": 0, "region_count": 0}
    try:
        with get_connection(db_path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COUNT(DISTINCT region) AS r FROM notices"
            ).fetchone()
        return {
            "notice_count": int(row["n"]) if row else 0,
            "region_count": int(row["r"]) if row and row["r"] is not None else 0,
        }
    except sqlite3.OperationalError:
        return {"notice_count": 0, "region_count": 0}


def _load_question_count(db_path: Optional[DBPathLike]) -> int:
    if db_path is None:
        return 0
    try:
        with get_connection(db_path) as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM questions").fetchone()
        return int(row["n"]) if row else 0
    except sqlite3.OperationalError:
        return 0


def render_overview_html(
    top_clauses: Sequence[ClauseFrequency],
    dept_progresses: Sequence[DeptProgress],
    risk_distribution: Optional[RiskDistribution],
    high_risk_items: Sequence[Dict[str, Any]],
    kpi: Dict[str, int],
    recent_drills: Sequence[RecentDrill],
    *,
    templates_dir: Union[str, Path],
    config: Optional[OverviewDashboardConfig] = None,
) -> str:
    """渲染完整总览看板 HTML（dashboard.html）。

    参数
    ----
    top_clauses : Sequence[ClauseFrequency]
        TOP 条款列表（已由 ``aggregate_clause_frequency`` 排序）。
    dept_progresses : Sequence[DeptProgress]
        部门维度进度。
    risk_distribution : RiskDistribution | None
        全院风险分布。
    high_risk_items : Sequence[Dict[str, Any]]
        高风险条目预警列表。
    kpi : Dict[str, int]
        顶部 KPI 数据 ``{notice_count, region_count, top_clause_count,
        question_count, high_risk_count}``。
    recent_drills : Sequence[RecentDrill]
        最近演练记录。
    templates_dir : str | Path
        Jinja2 模板根目录。
    config : OverviewDashboardConfig | None
        渲染配置。

    返回
    ----
    str
        渲染后的 HTML 字符串。
    """
    cfg = config or OverviewDashboardConfig()
    generated_at = cfg.generated_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = env.get_template(OVERVIEW_TEMPLATE_NAME)

    top_ctx = _build_top_clauses_ctx(top_clauses, cfg.top_n)
    dept_ctx = _build_dept_progresses_ctx(dept_progresses, cfg.heatmap_dept_limit)
    risk_ctx = _risk_summary_to_ctx(risk_distribution)
    drill_ctx = [
        rd.to_dict(stem_max_length=cfg.stem_max_length) for rd in recent_drills
    ]

    # kpi 缺字段兜底
    full_kpi = {
        "notice_count": int(kpi.get("notice_count", 0)),
        "region_count": int(kpi.get("region_count", 0)),
        "top_clause_count": int(kpi.get("top_clause_count", len(top_ctx))),
        "question_count": int(kpi.get("question_count", 0)),
        "high_risk_count": int(kpi.get("high_risk_count", risk_ctx.get("high", 0))),
    }

    context = {
        "html_title": cfg.html_title,
        "generated_at": generated_at,
        "static_prefix": cfg.static_prefix,
        "nav_links": dict(cfg.nav_links),
        "kpi": full_kpi,
        "top_clauses": top_ctx,
        "dept_progresses": dept_ctx,
        "risk_summary": risk_ctx,
        "high_risk_items": list(high_risk_items),
        "recent_drills": drill_ctx if cfg.include_drill_history else [],
    }
    return template.render(**context)


def export_overview_html(
    output_path: Union[str, Path],
    top_clauses: Sequence[ClauseFrequency],
    dept_progresses: Sequence[DeptProgress],
    risk_distribution: Optional[RiskDistribution],
    high_risk_items: Sequence[Dict[str, Any]],
    kpi: Dict[str, int],
    recent_drills: Sequence[RecentDrill],
    *,
    templates_dir: Union[str, Path],
    config: Optional[OverviewDashboardConfig] = None,
) -> Path:
    """渲染并写入总览看板 HTML 到磁盘。"""
    out = Path(output_path)
    if out.parent and not out.parent.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
    html_text = render_overview_html(
        top_clauses=top_clauses,
        dept_progresses=dept_progresses,
        risk_distribution=risk_distribution,
        high_risk_items=high_risk_items,
        kpi=kpi,
        recent_drills=recent_drills,
        templates_dir=templates_dir,
        config=config,
    )
    out.write_text(html_text, encoding="utf-8")
    logger.info("总览看板已写入：%s", out)
    return out


# ---- 高级 API：OverviewDashboard ----


class OverviewDashboard:
    """压力测试概览看板高级 API — 持有 ``db_path`` / DAO，按方法名渲染各视图。

    构造参数
    --------

    db_path : DBPathLike | None
        SQLite 数据库路径。``None`` 时所有渲染必须显式传入数据。
    templates_dir : str | Path | None
        模板目录；``None`` 时按「项目根 / templates/」自动定位。
    notice_dao / clause_dao / question_dao / progress_dao : DAO | None
        注入 DAO（便于测试 / 多 db 切换）。
    progress_tracker : ProgressTracker | None
        注入 tracker。
    ensure_db : bool
        构造时是否自动 ``init_db``（默认 True）。
    """

    def __init__(
        self,
        db_path: Optional[DBPathLike] = None,
        *,
        templates_dir: Optional[Union[str, Path]] = None,
        notice_dao: Optional[NoticeDAO] = None,
        clause_dao: Optional[ClauseDAO] = None,
        question_dao: Optional[QuestionDAO] = None,
        progress_dao: Optional[ProgressDAO] = None,
        progress_tracker: Optional[ProgressTracker] = None,
        ensure_db: bool = True,
    ) -> None:
        self.db_path = db_path
        self.templates_dir = self._resolve_templates_dir(templates_dir)
        self._notice_dao = notice_dao or NoticeDAO()
        self._clause_dao = clause_dao or ClauseDAO()
        self._question_dao = question_dao or QuestionDAO()
        self._progress_dao = progress_dao or ProgressDAO()
        self._explicit_tracker = progress_tracker

        if ensure_db and db_path is not None:
            init_db(db_path)

    # ---- 工具 ----

    @staticmethod
    def _resolve_templates_dir(
        templates_dir: Optional[Union[str, Path]],
    ) -> Path:
        if templates_dir is not None:
            return Path(templates_dir)
        project_root = Path(__file__).resolve().parent.parent.parent.parent
        return project_root / "templates"

    def tracker(self) -> ProgressTracker:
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
        lookup: Dict[str, str] = {}
        if self.db_path is None:
            return lookup
        for c in self._clause_dao.list(self.db_path):
            if c.code and c.name:
                lookup[c.code] = c.name
        return lookup

    # ---- 数据装配（便于复用 / 测试） ----

    def build_top_clauses(
        self,
        clauses: Optional[Sequence[ClauseFrequency]] = None,
    ) -> List[ClauseFrequency]:
        """获取 TOP 条款。``None`` 时从 DB notices 自动蒸馏（聚合 clause_hits）。"""
        if clauses is not None:
            return list(clauses)
        if self.db_path is None:
            return []
        return self._compute_top_clauses_from_db()

    def _compute_top_clauses_from_db(self) -> List[ClauseFrequency]:
        """从 ``notices.clause_hits`` JSON 字段聚合 TOP 条款（无 LLM 路径）。"""
        if self.db_path is None:
            return []
        try:
            with get_connection(self.db_path) as conn:
                rows = conn.execute(
                    "SELECT id, clause_hits FROM notices WHERE clause_hits IS NOT NULL"
                ).fetchall()
        except sqlite3.OperationalError:
            return []
        # 按 notice_id 聚合 ClauseHit，然后构 ExtractionResult
        hits_by_notice: Dict[int, List[ClauseHit]] = {}
        for r in rows:
            raw = r["clause_hits"]
            if not raw:
                continue
            try:
                hits = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(hits, list):
                continue
            try:
                notice_id = int(r["id"]) if r["id"] is not None else None
            except (TypeError, ValueError):
                notice_id = None
            if notice_id is None:
                continue
            bucket = hits_by_notice.setdefault(notice_id, [])
            for h in hits:
                if not isinstance(h, dict):
                    continue
                code = h.get("code") or h.get("clause_code")
                if not code:
                    continue
                try:
                    conf = float(h.get("confidence", 0.8))
                except (TypeError, ValueError):
                    conf = 0.8
                bucket.append(
                    ClauseHit(
                        code=str(code),
                        matched_text=str(h.get("matched_text", "")),
                        confidence=conf,
                    )
                )

        ers: List[ExtractionResult] = []
        for notice_id, hits in hits_by_notice.items():
            ers.append(
                ExtractionResult(
                    notice_id=notice_id,
                    confident_hits=hits,
                    uncertain_hits=[],
                )
            )
        report = aggregate_clause_frequency(ers, top_n=0)
        return list(report.top_clauses)

    def build_dept_progresses(
        self,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> List[DeptProgress]:
        return self.tracker().list_dept_progress(progresses)

    def build_risk_distribution(
        self,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> Optional[RiskDistribution]:
        data = progresses if progresses is not None else self.tracker()._load_all()
        if not data:
            return None
        return self.tracker().compute_risk_distribution(data)

    def build_high_risk_items(
        self,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
        limit: int = DEFAULT_RISK_ALERT_LIMIT,
        stem_max_length: int = 24,
    ) -> List[Dict[str, Any]]:
        data = progresses if progresses is not None else self.tracker()._load_all()
        if not data:
            return []
        stem_lookup: Dict[int, str] = {}
        if self.db_path is not None:
            for q in self._question_dao.list(self.db_path):
                if q.id is not None and q.stem:
                    stem_lookup[int(q.id)] = q.stem
        return _build_risk_alert_items(
            progresses=data,
            question_stem_lookup=stem_lookup,
            limit=limit,
            stem_max_length=stem_max_length,
        )

    def build_recent_drills(
        self,
        limit: int = DEFAULT_DRILL_HISTORY_LIMIT,
    ) -> List[RecentDrill]:
        return _load_recent_drills(
            self.db_path,
            self._question_dao,
            limit,
        )

    def build_kpi(
        self,
        top_clauses: Optional[Sequence[ClauseFrequency]] = None,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> Dict[str, int]:
        notice_stats = _load_notice_stats(self.db_path)
        top_list = self.build_top_clauses(top_clauses)
        risk = self.build_risk_distribution(progresses)
        return {
            "notice_count": int(notice_stats.get("notice_count", 0)),
            "region_count": int(notice_stats.get("region_count", 0)),
            "top_clause_count": int(len(top_list)),
            "question_count": int(_load_question_count(self.db_path)),
            "high_risk_count": int(risk.high_risk_count) if risk is not None else 0,
        }

    # ---- 渲染各视图（dashboard.html 完整页） ----

    def render_top_clauses(
        self,
        top_n: int = DEFAULT_TOP_N,
        clauses: Optional[Sequence[ClauseFrequency]] = None,
    ) -> str:
        """渲染 TOP 条款视图（完整 dashboard.html 页）。"""
        return self._render_full(
            clauses=clauses,
            top_n=top_n,
        )

    def render_heatmap(
        self,
        dept_limit: int = 0,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> str:
        """渲染热力图视图（完整 dashboard.html 页；热力图数据通过 dept_progresses
        维度透传）。"""
        return self._render_full(
            progresses=progresses,
            dept_limit=dept_limit,
        )

    def render_risk_alerts(
        self,
        limit: int = DEFAULT_RISK_ALERT_LIMIT,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> str:
        return self._render_full(
            progresses=progresses,
            risk_alert_limit=limit,
        )

    def render_recent_drill_history(
        self,
        limit: int = DEFAULT_DRILL_HISTORY_LIMIT,
    ) -> str:
        return self._render_full(
            drill_limit=limit,
        )

    # ---- 内部：统一渲染 ----

    def _render_full(
        self,
        *,
        clauses: Optional[Sequence[ClauseFrequency]] = None,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
        top_n: Optional[int] = None,
        dept_limit: Optional[int] = None,
        risk_alert_limit: Optional[int] = None,
        drill_limit: Optional[int] = None,
    ) -> str:
        """统一渲染入口：按需要覆盖某些 config 字段。"""
        cfg = OverviewDashboardConfig()
        if top_n is not None:
            cfg.top_n = int(top_n)
        if dept_limit is not None:
            cfg.heatmap_dept_limit = int(dept_limit)
        if risk_alert_limit is not None:
            cfg.risk_alert_limit = int(risk_alert_limit)
        if drill_limit is not None:
            cfg.drill_history_limit = int(drill_limit)

        top_list = self.build_top_clauses(clauses)
        depts = self.build_dept_progresses(progresses)
        risk = self.build_risk_distribution(progresses)
        high = self.build_high_risk_items(
            progresses,
            limit=cfg.risk_alert_limit,
            stem_max_length=cfg.stem_max_length,
        )
        drills = self.build_recent_drills(cfg.drill_history_limit)
        kpi = self.build_kpi(top_list, progresses)

        return render_overview_html(
            top_clauses=top_list,
            dept_progresses=depts,
            risk_distribution=risk,
            high_risk_items=high,
            kpi=kpi,
            recent_drills=drills,
            templates_dir=self.templates_dir,
            config=cfg,
        )

    # ---- 整页导出 ----

    def export_overview_html(
        self,
        output_path: Union[str, Path],
        *,
        config: Optional[OverviewDashboardConfig] = None,
    ) -> Path:
        """渲染并写入总览看板 HTML 文件。"""
        cfg = config or OverviewDashboardConfig()
        top_list = self.build_top_clauses()
        depts = self.build_dept_progresses()
        risk = self.build_risk_distribution()
        high = self.build_high_risk_items(
            limit=cfg.risk_alert_limit,
            stem_max_length=cfg.stem_max_length,
        )
        drills = self.build_recent_drills(cfg.drill_history_limit)
        kpi = self.build_kpi(top_list, None)

        return export_overview_html(
            output_path=output_path,
            top_clauses=top_list,
            dept_progresses=depts,
            risk_distribution=risk,
            high_risk_items=high,
            kpi=kpi,
            recent_drills=drills,
            templates_dir=self.templates_dir,
            config=cfg,
        )


__all__ = [
    "DEFAULT_TOP_N",
    "DEFAULT_HEATMAP_COLS",
    "DEFAULT_RISK_ALERT_LIMIT",
    "DEFAULT_DRILL_HISTORY_LIMIT",
    "OVERVIEW_TEMPLATE_NAME",
    "HEATMAP_DAY_KEYS",
    "SEVERITY_LABELS",
    "SEVERITY_CSS_CLASSES",
    "DRILL_STATUS_LABELS",
    "DRILL_STATUS_CSS_CLASSES",
    "OverviewDashboard",
    "OverviewDashboardConfig",
    "RecentDrill",
    "export_overview_html",
    "render_overview_html",
]

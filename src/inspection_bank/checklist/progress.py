"""自查进度跟踪 — 按部门 / 风险等级 / 条款维度统计自查进度。

设计原则
--------

- 跟踪器（``ProgressTracker``）提供五个核心维度：
  1. ``compute_dept_progress(dept)`` — 单部门完成率 + 状态分布
  2. ``compute_risk_distribution()`` — 全院风险等级分布
  3. ``compute_clause_progress(clause_code)`` — 单条款完成率（需 join 题库）
  4. ``get_overdue_items(days_threshold)`` — 超过 X 天未更新的条目
  5. ``export_progress_summary(file_path)`` — JSON / CSV 汇总导出

- **数据源灵活**：既可以从 DB 实时读（构造时绑定 ``db_path``），也接受外部
  注入的 ``SelfCheckProgress`` 列表（便于测试 / 离线计算）。
- **计算口径可见**：「完成率」= ``(self_checked + remediated) / total``，
  默认完成态集合 ``DEFAULT_COMPLETED_STATUSES`` 可被覆盖，便于医保办按
  实际口径调整（例：把 ``risk`` 已整改的也算完成）。
- **边界稳健**：空数据 / 未知状态 / 阈值非法 / 文件路径非法都有兜底。

中式实务考量
-----------

- 部门名称自动 ``strip``，避免「医保办」vs「医保办 」产生两份摘要。
- 逾期判断把 ``REMEDIATED`` 默认排除（已闭环不算逾期）；可用
  ``include_statuses`` 覆盖。
- 风险条目数与风险率同时输出，便于医保办在「按部门」视图直接排序整改
  优先级。
- 导出 CSV 用扁平化「多块 + 标题行」格式，Excel 打开即可分块阅读，
  避免多 sheet 兼容性问题。
"""

from __future__ import annotations

import csv
import json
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

from inspection_bank.models.progress import (
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.storage.dao import DBPathLike, ProgressDAO, QuestionDAO
from inspection_bank.storage.db import init_db


# 默认「已完成」状态集合：自查通过 + 已整改
DEFAULT_COMPLETED_STATUSES: Tuple[ProgressStatus, ...] = (
    ProgressStatus.SELF_CHECKED,
    ProgressStatus.REMEDIATED,
)

# 逾期默认排除的状态：已闭环（REMEDIATED）不算逾期
DEFAULT_EXCLUDED_OVERDUE_STATUSES: Tuple[ProgressStatus, ...] = (
    ProgressStatus.REMEDIATED,
)


# ---- 工具函数 ----


def _normalize_dept(value: Any) -> str:
    """部门名称归一化：strip；空值返空串。"""
    if value is None:
        return ""
    return str(value).strip()


def _status_counter(
    progresses: Iterable[SelfCheckProgress],
) -> Dict[ProgressStatus, int]:
    """按状态计数。"""
    counter: Dict[ProgressStatus, int] = {st: 0 for st in ProgressStatus}
    for p in progresses:
        counter[p.status] = counter.get(p.status, 0) + 1
    return counter


def _ratio(numerator: int, denominator: int) -> float:
    """安全的比例计算；分母为 0 时返回 0.0。"""
    if denominator <= 0:
        return 0.0
    return numerator / denominator


# ---- 计算结果数据类 ----


@dataclass
class DeptProgress:
    """单部门进度汇总。"""

    dept: str
    total: int
    not_started: int
    in_progress: int
    self_checked: int
    risk: int
    remediated: int
    completion_rate: float
    risk_rate: float
    high_risk_count: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dept": self.dept,
            "total": self.total,
            "not_started": self.not_started,
            "in_progress": self.in_progress,
            "self_checked": self.self_checked,
            "risk": self.risk,
            "remediated": self.remediated,
            "completion_rate": round(self.completion_rate, 4),
            "risk_rate": round(self.risk_rate, 4),
            "high_risk_count": self.high_risk_count,
        }


@dataclass
class RiskDistribution:
    """全院风险等级分布。"""

    high_risk_count: int
    medium_risk_count: int
    low_risk_count: int
    total: int
    high_risk_rate: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "high_risk_count": self.high_risk_count,
            "medium_risk_count": self.medium_risk_count,
            "low_risk_count": self.low_risk_count,
            "total": self.total,
            "high_risk_rate": round(self.high_risk_rate, 4),
        }


@dataclass
class ClauseProgress:
    """单条款进度汇总。"""

    clause_code: str
    total: int
    not_started: int
    in_progress: int
    self_checked: int
    risk: int
    remediated: int
    completion_rate: float
    dept_count: int
    risk_count: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "clause_code": self.clause_code,
            "total": self.total,
            "not_started": self.not_started,
            "in_progress": self.in_progress,
            "self_checked": self.self_checked,
            "risk": self.risk,
            "remediated": self.remediated,
            "completion_rate": round(self.completion_rate, 4),
            "dept_count": self.dept_count,
            "risk_count": self.risk_count,
        }


@dataclass
class OverdueItem:
    """逾期条目。"""

    id: Optional[int]
    question_id: Optional[int]
    dept: str
    owner: str
    status: ProgressStatus
    risk_level: RiskLevel
    last_updated: Optional[datetime]
    days_since_update: Optional[int]
    note: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "question_id": self.question_id,
            "dept": self.dept,
            "owner": self.owner,
            "status": self.status.value,
            "risk_level": self.risk_level.value,
            "last_updated": (
                self.last_updated.isoformat() if self.last_updated else None
            ),
            "days_since_update": self.days_since_update,
            "note": self.note,
        }


@dataclass
class ProgressSummary:
    """全院进度汇总（多维度合集）。"""

    depts: List[DeptProgress] = field(default_factory=list)
    risk: Optional[RiskDistribution] = None
    clauses: List[ClauseProgress] = field(default_factory=list)
    generated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "depts": [d.to_dict() for d in self.depts],
            "risk": self.risk.to_dict() if self.risk else None,
            "clauses": [c.to_dict() for c in self.clauses],
        }


# ---- 纯函数（便于测试 & 复用） ----


def compute_dept_progress(
    dept: str,
    progresses: Sequence[SelfCheckProgress],
    *,
    completed_statuses: Sequence[ProgressStatus] = DEFAULT_COMPLETED_STATUSES,
) -> DeptProgress:
    """计算单个部门的完成率 + 状态分布。

    参数
    ----
    dept : str
        责任部门名称。
    progresses : Sequence[SelfCheckProgress]
        全量进度数据（函数内按 dept 过滤）。
    completed_statuses : Sequence[ProgressStatus]
        计入「完成」的默认状态集合。

    抛出
    ----
    ValueError
        ``dept`` 为空。
    """
    dept_n = _normalize_dept(dept)
    if not dept_n:
        raise ValueError("dept 不能为空")

    relevant = [p for p in progresses if _normalize_dept(p.dept) == dept_n]
    counter = _status_counter(relevant)
    total = len(relevant)
    completed = sum(counter.get(st, 0) for st in completed_statuses)
    risk_count = counter.get(ProgressStatus.RISK, 0)
    high_risk_count = sum(
        1 for p in relevant if p.risk_level == RiskLevel.HIGH
    )

    return DeptProgress(
        dept=dept_n,
        total=total,
        not_started=counter.get(ProgressStatus.NOT_STARTED, 0),
        in_progress=counter.get(ProgressStatus.IN_PROGRESS, 0),
        self_checked=counter.get(ProgressStatus.SELF_CHECKED, 0),
        risk=risk_count,
        remediated=counter.get(ProgressStatus.REMEDIATED, 0),
        completion_rate=_ratio(completed, total),
        risk_rate=_ratio(risk_count, total),
        high_risk_count=high_risk_count,
    )


def compute_risk_distribution(
    progresses: Sequence[SelfCheckProgress],
) -> RiskDistribution:
    """全院风险等级分布统计。"""
    high = sum(1 for p in progresses if p.risk_level == RiskLevel.HIGH)
    medium = sum(1 for p in progresses if p.risk_level == RiskLevel.MEDIUM)
    low = sum(1 for p in progresses if p.risk_level == RiskLevel.LOW)
    total = len(progresses)
    return RiskDistribution(
        high_risk_count=high,
        medium_risk_count=medium,
        low_risk_count=low,
        total=total,
        high_risk_rate=_ratio(high, total),
    )


def compute_clause_progress(
    clause_code: str,
    progresses: Sequence[SelfCheckProgress],
    question_dao: Optional[QuestionDAO] = None,
    db_path: Optional[DBPathLike] = None,
    questions_index: Optional[Mapping[Any, str]] = None,
    *,
    completed_statuses: Sequence[ProgressStatus] = DEFAULT_COMPLETED_STATUSES,
) -> ClauseProgress:
    """按条款 code 聚合进度。

    条款 code 需通过 ``question_id`` 反查 ``questions`` 表获得。
    支持两种查询方式（按优先级）：

    1. 注入 ``questions_index``：``{question_id: clause_code}`` 字典（测试 / 离线）。
    2. 注入 ``question_dao`` + ``db_path``：从 DB 实时查。

    抛出
    ----
    ValueError
        ``clause_code`` 为空 / 既无 ``questions_index`` 也无 ``question_dao``。
    """
    code_n = _normalize_dept(clause_code)
    if not code_n:
        raise ValueError("clause_code 不能为空")

    qid_to_clause: Dict[int, str] = {}
    if questions_index is not None:
        qid_to_clause = {int(k): str(v) for k, v in questions_index.items() if k is not None}
    elif question_dao is not None and db_path is not None:
        for q in question_dao.list(db_path, limit=100000):
            if q.id is not None and q.clause_code:
                qid_to_clause[int(q.id)] = q.clause_code
    else:
        raise ValueError(
            "必须提供 questions_index 或 (question_dao, db_path) 二者之一"
        )

    relevant: List[SelfCheckProgress] = []
    for p in progresses:
        if p.question_id is None:
            continue
        if qid_to_clause.get(int(p.question_id)) == code_n:
            relevant.append(p)

    counter = _status_counter(relevant)
    total = len(relevant)
    completed = sum(counter.get(st, 0) for st in completed_statuses)
    risk_count = counter.get(ProgressStatus.RISK, 0)
    dept_set = {
        _normalize_dept(p.dept)
        for p in relevant
        if _normalize_dept(p.dept)
    }

    return ClauseProgress(
        clause_code=code_n,
        total=total,
        not_started=counter.get(ProgressStatus.NOT_STARTED, 0),
        in_progress=counter.get(ProgressStatus.IN_PROGRESS, 0),
        self_checked=counter.get(ProgressStatus.SELF_CHECKED, 0),
        risk=risk_count,
        remediated=counter.get(ProgressStatus.REMEDIATED, 0),
        completion_rate=_ratio(completed, total),
        dept_count=len(dept_set),
        risk_count=risk_count,
    )


def get_overdue_items(
    progresses: Sequence[SelfCheckProgress],
    days_threshold: int = 7,
    *,
    now: Optional[datetime] = None,
    include_statuses: Optional[Sequence[ProgressStatus]] = None,
    exclude_statuses: Sequence[ProgressStatus] = DEFAULT_EXCLUDED_OVERDUE_STATUSES,
) -> List[OverdueItem]:
    """返回超过 X 天未更新的条目。

    判定规则
    --------
    - ``days_threshold <= 0`` 抛 ``ValueError``。
    - 终态（``REMEDIATED``）默认排除，可用 ``include_statuses`` / ``exclude_statuses``
      覆盖。
    - 没有 ``last_updated`` 的条目默认排除（无法判断天数）。
    - 结果按 ``days_since_update`` 降序 → dept 升序 → id 升序 排序。

    参数
    ----
    progresses : Sequence[SelfCheckProgress]
        全量进度数据。
    days_threshold : int
        阈值天数（默认 7）。
    now : datetime | None
        「当前时间」注入点（便于测试；默认 ``datetime.now()``）。
    include_statuses : Sequence[ProgressStatus] | None
        只查这些状态；``None`` 时按 ``exclude_statuses`` 过滤。
    exclude_statuses : Sequence[ProgressStatus]
        排除的状态集合（默认 ``REMEDIATED``）。
    """
    if not isinstance(days_threshold, int) or days_threshold <= 0:
        raise ValueError(
            f"days_threshold 必须为正整数，得到 {days_threshold!r}"
        )

    cutoff = now if isinstance(now, datetime) else datetime.now()

    if include_statuses is not None:
        considered: set = set(include_statuses)
    else:
        all_statuses = set(ProgressStatus)
        considered = all_statuses - set(exclude_statuses)

    overdue: List[OverdueItem] = []
    for p in progresses:
        if p.status not in considered:
            continue
        if p.last_updated is None:
            continue
        delta = cutoff - p.last_updated
        if delta.days >= days_threshold:
            overdue.append(
                OverdueItem(
                    id=p.id,
                    question_id=p.question_id,
                    dept=_normalize_dept(p.dept),
                    owner=str(p.owner or "").strip(),
                    status=p.status,
                    risk_level=p.risk_level,
                    last_updated=p.last_updated,
                    days_since_update=delta.days,
                    note=str(p.note or ""),
                )
            )

    overdue.sort(
        key=lambda x: (
            -(x.days_since_update if x.days_since_update is not None else 0),
            x.dept,
            x.id if x.id is not None else 0,
        )
    )
    return overdue


def export_progress_summary(
    summary: ProgressSummary,
    file_path: Union[str, Path],
    *,
    fmt: Optional[str] = None,
) -> Path:
    """导出进度汇总到文件。返回写入的文件路径。

    支持 ``fmt``:
    - ``"json"``：嵌套 dict，``ensure_ascii=False``。
    - ``"csv"``：扁平化「多块 + 标题行」格式（depts / clauses / risk 三块）。

    未指定 ``fmt`` 时按 ``file_path`` 后缀推断（``.json`` / ``.csv``），否则默认 JSON。
    """
    path = Path(file_path)
    parent = path.parent
    if parent and not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)

    fmt_n = (fmt or path.suffix.lstrip(".").lower() or "json")
    if fmt_n not in ("json", "csv"):
        raise ValueError(f"fmt 必须是 'json' 或 'csv'，得到 {fmt_n!r}")

    if fmt_n == "json":
        with path.open("w", encoding="utf-8") as f:
            json.dump(summary.to_dict(), f, ensure_ascii=False, indent=2)
        return path

    # CSV
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["# generated_at", summary.generated_at])
        w.writerow([])

        w.writerow(["## 部门维度"])
        w.writerow(
            [
                "dept",
                "total",
                "not_started",
                "in_progress",
                "self_checked",
                "risk",
                "remediated",
                "completion_rate",
                "risk_rate",
                "high_risk_count",
            ]
        )
        for d in summary.depts:
            w.writerow(
                [
                    d.dept,
                    d.total,
                    d.not_started,
                    d.in_progress,
                    d.self_checked,
                    d.risk,
                    d.remediated,
                    f"{d.completion_rate:.4f}",
                    f"{d.risk_rate:.4f}",
                    d.high_risk_count,
                ]
            )
        w.writerow([])

        w.writerow(["## 条款维度"])
        w.writerow(
            [
                "clause_code",
                "total",
                "not_started",
                "in_progress",
                "self_checked",
                "risk",
                "remediated",
                "completion_rate",
                "dept_count",
                "risk_count",
            ]
        )
        for c in summary.clauses:
            w.writerow(
                [
                    c.clause_code,
                    c.total,
                    c.not_started,
                    c.in_progress,
                    c.self_checked,
                    c.risk,
                    c.remediated,
                    f"{c.completion_rate:.4f}",
                    c.dept_count,
                    c.risk_count,
                ]
            )
        w.writerow([])

        w.writerow(["## 风险等级维度"])
        if summary.risk:
            r = summary.risk
            w.writerow(
                [
                    "total",
                    "high_risk_count",
                    "medium_risk_count",
                    "low_risk_count",
                    "high_risk_rate",
                ]
            )
            w.writerow(
                [
                    r.total,
                    r.high_risk_count,
                    r.medium_risk_count,
                    r.low_risk_count,
                    f"{r.high_risk_rate:.4f}",
                ]
            )
    return path


# ---- 主类 ----


class ProgressTracker:
    """自查进度跟踪器（高层 API）。

    构造参数
    --------
    db_path : DBPathLike
        SQLite 数据库路径。
    progress_dao : ProgressDAO | None
        注入 DAO（便于测试 / 多 db 切换）。
    question_dao : QuestionDAO | None
        注入 DAO（用于条款维度反查）。
    ensure_db : bool
        构造时是否自动 ``init_db``（默认 True）。
    """

    def __init__(
        self,
        db_path: DBPathLike,
        *,
        progress_dao: Optional[ProgressDAO] = None,
        question_dao: Optional[QuestionDAO] = None,
        ensure_db: bool = True,
    ) -> None:
        self.db_path = db_path
        self._progress_dao = progress_dao or ProgressDAO()
        self._question_dao = question_dao or QuestionDAO()
        if ensure_db:
            init_db(db_path)

    # ---- 数据加载 ----

    def _load_all(self) -> List[SelfCheckProgress]:
        return self._progress_dao.list(self.db_path)

    def _questions_index(self) -> Dict[int, str]:
        idx: Dict[int, str] = {}
        for q in self._question_dao.list(self.db_path, limit=100000):
            if q.id is not None and q.clause_code:
                idx[int(q.id)] = q.clause_code
        return idx

    # ---- 部门 ----

    def compute_dept_progress(
        self,
        dept: str,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
        *,
        completed_statuses: Sequence[ProgressStatus] = DEFAULT_COMPLETED_STATUSES,
    ) -> DeptProgress:
        data = progresses if progresses is not None else self._load_all()
        return compute_dept_progress(
            dept, data, completed_statuses=completed_statuses
        )

    def list_dept_progress(
        self,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> List[DeptProgress]:
        data = progresses if progresses is not None else self._load_all()
        depts = sorted(
            {_normalize_dept(p.dept) for p in data if _normalize_dept(p.dept)}
        )
        return [compute_dept_progress(d, data) for d in depts]

    # ---- 风险 ----

    def compute_risk_distribution(
        self,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> RiskDistribution:
        data = progresses if progresses is not None else self._load_all()
        return compute_risk_distribution(data)

    # ---- 条款 ----

    def compute_clause_progress(
        self,
        clause_code: str,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
        *,
        completed_statuses: Sequence[ProgressStatus] = DEFAULT_COMPLETED_STATUSES,
    ) -> ClauseProgress:
        data = progresses if progresses is not None else self._load_all()
        return compute_clause_progress(
            clause_code,
            data,
            question_dao=self._question_dao,
            db_path=self.db_path,
            completed_statuses=completed_statuses,
        )

    def list_clause_progress(
        self,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> List[ClauseProgress]:
        data = progresses if progresses is not None else self._load_all()
        idx = self._questions_index()
        codes = sorted(set(idx.values()))
        return [
            compute_clause_progress(code, data, questions_index=idx)
            for code in codes
        ]

    # ---- 逾期 ----

    def get_overdue_items(
        self,
        days_threshold: int = 7,
        *,
        now: Optional[datetime] = None,
        include_statuses: Optional[Sequence[ProgressStatus]] = None,
        exclude_statuses: Sequence[ProgressStatus] = DEFAULT_EXCLUDED_OVERDUE_STATUSES,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
    ) -> List[OverdueItem]:
        data = progresses if progresses is not None else self._load_all()
        return get_overdue_items(
            data,
            days_threshold,
            now=now,
            include_statuses=include_statuses,
            exclude_statuses=exclude_statuses,
        )

    # ---- 全量汇总 ----

    def build_summary(
        self,
        progresses: Optional[Sequence[SelfCheckProgress]] = None,
        *,
        clause_codes: Optional[Sequence[str]] = None,
        include_clauses: bool = True,
    ) -> ProgressSummary:
        data = progresses if progresses is not None else self._load_all()
        depts = self.list_dept_progress(data)
        risk = self.compute_risk_distribution(data)
        clauses: List[ClauseProgress] = []
        if include_clauses:
            clauses = self.list_clause_progress(data)
            if clause_codes is not None:
                wanted = {_normalize_dept(c) for c in clause_codes if _normalize_dept(c)}
                clauses = [c for c in clauses if c.clause_code in wanted]
        return ProgressSummary(
            depts=depts,
            risk=risk,
            clauses=clauses,
            generated_at=datetime.now().isoformat(timespec="seconds"),
        )

    def export_progress_summary(
        self,
        file_path: Union[str, Path],
        *,
        fmt: Optional[str] = None,
        clause_codes: Optional[Sequence[str]] = None,
        include_clauses: bool = True,
    ) -> Path:
        summary = self.build_summary(
            clause_codes=clause_codes,
            include_clauses=include_clauses,
        )
        return export_progress_summary(summary, file_path, fmt=fmt)


__all__ = [
    "DEFAULT_COMPLETED_STATUSES",
    "DEFAULT_EXCLUDED_OVERDUE_STATUSES",
    "DeptProgress",
    "RiskDistribution",
    "ClauseProgress",
    "OverdueItem",
    "ProgressSummary",
    "compute_dept_progress",
    "compute_risk_distribution",
    "compute_clause_progress",
    "get_overdue_items",
    "export_progress_summary",
    "ProgressTracker",
]

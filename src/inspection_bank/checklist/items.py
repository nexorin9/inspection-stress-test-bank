"""自查清单条目管理 — 把题库题目展开为可执行的自查条目。

核心 API
--------

- ``expand_to_checklist(question, dept, owner, risk_level)``：
  把一道题展开为一条 ``ChecklistItem``（含题干、判定标准、证据要求、责任部门、
  责任人、初始状态）。
- ``expand_to_checklist_batch(questions, dept, owner)``：批量展开（多个题目 →
  同一部门的多条条目）。
- ``list_checklist_items(filter_dict)``：按 ``{dept, status, risk_level,
  question_id, owner}`` 任意子集筛选。
- ``ChecklistManager``：上述能力的「持有 db_path」的高层包装，便于 CLI /
  dashboard 调用。

中式实务考量
-----------

- 责任部门名称规范化：自动 ``strip`` + 折叠多余空白，避免因手抖产生「医保办 」
  vs「医保办」两份条目。
- 状态机复用 ``ProgressStatus``，流转合法性由 ``SelfCheckProgress.can_transition_to``
  兜底，不合法跳变抛 ``ValueError``。
- 批量分配（``batch_assign``）支持「按部门 / 按风险等级 / 按题目」三种粒度的
  ``owner_dict`` 输入，便于医保办「一键把全科条目分给本科 3 位同事」式操作。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from inspection_bank.models.progress import (
    ALLOWED_TRANSITIONS,
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import (
    DBPathLike,
    ProgressDAO,
    QuestionDAO,
)
from inspection_bank.storage.db import init_db

# ---- 常量 ----

DEFAULT_DEPT = "医保办"
DEFAULT_OWNER = "未分配"
DEFAULT_RISK_LEVEL = RiskLevel.MEDIUM

# 内置的「条款分类 → 责任部门」兜底映射（被 build_default_assignment 使用）。
# 与 clause_catalog 的 category 字符串对齐。
ASSIGNMENT_DEFAULTS: Dict[str, str] = {
    "高值耗材类": "耗材管理委员会",
    "备案类": "医保办",
    "收费类": "财务科",
    "用药类": "药学部",
    "住院类": "医务科",
    "病历类": "病案室",
    "综合管理类": "信息科",
}

# 句内多余空白折叠（保留中文标点）
_WHITESPACE_RE = re.compile(r"[\t ]+")


# ---- 数据类 ----


@dataclass
class ChecklistItem:
    """一条自查条目 — 题目在某个责任部门下的实例化。

    与 ``SelfCheckProgress`` 的区别：
    - ``stem`` / ``judge_criteria`` / ``evidence_required`` / ``tags`` /
      ``clause_code`` / ``priority`` 这些题目侧字段在 ``ChecklistItem`` 上是
      冗余的，避免 dashboard / 报告「join 题目 + 进度」两次查询。
    - 写入 DB 时只持久化 ``SelfCheckProgress`` 字段（与 progress 表一一对应），
      题目侧字段通过 ``question_id`` 关联读出。
    """

    id: Optional[int] = None
    question_id: Optional[int] = None
    dept: str = DEFAULT_DEPT
    owner: str = DEFAULT_OWNER
    status: ProgressStatus = ProgressStatus.NOT_STARTED
    risk_level: RiskLevel = DEFAULT_RISK_LEVEL
    last_updated: Optional[datetime] = None
    note: str = ""

    # 题目侧冗余字段（不入 DB）
    clause_code: str = ""
    stem: str = ""
    judge_criteria: str = ""
    evidence_required: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    priority: QuestionPriority = QuestionPriority.MEDIUM

    def __post_init__(self) -> None:
        # 字符串归一化
        self.dept = _normalize_text(self.dept, default=DEFAULT_DEPT)
        self.owner = _normalize_text(self.owner, default=DEFAULT_OWNER)
        self.note = str(self.note or "")
        # 枚举兜底
        if not isinstance(self.status, ProgressStatus):
            self.status = ProgressStatus.coerce(self.status)
        if not isinstance(self.risk_level, RiskLevel):
            self.risk_level = RiskLevel.coerce(self.risk_level)
        if not isinstance(self.priority, QuestionPriority):
            self.priority = QuestionPriority.coerce(self.priority)
        # list 兜底
        if not isinstance(self.evidence_required, list):
            self.evidence_required = list(self.evidence_required or [])
        if not isinstance(self.tags, list):
            self.tags = list(self.tags or [])
        # last_updated ISO 字符串兼容
        if self.last_updated is not None and not isinstance(self.last_updated, datetime):
            s = str(self.last_updated).strip()
            if s:
                try:
                    self.last_updated = datetime.fromisoformat(s)
                except ValueError:
                    self.last_updated = None
            else:
                self.last_updated = None

    # ---- 序列化 ----

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "question_id": self.question_id,
            "dept": self.dept,
            "owner": self.owner,
            "status": self.status.value,
            "risk_level": self.risk_level.value,
            "last_updated": self.last_updated.isoformat() if self.last_updated else None,
            "note": self.note,
            "clause_code": self.clause_code,
            "stem": self.stem,
            "judge_criteria": self.judge_criteria,
            "evidence_required": list(self.evidence_required),
            "tags": list(self.tags),
            "priority": self.priority.value,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ChecklistItem":
        return cls(
            id=data.get("id"),
            question_id=data.get("question_id"),
            dept=str(data.get("dept", DEFAULT_DEPT)),
            owner=str(data.get("owner", DEFAULT_OWNER)),
            status=ProgressStatus.coerce(data.get("status", "not_started")),
            risk_level=RiskLevel.coerce(data.get("risk_level", "medium")),
            last_updated=data.get("last_updated"),
            note=str(data.get("note", "")),
            clause_code=str(data.get("clause_code", "")),
            stem=str(data.get("stem", "")),
            judge_criteria=str(data.get("judge_criteria", "")),
            evidence_required=list(data.get("evidence_required") or []),
            tags=list(data.get("tags") or []),
            priority=QuestionPriority.coerce(data.get("priority", "medium")),
        )

    # ---- 校验 / 状态机 ----

    def validate(self) -> List[str]:
        errors: List[str] = []
        if self.question_id is None or int(self.question_id or 0) <= 0:
            errors.append("question_id 必须为正整数")
        if not self.dept:
            errors.append("dept 不能为空")
        return errors

    def is_valid(self) -> bool:
        return len(self.validate()) == 0

    def can_transition_to(self, new_status: ProgressStatus) -> bool:
        return new_status in ALLOWED_TRANSITIONS.get(self.status, [])

    def to_progress(self) -> SelfCheckProgress:
        """把 ChecklistItem 投影为 SelfCheckProgress（用于 DB 写入）。"""
        return SelfCheckProgress(
            id=self.id,
            question_id=self.question_id,
            dept=self.dept,
            owner=self.owner,
            status=self.status,
            risk_level=self.risk_level,
            last_updated=self.last_updated,
            note=self.note,
        )

    @classmethod
    def from_progress(
        cls,
        progress: SelfCheckProgress,
        question: Optional[DrillQuestion] = None,
    ) -> "ChecklistItem":
        """把 DB 中的 SelfCheckProgress 反向提升为 ChecklistItem。

        若传入 ``question``，会自动填充题目侧冗余字段。
        """
        item = cls(
            id=progress.id,
            question_id=progress.question_id,
            dept=progress.dept,
            owner=progress.owner,
            status=progress.status,
            risk_level=progress.risk_level,
            last_updated=progress.last_updated,
            note=progress.note,
        )
        if question is not None:
            item.clause_code = question.clause_code
            item.stem = question.stem
            item.judge_criteria = question.judge_criteria
            item.evidence_required = list(question.evidence_required or [])
            item.tags = list(question.tags or [])
            item.priority = question.priority
        return item


@dataclass
class ExpandResult:
    """expand_to_checklist 批量展开的结果汇总。"""

    items: List[ChecklistItem] = field(default_factory=list)
    inserted: int = 0
    skipped: int = 0
    failed: int = 0
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "items": [it.to_dict() for it in self.items],
            "inserted": self.inserted,
            "skipped": self.skipped,
            "failed": self.failed,
            "errors": list(self.errors),
            "total": len(self.items),
        }

    @property
    def total(self) -> int:
        return len(self.items)


@dataclass
class BatchAssignResult:
    """batch_assign 批量分配责任人的结果汇总。"""

    updated: int = 0
    skipped: int = 0
    failed: int = 0
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "updated": self.updated,
            "skipped": self.skipped,
            "failed": self.failed,
            "errors": list(self.errors),
            "total": self.updated + self.skipped + self.failed,
        }

    @property
    def total(self) -> int:
        return self.updated + self.skipped + self.failed


# ---- 纯函数（便于测试 & 复用） ----


def _normalize_text(value: Any, default: str = "") -> str:
    """strip + 折叠多余空白；空值返 default。"""
    if value is None:
        return default
    s = str(value).strip()
    if not s:
        return default
    return _WHITESPACE_RE.sub(" ", s)


def _normalize_owner_dict(owner_dict: Mapping[Any, Any]) -> Dict[str, str]:
    """把 owner_dict 归一化：键 = dept（归一化后），值 = owner。"""
    out: Dict[str, str] = {}
    for k, v in (owner_dict or {}).items():
        if k is None:
            continue
        dept = _normalize_text(k, default="")
        if not dept:
            continue
        owner = _normalize_text(v, default=DEFAULT_OWNER)
        out[dept] = owner or DEFAULT_OWNER
    return out


def _priority_to_risk_level(priority: Any) -> RiskLevel:
    """由题目 priority 推断条目初始 risk_level。"""
    p = QuestionPriority.coerce(priority) if not isinstance(priority, QuestionPriority) else priority
    if p == QuestionPriority.HIGH:
        return RiskLevel.HIGH
    if p == QuestionPriority.LOW:
        return RiskLevel.LOW
    return RiskLevel.MEDIUM


def normalize_filter(
    filter_dict: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """把 list_checklist_items 的 filter_dict 归一化。

    支持键：``dept`` / ``status`` / ``risk_level`` / ``question_id`` / ``owner``。
    空值（None / 空字符串）会被剔除，避免生成无意义的 WHERE 条件。
    """
    out: Dict[str, Any] = {}
    if not filter_dict:
        return out
    for key in ("dept", "status", "risk_level", "question_id", "owner"):
        if key not in filter_dict:
            continue
        v = filter_dict[key]
        if v is None or v == "":
            continue
        if key == "question_id":
            try:
                v = int(v)
                if v <= 0:
                    continue
            except (TypeError, ValueError):
                continue
        out[key] = v
    return out


def build_default_assignment(questions: Iterable[DrillQuestion]) -> Dict[str, str]:
    """根据题目的 clause_code 推断责任部门映射。

    简化策略：题目本身不带 category 字段；此处用 ``clause_code`` 前缀
    （如 ``HIGH_VALUE_MATERIAL_*`` → 高值耗材类 → 耗材管理委员会）匹配。
    """
    out: Dict[str, str] = {}
    for q in questions or []:
        code = (q.clause_code or "").upper()
        dept = DEFAULT_DEPT
        if "HIGH_VALUE_MATERIAL" in code or "MATERIAL" in code:
            dept = ASSIGNMENT_DEFAULTS["高值耗材类"]
        elif "SPECIAL_DISEASE" in code or "REG" in code:
            dept = ASSIGNMENT_DEFAULTS["备案类"]
        elif "BILLING" in code or "SWAP" in code or "CATALOG" in code:
            dept = ASSIGNMENT_DEFAULTS["收费类"]
        elif "DRUG" in code:
            dept = ASSIGNMENT_DEFAULTS["用药类"]
        elif "HOSP" in code or "STAY" in code:
            dept = ASSIGNMENT_DEFAULTS["住院类"]
        elif "RECORD" in code:
            dept = ASSIGNMENT_DEFAULTS["病历类"]
        else:
            dept = ASSIGNMENT_DEFAULTS["综合管理类"]
        out[code or f"Q{q.id}"] = dept
    return out


def expand_to_checklist(
    question: DrillQuestion,
    dept: str,
    owner: str = DEFAULT_OWNER,
    risk_level: Optional[RiskLevel] = None,
    *,
    initial_status: ProgressStatus = ProgressStatus.NOT_STARTED,
    note: str = "",
    persist_to_db: bool = False,
    db_path: Optional[DBPathLike] = None,
    progress_dao: Optional[ProgressDAO] = None,
) -> ChecklistItem:
    """把一道题展开为一条 ``ChecklistItem``。

    参数
    ----
    question : DrillQuestion
        题库中的原始题目（必填，question_id 取自 ``question.id``）。
    dept : str
        责任部门名称（自动 strip + 折叠空白）。
    owner : str
        责任人姓名 / 工号（默认 ``"未分配"``）。
    risk_level : RiskLevel | None
        风险等级；``None`` 时由题目 ``priority`` 推断（high→HIGH, medium→MEDIUM,
        low→LOW）。
    initial_status : ProgressStatus
        初始状态，默认 ``NOT_STARTED``。
    note : str
        备注，默认空字符串。
    persist_to_db : bool
        是否写入 DB（``True`` 时需同时提供 ``db_path`` 或 ``progress_dao``）。
    db_path : DBPathLike | None
        SQLite 数据库路径，仅 ``persist_to_db=True`` 时生效。
    progress_dao : ProgressDAO | None
        复用注入的 DAO；默认新建。

    返回
    ----
    ChecklistItem
        展开后的条目（``persist_to_db=True`` 时 ``id`` 字段已被 DB 回填）。
    """
    if not isinstance(question, DrillQuestion):
        raise TypeError(f"question 必须是 DrillQuestion 实例，得到 {type(question).__name__}")

    dept_n = _normalize_text(dept, default=DEFAULT_DEPT)
    owner_n = _normalize_text(owner, default=DEFAULT_OWNER)
    rl = risk_level if risk_level is not None else _priority_to_risk_level(question.priority)
    if not isinstance(rl, RiskLevel):
        rl = RiskLevel.coerce(rl)
    initial = initial_status if isinstance(initial_status, ProgressStatus) else ProgressStatus.coerce(initial_status)

    item = ChecklistItem(
        question_id=question.id,
        dept=dept_n,
        owner=owner_n,
        status=initial,
        risk_level=rl,
        last_updated=None,
        note=str(note or ""),
        clause_code=question.clause_code,
        stem=question.stem,
        judge_criteria=question.judge_criteria,
        evidence_required=list(question.evidence_required or []),
        tags=list(question.tags or []),
        priority=question.priority,
    )
    if not item.is_valid():
        raise ValueError(f"ChecklistItem 不合法: {item.validate()}")

    if persist_to_db:
        if db_path is None and progress_dao is None:
            raise ValueError("persist_to_db=True 时必须提供 db_path 或 progress_dao")
        dao = progress_dao or ProgressDAO()
        path = db_path
        new_id = dao.upsert(path or "", item.to_progress(), match_fields=("question_id", "dept"))
        item.id = new_id
    return item


def expand_to_checklist_batch(
    questions: Sequence[DrillQuestion],
    dept: str,
    owner: str = DEFAULT_OWNER,
    risk_level: Optional[RiskLevel] = None,
    *,
    initial_status: ProgressStatus = ProgressStatus.NOT_STARTED,
    note: str = "",
    persist_to_db: bool = False,
    db_path: Optional[DBPathLike] = None,
    progress_dao: Optional[ProgressDAO] = None,
    on_error: str = "continue",
) -> ExpandResult:
    """批量展开题目为自查条目。

    ``on_error`` 控制单条失败时的行为：
    - ``"continue"``（默认）：写入 ``result.errors``，继续后续条目。
    - ``"raise"``：立即抛 ``ValueError`` / ``TypeError``。
    """
    if on_error not in ("continue", "raise"):
        raise ValueError(f"on_error 必须是 'continue' 或 'raise'，得到 {on_error!r}")

    result = ExpandResult()
    dept_n = _normalize_text(dept, default=DEFAULT_DEPT)
    owner_n = _normalize_text(owner, default=DEFAULT_OWNER)
    for idx, q in enumerate(questions or []):
        if not isinstance(q, DrillQuestion):
            msg = f"第 {idx} 条 question 必须是 DrillQuestion 实例，得到 {type(q).__name__}"
            if on_error == "raise":
                raise TypeError(msg)
            result.failed += 1
            result.errors.append(msg)
            continue
        if q.id is None or int(q.id or 0) <= 0:
            msg = f"第 {idx} 条 question 缺少 id（id={q.id}），无法展开"
            if on_error == "raise":
                raise ValueError(msg)
            result.failed += 1
            result.errors.append(msg)
            continue
        try:
            item = expand_to_checklist(
                q,
                dept=dept_n,
                owner=owner_n,
                risk_level=risk_level,
                initial_status=initial_status,
                note=note,
                persist_to_db=persist_to_db,
                db_path=db_path,
                progress_dao=progress_dao,
            )
        except (TypeError, ValueError) as exc:
            if on_error == "raise":
                raise
            result.failed += 1
            result.errors.append(str(exc))
            continue
        result.items.append(item)
        result.inserted += 1
    return result


def list_checklist_items(
    db_path: DBPathLike,
    filter_dict: Optional[Mapping[str, Any]] = None,
    *,
    enrich_with_questions: bool = True,
    progress_dao: Optional[ProgressDAO] = None,
    question_dao: Optional[QuestionDAO] = None,
) -> List[ChecklistItem]:
    """按多条件筛选自查条目。

    ``filter_dict`` 支持：
    - ``dept``: 责任部门（精确匹配）
    - ``status``: 状态（ProgressStatus 或字符串）
    - ``risk_level``: 风险等级（RiskLevel 或字符串）
    - ``question_id``: 题目 id
    - ``owner``: 责任人（精确匹配）

    ``enrich_with_questions=True`` 时会自动 join 题库，把题目侧字段
    （``clause_code`` / ``stem`` / ``judge_criteria`` / ``evidence_required`` /
    ``tags`` / ``priority``）填进 ``ChecklistItem``，便于 dashboard 展示。
    """
    norm = normalize_filter(filter_dict)
    dao = progress_dao or ProgressDAO()
    progress_list = dao.list(
        db_path,
        dept=norm.get("dept"),
        status=norm.get("status"),
        risk_level=norm.get("risk_level"),
        question_id=norm.get("question_id"),
    )
    if "owner" in norm:
        owner = norm["owner"]
        progress_list = [p for p in progress_list if p.owner == owner]

    if not enrich_with_questions:
        return [ChecklistItem.from_progress(p) for p in progress_list]

    # join 题库（一次拉所有 question）
    q_dao = question_dao or QuestionDAO()
    qid_set = {p.question_id for p in progress_list if p.question_id is not None}
    question_map: Dict[int, DrillQuestion] = {}
    for qid in qid_set:
        q = q_dao.get(db_path, int(qid))
        if q is not None:
            question_map[int(qid)] = q

    items: List[ChecklistItem] = []
    for p in progress_list:
        q = question_map.get(int(p.question_id)) if p.question_id is not None else None
        items.append(ChecklistItem.from_progress(p, question=q))
    return items


def checklist_items_from_dicts(items: Sequence[Mapping[str, Any]]) -> List[ChecklistItem]:
    """把 dict 列表批量转 ChecklistItem（过滤非法项）。"""
    out: List[ChecklistItem] = []
    for raw in items or []:
        if not isinstance(raw, Mapping):
            continue
        try:
            out.append(ChecklistItem.from_dict(raw))
        except (TypeError, ValueError):
            continue
    return out


# ---- 主类 ----


class ChecklistManager:
    """自查清单条目的高层包装 — 把 ``expand_to_checklist`` / ``list_checklist_items``
    / ``mark_item_status`` / ``batch_assign`` 等 API 与 db_path 绑定。

    构造参数
    --------
    db_path : DBPathLike
        SQLite 数据库路径。
    progress_dao : ProgressDAO | None
        复用注入（便于测试 mock）。
    question_dao : QuestionDAO | None
        复用注入。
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

    # ---- 展开 ----

    def expand_to_checklist(
        self,
        question: DrillQuestion,
        dept: str,
        owner: str = DEFAULT_OWNER,
        risk_level: Optional[RiskLevel] = None,
        *,
        initial_status: ProgressStatus = ProgressStatus.NOT_STARTED,
        note: str = "",
    ) -> ChecklistItem:
        """把一道题展开为一条自查条目并写入 DB。"""
        return expand_to_checklist(
            question,
            dept=dept,
            owner=owner,
            risk_level=risk_level,
            initial_status=initial_status,
            note=note,
            persist_to_db=True,
            db_path=self.db_path,
            progress_dao=self._progress_dao,
        )

    def expand_to_checklist_batch(
        self,
        questions: Sequence[DrillQuestion],
        dept: str,
        owner: str = DEFAULT_OWNER,
        risk_level: Optional[RiskLevel] = None,
        *,
        initial_status: ProgressStatus = ProgressStatus.NOT_STARTED,
        note: str = "",
        on_error: str = "continue",
    ) -> ExpandResult:
        """批量展开为自查条目并写入 DB（按 ``(question_id, dept)`` upsert 幂等）。"""
        return expand_to_checklist_batch(
            questions,
            dept=dept,
            owner=owner,
            risk_level=risk_level,
            initial_status=initial_status,
            note=note,
            persist_to_db=True,
            db_path=self.db_path,
            progress_dao=self._progress_dao,
            on_error=on_error,
        )

    # ---- 列表 ----

    def list_items(
        self,
        filter_dict: Optional[Mapping[str, Any]] = None,
        *,
        enrich_with_questions: bool = True,
    ) -> List[ChecklistItem]:
        return list_checklist_items(
            self.db_path,
            filter_dict=filter_dict,
            enrich_with_questions=enrich_with_questions,
            progress_dao=self._progress_dao,
            question_dao=self._question_dao,
        )

    def get_item(self, item_id: int) -> Optional[ChecklistItem]:
        p = self._progress_dao.get(self.db_path, int(item_id))
        if p is None:
            return None
        q = self._question_dao.get(self.db_path, int(p.question_id)) if p.question_id else None
        return ChecklistItem.from_progress(p, question=q)

    # ---- 状态更新 ----

    def mark_item_status(
        self,
        item_id: int,
        status: Union[str, ProgressStatus],
        note: Optional[str] = None,
        *,
        risk_level: Optional[Union[str, RiskLevel]] = None,
        owner: Optional[str] = None,
        enforce_transition: bool = True,
    ) -> ChecklistItem:
        """更新条目状态，自动 last_updated。

        参数
        ----
        item_id : int
            待更新的条目 id。
        status : str | ProgressStatus
            新状态。
        note : str | None
            新备注；``None`` 表示不更新。
        risk_level : str | RiskLevel | None
            新风险等级；``None`` 表示不更新。
        owner : str | None
            新责任人；``None`` 表示不更新。
        enforce_transition : bool
            是否强制状态机校验（默认 True）。不合法跳变会抛 ``ValueError``。

        返回
        ----
        ChecklistItem
            更新后的条目（含最新 DB 字段 + 题库冗余字段）。

        抛出
        ----
        ValueError
            - ``item_id`` 非法
            - ``status`` 非法
            - ``enforce_transition=True`` 且状态机不合法
            - 目标条目不存在
        """
        try:
            iid = int(item_id)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"item_id 必须是整数，得到 {item_id!r}") from exc
        if iid <= 0:
            raise ValueError(f"item_id 必须为正整数，得到 {iid}")

        new_status = status if isinstance(status, ProgressStatus) else ProgressStatus.coerce(status)
        if enforce_transition:
            existing = self._progress_dao.get(self.db_path, iid)
            if existing is None:
                raise ValueError(f"条目 id={iid} 不存在")
            if not existing.can_transition_to(new_status):
                raise ValueError(
                    f"状态机不允许从 {existing.status.value} 跳变到 {new_status.value}"
                )

        # 优先通过 update 走 DB，避免覆盖其他字段
        kwargs: Dict[str, Any] = {"status": new_status, "last_updated": datetime.now()}
        if note is not None:
            kwargs["note"] = str(note)
        if risk_level is not None:
            kwargs["risk_level"] = (
                risk_level if isinstance(risk_level, RiskLevel) else RiskLevel.coerce(risk_level)
            )
        if owner is not None:
            kwargs["owner"] = _normalize_text(owner, default=DEFAULT_OWNER)
        ok = self._progress_dao.update(self.db_path, iid, **kwargs)
        if not ok:
            raise ValueError(f"条目 id={iid} 更新失败（DB rowcount=0）")

        # 重新读出
        refreshed = self.get_item(iid)
        if refreshed is None:
            raise ValueError(f"条目 id={iid} 更新后无法读出")
        return refreshed

    # ---- 批量分配 ----

    def batch_assign(
        self,
        items: Sequence[Union[ChecklistItem, int]],
        owner_dict: Optional[Mapping[Any, Any]] = None,
        default_owner: str = DEFAULT_OWNER,
    ) -> BatchAssignResult:
        """批量分配责任人。

        参数
        ----
        items : Sequence[ChecklistItem | int]
            待分配条目；接受 ``ChecklistItem`` 列表或 ``item_id`` 列表。
        owner_dict : Mapping | None
            部门 → 责任人 映射。命中时使用映射值；未命中时使用 ``default_owner``。
        default_owner : str
            ``owner_dict`` 未命中部门时的兜底责任人（默认 ``"未分配"``）。

        返回
        ----
        BatchAssignResult
            ``updated`` / ``skipped`` / ``failed`` / ``errors`` 累计结果。

        说明
        ----
        - 已被取消或已整改的条目会被自动 ``skipped``，避免覆盖历史结论。
        - 单条更新失败写入 ``errors`` 但不中断后续条目。
        """
        result = BatchAssignResult()
        owner_map = _normalize_owner_dict(owner_dict or {})
        default_owner_n = _normalize_text(default_owner, default=DEFAULT_OWNER)

        # 把 ChecklistItem / int 统一归一化为 item_id + dept
        normalized: List[Tuple[int, str]] = []
        for idx, it in enumerate(items or []):
            if isinstance(it, ChecklistItem):
                if it.id is None or int(it.id) <= 0:
                    result.failed += 1
                    result.errors.append(f"第 {idx} 条 ChecklistItem 缺少 id，跳过")
                    continue
                normalized.append((int(it.id), it.dept))
            elif isinstance(it, int):
                if it <= 0:
                    result.failed += 1
                    result.errors.append(f"第 {idx} 条 item_id 非法（{it}），跳过")
                    continue
                normalized.append((it, ""))
            else:
                result.failed += 1
                result.errors.append(
                    f"第 {idx} 条 item 必须是 ChecklistItem 或 int，得到 {type(it).__name__}"
                )
                continue

        for iid, dept_hint in normalized:
            existing = self._progress_dao.get(self.db_path, iid)
            if existing is None:
                result.failed += 1
                result.errors.append(f"条目 id={iid} 不存在，跳过")
                continue
            if existing.status in (ProgressStatus.REMEDIATED,):
                result.skipped += 1
                continue
            dept = dept_hint or existing.dept
            owner = owner_map.get(dept, default_owner_n)
            owner = _normalize_text(owner, default=default_owner_n) or default_owner_n
            ok = self._progress_dao.update(
                self.db_path,
                iid,
                owner=owner,
                last_updated=datetime.now(),
            )
            if ok:
                result.updated += 1
            else:
                result.failed += 1
                result.errors.append(f"条目 id={iid} 更新失败")
        return result

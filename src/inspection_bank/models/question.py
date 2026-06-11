"""题库数据模型 — 把「被通报条款 + 证据点」转化为压力测试题目。

设计原则：
- 一题对应一条被通报条款 + 多个证据点（evidence_required 列表）。
- priority 由频率统计器根据条款频次 / 严重度自动赋值（high/medium/low）。
- 演练答题时通过 tags 过滤（如"高值耗材" / "收费" / "特病备案"）。
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional


class QuestionPriority(str, Enum):
    """题目优先级 — 依据条款频次与严重度自动判定。"""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"

    @classmethod
    def coerce(cls, value: Any) -> "QuestionPriority":
        if isinstance(value, cls):
            return value
        s = str(value or "").strip().lower()
        for p in cls:
            if p.value == s:
                return p
        return cls.MEDIUM


@dataclass
class DrillQuestion:
    """一道压力测试题目。

    字段含义：
    - id: 自增主键，None 表示尚未入库
    - clause_code: 关联的条款编码
    - stem: 题干（中文，一句话陈述）
    - judge_criteria: 判定标准（人工核对时的依据）
    - evidence_required: 需要自证的证据点名称列表
    - tags: 标签（用于检索 / 分类，如"高值耗材" / "收费" / "分解住院"）
    - priority: 优先级（high / medium / low）
    - created_at: 创建时间
    """

    id: Optional[int] = None
    clause_code: str = ""
    stem: str = ""
    judge_criteria: str = ""
    evidence_required: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    priority: QuestionPriority = QuestionPriority.MEDIUM
    created_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        # 兼容构造时直接传 ISO 字符串的场景
        if self.created_at is not None and not isinstance(self.created_at, datetime):
            s = str(self.created_at).strip()
            if s:
                try:
                    self.created_at = datetime.fromisoformat(s)
                except ValueError:
                    self.created_at = None
            else:
                self.created_at = None
        if not isinstance(self.priority, QuestionPriority):
            self.priority = QuestionPriority.coerce(self.priority)

    # ---- 序列化 ----

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["priority"] = self.priority.value
        if self.created_at is not None:
            d["created_at"] = self.created_at.isoformat()
        else:
            d["created_at"] = ""
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DrillQuestion":
        created_raw = data.get("created_at")
        created: Optional[datetime] = None
        if isinstance(created_raw, datetime):
            created = created_raw
        elif isinstance(created_raw, str) and created_raw.strip():
            try:
                created = datetime.fromisoformat(created_raw)
            except ValueError:
                created = None
        return cls(
            id=data.get("id"),
            clause_code=str(data.get("clause_code", "")).strip(),
            stem=str(data.get("stem", "")).strip(),
            judge_criteria=str(data.get("judge_criteria", "")).strip(),
            evidence_required=list(data.get("evidence_required", []) or []),
            tags=list(data.get("tags", []) or []),
            priority=QuestionPriority.coerce(data.get("priority", "medium")),
            created_at=created,
        )

    # ---- 校验 ----

    def validate(self) -> List[str]:
        errors: List[str] = []
        if not self.clause_code:
            errors.append("clause_code 不能为空")
        if not self.stem:
            errors.append("stem 不能为空")
        if not self.judge_criteria:
            errors.append("judge_criteria 不能为空")
        if not self.evidence_required:
            errors.append("evidence_required 至少包含 1 条")
        return errors

    def is_valid(self) -> bool:
        return len(self.validate()) == 0

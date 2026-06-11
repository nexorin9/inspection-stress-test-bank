"""自查进度数据模型 — 题目 → 自查条目 → 部门 / 责任人 / 状态。

设计原则：
- status 流转：not_started → in_progress → self_checked → (risk → remediated)
  - not_started: 尚未分配或未启动
  - in_progress: 已分配，正在准备证据
  - self_checked: 自查通过，待复核
  - risk: 自查发现风险，需整改
  - remediated: 已整改 / 风险闭环
- risk_level 评估条目本身的风险等级（high/medium/low），与 status 正交：
  - 同一 status 下可分高/中/低风险，priority 由题目 priority + 风险综合判定。
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional


class ProgressStatus(str, Enum):
    """自查条目状态。"""

    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    SELF_CHECKED = "self_checked"
    RISK = "risk"
    REMEDIATED = "remediated"

    @classmethod
    def coerce(cls, value: Any) -> "ProgressStatus":
        if isinstance(value, cls):
            return value
        s = str(value or "").strip().lower()
        for st in cls:
            if st.value == s:
                return st
        return cls.NOT_STARTED


class RiskLevel(str, Enum):
    """风险等级 — 与状态正交，用于自查看板排序。"""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"

    @classmethod
    def coerce(cls, value: Any) -> "RiskLevel":
        if isinstance(value, cls):
            return value
        s = str(value or "").strip().lower()
        for r in cls:
            if r.value == s:
                return r
        return cls.MEDIUM


# 合法状态流转：用于校验 update 时是否可跳变
ALLOWED_TRANSITIONS: Dict[ProgressStatus, List[ProgressStatus]] = {
    ProgressStatus.NOT_STARTED: [ProgressStatus.IN_PROGRESS, ProgressStatus.RISK],
    ProgressStatus.IN_PROGRESS: [
        ProgressStatus.SELF_CHECKED,
        ProgressStatus.RISK,
        ProgressStatus.NOT_STARTED,
    ],
    ProgressStatus.SELF_CHECKED: [
        ProgressStatus.REMEDIATED,
        ProgressStatus.RISK,
        ProgressStatus.IN_PROGRESS,
    ],
    ProgressStatus.RISK: [ProgressStatus.REMEDIATED, ProgressStatus.IN_PROGRESS],
    ProgressStatus.REMEDIATED: [ProgressStatus.IN_PROGRESS, ProgressStatus.RISK],
}


@dataclass
class SelfCheckProgress:
    """一条自查进度。

    字段含义：
    - id: 自增主键
    - question_id: 关联的题目 id
    - dept: 责任科室（如"医保办" / "信息科" / "心内科"）
    - owner: 责任人姓名 / 工号
    - status: 当前状态
    - risk_level: 风险等级
    - last_updated: 最近一次更新时间
    - note: 备注（风险描述 / 整改记录）
    """

    id: Optional[int] = None
    question_id: Optional[int] = None
    dept: str = ""
    owner: str = ""
    status: ProgressStatus = ProgressStatus.NOT_STARTED
    risk_level: RiskLevel = RiskLevel.MEDIUM
    last_updated: Optional[datetime] = None
    note: str = ""

    def __post_init__(self) -> None:
        # 兼容构造时直接传 ISO 字符串的场景
        if self.last_updated is not None and not isinstance(self.last_updated, datetime):
            s = str(self.last_updated).strip()
            if s:
                try:
                    self.last_updated = datetime.fromisoformat(s)
                except ValueError:
                    self.last_updated = None
            else:
                self.last_updated = None
        # 枚举值兜底
        if not isinstance(self.status, ProgressStatus):
            self.status = ProgressStatus.coerce(self.status)
        if not isinstance(self.risk_level, RiskLevel):
            self.risk_level = RiskLevel.coerce(self.risk_level)

    # ---- 序列化 ----

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        d["risk_level"] = self.risk_level.value
        if self.last_updated is not None:
            d["last_updated"] = self.last_updated.isoformat()
        else:
            d["last_updated"] = ""
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SelfCheckProgress":
        updated_raw = data.get("last_updated")
        updated: Optional[datetime] = None
        if isinstance(updated_raw, datetime):
            updated = updated_raw
        elif isinstance(updated_raw, str) and updated_raw.strip():
            try:
                updated = datetime.fromisoformat(updated_raw)
            except ValueError:
                updated = None
        return cls(
            id=data.get("id"),
            question_id=data.get("question_id"),
            dept=str(data.get("dept", "")).strip(),
            owner=str(data.get("owner", "")).strip(),
            status=ProgressStatus.coerce(data.get("status", "not_started")),
            risk_level=RiskLevel.coerce(data.get("risk_level", "medium")),
            last_updated=updated,
            note=str(data.get("note", "")),
        )

    # ---- 校验 ----

    def validate(self) -> List[str]:
        errors: List[str] = []
        if self.question_id is None:
            errors.append("question_id 不能为空")
        if not self.dept:
            errors.append("dept 不能为空")
        return errors

    def is_valid(self) -> bool:
        return len(self.validate()) == 0

    # ---- 状态流转 ----

    def can_transition_to(self, new_status: ProgressStatus) -> bool:
        allowed = ALLOWED_TRANSITIONS.get(self.status, [])
        return new_status in allowed

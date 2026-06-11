"""证据点数据模型 — 题库条目对应的「院内需要自证的证据点」。

设计原则：
- 一条证据点归属于一道题目（question_id）。
- evidence_type 区分四大类：
  - document: 纸质 / 电子档案（病历 / 处方 / 备案表 / 知情同意书）
  - system_log: 系统日志（HIS / LIS / 电子病历 / 医保结算系统后台记录）
  - interview: 访谈记录（科室晨会 / 交班 / 询问笔录）
  - sample: 抽样核查（盘点 / 比对 / 现场抽查）
- owner_role 标注责任角色（医保办 / 医务科 / 信息科 / 临床科室主任 / 护士长 等）。
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Dict, List, Optional


class EvidenceType(str, Enum):
    """证据类型 — 飞检现场取证的四大类别。"""

    DOCUMENT = "document"
    SYSTEM_LOG = "system_log"
    INTERVIEW = "interview"
    SAMPLE = "sample"

    @classmethod
    def coerce(cls, value: Any) -> "EvidenceType":
        if isinstance(value, cls):
            return value
        s = str(value or "").strip().lower()
        for t in cls:
            if t.value == s:
                return t
        return cls.DOCUMENT


@dataclass
class EvidencePoint:
    """一条证据点。

    字段含义：
    - id: 自增主键
    - question_id: 关联的题目 id
    - name: 证据点简称（如"高值耗材使用登记表"）
    - description: 一句话说明（什么场景下需要 / 怎么取证）
    - evidence_type: 证据类型（document / system_log / interview / sample）
    - owner_role: 责任角色（医保办 / 医务科 / 信息科 / 临床科室 等）
    """

    id: Optional[int] = None
    question_id: Optional[int] = None
    name: str = ""
    description: str = ""
    evidence_type: EvidenceType = EvidenceType.DOCUMENT
    owner_role: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.evidence_type, EvidenceType):
            self.evidence_type = EvidenceType.coerce(self.evidence_type)

    # ---- 序列化 ----

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["evidence_type"] = self.evidence_type.value
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EvidencePoint":
        return cls(
            id=data.get("id"),
            question_id=data.get("question_id"),
            name=str(data.get("name", "")).strip(),
            description=str(data.get("description", "")).strip(),
            evidence_type=EvidenceType.coerce(data.get("evidence_type", "document")),
            owner_role=str(data.get("owner_role", "")).strip(),
        )

    # ---- 校验 ----

    def validate(self) -> List[str]:
        errors: List[str] = []
        if not self.name:
            errors.append("name 不能为空")
        if not self.description:
            errors.append("description 不能为空")
        if self.question_id is None:
            errors.append("question_id 不能为空")
        return errors

    def is_valid(self) -> bool:
        return len(self.validate()) == 0

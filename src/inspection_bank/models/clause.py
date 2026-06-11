"""条款数据模型 — 医保飞检被通报条款的归一化表示。

设计原则：
- 一份条款字典（见 clause_catalog.py）覆盖 TOP-N 常见被通报条款。
- level 区分国家 / 省 / 市三级，统计时按级别加权。
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Dict, List, Optional


class ClauseLevel(str, Enum):
    """条款级别 — 国家级 > 省级 > 市级，统计时按级别加权。"""

    NATIONAL = "national"
    PROVINCIAL = "provincial"
    MUNICIPAL = "municipal"

    @classmethod
    def coerce(cls, value: Any) -> "ClauseLevel":
        if isinstance(value, cls):
            return value
        s = str(value or "").strip().lower()
        for lvl in cls:
            if lvl.value == s:
                return lvl
        return cls.NATIONAL


@dataclass
class RegulationClause:
    """一条归一化的医保飞检被通报条款。

    字段含义：
    - code: 条款唯一编码（如 HIGH_VALUE_MATERIAL_REG-001）
    - level: 条款级别（national / provincial / municipal）
    - category: 类别（高值耗材类 / 备案类 / 收费类 / 用药类 / 住院类 / 病历类 等）
    - name: 条款简称（中文，便于医保办看懂）
    - description: 一句话中文描述
    - source_url: 条款来源链接（法规原文 / 公开通报 / 内部规定）
    """

    code: str
    name: str
    category: str = ""
    level: ClauseLevel = ClauseLevel.NATIONAL
    description: str = ""
    source_url: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.level, ClauseLevel):
            self.level = ClauseLevel.coerce(self.level)

    # ---- 序列化 ----

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["level"] = self.level.value
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RegulationClause":
        return cls(
            code=str(data.get("code", "")).strip(),
            name=str(data.get("name", "")).strip(),
            category=str(data.get("category", "")).strip(),
            level=ClauseLevel.coerce(data.get("level", "national")),
            description=str(data.get("description", "")).strip(),
            source_url=str(data.get("source_url", "")).strip(),
        )

    # ---- 校验 ----

    def validate(self) -> List[str]:
        errors: List[str] = []
        if not self.code:
            errors.append("code 不能为空")
        if not self.name:
            errors.append("name 不能为空")
        return errors

    def is_valid(self) -> bool:
        return len(self.validate()) == 0

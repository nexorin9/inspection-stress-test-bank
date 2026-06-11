"""通报数据模型 — 医保飞检公开通报的内部表示。

设计原则：
- 用 dataclass 而非 ORM，跨模块（采集 / 蒸馏 / 报告）传递不依赖 SQLAlchemy。
- to_dict / from_dict 用于 JSON 序列化与 SQLite 存储。
- 字段命名贴近中式实务用语（通报 / 条款命中），便于医保办、信息科同事看懂。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from datetime import date, datetime
from typing import Any, Dict, List, Optional

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
URL_RE = re.compile(r"^https?://[^\s]+$")


def _coerce_date(value: Any) -> Optional[date]:
    """把字符串 / date / datetime 统一成 date，非法返回 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        # 兼容 "YYYY-MM-DD" 与 "YYYY-MM-DDTHH:MM:SS"
        for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
    return None


@dataclass
class ClauseHit:
    """通报中命中的条款 — 用于保留 LLM 抽取结果与原句引用。"""

    code: str
    matched_text: str = ""
    confidence: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ClauseHit":
        return cls(
            code=str(data.get("code", "")).strip(),
            matched_text=str(data.get("matched_text", "")),
            confidence=float(data.get("confidence", 0.0) or 0.0),
        )


@dataclass
class InspectionNotice:
    """一条医保飞检公开通报的内部表示。

    字段含义贴合医保办日常工作语境：
    - source: 通报来源（国家医保局 / 省医保局 / 市医保局 / 公开新闻 / 其他）
    - region: 通报所涉地区（被通报的医院所在地 / 省份）
    - publish_date: 通报发布日期
    - title / content: 通报标题与正文
    - url: 通报原文链接
    - clause_hits: 被通报条款的抽取结果（由 LLM / 规则引擎填充，可为空列表）
    """

    id: Optional[int] = None
    source: str = ""
    region: str = ""
    publish_date: Optional[date] = None
    title: str = ""
    content: str = ""
    url: str = ""
    clause_hits: List[ClauseHit] = field(default_factory=list)

    def __post_init__(self) -> None:
        # 兼容构造时直接传 ISO 字符串的场景（如 JSON 解析后）
        if not isinstance(self.publish_date, date) or isinstance(self.publish_date, datetime):
            self.publish_date = _coerce_date(self.publish_date)

    # ---- 序列化 ----

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        # date 转 ISO 字符串，便于 JSON 序列化
        if self.publish_date is not None:
            d["publish_date"] = self.publish_date.isoformat()
        else:
            d["publish_date"] = ""
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "InspectionNotice":
        hits_raw = data.get("clause_hits", []) or []
        hits = [ClauseHit.from_dict(h) if isinstance(h, dict) else h for h in hits_raw]
        return cls(
            id=data.get("id"),
            source=str(data.get("source", "")).strip(),
            region=str(data.get("region", "")).strip(),
            publish_date=_coerce_date(data.get("publish_date")),
            title=str(data.get("title", "")).strip(),
            content=str(data.get("content", "")),
            url=str(data.get("url", "")).strip(),
            clause_hits=hits,
        )

    # ---- 校验 ----

    def validate(self) -> List[str]:
        """返回错误信息列表；空列表表示通过。"""
        errors: List[str] = []
        if not self.title:
            errors.append("title 不能为空")
        if not self.content:
            errors.append("content 不能为空")
        if self.publish_date is None:
            errors.append("publish_date 缺失或格式不合法（应为 YYYY-MM-DD）")
        if self.url and not URL_RE.match(self.url):
            errors.append(f"url 格式不合法: {self.url!r}")
        if not self.source:
            errors.append("source 不能为空（国家医保局 / 省医保局 / 市医保局 等）")
        return errors

    def is_valid(self) -> bool:
        return len(self.validate()) == 0

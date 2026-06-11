"""题库—通报双向链接数据模型。

设计要点
--------

- 一条链接记录 ``QuestionNoticeLink`` 表示「一道题（``question_id``）来源于一条
  通报（``notice_id``）」，是 **多对多** 关系（同一道题可能由多条通报衍生）。
- DB 层在 ``(question_id, notice_id)`` 上加了 ``UNIQUE`` 约束，避免重复链接。
- ``matched_text`` 字段保留 LLM 抽取时引用的「原句」，便于人工溯源核对；
  允许为空（如人工手动建立关联时不带原句）。
- ``created_at`` 用于审计与排序；不允许业务侧修改。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Optional


def _coerce_int(value: Any) -> Optional[int]:
    """把 int / str / None 归一化为 int；非法值返回 None（不抛错）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        # 避免 True/False 被当成 1/0 误处理
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            return None
    return None


@dataclass
class QuestionNoticeLink:
    """题库与通报之间的双向链接记录。

    字段
    ----
    id : int | None
        主键；新建时为 None，由 DAO 层写入时分配。
    question_id : int
        题库题目 id（外键 → questions.id）。
    notice_id : int
        通报表 id（外键 → notices.id）。
    matched_text : str | None
        LLM 抽取时引用的「原句」，便于人工核对；可为空。
    created_at : datetime | None
        创建时间（DB DEFAULT），由 DB 默认填充；业务侧可传入覆盖。
    """

    question_id: int
    notice_id: int
    matched_text: Optional[str] = None
    id: Optional[int] = None
    created_at: Optional[datetime] = None

    # ---- 校验 ----

    def validate(self) -> None:
        """校验字段合法性；不合法抛 ``ValueError``。

        - ``question_id`` / ``notice_id`` 必须为正整数
        - ``matched_text`` 若传入则 strip 后非空，否则视为 None
        """
        if _coerce_int(self.question_id) is None:
            raise ValueError(
                f"QuestionNoticeLink.question_id 必须为正整数，实际: {self.question_id!r}"
            )
        if int(self.question_id) <= 0:
            raise ValueError(
                f"QuestionNoticeLink.question_id 必须 > 0，实际: {self.question_id}"
            )
        if _coerce_int(self.notice_id) is None:
            raise ValueError(
                f"QuestionNoticeLink.notice_id 必须为正整数，实际: {self.notice_id!r}"
            )
        if int(self.notice_id) <= 0:
            raise ValueError(
                f"QuestionNoticeLink.notice_id 必须 > 0，实际: {self.notice_id}"
            )
        if self.matched_text is not None:
            stripped = self.matched_text.strip()
            if not stripped:
                # 业务约定：空串等价于 None（便于宽松写入）
                object.__setattr__(self, "matched_text", None)

    # ---- 序列化 ----

    def to_dict(self) -> Dict[str, Any]:
        """转为可 JSON 序列化的 dict。"""
        return {
            "id": self.id,
            "question_id": int(self.question_id) if self.question_id is not None else None,
            "notice_id": int(self.notice_id) if self.notice_id is not None else None,
            "matched_text": self.matched_text,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "QuestionNoticeLink":
        """从 dict 构造；缺字段使用默认值。"""
        if not isinstance(data, dict):
            raise ValueError(
                f"QuestionNoticeLink.from_dict 需要 dict 实际: {type(data).__name__}"
            )
        qid = _coerce_int(data.get("question_id"))
        nid = _coerce_int(data.get("notice_id"))
        if qid is None or nid is None:
            raise ValueError(
                "QuestionNoticeLink.from_dict 缺少 question_id 或 notice_id"
            )
        mt_raw = data.get("matched_text")
        mt = str(mt_raw).strip() if mt_raw is not None and str(mt_raw).strip() else None
        ca_raw = data.get("created_at")
        ca = None
        if ca_raw:
            try:
                ca = datetime.fromisoformat(str(ca_raw))
            except (ValueError, TypeError):
                ca = None
        return cls(
            id=_coerce_int(data.get("id")),
            question_id=qid,
            notice_id=nid,
            matched_text=mt,
            created_at=ca,
        )

    # ---- 派生属性 ----

    @property
    def pair_key(self) -> tuple:
        """返回 ``(question_id, notice_id)`` 元组，便于唯一性判断。"""
        return (int(self.question_id), int(self.notice_id))


__all__ = ["QuestionNoticeLink"]
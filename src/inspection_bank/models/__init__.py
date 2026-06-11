"""数据模型包 — 通报 / 条款 / 题库 / 证据 / 自查进度。

所有模型都遵循：
- dataclass 定义，含 to_dict / from_dict / validate / is_valid。
- 枚举值用 str 子类（便于 JSON 序列化与 SQLite TEXT 列存储）。
- 命名贴近中式实务用语，便于医保办、信息科同事看懂字段含义。
"""

from .clause import ClauseLevel, RegulationClause
from .clause_catalog import (
    CLAUSE_CATALOG,
    catalog_size,
    get_clause_by_code,
    list_clauses_by_category,
    list_clauses_by_level,
    search_clauses,
)
from .evidence import EvidencePoint, EvidenceType
from .notice import ClauseHit, InspectionNotice
from .progress import (
    ALLOWED_TRANSITIONS,
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from .question import DrillQuestion, QuestionPriority
from .question_notice_link import QuestionNoticeLink

__all__ = [
    # notice
    "ClauseHit",
    "InspectionNotice",
    # clause
    "ClauseLevel",
    "RegulationClause",
    "CLAUSE_CATALOG",
    "catalog_size",
    "get_clause_by_code",
    "search_clauses",
    "list_clauses_by_category",
    "list_clauses_by_level",
    # question
    "DrillQuestion",
    "QuestionPriority",
    # evidence
    "EvidencePoint",
    "EvidenceType",
    # progress
    "ALLOWED_TRANSITIONS",
    "ProgressStatus",
    "RiskLevel",
    "SelfCheckProgress",
    # question-notice link
    "QuestionNoticeLink",
]

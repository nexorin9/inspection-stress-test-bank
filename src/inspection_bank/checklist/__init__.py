"""自查清单管理模块 — 把题库题目展开为「可执行的自查条目」并跟踪执行状态。

设计原则：
- 题目（``DrillQuestion``）≠ 自查条目（``ChecklistItem``）。
  同一道题在不同责任部门下可以是多条自查条目（如「高值耗材使用登记」对
  医保办、耗材管理委员会、信息科三方分别展开），由 ``(question_id, dept)``
  复合键保证不重复。
- ``ChecklistItem`` 复用 ``SelfCheckProgress`` 的字段，但额外持有原始题目
  引用，便于看板展示「题干 / 判定标准 / 证据要求」一站式视图。
- 状态机沿用 ``ProgressStatus`` 流转；写入 DB 由 ``ProgressDAO.upsert`` 兜底。
- 批量分配（``batch_assign``）接受 ``List[ChecklistItem]`` + ``{dept: owner}``
  字典，幂等地把部门下的所有条目 owner 写回。
"""

from __future__ import annotations

from .items import (
    ASSIGNMENT_DEFAULTS,
    BatchAssignResult,
    ChecklistItem,
    ChecklistManager,
    DEFAULT_DEPT,
    DEFAULT_OWNER,
    DEFAULT_RISK_LEVEL,
    ExpandResult,
    build_default_assignment,
    checklist_items_from_dicts,
    expand_to_checklist,
    expand_to_checklist_batch,
    list_checklist_items,
    normalize_filter,
)
from .assignment import (
    DEFAULT_ASSIGNMENT,
    DEFAULT_CATEGORY_ASSIGNMENT,
    DEFAULT_CLAUSE_ASSIGNMENT,
    DEFAULT_FALLBACK_DEPT,
    DEFAULT_FALLBACK_OWNER_NAME,
    DEFAULT_FALLBACK_OWNER_ROLE,
    DEFAULT_PREFIX_ASSIGNMENT,
    Assignment,
    AssignmentEngine,
    AssignmentResult,
    assign_for_question as assign_for_question_default,
    batch_assign_for_top_clauses as batch_assign_for_top_clauses_default,
    get_default_engine,
    load_assignment_from_yaml,
)
from .progress import (
    DEFAULT_COMPLETED_STATUSES,
    DEFAULT_EXCLUDED_OVERDUE_STATUSES,
    ClauseProgress,
    DeptProgress,
    OverdueItem,
    ProgressSummary,
    ProgressTracker,
    RiskDistribution,
    compute_clause_progress,
    compute_dept_progress,
    compute_risk_distribution,
    export_progress_summary,
    get_overdue_items,
)

__all__ = [
    "ChecklistItem",
    "ChecklistManager",
    "ExpandResult",
    "BatchAssignResult",
    "DEFAULT_DEPT",
    "DEFAULT_OWNER",
    "DEFAULT_RISK_LEVEL",
    "ASSIGNMENT_DEFAULTS",
    "expand_to_checklist",
    "expand_to_checklist_batch",
    "list_checklist_items",
    "build_default_assignment",
    "normalize_filter",
    "checklist_items_from_dicts",
    "DEFAULT_COMPLETED_STATUSES",
    "DEFAULT_EXCLUDED_OVERDUE_STATUSES",
    "ClauseProgress",
    "DeptProgress",
    "OverdueItem",
    "ProgressSummary",
    "ProgressTracker",
    "RiskDistribution",
    "compute_clause_progress",
    "compute_dept_progress",
    "compute_risk_distribution",
    "export_progress_summary",
    "get_overdue_items",
    "Assignment",
    "AssignmentEngine",
    "AssignmentResult",
    "DEFAULT_ASSIGNMENT",
    "DEFAULT_CATEGORY_ASSIGNMENT",
    "DEFAULT_CLAUSE_ASSIGNMENT",
    "DEFAULT_PREFIX_ASSIGNMENT",
    "DEFAULT_FALLBACK_DEPT",
    "DEFAULT_FALLBACK_OWNER_ROLE",
    "DEFAULT_FALLBACK_OWNER_NAME",
    "load_assignment_from_yaml",
    "get_default_engine",
    "assign_for_question_default",
    "batch_assign_for_top_clauses_default",
]

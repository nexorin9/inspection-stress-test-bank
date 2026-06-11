"""题库管理模块 — 把题目的 CRUD / 检索 / 导入导出 + 题库—通报双向链接封装成统一接口。

设计原则：
- QuestionBankManager 是「题库」概念的高层包装，对下封装 QuestionDAO 持久化层，
  对上为 CLI（`bank` 子命令） / dashboard / 报告生成提供一致 API。
- 导入导出格式：JSON（默认，便于程序化处理）+ CSV（便于 Excel 人工查阅）。
- 任何字段不合法时，记录错误到 summary，不抛异常（便于批量导入）。
- QuestionNoticeLinker 提供题库与通报的多对多双向链接，便于按通报溯源 / 按题目
  反查其「上次被通报」上下文。
"""

from __future__ import annotations

from .linker import (
    LINK_REPORT_CSV_COLUMNS,
    LINK_REPORT_FORMAT_CSV,
    LINK_REPORT_FORMAT_JSON,
    LinkReport,
    LinkSummary,
    QuestionNoticeLinker,
    SUPPORTED_LINK_FORMATS,
    link_summaries_from_dicts,
)
from .manager import (
    CSV_COLUMNS,
    EXPORT_FORMAT_CSV,
    EXPORT_FORMAT_JSON,
    ImportSummary,
    QuestionBankManager,
    compute_priority_breakdown,
    deduplicate_by_stem,
    normalize_question_input,
    questions_from_dicts,
    questions_to_csv_text,
)

__all__ = [
    # 题库管理
    "QuestionBankManager",
    "ImportSummary",
    "CSV_COLUMNS",
    "EXPORT_FORMAT_JSON",
    "EXPORT_FORMAT_CSV",
    "compute_priority_breakdown",
    "deduplicate_by_stem",
    "normalize_question_input",
    "questions_from_dicts",
    "questions_to_csv_text",
    # 题库—通报双向链接
    "QuestionNoticeLinker",
    "LinkSummary",
    "LinkReport",
    "LINK_REPORT_FORMAT_JSON",
    "LINK_REPORT_FORMAT_CSV",
    "SUPPORTED_LINK_FORMATS",
    "LINK_REPORT_CSV_COLUMNS",
    "link_summaries_from_dicts",
]

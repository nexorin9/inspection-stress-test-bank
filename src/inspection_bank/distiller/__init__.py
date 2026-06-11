"""蒸馏器（Distiller）— 把公开医保通报反向蒸馏为「条款 /证据 / 题库」。

设计原则：
- 数据驱动：所有输出按 clause_catalog.code归一化，便于跨模块传递。
- LLM强辅助：默认 mock模式（基于关键词字典），可选 api模式（OpenAI兼容）。
-引用原句：每条抽取结果必须保留 matched_text 原句引用，便于人工核对。
-置信度过滤：confidence <0.6 的结果标为 uncertain单独输出，不参与 TOP-N聚合。

子模块：
- clause_extractor.py：条款抽取器（任务11）
- frequency_aggregator.py：频率统计器（任务12）
- evidence_generator.py：证据点生成器（任务13）
- question_generator.py：题库生成器（任务14）
- pipeline.py：蒸馏流水线 orchestrator（任务15）
"""

from __future__ import annotations

from .clause_extractor import (
 EXTRACT_CONFIDENCE_THRESHOLD,
 ExtractionResult,
 extract_clauses,
 extract_clauses_batch,
)
from .frequency_aggregator import (
 DEFAULT_SAMPLE_LIMIT,
 DEFAULT_TOP_N,
 LEVEL_WEIGHT,
 ClauseFrequency,
 FrequencyReport,
 aggregate_by_category,
 aggregate_clause_frequency,
 frequency_rank,
 frequency_rank_dict,
 top_clauses_json,
)
from .evidence_generator import (
 DEFAULT_EVIDENCE_COUNT,
 DEFAULT_OWNER_ROLE,
 VALID_EVIDENCE_TYPES,
 EvidenceGenerationResult,
 generate_evidence_for_top_clauses,
 generate_evidence_points,
)
from .question_generator import (
 DEFAULT_QUESTION_COUNT,
 DEFAULT_TAGS,
 MAX_EVIDENCE_PER_QUESTION,
 MAX_TAGS_PER_QUESTION,
 VALID_PRIORITIES,
 QuestionGenerationResult,
 generate_questions,
 generate_questions_for_top_clauses,
)
from .pipeline import (
 DEFAULT_QUESTIONS_PER_CLAUSE,
 PIPELINE_STAGES,
 STAGE_AGGREGATE,
 STAGE_EVIDENCE,
 STAGE_EXTRACT,
 STAGE_LOAD_NOTICES,
 STAGE_PERSIST,
 STAGE_QUESTION,
 DistillPipeline,
 DistillResult,
 PipelineStageStats,
 run_pipeline,
)

__all__ = [
 "EXTRACT_CONFIDENCE_THRESHOLD",
 "ExtractionResult",
 "extract_clauses",
 "extract_clauses_batch",
 "DEFAULT_TOP_N",
 "DEFAULT_SAMPLE_LIMIT",
 "LEVEL_WEIGHT",
 "ClauseFrequency",
 "FrequencyReport",
 "aggregate_clause_frequency",
 "frequency_rank",
 "frequency_rank_dict",
 "aggregate_by_category",
 "top_clauses_json",
 "DEFAULT_EVIDENCE_COUNT",
 "DEFAULT_OWNER_ROLE",
 "VALID_EVIDENCE_TYPES",
 "EvidenceGenerationResult",
 "generate_evidence_points",
 "generate_evidence_for_top_clauses",
 "DEFAULT_QUESTION_COUNT",
 "DEFAULT_TAGS",
 "MAX_EVIDENCE_PER_QUESTION",
 "MAX_TAGS_PER_QUESTION",
 "VALID_PRIORITIES",
 "QuestionGenerationResult",
 "generate_questions",
 "generate_questions_for_top_clauses",
 "STAGE_LOAD_NOTICES",
 "STAGE_EXTRACT",
 "STAGE_AGGREGATE",
 "STAGE_EVIDENCE",
 "STAGE_QUESTION",
 "STAGE_PERSIST",
 "PIPELINE_STAGES",
 "DEFAULT_QUESTIONS_PER_CLAUSE",
 "PipelineStageStats",
 "DistillResult",
 "DistillPipeline",
 "run_pipeline",
]
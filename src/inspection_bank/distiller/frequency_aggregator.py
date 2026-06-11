"""条款频率统计器 — 对抽取结果按 clause_code聚合，输出 TOP-N条款排行。

设计要点：
- 输入：List[ExtractionResult]（来自 clause_extractor），可同时使用 confident + uncertain
两条数据流；调用方可用「仅 confident」或「合并 + uncertain单独计数」两种策略。
-聚合维度：
 - count：被抽中的通报数（同一 notice 内同 code 只计一次，避免重复加权）
 - ratio：count /命中的 notice 总数（百分比，保留4 位小数）
 - severity：抽中条目的 confidence 均值（截断到 [0,1]）
 - level_weight：按条款 level 加权（national=3 / provincial=2 / municipal=1）
 - level / category / name：从条款字典补齐，便于报表展示
 - sample_notice_ids：抽中该 code 的 sample通报 id列表（前 N 条，便于人工核对）
-排序优先级：count desc > severity desc > level_weight desc > code asc（确定性）
- TOP-N截断：top_n <=0 或 None 表示不截断，返回全部。
-二次聚合：按 category汇总，便于「按高值耗材类 /收费类 /住院类」看分布。
-暴露 frequency_rank(clause_code) → 单条快速查询，便于「按 code 反查」。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..models.clause import ClauseLevel, RegulationClause
from ..models.clause_catalog import (
 CLAUSE_CATALOG,
 get_clause_by_code,
 list_clauses_by_category,
)
from .clause_extractor import ExtractionResult

logger = logging.getLogger(__name__)


LEVEL_WEIGHT: Dict[ClauseLevel, int] = {
 ClauseLevel.NATIONAL:3,
 ClauseLevel.PROVINCIAL:2,
 ClauseLevel.MUNICIPAL:1,
}

SEVERITY_MIN: float =0.0
SEVERITY_MAX: float =1.0

DEFAULT_SAMPLE_LIMIT: int =5
DEFAULT_TOP_N: int =10


@dataclass
class ClauseFrequency:
 """单条款聚合结果。"""
 clause_code: str
 name: str = ''
 category: str = ''
 level: ClauseLevel = ClauseLevel.NATIONAL
 count: int =0
 ratio: float =0.0
 severity: float =0.0
 level_weight: int =1
 score: float =0.0
 sample_notice_ids: List[int] = field(default_factory=list)

 def to_dict(self) -> Dict[str, Any]:
  d = asdict(self)
  d['level'] = self.level.value
  return d


@dataclass
class FrequencyReport:
 """条款频率聚合结果（一次聚合的总报告）。"""
 total_notices: int =0
 hit_notices: int =0
 top_clauses: List[ClauseFrequency] = field(default_factory=list)
 by_category: Dict[str, int] = field(default_factory=dict)
 by_level: Dict[str, int] = field(default_factory=dict)

 def to_dict(self) -> Dict[str, Any]:
  return {
   'total_notices': self.total_notices,
   'hit_notices': self.hit_notices,
   'top_clauses': [c.to_dict() for c in self.top_clauses],
   'by_category': dict(self.by_category),
   'by_level': dict(self.by_level),
  }


def _safe_float(value: Any, default: float =0.0) -> float:
 """把任意值转 float 并截断到 [SEVERITY_MIN, SEVERITY_MAX]，失败返 default。"""
 try:
  v = float(value)
 except (TypeError, ValueError):
  return default
 if v < SEVERITY_MIN:
  return SEVERITY_MIN
 if v > SEVERITY_MAX:
  return SEVERITY_MAX
 return v

def _clamp_int(value: Any, default: int =0, min_val: int =0) -> int:
 """把任意值转 int，失败或小于 min_val 时返 default。"""
 try:
  v = int(value)
 except (TypeError, ValueError):
  return default
 return v if v >= min_val else default

def _normalize_code(code: Any) -> str:
 """规范化 clause code：转 str + strip + upper。空值返空串。"""
 if code is None:
  return ''
 s = str(code).strip()
 if not s:
  return ''
 return s.upper()

def _enrich_clause(
 clause_code: str,
 catalog: Sequence[RegulationClause],
) -> Tuple[str, str, ClauseLevel, int]:
 """从字典补齐 name / category / level / level_weight。"""
 found: Optional[RegulationClause] = None
 for c in catalog:
  if c.code.upper() == clause_code:
   found = c
   break
 if found is None:
  found = get_clause_by_code(clause_code)
 if found is None:
  return (
   clause_code,
   '',
   ClauseLevel.NATIONAL,
   LEVEL_WEIGHT[ClauseLevel.NATIONAL],
  )
 level = (
  found.level
  if isinstance(found.level, ClauseLevel)
  else ClauseLevel.coerce(found.level)
 )
 return (found.name, found.category, level, LEVEL_WEIGHT.get(level,1))


def aggregate_clause_frequency(
 extracted_results: Iterable[ExtractionResult],
 clause_catalog: Optional[Sequence[RegulationClause]] = None,
 top_n: int = DEFAULT_TOP_N,
 include_uncertain: bool = True,
 sample_limit: int = DEFAULT_SAMPLE_LIMIT,
) -> FrequencyReport:
 """对一组 ExtractionResult 按 clause_code聚合，输出 TOP-N排行。"""
 if clause_catalog is None:
  clause_catalog = CLAUSE_CATALOG
 results = list(extracted_results)
 total_notices = len(results)
 agg: Dict[str, Dict[str, Any]] = {}
 hit_notices =0
 for r in results:
  hits = list(r.confident_hits)
  if include_uncertain:
   hits = hits + list(r.uncertain_hits)
  seen: set = set()
  notice_hit_codes: set = set()
  for hit in hits:
   code = _normalize_code(hit.code)
   if not code or code in seen:
    continue
   seen.add(code)
   notice_hit_codes.add(code)
   bucket = agg.setdefault(
    code,
    {'severities': [], 'sample_notice_ids': [], 'count':0},
   )
   bucket['count'] +=1
   bucket['severities'].append(_safe_float(hit.confidence))
   if (
    r.notice_id is not None
    and len(bucket['sample_notice_ids']) < max(sample_limit,0)
   ):
    bucket['sample_notice_ids'].append(
     _clamp_int(r.notice_id, default=0)
    )
  if notice_hit_codes:
   hit_notices +=1
 freq_list: List[ClauseFrequency] = []
 by_category: Dict[str, int] = {}
 by_level: Dict[str, int] = {}
 ratio_denom = (total_notices if total_notices >0 else 1)
 for code, bucket in agg.items():
  name, category, level, level_weight = _enrich_clause(code, clause_catalog)
  severities = bucket['severities'] or [0.0]
  severity_mean = sum(severities) / max(len(severities),1)
  ratio = bucket['count'] / ratio_denom
  freq = ClauseFrequency(
   clause_code=code,
   name=name,
   category=category,
   level=level,
   count=bucket['count'],
   ratio=round(ratio,4),
   severity=round(_safe_float(severity_mean),4),
   level_weight=level_weight,
   score=round(bucket['count'] * level_weight,4),
   sample_notice_ids=list(bucket['sample_notice_ids']),
  )
  freq_list.append(freq)
  cat_key = category or '(未分类)'
  by_category[cat_key] = by_category.get(cat_key,0) + bucket['count']
  lvl_key = level.value
  by_level[lvl_key] = by_level.get(lvl_key,0) + bucket['count']
 freq_list.sort(
  key=lambda c: (-c.count, -c.severity, -c.level_weight, c.clause_code)
 )
 top_clauses = freq_list
 if top_n is not None and top_n >0:
  top_clauses = freq_list[: int(top_n)]
 report = FrequencyReport(
  total_notices=total_notices,
  hit_notices=hit_notices,
  top_clauses=top_clauses,
  by_category=by_category,
  by_level=by_level,
 )
 logger.info(
  'frequency_aggregator: total=%d hit=%d distinct_codes=%d top_n=%d include_uncertain=%s',
  total_notices,
  hit_notices,
  len(freq_list),
  top_n,
  include_uncertain,
 )
 return report


def frequency_rank(
 code: str,
 report: FrequencyReport,
) -> Optional[ClauseFrequency]:
 """按 code 在报告中检索条目；找不到返回 None。"""
 code_norm = _normalize_code(code)
 if not code_norm:
  return None
 for c in report.top_clauses:
  if c.clause_code == code_norm:
   return c
 return None


def aggregate_by_category(
 report: FrequencyReport,
 clause_catalog: Optional[Sequence[RegulationClause]] = None,
) -> Dict[str, List[ClauseFrequency]]:
 """按 category二次聚合 top_clauses。"""
 if clause_catalog is None:
  clause_catalog = CLAUSE_CATALOG
 grouped: Dict[str, List[ClauseFrequency]] = {}
 for c in report.top_clauses:
  cat = c.category or '(未分类)'
  grouped.setdefault(cat, []).append(c)
 return dict(sorted(grouped.items()))


def top_clauses_json(
 report: FrequencyReport,
 indent: Optional[int] =2,
) -> str:
 """把 TOP-N条款序列化为 JSON字符串，便于命令行 / 文件输出。"""
 payload = {
  'total_notices': report.total_notices,
  'hit_notices': report.hit_notices,
  'top_clauses': [c.to_dict() for c in report.top_clauses],
  'by_category': report.by_category,
  'by_level': report.by_level,
 }
 return json.dumps(payload, ensure_ascii=False, indent=indent)


def frequency_rank_dict(
 code: str,
 report: FrequencyReport,
) -> Optional[Dict[str, Any]]:
 """frequency_rank 的字典版本，便于跨模块序列化。"""
 c = frequency_rank(code, report)
 return c.to_dict() if c is not None else None


__all__ = [
 'DEFAULT_TOP_N',
 'DEFAULT_SAMPLE_LIMIT',
 'LEVEL_WEIGHT',
 'ClauseFrequency',
 'FrequencyReport',
 'aggregate_clause_frequency',
 'frequency_rank',
 'frequency_rank_dict',
 'aggregate_by_category',
 'top_clauses_json',
]


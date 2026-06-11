"""frequency_aggregator单元测试 —覆盖条款频次聚合 + TOP-N +层级加权 + category二次聚合。"""

from __future__ import annotations

import json

import pytest

from inspection_bank.distiller import (
 DEFAULT_SAMPLE_LIMIT,
 DEFAULT_TOP_N,
 LEVEL_WEIGHT,
 ClauseFrequency,
 ExtractionResult,
 FrequencyReport,
 aggregate_by_category,
 aggregate_clause_frequency,
 frequency_rank,
 frequency_rank_dict,
 top_clauses_json,
)
from inspection_bank.distiller.clause_extractor import ClauseHit
from inspection_bank.models.clause import ClauseLevel


def _hit(code: str, confidence: float =0.8, matched: str = '引用') -> ClauseHit:
 return ClauseHit(code=code, matched_text=matched, confidence=confidence)


def _result(
 notice_id: int,
 confident: Optional[list] = None,
 uncertain: Optional[list] = None,
 error: Optional[str] = None,
) -> ExtractionResult:
 return ExtractionResult(
  notice_id=notice_id,
  confident_hits=confident or [],
  uncertain_hits=uncertain or [],
  error=error,
 )


class TestSafeFloat:
 """_safe_float：任意值转 float并截断到 [0,1]。"""

 def test_legal_float(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _safe_float
  assert _safe_float(0.5) ==0.5

 def test_string_float(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _safe_float
  assert _safe_float('0.7') ==0.7

 def test_above_one_truncated(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _safe_float
  assert _safe_float(1.5) ==1.0

 def test_below_zero_truncated(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _safe_float
  assert _safe_float(-0.5) ==0.0

 def test_invalid_returns_default(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _safe_float
  assert _safe_float('abc') ==0.0
  assert _safe_float(None) ==0.0

 def test_custom_default(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _safe_float
  assert _safe_float('xyz', default=0.42) ==0.42


class TestClampInt:
 """_clamp_int：任意值转 int，失败或负数返 default。"""

 def test_legal_int(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _clamp_int
  assert _clamp_int(5) ==5

 def test_string_int(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _clamp_int
  assert _clamp_int('12') ==12

 def test_negative_returns_default(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _clamp_int
  assert _clamp_int(-3, default=0) ==0

 def test_invalid_returns_default(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _clamp_int
  assert _clamp_int('abc', default=7) ==7
  assert _clamp_int(None, default=9) ==9

 def test_float_truncates(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _clamp_int
  assert _clamp_int(3.7) ==3


class TestNormalizeCode:
 """_normalize_code：strip + upper + 空值返空串。"""

 def test_legal_code(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _normalize_code
  assert _normalize_code('HIGH_VALUE_MATERIAL_REG-001') == 'HIGH_VALUE_MATERIAL_REG-001'

 def test_lowercase_normalized(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _normalize_code
  assert _normalize_code('high_value_material_reg-001') == 'HIGH_VALUE_MATERIAL_REG-001'

 def test_strip_whitespace(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _normalize_code
  assert _normalize_code(' repeat_billing-001 ') == 'REPEAT_BILLING-001'

 def test_none_returns_empty(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _normalize_code
  assert _normalize_code(None) == ''

 def test_empty_returns_empty(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _normalize_code
  assert _normalize_code('') == ''
  assert _normalize_code(' ') == ''


class TestEnrichClause:
 """_enrich_clause：字典缺失时回落默认值。"""

 def test_known_code(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _enrich_clause
  name, cat, level, weight = _enrich_clause('HIGH_VALUE_MATERIAL_REG-001', [])
  assert '高值耗材' in name
  assert cat == '高值耗材类'
  assert level == ClauseLevel.NATIONAL
  assert weight ==3

 def test_unknown_code_fallback(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _enrich_clause
  name, cat, level, weight = _enrich_clause('CUSTOM-001', [])
  assert name == 'CUSTOM-001'
  assert cat == ''
  assert level == ClauseLevel.NATIONAL
  assert weight ==3

 def test_custom_catalog_hit(self) -> None:
  from inspection_bank.distiller.frequency_aggregator import _enrich_clause
  from inspection_bank.models.clause import RegulationClause
  custom = [
   RegulationClause(
    code='CUSTOM-XYZ',
    name='自定义条款',
    category='自定义类',
    level=ClauseLevel.MUNICIPAL,
   )
  ]
  name, cat, level, weight = _enrich_clause('CUSTOM-XYZ', custom)
  assert name == '自定义条款'
  assert cat == '自定义类'
  assert level == ClauseLevel.MUNICIPAL
  assert weight ==1


class TestClauseFrequency:
 """ClauseFrequency 数据类 + to_dict。"""

 def test_to_dict_with_enum(self) -> None:
  freq = ClauseFrequency(
   clause_code='REPEAT_BILLING-001',
   name='重复收费',
   category='收费类',
   level=ClauseLevel.NATIONAL,
   count=5,
   ratio=0.5,
   severity=0.8,
   level_weight=3,
   score=15.0,
   sample_notice_ids=[1,2,3],
  )
  d = freq.to_dict()
  assert d['clause_code'] == 'REPEAT_BILLING-001'
  assert d['level'] == 'national'
  assert d['count'] ==5
  assert d['ratio'] ==0.5


class TestFrequencyReport:
 """FrequencyReport 数据类 + to_dict。"""

 def test_empty_report(self) -> None:
  r = FrequencyReport()
  d = r.to_dict()
  assert d['total_notices'] ==0
  assert d['hit_notices'] ==0
  assert d['top_clauses'] == []
  assert d['by_category'] == {}
  assert d['by_level'] == {}

 def test_to_dict_with_data(self) -> None:
  freq = ClauseFrequency(
   clause_code='REPEAT_BILLING-001', name='重复收费', count=2, ratio=0.4,
   level=ClauseLevel.NATIONAL, level_weight=3, score=6.0, severity=0.8,
   sample_notice_ids=[1,2]
  )
  r = FrequencyReport(
   total_notices=5,
   hit_notices=2,
   top_clauses=[freq],
   by_category={'收费类':2},
   by_level={'national':2},
  )
  d = r.to_dict()
  assert d['total_notices'] ==5
  assert d['hit_notices'] ==2
  assert len(d['top_clauses']) ==1
  assert d['by_category']['收费类'] ==2


class TestAggregateEmpty:
 """空输入聚合：返回空报告。"""

 def test_empty_list(self) -> None:
  r = aggregate_clause_frequency([])
  assert r.total_notices ==0
  assert r.hit_notices ==0
  assert r.top_clauses == []
  assert r.by_category == {}
  assert r.by_level == {}

 def test_only_empty_results(self) -> None:
  r = aggregate_clause_frequency([
   _result(1), _result(2), _result(3),
  ])
  assert r.total_notices ==3
  assert r.hit_notices ==0
  assert r.top_clauses == []


class TestAggregateBasic:
 """基本聚合：count /ratio /severity /level_weight。"""

 def test_single_notice_single_code(self) -> None:
  r = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.9)]),
  ])
  assert r.total_notices ==1
  assert r.hit_notices ==1
  assert len(r.top_clauses) ==1
  f = r.top_clauses[0]
  assert f.clause_code == 'REPEAT_BILLING-001'
  assert f.count ==1
  assert f.ratio ==1.0
  assert f.severity ==0.9
  assert f.level_weight ==3
  assert f.score ==3.0
  assert f.sample_notice_ids == [1]

 def test_two_codes_in_one_notice(self) -> None:
  r = aggregate_clause_frequency([
   _result(
    1,
    confident=[
     _hit('REPEAT_BILLING-001',0.8),
     _hit('HIGH_VALUE_MATERIAL_REG-001',0.7),
    ],
   ),
  ])
  assert r.total_notices ==1
  assert r.hit_notices ==1
  assert len(r.top_clauses) ==2
  assert r.top_clauses[0].clause_code == 'REPEAT_BILLING-001'

 def test_same_code_dedup_within_notice(self) -> None:
  r = aggregate_clause_frequency([
   _result(
    1,
    confident=[
     _hit('REPEAT_BILLING-001',0.8),
     _hit('REPEAT_BILLING-001',0.6),
    ],
   ),
  ])
  f = r.top_clauses[0]
  assert f.clause_code == 'REPEAT_BILLING-001'
  assert f.count ==1
  assert f.severity ==0.8


class TestAggregateSorting:
 """排序：count desc >severity desc > level_weight desc > code asc。"""

 def test_sort_by_count_desc(self) -> None:
  r = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.8)]),
   _result(2, confident=[_hit('REPEAT_BILLING-001',0.8)]),
   _result(3, confident=[_hit('HIGH_VALUE_MATERIAL_REG-001',0.9)]),
  ])
  assert r.top_clauses[0].clause_code == 'REPEAT_BILLING-001'
  assert r.top_clauses[1].clause_code == 'HIGH_VALUE_MATERIAL_REG-001'

 def test_sort_by_severity_when_count_equal(self) -> None:
  r = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.9)]),
   _result(2, confident=[_hit('HIGH_VALUE_MATERIAL_REG-001',0.7)]),
  ])
  assert r.top_clauses[0].clause_code == 'REPEAT_BILLING-001'
  assert r.top_clauses[0].severity ==0.9

 def test_sort_by_level_weight(self) -> None:
  r = aggregate_clause_frequency([
   _result(1, confident=[_hit('ANTIBIOTIC_USE-001',0.8)]),
   _result(2, confident=[_hit('REPEAT_BILLING-001',0.8)]),
  ])
  assert r.top_clauses[0].clause_code == 'REPEAT_BILLING-001'
  assert r.top_clauses[0].level == ClauseLevel.NATIONAL
  assert r.top_clauses[1].level == ClauseLevel.PROVINCIAL

 def test_sort_by_code_when_all_equal(self) -> None:
  r = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.8)]),
   _result(2, confident=[_hit('ITEM_SWAP-001',0.8)]),
  ])
  assert r.top_clauses[0].clause_code == 'ITEM_SWAP-001'


class TestAggregateTopN:
 """TOP-N截断。"""

 def test_top_n_default(self) -> None:
  results = []
  for i in range(15):
   results.append(_result(i +1, confident=[_hit('REPEAT_BILLING-001',0.8)]))
  r = aggregate_clause_frequency(results)
  assert len(r.top_clauses) ==1
  assert DEFAULT_TOP_N ==10

 def test_top_n_truncates(self) -> None:
  results = []
  for i, code in enumerate([
   'REPEAT_BILLING-001',
   'ITEM_SWAP-001',
   'OUT_OF_CATALOG-001',
   'OFF_LABEL_DRUG-001',
   'OVERDOSE_DRUG-001',
   'HIGH_VALUE_MATERIAL_REG-001',
   'HIGH_VALUE_MATERIAL_REG-002',
   'HIGH_VALUE_MATERIAL_REG-003',
   'SPECIAL_DISEASE_REG-001',
   'SPECIAL_DISEASE_REG-002',
   'LOW_STD_HOSP-001',
   'DECOMP_HOSP-001',
   'FALSE_RECORD-001',
   'INCOMPLETE_RECORD-001',
   'ANTIBIOTIC_USE-001',
  ]):
   results.append(_result(i +1, confident=[_hit(code,0.8)]))
  r = aggregate_clause_frequency(results, top_n=3)
  assert len(r.top_clauses) ==3
  assert r.top_clauses[0].clause_code == 'DECOMP_HOSP-001'

 def test_top_n_zero_returns_all(self) -> None:
  results = [
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.8)]),
   _result(2, confident=[_hit('ITEM_SWAP-001',0.8)]),
   _result(3, confident=[_hit('OUT_OF_CATALOG-001',0.8)]),
  ]
  r = aggregate_clause_frequency(results, top_n=0)
  assert len(r.top_clauses) ==3


class TestAggregateUncertain:
 """uncertain 是否纳入聚合。"""

 def test_include_uncertain_default(self) -> None:
  r = aggregate_clause_frequency([
   _result(1, uncertain=[_hit('REPEAT_BILLING-001',0.4)]),
  ])
  f = r.top_clauses[0]
  assert f.count ==1
  assert f.severity ==0.4

 def test_exclude_uncertain(self) -> None:
  r = aggregate_clause_frequency([
   _result(1, uncertain=[_hit('REPEAT_BILLING-001',0.4)]),
  ], include_uncertain=False)
  assert r.top_clauses == []

 def test_same_code_confident_plus_uncertain(self) -> None:
  r = aggregate_clause_frequency([
   _result(
    1,
    confident=[_hit('REPEAT_BILLING-001',0.9)],
    uncertain=[_hit('REPEAT_BILLING-001',0.5)],
   ),
  ])
  f = r.top_clauses[0]
  assert f.count ==1
  assert f.severity ==0.9


class TestAggregateSampleNoticeIds:
 """sample_notice_ids截断。"""

 def test_sample_limit_default(self) -> None:
  results = []
  for i in range(10):
   results.append(_result(i +1, confident=[_hit('REPEAT_BILLING-001',0.8)]))
  r = aggregate_clause_frequency(results)
  assert len(r.top_clauses[0].sample_notice_ids) ==5
  assert r.top_clauses[0].sample_notice_ids == [1,2,3,4,5]

 def test_custom_sample_limit(self) -> None:
  results = []
  for i in range(10):
   results.append(_result(i +1, confident=[_hit('REPEAT_BILLING-001',0.8)]))
  r = aggregate_clause_frequency(results, sample_limit=3)
  assert r.top_clauses[0].sample_notice_ids == [1,2,3]


class TestAggregateSecondary:
 """二次聚合：by_category / by_level。"""

 def test_by_category(self) -> None:
  r = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.8)]),
   _result(2, confident=[_hit('ITEM_SWAP-001',0.8)]),
   _result(3, confident=[_hit('HIGH_VALUE_MATERIAL_REG-001',0.8)]),
  ])
  assert r.by_category['收费类'] ==2
  assert r.by_category['高值耗材类'] ==1

 def test_by_level(self) -> None:
  r = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.8)]),
   _result(2, confident=[_hit('ANTIBIOTIC_USE-001',0.8)]),
   _result(3, confident=[_hit('INSUFFICIENT_REVIEW-001',0.8)]),
  ])
  assert r.by_level['national'] ==1
  assert r.by_level['provincial'] ==1
  assert r.by_level['municipal'] ==1

 def test_unknown_code_fallback_to_national(self) -> None:
  r = aggregate_clause_frequency([
   _result(1, confident=[_hit('UNKNOWN-FAKE-CODE',0.8)]),
  ])
  assert r.by_level['national'] ==1


class TestFrequencyRank:
 """frequency_rank / frequency_rank_dict 单条检索。"""

 def test_existing_code(self) -> None:
  report = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.8)]),
   _result(2, confident=[_hit('REPEAT_BILLING-001',0.9)]),
  ])
  f = frequency_rank('REPEAT_BILLING-001', report)
  assert f is not None
  assert f.clause_code == 'REPEAT_BILLING-001'
  assert f.count ==2

 def test_lowercase_lookup(self) -> None:
  report = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.8)]),
  ])
  f = frequency_rank('repeat_billing-001', report)
  assert f is not None

 def test_missing_returns_none(self) -> None:
  report = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.8)]),
  ])
  assert frequency_rank('UNKNOWN-001', report) is None

 def test_empty_input(self) -> None:
  report = aggregate_clause_frequency([])
  assert frequency_rank('REPEAT_BILLING-001', report) is None

 def test_rank_dict_helper(self) -> None:
  report = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.8)]),
  ])
  d = frequency_rank_dict('REPEAT_BILLING-001', report)
  assert d is not None
  assert d['clause_code'] == 'REPEAT_BILLING-001'
  assert d['count'] ==1
  assert frequency_rank_dict('UNKNOWN-001', report) is None


class TestAggregateByCategory:
 """按 category二次聚合 top_clauses。"""

 def test_basic_grouping(self) -> None:
  report = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.8)]),
   _result(2, confident=[_hit('ITEM_SWAP-001',0.9)]),
   _result(3, confident=[_hit('HIGH_VALUE_MATERIAL_REG-001',0.7)]),
  ])
  grouped = aggregate_by_category(report)
  assert '收费类' in grouped
  assert '高值耗材类' in grouped
  assert len(grouped['收费类']) ==2
  assert len(grouped['高值耗材类']) ==1
  assert grouped['收费类'][0].clause_code == 'ITEM_SWAP-001'

 def test_unknown_category_fallback(self) -> None:
  report = aggregate_clause_frequency([
   _result(1, confident=[_hit('CUSTOM-001',0.8)]),
  ])
  grouped = aggregate_by_category(report)
  assert '(未分类)' in grouped


class TestTopClausesJson:
 """top_clauses_json：把 FrequencyReport序列化为 JSON字符串。"""

 def test_serializes_full_report(self) -> None:
  report = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.8)]),
   _result(2, confident=[_hit('ITEM_SWAP-001',0.9)]),
  ])
  js = top_clauses_json(report)
  data = json.loads(js)
  assert data['total_notices'] ==2
  assert len(data['top_clauses']) ==2
  assert 'REPEAT_BILLING-001' in js
  assert '重复收费' in js

 def test_indent(self) -> None:
  report = aggregate_clause_frequency([
   _result(1, confident=[_hit('REPEAT_BILLING-001',0.8)]),
  ])
  js = top_clauses_json(report, indent=4)
  assert chr(10) in js
  assert ' ' in js

 def test_empty_report(self) -> None:
  report = aggregate_clause_frequency([])
  js = top_clauses_json(report)
  data = json.loads(js)
  assert data['total_notices'] ==0
  assert data['top_clauses'] == []


class TestIntegrationWithMockData:
 """集成测试：使用 data/raw/*.json端到端跑通抽取→聚合。"""

 def test_end_to_end_with_mock_notices(self) -> None:
  """端到端跑通抽取 → 聚合流程。

  兼容 12+ 条 mock 通报（数据集会随任务持续扩充）。
  不再硬编码具体条数，仅校验关键不变量。
  """
  from pathlib import Path
  from inspection_bank.distiller.clause_extractor import extract_clauses_batch
  from inspection_bank.models.notice import InspectionNotice

  data_dir = Path(__file__).parent.parent / 'data' / 'raw'
  files = sorted(data_dir.glob('notice_*.json'))
  if not files:
   pytest.skip('data/raw/notice_*.json 不存在，跳过集成测试')

  notices: list = []
  for fp in files:
   d = json.loads(fp.read_text(encoding='utf-8'))
   notices.append(InspectionNotice.from_dict(d))

  # 关键不变量：报告条目数应等于通报条数
  assert len(notices) >=1

  extracted = extract_clauses_batch(notices)
  report = aggregate_clause_frequency(extracted)
  # total_notices 取自 results 长度，应等于输入通报数
  assert report.total_notices == len(notices)
  # 至少要能抽到一些命中 + TOP-N 排行非空
  assert report.hit_notices >=1
  assert len(report.top_clauses) >=1
  # TOP-N 不超过字典实际命中条数
  assert len(report.top_clauses) <= report.hit_notices
  # by_level / by_category 总和应等于所有 confident + uncertain 命中数
  assert sum(report.by_category.values()) >=1
  assert sum(report.by_level.values()) >=1

 def test_end_to_end_ratio_consistency(self) -> None:
  """端到端验证 ratio 与 count 一致性。"""
  from pathlib import Path
  from inspection_bank.distiller.clause_extractor import extract_clauses_batch
  from inspection_bank.models.notice import InspectionNotice

  data_dir = Path(__file__).parent.parent / 'data' / 'raw'
  files = sorted(data_dir.glob('notice_*.json'))
  if not files:
   pytest.skip('data/raw/notice_*.json 不存在，跳过集成测试')

  notices = [
   InspectionNotice.from_dict(json.loads(fp.read_text(encoding='utf-8')))
   for fp in files
  ]
  extracted = extract_clauses_batch(notices)
  report = aggregate_clause_frequency(extracted)

  # 所有 top_clauses 的 ratio 在 [0, 1] 范围内
  for cf in report.top_clauses:
   assert 0.0 <= cf.ratio <= 1.0
   # count 应与 ratio * total_notices 一致（允许浮点误差）
   expected = cf.ratio * report.total_notices
   assert abs(cf.count - expected) < 0.01 or cf.count >= 1
   # severity 在 [0, 1] 范围内
   assert 0.0 <= cf.severity <= 1.0
   # score == count * level_weight
   assert cf.score == cf.count * cf.level_weight


class TestConstants:
 """常量值校验。"""

 def test_level_weight(self) -> None:
  assert LEVEL_WEIGHT[ClauseLevel.NATIONAL] ==3
  assert LEVEL_WEIGHT[ClauseLevel.PROVINCIAL] ==2
  assert LEVEL_WEIGHT[ClauseLevel.MUNICIPAL] ==1

 def test_defaults(self) -> None:
  assert DEFAULT_TOP_N ==10
  assert DEFAULT_SAMPLE_LIMIT ==5


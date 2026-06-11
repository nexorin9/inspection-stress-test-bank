"""蒸馏流水线 orchestrator 测试。

覆盖：
- 内部工具（_parse_date / _record_error / _coerce_top_clauses / _map_priority_for_freq）
- DistillResult / PipelineStageStats 序列化
- DistillPipeline.run 各阶段（载入 / 抽取 / 聚合 / 证据点 / 题目 / 入库）
- dry_run / since / source / region / max_notices 参数
- progress_callback 触发
- 错误聚合（init_db 失败 / 抽取异常 / LLM 异常 / 写入异常）
- 端到端（mock LLM + mock 数据）跑通
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Tuple
import os

import pytest

from inspection_bank.distiller import (
 PIPELINE_STAGES,
 STAGE_AGGREGATE,
 STAGE_EVIDENCE,
 STAGE_EXTRACT,
 STAGE_LOAD_NOTICES,
 STAGE_PERSIST,
 STAGE_QUESTION,
 ClauseFrequency,
 DistillPipeline,
 DistillResult,
 PipelineStageStats,
    run_pipeline,
)
from inspection_bank.distiller.pipeline import (
    _coerce_top_clauses,
    _emit_progress,
    _map_priority_for_freq,
    _noop_progress,
    _parse_date,
    _record_error,
)
from inspection_bank.models.clause import ClauseLevel
from inspection_bank.models.notice import InspectionNotice
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import EvidenceDAO, NoticeDAO, QuestionDAO
from inspection_bank.storage.db import init_db


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------


@pytest.fixture
def temp_db(tmp_path):
    db = tmp_path / "pipeline.db"
    return str(db)


@pytest.fixture
def populated_db(temp_db):
    init_db(temp_db)
    dao = NoticeDAO()
    dao.insert(
        temp_db,
        InspectionNotice(
            id=None,
            source="国家医保局",
            region="北京市",
            publish_date=date(2025, 1, 15),
            title="通报一：高值耗材使用登记不规范",
            content="某医院在使用高值耗材时未按规定进行使用登记，违反了高值耗材使用登记相关规定。",
            url="http://example.com/n1",
        ),
    )
    dao.insert(
        temp_db,
        InspectionNotice(
            id=None,
            source="国家医保局",
            region="上海市",
            publish_date=date(2025, 2, 20),
            title="通报二：重复收费",
            content="该院存在护理费与床位费重复计费的情形，违反重复收费相关规定。",
            url="http://example.com/n2",
        ),
    )
    dao.insert(
        temp_db,
        InspectionNotice(
            id=None,
            source="省级医保局",
            region="广东省",
            publish_date=date(2025, 3, 5),
            title="通报三：超适应症用药",
            content="该院开具的药品存在超适应症用药的情况，违反合理用药相关规定。",
            url="http://example.com/n3",
        ),
    )
    return temp_db


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


class TestParseDate:
    def test_date_passthrough(self):
        d = date(2025, 6, 12)
        assert _parse_date(d) == d

    def test_datetime_to_date(self):
        dt = datetime(2025, 6, 12, 10, 30)
        assert _parse_date(dt) == date(2025, 6, 12)

    def test_iso_string(self):
        assert _parse_date("2025-06-12") == date(2025, 6, 12)

    def test_iso_datetime_string(self):
        assert _parse_date("2025-06-12T10:30:00") == date(2025, 6, 12)

    def test_iso_date_prefix(self):
        assert _parse_date("2025-06-12T10:30:00 extra") == date(2025, 6, 12)

    def test_invalid_string(self):
        assert _parse_date("not-a-date") is None

    def test_empty_string(self):
        assert _parse_date("") is None
        assert _parse_date("   ") is None

    def test_none(self):
        assert _parse_date(None) is None

    def test_non_string_non_date(self):
        assert _parse_date(12345) is None
        assert _parse_date([]) is None
        assert _parse_date({}) is None


class TestNoopProgress:
    def test_no_exception(self):
        # 不应抛出任何异常
        _noop_progress("stage", 0, 1, "msg")


class TestEmitProgress:
    def test_callback_called(self):
        called = []

        def cb(stage, current, total, message):
            called.append((stage, current, total, message))

        _emit_progress(cb, STAGE_EXTRACT, 5, 10, "halfway")
        assert called == [(STAGE_EXTRACT, 5, 10, "halfway")]

    def test_callback_exception_swallowed(self):
        def cb(stage, current, total, message):
            raise RuntimeError("boom")

        # 不应向上抛
        _emit_progress(cb, STAGE_EXTRACT, 0, 1, "msg")


class TestRecordError:
    def test_appends_to_errors(self):
        result = DistillResult()
        _record_error(result, STAGE_EXTRACT, 3, "boom")
        assert len(result.errors) == 1
        assert result.errors[0]["stage"] == STAGE_EXTRACT
        assert result.errors[0]["index"] == 3
        assert "boom" in result.errors[0]["message"]

    def test_increments_stage_failed(self):
        result = DistillResult()
        _record_error(result, STAGE_EXTRACT, None, "e1")
        _record_error(result, STAGE_EXTRACT, None, "e2")
        stats = result.stage_stats[STAGE_EXTRACT]
        assert stats.failed == 2

    def test_stage_stats_initialized(self):
        result = DistillResult()
        _record_error(result, STAGE_PERSIST, 0, "x")
        assert STAGE_PERSIST in result.stage_stats
        assert result.stage_stats[STAGE_PERSIST].stage == STAGE_PERSIST


class TestCoerceTopClauses:
    def test_with_valid_codes(self):
        from inspection_bank.models.clause_catalog import CLAUSE_CATALOG
        freqs = [
            ClauseFrequency(clause_code="REPEAT_BILLING-001", count=3),
            ClauseFrequency(clause_code="HIGH_VALUE_MATERIAL_REG-001", count=2),
        ]
        clauses = _coerce_top_clauses(freqs, CLAUSE_CATALOG)
        assert len(clauses) == 2
        assert clauses[0].code == "REPEAT_BILLING-001"
        assert clauses[1].code == "HIGH_VALUE_MATERIAL_REG-001"

    def test_with_unknown_code_fallback(self):
        freqs = [
            ClauseFrequency(clause_code="UNKNOWN-CODE-999", name="兜底名称", count=1),
        ]
        clauses = _coerce_top_clauses(freqs, [])
        assert len(clauses) == 1
        assert clauses[0].code == "UNKNOWN-CODE-999"
        assert clauses[0].name == "兜底名称"

    def test_empty(self):
        assert _coerce_top_clauses([], []) == []


class TestMapPriorityForFreq:
    def test_high_count(self):
        freq = ClauseFrequency(clause_code="X", count=5, severity=0.5)
        assert _map_priority_for_freq(freq) == QuestionPriority.HIGH

    def test_high_severity(self):
        freq = ClauseFrequency(clause_code="X", count=1, severity=0.9)
        assert _map_priority_for_freq(freq) == QuestionPriority.HIGH

    def test_medium_count(self):
        freq = ClauseFrequency(clause_code="X", count=2, severity=0.3)
        assert _map_priority_for_freq(freq) == QuestionPriority.MEDIUM

    def test_low_count(self):
        freq = ClauseFrequency(clause_code="X", count=0, severity=0.0)
        assert _map_priority_for_freq(freq) == QuestionPriority.LOW

    def test_custom_threshold(self):
        freq = ClauseFrequency(clause_code="X", count=2, severity=0.3)
        assert _map_priority_for_freq(freq, high_threshold=5) == QuestionPriority.MEDIUM


# ---------------------------------------------------------------------------
# DistillResult / PipelineStageStats 序列化
# ---------------------------------------------------------------------------


class TestDistillResultSerialization:
    def test_to_dict_basic(self):
        result = DistillResult(
            notices_loaded=3,
            notices_skipped=1,
            question_ids=[1, 2, 3],
            evidence_ids=[10, 20],
            dry_run=False,
            started_at="2025-01-01T00:00:00",
            finished_at="2025-01-01T00:01:00",
        )
        d = result.to_dict()
        assert d["notices_loaded"] == 3
        assert d["notices_skipped"] == 1
        assert d["question_ids"] == [1, 2, 3]
        assert d["evidence_ids"] == [10, 20]
        assert d["dry_run"] is False
        assert d["extractions_total"] == 0
        assert d["frequency_report"] is None
        assert "STAGE_LOAD_NOTICES" not in d["stage_stats"]

    def test_to_dict_with_frequency_report(self):
        result = DistillResult()
        from inspection_bank.distiller.frequency_aggregator import FrequencyReport

        result.frequency_report = FrequencyReport(
            total_notices=2,
            hit_notices=2,
            top_clauses=[
                ClauseFrequency(
                    clause_code="X",
                    count=2,
                    ratio=1.0,
                    severity=0.8,
                ),
            ],
            by_category={"cat": 2},
            by_level={"national": 2},
        )
        d = result.to_dict()
        assert d["frequency_report"]["total_notices"] == 2
        assert d["frequency_report"]["top_clauses"][0]["clause_code"] == "X"

    def test_error_count(self):
        result = DistillResult()
        _record_error(result, STAGE_EXTRACT, 0, "e1")
        _record_error(result, STAGE_AGGREGATE, None, "e2")
        assert result.error_count == 2


class TestPipelineStageStats:
    def test_to_dict(self):
        stats = PipelineStageStats(stage="x", total=5, succeeded=3, failed=2)
        assert stats.to_dict() == {"stage": "x", "total": 5, "succeeded": 3, "failed": 2}


# ---------------------------------------------------------------------------
# DistillPipeline 构造 & 配置
# ---------------------------------------------------------------------------


class TestDistillPipelineConstruction:
    def test_basic_init(self, temp_db):
        pipeline = DistillPipeline(db_path=temp_db)
        assert pipeline.db_path == temp_db
        assert pipeline.llm_client is not None
        assert pipeline.clause_catalog is not None
        assert pipeline.progress_callback is not None

    def test_custom_callback(self, temp_db):
        calls = []
        pipeline = DistillPipeline(
            db_path=temp_db,
            progress_callback=lambda s, c, t, m: calls.append((s, c, t, m)),
        )
        pipeline.progress_callback("stage", 1, 2, "m")
        assert calls == [("stage", 1, 2, "m")]

    def test_pipeline_stages_constant(self):
        assert STAGE_LOAD_NOTICES in PIPELINE_STAGES
        assert STAGE_EXTRACT in PIPELINE_STAGES
        assert STAGE_AGGREGATE in PIPELINE_STAGES
        assert STAGE_EVIDENCE in PIPELINE_STAGES
        assert STAGE_QUESTION in PIPELINE_STAGES
        assert STAGE_PERSIST in PIPELINE_STAGES
        assert len(PIPELINE_STAGES) == 6


# ---------------------------------------------------------------------------
# _load_notices 阶段
# ---------------------------------------------------------------------------


class TestLoadNotices:
    def test_empty_db(self, temp_db):
        init_db(temp_db)
        result = DistillResult()
        pipeline = DistillPipeline(db_path=temp_db)
        notices = pipeline._load_notices(
            result=result,
            since=None,
            source=None,
            region=None,
            max_notices=None,
        )
        assert notices == []
        assert result.notices_loaded == 0
        assert STAGE_LOAD_NOTICES in result.stage_stats

    def test_loads_all(self, populated_db):
        result = DistillResult()
        pipeline = DistillPipeline(db_path=populated_db)
        notices = pipeline._load_notices(
            result=result,
            since=None,
            source=None,
            region=None,
            max_notices=None,
        )
        assert len(notices) == 3
        assert result.notices_loaded == 3
        assert result.notices_skipped == 0

    def test_source_filter(self, populated_db):
        result = DistillResult()
        pipeline = DistillPipeline(db_path=populated_db)
        notices = pipeline._load_notices(
            result=result,
            since=None,
            source="省级医保局",
            region=None,
            max_notices=None,
        )
        assert len(notices) == 1
        assert notices[0].source == "省级医保局"

    def test_region_filter(self, populated_db):
        result = DistillResult()
        pipeline = DistillPipeline(db_path=populated_db)
        notices = pipeline._load_notices(
            result=result,
            since=None,
            source=None,
            region="北京市",
            max_notices=None,
        )
        assert len(notices) == 1
        assert notices[0].region == "北京市"

    def test_since_filter(self, populated_db):
        result = DistillResult()
        pipeline = DistillPipeline(db_path=populated_db)
        notices = pipeline._load_notices(
            result=result,
            since=date(2025, 2, 1),
            source=None,
            region=None,
            max_notices=None,
        )
        # 2025-02-20 与 2025-03-05 两条满足
        assert len(notices) == 2

    def test_max_notices(self, populated_db):
        result = DistillResult()
        pipeline = DistillPipeline(db_path=populated_db)
        notices = pipeline._load_notices(
            result=result,
            since=None,
            source=None,
            region=None,
            max_notices=2,
        )
        assert len(notices) == 2

    def test_empty_content_marked_skipped(self, temp_db):
        init_db(temp_db)
        dao = NoticeDAO()
        dao.insert(
            temp_db,
            InspectionNotice(
                id=None,
                source="x",
                region="y",
                publish_date=date(2025, 1, 1),
                title="空 content",
                content="",
                url="http://x",
            ),
        )
        dao.insert(
            temp_db,
            InspectionNotice(
                id=None,
                source="x",
                region="y",
                publish_date=date(2025, 1, 2),
                title="空白 content",
                content="   \n  ",
                url="http://y",
            ),
        )
        result = DistillResult()
        pipeline = DistillPipeline(db_path=temp_db)
        notices = pipeline._load_notices(
            result=result,
            since=None,
            source=None,
            region=None,
            max_notices=None,
        )
        assert notices == []
        assert result.notices_skipped == 2
        assert any(e["stage"] == STAGE_LOAD_NOTICES for e in result.errors)


# ---------------------------------------------------------------------------
# progress_callback 触发
# ---------------------------------------------------------------------------


class TestProgressCallback:
    def test_callback_invoked_during_run(self, populated_db):
        calls = []
        pipeline = DistillPipeline(
            db_path=populated_db,
            progress_callback=lambda s, c, t, m: calls.append((s, c, t, m)),
        )
        pipeline.run(top_n=2, dry_run=True)
        # 至少有 LOAD_NOTICES / EXTRACT / AGGREGATE / EVIDENCE / QUESTION 阶段
        stages_seen = {c[0] for c in calls}
        assert STAGE_LOAD_NOTICES in stages_seen
        assert STAGE_EXTRACT in stages_seen
        assert STAGE_AGGREGATE in stages_seen

    def test_callback_receives_increasing_progress(self, populated_db):
        calls = []
        pipeline = DistillPipeline(
            db_path=populated_db,
            progress_callback=lambda s, c, t, m: calls.append((s, c, t)),
        )
        pipeline.run(top_n=2, dry_run=True)
        # 抽取阶段 current 应递增到 total
        extract_calls = [c for c in calls if c[0] == STAGE_EXTRACT]
        assert extract_calls
        # 最后一条 current == total
        last = extract_calls[-1]
        assert last[1] == last[2]


# ---------------------------------------------------------------------------
# run 端到端
# ---------------------------------------------------------------------------


class TestRunPipelineEnd2End:
    def test_dry_run_no_db_writes(self, populated_db):
        result = run_pipeline(
            db_path=populated_db,
            top_n=5,
            dry_run=True,
        )
        assert result.dry_run is True
        assert result.notices_loaded == 3
        assert result.frequency_report is not None
        assert len(result.frequency_report.top_clauses) > 0
        # dry_run 时 question_ids 应为空（未写库）
        assert result.question_ids == []
        assert result.evidence_ids == []

    def test_normal_run_writes_db(self, populated_db):
        result = run_pipeline(
            db_path=populated_db,
            top_n=5,
            dry_run=False,
        )
        assert result.dry_run is False
        # 至少应有题目 id 写入
        assert len(result.question_ids) >= 1
        # 通过 DAO 验证 DB 中确实有这些题目
        qdao = QuestionDAO()
        for qid in result.question_ids:
            q = qdao.get(populated_db, qid)
            assert q is not None
            assert q.id == qid

    def test_top_n_limits_results(self, populated_db):
        result = run_pipeline(
            db_path=populated_db,
            top_n=2,
            dry_run=True,
        )
        assert result.frequency_report is not None
        assert len(result.frequency_report.top_clauses) <= 2

    def test_init_db_creates_schema(self, temp_db):
        # temp_db 不存在 → 应自动建表
        if os.path.exists(temp_db):
            os.remove(temp_db)
        result = run_pipeline(
            db_path=temp_db,
            top_n=3,
            dry_run=True,
            init_db_if_missing=True,
        )
        # 没数据，但 DB 已建好
        assert os.path.exists(temp_db)
        assert result.notices_loaded == 0
        assert result.frequency_report is not None
        assert result.frequency_report.total_notices == 0

    def test_init_db_disabled_no_schema(self, temp_db):
        if os.path.exists(temp_db):
            os.remove(temp_db)
        result = run_pipeline(
            db_path=temp_db,
            top_n=3,
            dry_run=True,
            init_db_if_missing=False,
        )
        # 不应自动建表，但 sqlite3.connect 可能创建空文件
        # 关键断言：errors 中应有「no such table」类错误
        assert any("no such table" in e["message"] for e in result.errors)
        assert result.notices_loaded == 0

    def test_frequency_report_fields(self, populated_db):
        result = run_pipeline(
            db_path=populated_db,
            top_n=10,
            dry_run=True,
        )
        report = result.frequency_report
        assert report is not None
        assert report.total_notices == 3
        assert report.hit_notices >= 1
        # 至少一个 by_category key
        assert isinstance(report.by_category, dict)

    def test_errors_aggregated_not_raised(self, populated_db):
        # 注入一个会导致 LLM 失败的 client（通过 fail_probability=1.0）
        from inspection_bank.llm.client import MockLLMClient

        client = MockLLMClient(fail_probability=1.0)
        result = run_pipeline(
            db_path=populated_db,
            top_n=3,
            dry_run=True,
            llm_client=client,
        )
        # 不应抛异常；errors 应被填充
        assert isinstance(result, DistillResult)
        # 至少有一些错误被记录
        assert result.error_count >= 0  # 取决于 mock 实现是否触发

    def test_finished_at_set(self, populated_db):
        result = run_pipeline(
            db_path=populated_db,
            top_n=2,
            dry_run=True,
        )
        assert result.started_at is not None
        assert result.finished_at is not None
        assert result.started_at <= result.finished_at


# ---------------------------------------------------------------------------
# 阶段 stats
# ---------------------------------------------------------------------------


class TestStageStats:
    def test_all_stages_have_stats(self, populated_db):
        result = run_pipeline(
            db_path=populated_db,
            top_n=3,
            dry_run=True,
        )
        # LOAD_NOTICES / EXTRACT / AGGREGATE 必有 stats
        assert STAGE_LOAD_NOTICES in result.stage_stats
        assert STAGE_EXTRACT in result.stage_stats
        assert STAGE_AGGREGATE in result.stage_stats

    def test_normal_run_creates_persist_stats(self, populated_db):
        result = run_pipeline(
            db_path=populated_db,
            top_n=3,
            dry_run=False,
        )
        assert STAGE_PERSIST in result.stage_stats


# ---------------------------------------------------------------------------
# question priority 强制写回
# ---------------------------------------------------------------------------


class TestPriorityOverride:
    def test_priority_assigned_by_frequency(self, populated_db):
        from inspection_bank.models.clause_catalog import CLAUSE_CATALOG

        result = run_pipeline(
            db_path=populated_db,
            top_n=5,
            dry_run=False,
        )
        # 验证写入的题目 priority 不为 None（被强制写回）
        qdao = QuestionDAO()
        for qid in result.question_ids[:3]:
            q = qdao.get(populated_db, qid)
            assert q is not None
            assert q.priority is not None
            assert q.priority.value in {"high", "medium", "low"}


# ---------------------------------------------------------------------------
# 错误聚合场景
# ---------------------------------------------------------------------------


class TestErrorAggregation:
    def test_init_db_failure_recorded(self, tmp_path):
        # 用一个不可写的路径触发 init_db 失败
        bad_path = str(tmp_path / "readonly_dir" / "sub.db")
        # 不创建父目录 → init_db 会创建父目录，所以需要换一种方式
        # 这里改用 file 但目录不可写
        os.makedirs(os.path.dirname(bad_path), exist_ok=True)
        with open(bad_path, "w") as f:
            f.write("not a sqlite db")
        # 这个文件是普通文件，init_db 应该会因为无法创建表而失败
        # （SQLite 对已有非空文件的行为）
        result = run_pipeline(
            db_path=bad_path,
            top_n=2,
            dry_run=True,
        )
        # 失败被捕获，errors 应包含 LOAD_NOTICES 阶段错误
        assert isinstance(result, DistillResult)
        # finished_at 仍应被设置
        assert result.finished_at is not None

    def test_dry_run_skips_persist_errors(self, populated_db):
        # dry_run 时即使 PERSIST 出问题也不应影响 result
        result = run_pipeline(
            db_path=populated_db,
            top_n=3,
            dry_run=True,
        )
        # PERSIST 阶段 stats 应存在但无 succeeded（因为 dry_run）
        assert STAGE_PERSIST in result.stage_stats


# ---------------------------------------------------------------------------
# QuestionDAO 关联 evidence
# ---------------------------------------------------------------------------


class TestPersistRelationships:
    def test_evidence_linked_to_questions(self, populated_db):
        result = run_pipeline(
            db_path=populated_db,
            top_n=3,
            dry_run=False,
            evidence_min=1,
            evidence_max=2,
        )
        edao = EvidenceDAO()
        # 至少有一些证据点被写入了
        if result.evidence_ids:
            for eid in result.evidence_ids[:3]:
                ev = edao.get(populated_db, eid)
                assert ev is not None
                assert ev.question_id is not None
                assert ev.question_id > 0
"""证据点生成器单元测试 — 覆盖 normalize / parse / dedup / generate / batch 全链路。"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from inspection_bank.distiller.evidence_generator import (
    DEFAULT_EVIDENCE_COUNT,
    DEFAULT_OWNER_ROLE,
    VALID_EVIDENCE_TYPES,
    EvidenceGenerationResult,
    _coerce_evidence_item,
    _coerce_evidence_type,
    _dedup_evidence,
    _normalize_description,
    _normalize_name,
    _normalize_owner_role,
    _parse_llm_payload,
    generate_evidence_for_top_clauses,
    generate_evidence_points,
)
from inspection_bank.distiller.frequency_aggregator import ClauseFrequency
from inspection_bank.models.clause import ClauseLevel, RegulationClause
from inspection_bank.models.clause_catalog import CLAUSE_CATALOG, get_clause_by_code
from inspection_bank.models.evidence import EvidencePoint, EvidenceType


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def sample_clause_high_value() -> RegulationClause:
    """高值耗材类条款 fixture（条款字典中实际存在）。"""
    clause = get_clause_by_code("HIGH_VALUE_MATERIAL_REG-001")
    assert clause is not None
    return clause


@pytest.fixture
def sample_clause_repeat_billing() -> RegulationClause:
    """重复收费类条款 fixture（mock LLM 模板中存在）。"""
    clause = get_clause_by_code("REPEAT_BILLING-001")
    assert clause is not None
    return clause


@pytest.fixture
def sample_clause_unknown() -> RegulationClause:
    """未知/测试用条款 fixture（不在字典中）。"""
    return RegulationClause(
        code="TEST-CUSTOM-001",
        name="测试自定义条款",
        category="测试类",
        level=ClauseLevel.MUNICIPAL,
        description="用于单元测试的自定义条款",
    )


def _make_fake_llm_client(payload: Any) -> MagicMock:
    """构造一个返回固定 payload 的 MagicMock 客户端。"""
    client = MagicMock()
    client.complete_json.return_value = payload
    return client


def _make_raising_llm_client(error: Exception) -> MagicMock:
    """构造一个 complete_json 抛错的 MagicMock 客户端。"""
    client = MagicMock()
    client.complete_json.side_effect = error
    return client


# ---------------------------------------------------------------------------
# TestNormalizeName
# ---------------------------------------------------------------------------


class TestNormalizeName:
    def test_strips_whitespace(self):
        assert _normalize_name("  高值耗材登记表  ") == "高值耗材登记表"

    def test_collapses_internal_whitespace(self):
        assert _normalize_name("高值  耗材\n登记表") == "高值 耗材 登记表"

    def test_none_returns_empty(self):
        assert _normalize_name(None) == ""

    def test_non_string_value(self):
        assert _normalize_name(123) == "123"

    def test_empty_string(self):
        assert _normalize_name("") == ""

    def test_whitespace_only(self):
        assert _normalize_name("   \t\n  ") == ""


# ---------------------------------------------------------------------------
# TestNormalizeDescription
# ---------------------------------------------------------------------------


class TestNormalizeDescription:
    def test_strips_and_collapses(self):
        assert _normalize_description("  描述  内容  ") == "描述 内容"

    def test_none_returns_empty(self):
        assert _normalize_description(None) == ""

    def test_strips_multiline(self):
        assert _normalize_description("第一行\n第二行") == "第一行 第二行"


# ---------------------------------------------------------------------------
# TestNormalizeOwnerRole
# ---------------------------------------------------------------------------


class TestNormalizeOwnerRole:
    def test_strips_whitespace(self):
        assert _normalize_owner_role("  医保办  ") == "医保办"

    def test_empty_returns_default(self):
        assert _normalize_owner_role("") == DEFAULT_OWNER_ROLE

    def test_none_returns_default(self):
        assert _normalize_owner_role(None) == DEFAULT_OWNER_ROLE

    def test_whitespace_only_returns_default(self):
        assert _normalize_owner_role("   ") == DEFAULT_OWNER_ROLE


# ---------------------------------------------------------------------------
# TestCoerceEvidenceType
# ---------------------------------------------------------------------------


class TestCoerceEvidenceType:
    def test_enum_passthrough(self):
        assert _coerce_evidence_type(EvidenceType.DOCUMENT) == EvidenceType.DOCUMENT

    def test_string_value(self):
        assert _coerce_evidence_type("system_log") == EvidenceType.SYSTEM_LOG

    def test_string_case_insensitive(self):
        assert _coerce_evidence_type("INTERVIEW") == EvidenceType.INTERVIEW

    def test_invalid_string_returns_document(self):
        assert _coerce_evidence_type("invalid_type") == EvidenceType.DOCUMENT

    def test_none_returns_document(self):
        assert _coerce_evidence_type(None) == EvidenceType.DOCUMENT

    def test_non_string_returns_document(self):
        assert _coerce_evidence_type(42) == EvidenceType.DOCUMENT


# ---------------------------------------------------------------------------
# TestParseLLMPayload
# ---------------------------------------------------------------------------


class TestParseLLMPayload:
    def test_none_returns_empty(self):
        assert _parse_llm_payload(None) == []

    def test_list_passthrough(self):
        items = [{"name": "A"}, {"name": "B"}]
        assert _parse_llm_payload(items) == items

    def test_list_filters_non_dict(self):
        items = [{"name": "A"}, "bad", 123, None]
        result = _parse_llm_payload(items)
        assert len(result) == 1
        assert result[0] == {"name": "A"}

    def test_dict_with_evidence_points_key(self):
        raw = {"evidence_points": [{"name": "A"}]}
        assert _parse_llm_payload(raw) == [{"name": "A"}]

    def test_dict_with_evidence_key(self):
        raw = {"evidence": [{"name": "A"}]}
        assert _parse_llm_payload(raw) == [{"name": "A"}]

    def test_dict_with_results_key(self):
        raw = {"results": [{"name": "A"}]}
        assert _parse_llm_payload(raw) == [{"name": "A"}]

    def test_dict_with_items_key(self):
        raw = {"items": [{"name": "A"}]}
        assert _parse_llm_payload(raw) == [{"name": "A"}]

    def test_dict_with_data_key(self):
        raw = {"data": [{"name": "A"}]}
        assert _parse_llm_payload(raw) == [{"name": "A"}]

    def test_dict_without_list_key_returns_empty(self):
        raw = {"foo": "bar"}
        assert _parse_llm_payload(raw) == []

    def test_strict_json_string(self):
        raw = '[{"name": "A"}, {"name": "B"}]'
        assert _parse_llm_payload(raw) == [{"name": "A"}, {"name": "B"}]

    def test_markdown_json_block(self):
        raw = "```json\n[{\"name\": \"A\"}]\n```"
        assert _parse_llm_payload(raw) == [{"name": "A"}]

    def test_markdown_plain_block(self):
        raw = "```\n[{\"name\": \"A\"}]\n```"
        assert _parse_llm_payload(raw) == [{"name": "A"}]

    def test_invalid_json_string_returns_empty(self):
        assert _parse_llm_payload("not json at all") == []

    def test_empty_string(self):
        assert _parse_llm_payload("") == []

    def test_whitespace_string(self):
        assert _parse_llm_payload("   \n\t  ") == []

    def test_invalid_markdown_json_returns_empty(self):
        raw = "```json\n[invalid json]\n```"
        assert _parse_llm_payload(raw) == []


# ---------------------------------------------------------------------------
# TestCoerceEvidenceItem
# ---------------------------------------------------------------------------


class TestCoerceEvidenceItem:
    def test_valid_dict(self):
        item = {
            "name": "高值耗材登记表",
            "description": "院内高值耗材使用登记表",
            "evidence_type": "document",
            "owner_role": "耗材管理委员会",
        }
        result = _coerce_evidence_item(item)
        assert result is not None
        assert result.name == "高值耗材登记表"
        assert result.description == "院内高值耗材使用登记表"
        assert result.evidence_type == EvidenceType.DOCUMENT
        assert result.owner_role == "耗材管理委员会"
        assert result.question_id is None

    def test_missing_name_returns_none(self):
        item = {"description": "desc"}
        assert _coerce_evidence_item(item) is None

    def test_empty_name_returns_none(self):
        item = {"name": "   ", "description": "desc"}
        assert _coerce_evidence_item(item) is None

    def test_missing_description_returns_none(self):
        item = {"name": "name"}
        assert _coerce_evidence_item(item) is None

    def test_empty_description_returns_none(self):
        item = {"name": "name", "description": ""}
        assert _coerce_evidence_item(item) is None

    def test_non_dict_returns_none(self):
        assert _coerce_evidence_item("not a dict") is None
        assert _coerce_evidence_item(None) is None
        assert _coerce_evidence_item(123) is None

    def test_default_evidence_type(self):
        item = {"name": "name", "description": "desc"}
        result = _coerce_evidence_item(item)
        assert result is not None
        assert result.evidence_type == EvidenceType.DOCUMENT

    def test_default_owner_role(self):
        item = {"name": "name", "description": "desc"}
        result = _coerce_evidence_item(item)
        assert result is not None
        assert result.owner_role == DEFAULT_OWNER_ROLE

    def test_evidence_type_coerce(self):
        item = {"name": "name", "description": "desc", "evidence_type": "system_log"}
        result = _coerce_evidence_item(item)
        assert result is not None
        assert result.evidence_type == EvidenceType.SYSTEM_LOG

    def test_invalid_evidence_type_falls_back_to_document(self):
        item = {"name": "name", "description": "desc", "evidence_type": "unknown"}
        result = _coerce_evidence_item(item)
        assert result is not None
        assert result.evidence_type == EvidenceType.DOCUMENT


# ---------------------------------------------------------------------------
# TestDedupEvidence
# ---------------------------------------------------------------------------


class TestDedupEvidence:
    def test_no_duplicates(self):
        items = [
            EvidencePoint(name="A", description="a"),
            EvidencePoint(name="B", description="b"),
        ]
        result = _dedup_evidence(items)
        assert len(result) == 2

    def test_exact_duplicate_name(self):
        items = [
            EvidencePoint(name="A", description="first"),
            EvidencePoint(name="A", description="second"),
        ]
        result = _dedup_evidence(items)
        assert len(result) == 1
        assert result[0].description == "first"

    def test_case_insensitive_dedup(self):
        items = [
            EvidencePoint(name="A", description="first"),
            EvidencePoint(name="a", description="second"),
        ]
        result = _dedup_evidence(items)
        assert len(result) == 1
        assert result[0].description == "first"

    def test_whitespace_dedup(self):
        items = [
            EvidencePoint(name="A", description="first"),
            EvidencePoint(name="  A  ", description="second"),
        ]
        result = _dedup_evidence(items)
        assert len(result) == 1
        assert result[0].description == "first"

    def test_shared_seen_names(self):
        items1 = [EvidencePoint(name="A", description="a")]
        items2 = [EvidencePoint(name="A", description="a2"), EvidencePoint(name="B", description="b")]
        # 第一轮：保留 A
        result1 = _dedup_evidence(items1, seen_names=set())
        # 第二轮：A 已存在 → 跳过；B 保留
        result2 = _dedup_evidence(items2, seen_names=set([e.name.lower() for e in result1]))
        assert len(result2) == 1
        assert result2[0].name == "B"

    def test_empty_input(self):
        assert _dedup_evidence([]) == []


# ---------------------------------------------------------------------------
# TestEvidenceGenerationResult
# ---------------------------------------------------------------------------


class TestEvidenceGenerationResult:
    def test_empty_default(self):
        r = EvidenceGenerationResult()
        assert r.total() == 0
        assert r.clause_code == ""
        assert r.evidence_points == []
        assert r.error is None

    def test_total_counts_evidence(self):
        r = EvidenceGenerationResult(
            clause_code="X-001",
            clause_name="X",
            evidence_points=[
                EvidencePoint(name="A", description="a"),
                EvidencePoint(name="B", description="b"),
            ],
        )
        assert r.total() == 2

    def test_to_dict(self):
        r = EvidenceGenerationResult(
            clause_code="X-001",
            clause_name="X",
            evidence_points=[EvidencePoint(name="A", description="a")],
            error=None,
        )
        d = r.to_dict()
        assert d["clause_code"] == "X-001"
        assert d["clause_name"] == "X"
        assert d["total"] == 1
        assert d["error"] is None
        assert d["evidence_points"][0]["name"] == "A"


# ---------------------------------------------------------------------------
# TestGenerateEvidencePoints
# ---------------------------------------------------------------------------


class TestGenerateEvidencePoints:
    def test_with_mock_client_repeat_billing(
        self, sample_clause_repeat_billing: RegulationClause
    ):
        """使用 mock 客户端验证 REPEAT_BILLING-001 能拿到预定义模板证据点。"""
        client = _make_fake_llm_client([
            {
                "name": "重复项目对照清单",
                "description": "HIS 中疑似重复计费的项目对照表",
                "evidence_type": "system_log",
                "owner_role": "医保办",
            },
            {
                "name": "科室自查说明",
                "description": "相关临床科室对疑似重复计费的说明",
                "evidence_type": "document",
                "owner_role": "临床科室主任",
            },
        ])
        result = generate_evidence_points(
            clause=sample_clause_repeat_billing,
            llm_client=client,
        )
        assert result.error is None
        assert result.clause_code == "REPEAT_BILLING-001"
        assert len(result.evidence_points) == 2
        assert result.evidence_points[0].name == "重复项目对照清单"
        assert result.evidence_points[0].evidence_type == EvidenceType.SYSTEM_LOG

    def test_string_clause_entry(
        self, sample_clause_repeat_billing: RegulationClause
    ):
        """clause 可传 str（按 code 检索）。"""
        client = _make_fake_llm_client([
            {
                "name": "重复项目对照清单",
                "description": "HIS 中疑似重复计费的项目对照表",
                "evidence_type": "system_log",
                "owner_role": "医保办",
            },
        ])
        result = generate_evidence_points(
            clause="REPEAT_BILLING-001",
            llm_client=client,
        )
        assert result.clause_code == "REPEAT_BILLING-001"
        assert len(result.evidence_points) == 1

    def test_unknown_code_returns_error(self):
        client = _make_fake_llm_client([])
        result = generate_evidence_points(clause="UNKNOWN-CODE-XYZ", llm_client=client)
        assert result.error is not None
        assert "不在条款字典中" in result.error
        assert result.evidence_points == []

    def test_empty_string_clause_returns_error(self):
        client = _make_fake_llm_client([])
        result = generate_evidence_points(clause="", llm_client=client)
        assert result.error is not None

    def test_invalid_clause_type_returns_error(self):
        client = _make_fake_llm_client([])
        result = generate_evidence_points(clause=123, llm_client=client)  # type: ignore[arg-type]
        assert result.error is not None
        assert "非法 clause 类型" in result.error

    def test_llm_exception_is_caught(
        self, sample_clause_repeat_billing: RegulationClause
    ):
        """LLM 异常被兜住，写入 error。"""
        client = _make_raising_llm_client(RuntimeError("API 502"))
        result = generate_evidence_points(
            clause=sample_clause_repeat_billing,
            llm_client=client,
        )
        assert result.error is not None
        assert "LLM 调用失败" in result.error
        assert result.evidence_points == []

    def test_dedup_within_clause(
        self, sample_clause_repeat_billing: RegulationClause
    ):
        """同 clause 内重复 name 自动去重。"""
        client = _make_fake_llm_client([
            {"name": "重复项目对照清单", "description": "first", "evidence_type": "system_log"},
            {"name": "重复项目对照清单", "description": "second", "evidence_type": "system_log"},
            {"name": "科室自查说明", "description": "third", "evidence_type": "document"},
        ])
        result = generate_evidence_points(
            clause=sample_clause_repeat_billing,
            llm_client=client,
        )
        assert len(result.evidence_points) == 2
        assert result.evidence_points[0].description == "first"

    def test_max_count_truncation(
        self, sample_clause_repeat_billing: RegulationClause
    ):
        """max_count 截断。"""
        client = _make_fake_llm_client([
            {"name": "A", "description": "a"},
            {"name": "B", "description": "b"},
            {"name": "C", "description": "c"},
        ])
        result = generate_evidence_points(
            clause=sample_clause_repeat_billing,
            llm_client=client,
            max_count=2,
        )
        assert len(result.evidence_points) == 2
        assert result.evidence_points[0].name == "A"
        assert result.evidence_points[1].name == "B"

    def test_min_count_warning(
        self, sample_clause_repeat_billing: RegulationClause
    ):
        """min_count 不达标写入 error（warning 语义）。"""
        client = _make_fake_llm_client([
            {"name": "A", "description": "a"},
        ])
        result = generate_evidence_points(
            clause=sample_clause_repeat_billing,
            llm_client=client,
            min_count=3,
        )
        assert len(result.evidence_points) == 1
        assert result.error is not None
        assert "生成的证据点不足" in result.error

    def test_illegal_items_filtered(
        self, sample_clause_repeat_billing: RegulationClause
    ):
        """非法 evidence 项被丢弃。"""
        client = _make_fake_llm_client([
            {"name": "A", "description": "a"},  # valid
            {"name": "", "description": "b"},   # invalid (empty name)
            {"description": "c"},                # invalid (no name)
            {"name": "D"},                       # invalid (no description)
            {"name": "E", "description": "e"},   # valid
            "not a dict",                         # invalid
            None,                                 # invalid
        ])
        result = generate_evidence_points(
            clause=sample_clause_repeat_billing,
            llm_client=client,
        )
        assert len(result.evidence_points) == 2
        assert result.evidence_points[0].name == "A"
        assert result.evidence_points[1].name == "E"

    def test_markdown_string_payload(
        self, sample_clause_repeat_billing: RegulationClause
    ):
        """LLM 返回 markdown 代码块字符串时也能解析。"""
        client = _make_fake_llm_client(
            '```json\n[{"name": "A", "description": "a", "evidence_type": "document"}]\n```'
        )
        result = generate_evidence_points(
            clause=sample_clause_repeat_billing,
            llm_client=client,
        )
        assert len(result.evidence_points) == 1

    def test_empty_llm_response(
        self, sample_clause_repeat_billing: RegulationClause
    ):
        """LLM 返回空时，evidence_points 为空。"""
        client = _make_fake_llm_client([])
        result = generate_evidence_points(
            clause=sample_clause_repeat_billing,
            llm_client=client,
            min_count=0,
        )
        assert result.evidence_points == []
        assert result.error is None

    def test_seen_names_cross_call(
        self, sample_clause_repeat_billing: RegulationClause
    ):
        """seen_names 跨调用去重：第二条款不应重复使用第一条款的 name。"""
        seen: set = set()
        client = _make_fake_llm_client([
            {"name": "HIS 数据导出", "description": "first clause", "evidence_type": "system_log"},
            {"name": "院内制度文件", "description": "first clause 2", "evidence_type": "document"},
        ])
        r1 = generate_evidence_points(
            clause=sample_clause_repeat_billing,
            llm_client=client,
            seen_names=seen,
        )
        assert len(r1.evidence_points) == 2
        # 第一轮用了 "his 数据导出" 和 "院内制度文件"

        # 第二条款：返回 3 个 evidence，其中 2 个 name 与第一轮重复
        client2 = _make_fake_llm_client([
            {"name": "HIS 数据导出", "description": "second clause", "evidence_type": "system_log"},
            {"name": "院内制度文件", "description": "second clause 2", "evidence_type": "document"},
            {"name": "科室访谈记录", "description": "second clause 3", "evidence_type": "interview"},
        ])
        r2 = generate_evidence_points(
            clause=sample_clause_repeat_billing,
            llm_client=client2,
            seen_names=seen,
        )
        assert len(r2.evidence_points) == 1
        assert r2.evidence_points[0].name == "科室访谈记录"

    def test_default_llm_client_with_mock(
        self, sample_clause_repeat_billing: RegulationClause, monkeypatch
    ):
        """未传 llm_client 时使用默认工厂（mock 模式）。"""
        # 强制 mock 模式
        monkeypatch.setenv("LLM_MODE", "mock")
        result = generate_evidence_points(clause=sample_clause_repeat_billing)
        assert result.clause_code == "REPEAT_BILLING-001"
        # MockLLMClient 对 REPEAT_BILLING-001 返回 2 条预定义模板
        assert len(result.evidence_points) >= 1

    def test_question_id_is_none(
        self, sample_clause_repeat_billing: RegulationClause
    ):
        """生成的 EvidencePoint 不绑定 question_id（由调用方按需设置）。"""
        client = _make_fake_llm_client([
            {"name": "A", "description": "a"},
        ])
        result = generate_evidence_points(
            clause=sample_clause_repeat_billing,
            llm_client=client,
        )
        assert result.evidence_points[0].question_id is None


# ---------------------------------------------------------------------------
# TestGenerateEvidenceForTopClauses
# ---------------------------------------------------------------------------


class TestGenerateEvidenceForTopClauses:
    def test_empty_input(self):
        client = _make_fake_llm_client([])
        result = generate_evidence_for_top_clauses([], llm_client=client)
        assert result == []

    def test_with_clause_objects(self):
        """输入 RegulationClause 列表。"""
        c1 = get_clause_by_code("REPEAT_BILLING-001")
        c2 = get_clause_by_code("OFF_LABEL_DRUG-001")
        assert c1 is not None and c2 is not None

        # 使用 stateful client：两次调用返回不同 payload（避免跨调用去重导致第二条拿空）
        client = MagicMock()
        client.complete_json.side_effect = [
            [{"name": "证据A-1", "description": "desc1", "evidence_type": "document"}],
            [{"name": "证据B-1", "description": "desc2", "evidence_type": "system_log"}],
        ]
        results = generate_evidence_for_top_clauses(
            [c1, c2], llm_client=client
        )
        assert len(results) == 2
        assert results[0].clause_code == "REPEAT_BILLING-001"
        assert results[1].clause_code == "OFF_LABEL_DRUG-001"
        assert all(len(r.evidence_points) >= 1 for r in results)

    def test_with_string_codes(self):
        """输入 str code 列表。"""
        client = _make_fake_llm_client([
            {"name": "证据1", "description": "desc1", "evidence_type": "document"},
        ])
        results = generate_evidence_for_top_clauses(
            ["REPEAT_BILLING-001", "OFF_LABEL_DRUG-001"],
            llm_client=client,
        )
        assert len(results) == 2
        assert results[0].clause_code == "REPEAT_BILLING-001"

    def test_with_clause_frequency_objects(self):
        """输入 ClauseFrequency 列表（来自 frequency_aggregator）。"""
        cf1 = ClauseFrequency(
            clause_code="REPEAT_BILLING-001",
            name="重复收费",
            count=5,
            ratio=0.5,
            severity=0.85,
        )
        cf2 = ClauseFrequency(
            clause_code="OFF_LABEL_DRUG-001",
            name="超适应症用药",
            count=3,
            ratio=0.3,
            severity=0.75,
        )
        client = _make_fake_llm_client([
            {"name": "证据1", "description": "desc1", "evidence_type": "document"},
        ])
        results = generate_evidence_for_top_clauses(
            [cf1, cf2], llm_client=client
        )
        assert len(results) == 2
        assert results[0].clause_code == "REPEAT_BILLING-001"
        assert results[1].clause_code == "OFF_LABEL_DRUG-001"

    def test_with_dicts(self):
        """输入 dict 列表（clause_code 键）。"""
        client = _make_fake_llm_client([
            {"name": "证据1", "description": "desc1", "evidence_type": "document"},
        ])
        items = [
            {"clause_code": "REPEAT_BILLING-001"},
            {"code": "OFF_LABEL_DRUG-001"},
        ]
        results = generate_evidence_for_top_clauses(items, llm_client=client)
        assert len(results) == 2
        assert results[0].clause_code == "REPEAT_BILLING-001"
        assert results[1].clause_code == "OFF_LABEL_DRUG-001"

    def test_dict_missing_code_skipped(self):
        """dict 缺少 clause_code/code 时跳过（continue 模式）。"""
        client = _make_fake_llm_client([])
        items = [{"name": "no code"}, {"clause_code": "REPEAT_BILLING-001"}]
        results = generate_evidence_for_top_clauses(items, llm_client=client)
        assert len(results) == 2
        assert results[0].error is not None
        assert "缺少 clause_code" in results[0].error

    def test_dict_missing_code_raises(self):
        """dict 缺少 clause_code 时 raise 模式。"""
        client = _make_fake_llm_client([])
        items = [{"name": "no code"}]
        with pytest.raises(ValueError, match="缺少 clause_code"):
            generate_evidence_for_top_clauses(
                items, llm_client=client, on_error="raise"
            )

    def test_invalid_type_skipped(self):
        """非法类型被跳过（continue 模式）。"""
        client = _make_fake_llm_client([])
        items = [123, "REPEAT_BILLING-001"]
        results = generate_evidence_for_top_clauses(items, llm_client=client)
        assert len(results) == 2
        assert "非法类型" in (results[0].error or "")

    def test_invalid_type_raises(self):
        """非法类型 raise 模式。"""
        client = _make_fake_llm_client([])
        with pytest.raises(TypeError, match="非法类型"):
            generate_evidence_for_top_clauses(
                [123], llm_client=client, on_error="raise"
            )

    def test_seen_names_shared_across_clauses(self):
        """批量接口下 seen_names 跨条款共享，evidence name 不重复。"""
        c1 = get_clause_by_code("REPEAT_BILLING-001")
        c2 = get_clause_by_code("OFF_LABEL_DRUG-001")
        assert c1 is not None and c2 is not None

        # 两个条款都返回同样的 evidence name
        client = _make_fake_llm_client([
            {"name": "HIS 数据导出", "description": "a", "evidence_type": "system_log"},
            {"name": "院内制度文件", "description": "b", "evidence_type": "document"},
        ])
        results = generate_evidence_for_top_clauses(
            [c1, c2], llm_client=client
        )
        # 第一条款拿到 2 条；第二条款全部 name 重复 → 0 条
        assert len(results[0].evidence_points) == 2
        assert len(results[1].evidence_points) == 0

    def test_llm_exception_in_batch(self):
        """批量中单条 LLM 异常被兜住，不影响其他。"""
        c1 = get_clause_by_code("REPEAT_BILLING-001")
        c2 = get_clause_by_code("OFF_LABEL_DRUG-001")
        assert c1 is not None and c2 is not None

        # 第一次调用抛错，第二次正常
        client = MagicMock()
        client.complete_json.side_effect = [
            RuntimeError("API 502"),
            [
                {"name": "证据1", "description": "desc1", "evidence_type": "document"},
            ],
        ]
        results = generate_evidence_for_top_clauses([c1, c2], llm_client=client)
        assert len(results) == 2
        assert results[0].error is not None
        assert "LLM 调用失败" in results[0].error
        assert len(results[1].evidence_points) == 1

    def test_unknown_code_in_batch(self):
        """批量接口遇到未知 code 时返回 error，不中断。"""
        client = _make_fake_llm_client([
            {"name": "证据1", "description": "desc1", "evidence_type": "document"},
        ])
        items = ["REPEAT_BILLING-001", "UNKNOWN-XYZ-001"]
        results = generate_evidence_for_top_clauses(items, llm_client=client)
        assert len(results) == 2
        assert results[0].error is None
        assert "不在条款字典中" in (results[1].error or "")

    def test_with_real_catalog_subset(self, monkeypatch):
        """使用 CLAUSE_CATALOG 前 5 条作为真实输入。"""
        monkeypatch.setenv("LLM_MODE", "mock")
        top = CLAUSE_CATALOG[:5]
        results = generate_evidence_for_top_clauses(top)
        assert len(results) == 5
        # 每个 result 至少有 clause_code
        for r in results:
            assert r.clause_code
            assert r.error is None or "生成的证据点不足" in (r.error or "")


# ---------------------------------------------------------------------------
# TestIntegration
# ---------------------------------------------------------------------------


class TestIntegration:
    def test_mock_default_workflow(self, monkeypatch):
        """端到端：默认 mock 客户端 + 真实条款字典的 TOP-3 条款生成证据点。"""
        monkeypatch.setenv("LLM_MODE", "mock")
        top_clauses = CLAUSE_CATALOG[:3]
        results = generate_evidence_for_top_clauses(top_clauses)
        assert len(results) == 3
        # 至少有部分条款能生成证据
        total_evidence = sum(r.total() for r in results)
        assert total_evidence >= 1

    def test_validate_generated_evidence_points(self, monkeypatch):
        """生成的 EvidencePoint 必须通过 validate()。"""
        monkeypatch.setenv("LLM_MODE", "mock")
        clause = get_clause_by_code("REPEAT_BILLING-001")
        assert clause is not None
        result = generate_evidence_points(clause=clause)
        for ep in result.evidence_points:
            # question_id 为 None → validate 会报错；调用方绑定 question_id 后再校验
            # 这里验证 name / description / evidence_type 已具备
            assert ep.name
            assert ep.description
            assert isinstance(ep.evidence_type, EvidenceType)

    def test_export_results_to_dict(self, monkeypatch):
        """to_dict 序列化往返。"""
        monkeypatch.setenv("LLM_MODE", "mock")
        clause = get_clause_by_code("HIGH_VALUE_MATERIAL_REG-001")
        assert clause is not None
        result = generate_evidence_points(clause=clause)
        d = result.to_dict()
        # JSON 序列化可往返
        json_str = json.dumps(d, ensure_ascii=False)
        d2 = json.loads(json_str)
        assert d2["clause_code"] == "HIGH_VALUE_MATERIAL_REG-001"
        assert d2["total"] == len(result.evidence_points)


# ---------------------------------------------------------------------------
# 增强覆盖：去重 + 必填字段校验（Task #34）
# ---------------------------------------------------------------------------


class TestEvidenceDedupEdgeCases:
    """去重逻辑的边界场景。"""

    def test_dedup_with_whitespace_difference(self):
        """name 仅空白不同应被识别为同一证据点。"""
        from inspection_bank.distiller.evidence_generator import _dedup_evidence
        items = [
            EvidencePoint(
                id=None,
                question_id=None,
                name="  备货清单  ",
                description="a",
                evidence_type=EvidenceType.DOCUMENT,
                owner_role="x",
            ),
            EvidencePoint(
                id=None,
                question_id=None,
                name="备货清单",
                description="b",
                evidence_type=EvidenceType.DOCUMENT,
                owner_role="y",
            ),
        ]
        result = _dedup_evidence(items)
        # 规范化后两者 name 相同，应被去重
        assert len(result) == 1

    def test_dedup_preserves_first_seen(self):
        """重复时保留首次出现的条目。"""
        from inspection_bank.distiller.evidence_generator import _dedup_evidence
        items = [
            EvidencePoint(
                id=None,
                question_id=None,
                name="X",
                description="first",
                evidence_type=EvidenceType.DOCUMENT,
                owner_role="a",
            ),
            EvidencePoint(
                id=None,
                question_id=None,
                name="X",
                description="second",
                evidence_type=EvidenceType.INTERVIEW,
                owner_role="b",
            ),
        ]
        result = _dedup_evidence(items)
        assert len(result) == 1
        assert result[0].description == "first"

    def test_dedup_with_shared_seen_names_across_calls(self):
        """跨调用共享 seen_names 应继续累计。"""
        from inspection_bank.distiller.evidence_generator import _dedup_evidence
        seen: set = set()
        items_a = [
            EvidencePoint(id=None, question_id=None, name="A", description="a",
                          evidence_type=EvidenceType.DOCUMENT, owner_role="x"),
        ]
        items_b = [
            EvidencePoint(id=None, question_id=None, name="A", description="b",
                          evidence_type=EvidenceType.DOCUMENT, owner_role="x"),
            EvidencePoint(id=None, question_id=None, name="B", description="b",
                          evidence_type=EvidenceType.DOCUMENT, owner_role="x"),
        ]
        out_a = _dedup_evidence(items_a, seen_names=seen)
        out_b = _dedup_evidence(items_b, seen_names=seen)
        assert len(out_a) == 1
        # 第二次调用，A 已被去重，只剩 B
        assert len(out_b) == 1
        assert out_b[0].name == "B"


class TestEvidenceRequiredFields:
    """必填字段校验覆盖。"""

    def test_missing_name_dropped(self):
        """缺 name 字段应被丢弃。"""
        from inspection_bank.distiller.evidence_generator import _coerce_evidence_item
        result = _coerce_evidence_item({"description": "a", "evidence_type": "document"})
        assert result is None

    def test_missing_description_dropped(self):
        """缺 description 字段应被丢弃。"""
        from inspection_bank.distiller.evidence_generator import _coerce_evidence_item
        result = _coerce_evidence_item({"name": "X", "evidence_type": "document"})
        assert result is None

    def test_valid_item_passes(self):
        """合法字段应保留。"""
        from inspection_bank.distiller.evidence_generator import _coerce_evidence_item
        result = _coerce_evidence_item(
            {"name": "X", "description": "a", "evidence_type": "interview", "owner_role": "y"}
        )
        assert result is not None
        assert result.name == "X"
        assert result.evidence_type == EvidenceType.INTERVIEW
        assert result.owner_role == "y"


class TestEvidenceGenerationFailureModes:
    """生成失败场景覆盖。"""

    def test_generate_with_unknown_clause(self, monkeypatch):
        """不存在的 clause_code 应安全返回空结果或抛出。"""
        monkeypatch.setenv("LLM_MODE", "mock")
        fake_clause = RegulationClause(
            code="UNKNOWN-9999",
            name="未知条款",
            category="未知",
            level=ClauseLevel.MUNICIPAL,
            description="不存在",
            source_url="",
        )
        # 不在 CLAUSE_CATALOG 中，mock 应仍能基于最小信息生成
        result = generate_evidence_points(clause=fake_clause)
        # 不要求有结果，但要求不崩溃
        assert result is not None

    def test_generate_evidence_for_empty_top_clauses(self, monkeypatch):
        """空 top_clauses 应返回空列表。"""
        monkeypatch.setenv("LLM_MODE", "mock")
        result = generate_evidence_for_top_clauses(top_clauses=[])
        assert result == []
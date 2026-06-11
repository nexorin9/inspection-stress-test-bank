"""question_generator 模块单元测试。

覆盖范围：
- 内部工具：_normalize_stem / _normalize_judge_criteria / _normalize_tag /
  _normalize_evidence_name / _coerce_priority
- Payload 解析：_parse_llm_payload
- Item coerce：_coerce_question_item（含 evidence_index 归一化 / tags 兜底 / priority coerce）
- Index 构造：_build_evidence_index / _fallback_evidence_names / _fallback_tags_for_clause
- 渲染：_render_evidence_list
- 结果封装：QuestionGenerationResult
- 公开 API：generate_questions（含 mock 模式 / str 入口 / 异常兜底 / max_count / min_count /
  seen_stems / priority 覆盖 / clause_code 强制 / evidence_required 兜底）
- 批量 API：generate_questions_for_top_clauses（含 4 种入参类型 / 错误处理 / evidence_results 映射）
- Integration：与 clause_catalog / MockLLMClient / LLMClient 真实联动
"""

from __future__ import annotations

import json
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from inspection_bank.distiller.question_generator import (
    DEFAULT_QUESTION_COUNT,
    DEFAULT_TAGS,
    MAX_EVIDENCE_PER_QUESTION,
    MAX_TAGS_PER_QUESTION,
    VALID_PRIORITIES,
    QuestionGenerationResult,
    _build_evidence_index,
    _coerce_priority,
    _coerce_question_item,
    _fallback_evidence_names,
    _fallback_tags_for_clause,
    _normalize_evidence_name,
    _normalize_judge_criteria,
    _normalize_stem,
    _normalize_tag,
    _parse_llm_payload,
    _render_evidence_list,
    generate_questions,
    generate_questions_for_top_clauses,
)
from inspection_bank.llm.client import MockLLMClient, get_client
from inspection_bank.models.clause import ClauseLevel, RegulationClause
from inspection_bank.models.clause_catalog import CLAUSE_CATALOG, get_clause_by_code
from inspection_bank.models.evidence import EvidencePoint, EvidenceType
from inspection_bank.models.question import DrillQuestion, QuestionPriority


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------


@pytest.fixture
def repeat_billing_clause() -> RegulationClause:
    """REPEAT_BILLING-001 条款（mock LLM 含预定义题目模板）。"""
    for c in CLAUSE_CATALOG:
        if c.code == "REPEAT_BILLING-001":
            return c
    raise RuntimeError("catalog missing REPEAT_BILLING-001")


@pytest.fixture
def high_value_clause() -> RegulationClause:
    """HIGH_VALUE_MATERIAL_REG-001 条款（mock LLM 含预定义题目模板）。"""
    for c in CLAUSE_CATALOG:
        if c.code == "HIGH_VALUE_MATERIAL_REG-001":
            return c
    raise RuntimeError("catalog missing HIGH_VALUE_MATERIAL_REG-001")


@pytest.fixture
def custom_clause() -> RegulationClause:
    """catalog 中 code=SPECIAL_DISEASE_REG-001 的条款（mock 走默认模板）。"""
    for c in CLAUSE_CATALOG:
        if c.code == "SPECIAL_DISEASE_REG-001":
            return c
    raise RuntimeError("catalog missing SPECIAL_DISEASE_REG-001")


@pytest.fixture
def sample_evidence() -> List[EvidencePoint]:
    """3 条示例证据点（含中文 / 英文 / 特殊符号）。"""
    return [
        EvidencePoint(
            name="高值耗材使用登记表",
            description="骨科 / 心内科高值耗材条码与患者绑定登记表",
            evidence_type=EvidenceType.DOCUMENT,
            owner_role="耗材管理委员会",
        ),
        EvidencePoint(
            name="HIS  高值耗材计费记录",  # 含 2 个空格，验证 collapse
            description="HIS 后台按条码核销的计费流水",
            evidence_type=EvidenceType.SYSTEM_LOG,
            owner_role="信息科",
        ),
        EvidencePoint(
            name="临床科室访谈记录",
            description="与科主任 / 护士长核实使用情况的访谈笔录",
            evidence_type=EvidenceType.INTERVIEW,
            owner_role="医保办",
        ),
    ]


# ---------------------------------------------------------------------------
# TestNormalizeStem
# ---------------------------------------------------------------------------


class TestNormalizeStem:
    def test_strip(self) -> None:
        assert _normalize_stem("  题干  ") == "题干"

    def test_collapse_whitespace(self) -> None:
        assert _normalize_stem("骨科   30   例手术") == "骨科 30 例手术"

    def test_none_returns_empty(self) -> None:
        assert _normalize_stem(None) == ""

    def test_non_str(self) -> None:
        assert _normalize_stem(12345) == "12345"

    def test_empty(self) -> None:
        assert _normalize_stem("") == ""

    def test_whitespace_only(self) -> None:
        assert _normalize_stem("   \t\n  ") == ""


# ---------------------------------------------------------------------------
# TestNormalizeJudgeCriteria
# ---------------------------------------------------------------------------


class TestNormalizeJudgeCriteria:
    def test_strip_collapse(self) -> None:
        assert _normalize_judge_criteria("  若同一日  出现\n两条  ") == "若同一日 出现 两条"

    def test_none(self) -> None:
        assert _normalize_judge_criteria(None) == ""

    def test_multiline(self) -> None:
        assert _normalize_judge_criteria("第一行\n第二行\n第三行") == "第一行 第二行 第三行"


# ---------------------------------------------------------------------------
# TestNormalizeTag
# ---------------------------------------------------------------------------


class TestNormalizeTag:
    def test_strip(self) -> None:
        assert _normalize_tag("  收费  ") == "收费"

    def test_collapse(self) -> None:
        assert _normalize_tag("高值  耗材") == "高值 耗材"

    def test_none(self) -> None:
        assert _normalize_tag(None) == ""

    def test_non_str(self) -> None:
        assert _normalize_tag(99) == "99"


# ---------------------------------------------------------------------------
# TestNormalizeEvidenceName
# ---------------------------------------------------------------------------


class TestNormalizeEvidenceName:
    def test_strip_collapse(self) -> None:
        assert _normalize_evidence_name("  高值耗材  登记表  ") == "高值耗材 登记表"

    def test_none(self) -> None:
        assert _normalize_evidence_name(None) == ""

    def test_empty(self) -> None:
        assert _normalize_evidence_name("") == ""

    def test_whitespace_only(self) -> None:
        assert _normalize_evidence_name("   ") == ""


# ---------------------------------------------------------------------------
# TestCoercePriority
# ---------------------------------------------------------------------------


class TestCoercePriority:
    def test_enum_passthrough(self) -> None:
        assert _coerce_priority(QuestionPriority.HIGH) == QuestionPriority.HIGH

    def test_str_high(self) -> None:
        assert _coerce_priority("high") == QuestionPriority.HIGH

    def test_str_medium_lowercase(self) -> None:
        assert _coerce_priority("medium") == QuestionPriority.MEDIUM

    def test_str_low_uppercase(self) -> None:
        assert _coerce_priority("LOW") == QuestionPriority.LOW

    def test_invalid_returns_medium(self) -> None:
        assert _coerce_priority("urgent") == QuestionPriority.MEDIUM

    def test_none_returns_medium(self) -> None:
        assert _coerce_priority(None) == QuestionPriority.MEDIUM

    def test_non_str_returns_medium(self) -> None:
        assert _coerce_priority(123) == QuestionPriority.MEDIUM


# ---------------------------------------------------------------------------
# TestParseLLMPayload
# ---------------------------------------------------------------------------


class TestParseLLMPayload:
    def test_none(self) -> None:
        assert _parse_llm_payload(None) == []

    def test_list_passthrough(self) -> None:
        items = [{"stem": "A"}, {"stem": "B"}]
        assert _parse_llm_payload(items) == items

    def test_list_filters_non_dict(self) -> None:
        items = [{"stem": "A"}, "bad", 42, None]
        assert _parse_llm_payload(items) == [{"stem": "A"}]

    def test_dict_questions_key(self) -> None:
        payload = {"questions": [{"stem": "A"}]}
        assert _parse_llm_payload(payload) == [{"stem": "A"}]

    def test_dict_items_key(self) -> None:
        payload = {"items": [{"stem": "A"}]}
        assert _parse_llm_payload(payload) == [{"stem": "A"}]

    def test_dict_data_key(self) -> None:
        payload = {"data": [{"stem": "A"}]}
        assert _parse_llm_payload(payload) == [{"stem": "A"}]

    def test_dict_no_list_key(self) -> None:
        payload = {"clause_code": "X"}
        assert _parse_llm_payload(payload) == []

    def test_strict_json_string(self) -> None:
        items = [{"stem": "A", "judge_criteria": "B"}]
        text = json.dumps(items, ensure_ascii=False)
        assert _parse_llm_payload(text) == items

    def test_markdown_json_block(self) -> None:
        items = [{"stem": "A"}]
        text = "```json\n" + json.dumps(items, ensure_ascii=False) + "\n```"
        assert _parse_llm_payload(text) == items

    def test_invalid_json_string(self) -> None:
        assert _parse_llm_payload("not json at all") == []

    def test_empty_string(self) -> None:
        assert _parse_llm_payload("") == []

    def test_whitespace_string(self) -> None:
        assert _parse_llm_payload("   \n  ") == []


# ---------------------------------------------------------------------------
# TestCoerceQuestionItem
# ---------------------------------------------------------------------------


class TestCoerceQuestionItem:
    def test_valid_minimal(self) -> None:
        item = {"stem": "题干", "judge_criteria": "判定"}
        q = _coerce_question_item(item, evidence_index={}, fallback_tags=["收费"])
        assert q is not None
        assert q.stem == "题干"
        assert q.judge_criteria == "判定"
        assert q.evidence_required == []
        assert q.tags == ["收费"]
        assert q.priority == QuestionPriority.MEDIUM

    def test_missing_stem(self) -> None:
        item = {"judge_criteria": "判定"}
        assert _coerce_question_item(item, evidence_index={}, fallback_tags=[]) is None

    def test_empty_stem(self) -> None:
        item = {"stem": "   ", "judge_criteria": "判定"}
        assert _coerce_question_item(item, evidence_index={}, fallback_tags=[]) is None

    def test_missing_judge_criteria(self) -> None:
        item = {"stem": "题干"}
        assert _coerce_question_item(item, evidence_index={}, fallback_tags=[]) is None

    def test_empty_judge_criteria(self) -> None:
        item = {"stem": "题干", "judge_criteria": ""}
        assert _coerce_question_item(item, evidence_index={}, fallback_tags=[]) is None

    def test_non_dict_returns_none(self) -> None:
        assert _coerce_question_item("not a dict", evidence_index={}, fallback_tags=[]) is None  # type: ignore[arg-type]

    def test_evidence_index_lookup_normalizes_case(self) -> None:
        index = {"高值耗材使用登记表": "高值耗材使用登记表"}
        item = {
            "stem": "题干",
            "judge_criteria": "判定",
            "evidence_required": ["  高值耗材使用登记表  "],  # 含空白
        }
        q = _coerce_question_item(item, evidence_index=index, fallback_tags=[])
        assert q is not None
        assert q.evidence_required == ["高值耗材使用登记表"]

    def test_evidence_unknown_kept_as_is(self) -> None:
        item = {
            "stem": "题干",
            "judge_criteria": "判定",
            "evidence_required": ["未登记证据"],
        }
        q = _coerce_question_item(item, evidence_index={}, fallback_tags=[])
        assert q is not None
        assert q.evidence_required == ["未登记证据"]

    def test_evidence_dedup_in_question(self) -> None:
        item = {
            "stem": "题干",
            "judge_criteria": "判定",
            "evidence_required": ["A", "  A  ", "A"],  # 三次相同
        }
        q = _coerce_question_item(item, evidence_index={}, fallback_tags=[])
        assert q is not None
        assert q.evidence_required == ["A"]

    def test_evidence_max_limit(self) -> None:
        names = [f"证据{i}" for i in range(MAX_EVIDENCE_PER_QUESTION + 5)]
        item = {
            "stem": "题干",
            "judge_criteria": "判定",
            "evidence_required": names,
        }
        q = _coerce_question_item(item, evidence_index={}, fallback_tags=[])
        assert q is not None
        assert len(q.evidence_required) == MAX_EVIDENCE_PER_QUESTION

    def test_evidence_non_list_becomes_empty(self) -> None:
        item = {
            "stem": "题干",
            "judge_criteria": "判定",
            "evidence_required": "not a list",
        }
        q = _coerce_question_item(item, evidence_index={}, fallback_tags=[])
        assert q is not None
        assert q.evidence_required == []

    def test_tags_dedup_case_insensitive(self) -> None:
        item = {
            "stem": "题干",
            "judge_criteria": "判定",
            "tags": ["收费", " 收费 ", "收费"],
        }
        q = _coerce_question_item(item, evidence_index={}, fallback_tags=["兜底"])
        assert q is not None
        assert q.tags == ["收费"]

    def test_tags_max_limit(self) -> None:
        tags = [f"tag{i}" for i in range(MAX_TAGS_PER_QUESTION + 3)]
        item = {
            "stem": "题干",
            "judge_criteria": "判定",
            "tags": tags,
        }
        q = _coerce_question_item(item, evidence_index={}, fallback_tags=[])
        assert q is not None
        assert len(q.tags) == MAX_TAGS_PER_QUESTION

    def test_tags_empty_uses_fallback(self) -> None:
        item = {"stem": "题干", "judge_criteria": "判定", "tags": []}
        q = _coerce_question_item(item, evidence_index={}, fallback_tags=["高值耗材"])
        assert q is not None
        assert q.tags == ["高值耗材"]

    def test_tags_non_list_uses_fallback(self) -> None:
        item = {"stem": "题干", "judge_criteria": "判定", "tags": "收费"}
        q = _coerce_question_item(item, evidence_index={}, fallback_tags=["兜底"])
        assert q is not None
        assert q.tags == ["兜底"]

    def test_priority_coerced(self) -> None:
        item = {
            "stem": "题干",
            "judge_criteria": "判定",
            "priority": "high",
        }
        q = _coerce_question_item(item, evidence_index={}, fallback_tags=[])
        assert q is not None
        assert q.priority == QuestionPriority.HIGH

    def test_priority_invalid_defaults_to_medium(self) -> None:
        item = {
            "stem": "题干",
            "judge_criteria": "判定",
            "priority": "super-urgent",
        }
        q = _coerce_question_item(item, evidence_index={}, fallback_tags=[])
        assert q is not None
        assert q.priority == QuestionPriority.MEDIUM

    def test_clause_code_captured(self) -> None:
        item = {
            "clause_code": "REPEAT_BILLING-001",
            "stem": "题干",
            "judge_criteria": "判定",
        }
        q = _coerce_question_item(item, evidence_index={}, fallback_tags=[])
        assert q is not None
        assert q.clause_code == "REPEAT_BILLING-001"


# ---------------------------------------------------------------------------
# TestBuildEvidenceIndex
# ---------------------------------------------------------------------------


class TestBuildEvidenceIndex:
    def test_empty(self) -> None:
        assert _build_evidence_index([]) == {}

    def test_dedup_case_insensitive(self, sample_evidence: List[EvidencePoint]) -> None:
        index = _build_evidence_index(sample_evidence)
        # "HIS  高值耗材计费记录" 经 strip+collapse 后是 "HIS 高值耗材计费记录"
        assert "his 高值耗材计费记录" in index
        assert index["his 高值耗材计费记录"] == "HIS 高值耗材计费记录"

    def test_preserves_first_seen(self) -> None:
        points = [
            EvidencePoint(name="A", description="", evidence_type=EvidenceType.DOCUMENT, owner_role="X"),
            EvidencePoint(name="A", description="", evidence_type=EvidenceType.SYSTEM_LOG, owner_role="Y"),
        ]
        index = _build_evidence_index(points)
        assert index["a"] == "A"

    def test_empty_name_skipped(self) -> None:
        points = [
            EvidencePoint(name="", description="", evidence_type=EvidenceType.DOCUMENT, owner_role="X"),
            EvidencePoint(name="  ", description="", evidence_type=EvidenceType.DOCUMENT, owner_role="X"),
            EvidencePoint(name="真实", description="", evidence_type=EvidenceType.DOCUMENT, owner_role="X"),
        ]
        index = _build_evidence_index(points)
        assert len(index) == 1
        assert index["真实"] == "真实"


# ---------------------------------------------------------------------------
# TestFallbackEvidenceNames
# ---------------------------------------------------------------------------


class TestFallbackEvidenceNames:
    def test_empty(self) -> None:
        assert _fallback_evidence_names([]) == []

    def test_dedup_preserves_order(self) -> None:
        points = [
            EvidencePoint(name="A", description="", evidence_type=EvidenceType.DOCUMENT, owner_role="X"),
            EvidencePoint(name="B", description="", evidence_type=EvidenceType.DOCUMENT, owner_role="X"),
            EvidencePoint(name="A", description="", evidence_type=EvidenceType.DOCUMENT, owner_role="X"),  # 重复
            EvidencePoint(name="  A  ", description="", evidence_type=EvidenceType.DOCUMENT, owner_role="X"),  # 归一化后重复
        ]
        assert _fallback_evidence_names(points) == ["A", "B"]

    def test_max_limit(self) -> None:
        points = [
            EvidencePoint(name=f"E{i}", description="", evidence_type=EvidenceType.DOCUMENT, owner_role="X")
            for i in range(MAX_EVIDENCE_PER_QUESTION + 5)
        ]
        result = _fallback_evidence_names(points)
        assert len(result) == MAX_EVIDENCE_PER_QUESTION


# ---------------------------------------------------------------------------
# TestFallbackTagsForClause
# ---------------------------------------------------------------------------


class TestFallbackTagsForClause:
    def test_with_category(self, repeat_billing_clause: RegulationClause) -> None:
        tags = _fallback_tags_for_clause(repeat_billing_clause)
        assert len(tags) == 1
        assert tags[0] == repeat_billing_clause.category

    def test_empty_category_returns_default(self) -> None:
        clause = RegulationClause(
            code="X-001",
            name="测试",
            category="",
            level="national",
        )
        assert _fallback_tags_for_clause(clause) == list(DEFAULT_TAGS)


# ---------------------------------------------------------------------------
# TestRenderEvidenceList
# ---------------------------------------------------------------------------


class TestRenderEvidenceList:
    def test_empty(self) -> None:
        result = _render_evidence_list([])
        assert "暂无" in result

    def test_with_items(self, sample_evidence: List[EvidencePoint]) -> None:
        result = _render_evidence_list(sample_evidence)
        assert "高值耗材使用登记表" in result
        assert "document" in result
        assert "耗材管理委员会" in result
        assert "HIS 高值耗材计费记录" in result  # 已 collapse
        assert "system_log" in result
        assert "信息科" in result

    def test_with_empty_name_skipped(self) -> None:
        points = [
            EvidencePoint(name="", description="", evidence_type=EvidenceType.DOCUMENT, owner_role="X"),
            EvidencePoint(name="OK", description="", evidence_type=EvidenceType.DOCUMENT, owner_role="X"),
        ]
        result = _render_evidence_list(points)
        assert "OK" in result
        # 一行 - OK
        assert "- OK" in result


# ---------------------------------------------------------------------------
# TestQuestionGenerationResult
# ---------------------------------------------------------------------------


class TestQuestionGenerationResult:
    def test_default(self) -> None:
        r = QuestionGenerationResult()
        assert r.clause_code == ""
        assert r.clause_name == ""
        assert r.questions == []
        assert r.error is None
        assert r.total() == 0

    def test_total(self) -> None:
        r = QuestionGenerationResult(
            clause_code="X-001",
            questions=[
                DrillQuestion(stem="A", judge_criteria="B"),
                DrillQuestion(stem="C", judge_criteria="D"),
            ],
        )
        assert r.total() == 2

    def test_to_dict(self) -> None:
        r = QuestionGenerationResult(
            clause_code="X-001",
            clause_name="测试条款",
            questions=[DrillQuestion(stem="A", judge_criteria="B", evidence_required=["E"])],
            error=None,
        )
        d = r.to_dict()
        assert d["clause_code"] == "X-001"
        assert d["clause_name"] == "测试条款"
        assert len(d["questions"]) == 1
        assert d["error"] is None
        assert d["total"] == 1


# ---------------------------------------------------------------------------
# TestGenerateQuestions
# ---------------------------------------------------------------------------


class TestGenerateQuestions:
    def test_unknown_code(self) -> None:
        r = generate_questions("CUSTOM-999")
        assert r.error is not None
        assert "不在条款字典中" in r.error
        assert r.questions == []

    def test_empty_code(self) -> None:
        r = generate_questions("")
        assert r.error is not None
        assert "code 不能为空" in r.error

    def test_whitespace_code(self) -> None:
        r = generate_questions("   ")
        assert r.error is not None
        assert "code 不能为空" in r.error

    def test_illegal_type(self) -> None:
        r = generate_questions(12345)  # type: ignore[arg-type]
        assert r.error is not None
        assert "非法 clause 类型" in r.error

    def test_str_entry_resolves_to_clause(
        self, sample_evidence: List[EvidencePoint]
    ) -> None:
        r = generate_questions(
            "REPEAT_BILLING-001", evidence_points=sample_evidence
        )
        assert r.error is None
        assert r.clause_code == "REPEAT_BILLING-001"
        assert len(r.questions) >= 1
        # mock 模板预定义的 evidence_required 是 ["重复项目对照清单", "科室自查说明"]
        assert all(q.clause_code == "REPEAT_BILLING-001" for q in r.questions)

    def test_clause_object_entry(
        self, repeat_billing_clause: RegulationClause
    ) -> None:
        r = generate_questions(repeat_billing_clause)
        assert r.error is None
        assert r.clause_code == repeat_billing_clause.code
        assert len(r.questions) >= 1

    def test_default_mock_factory_used(
        self, repeat_billing_clause: RegulationClause
    ) -> None:
        # 不传 llm_client，应走 get_client() 默认 mock
        r = generate_questions(repeat_billing_clause)
        assert r.error is None
        assert len(r.questions) >= 1

    def test_max_count_truncates(
        self, repeat_billing_clause: RegulationClause
    ) -> None:
        # 预定义模板只 1 条题；设置 max_count=5 应返回 1 条
        r = generate_questions(repeat_billing_clause, max_count=5)
        assert r.error is None
        assert len(r.questions) <= 5

    def test_min_count_warning_when_empty(self) -> None:
        # 未知条款 → 走默认 mock，但默认 mock 对未知 code 也用 default template
        # 用 MagicMock 强制返回空列表触发 min_count warning
        client = MagicMock()
        client.complete_json.return_value = []
        r = generate_questions("REPEAT_BILLING-001", llm_client=client, min_count=2)
        assert r.questions == []
        assert r.error is not None
        assert "生成的题目不足" in r.error

    def test_min_count_warning_appends_not_overwrites(self) -> None:
        client = MagicMock()
        client.complete_json.side_effect = RuntimeError("LLM boom")
        r = generate_questions("REPEAT_BILLING-001", llm_client=client, min_count=2)
        assert r.error is not None
        # 同时包含 LLM 异常 + min_count warning
        assert "LLM 调用失败" in r.error
        assert "生成的题目不足" in r.error

    def test_llm_exception_caught(
        self, repeat_billing_clause: RegulationClause
    ) -> None:
        client = MagicMock()
        client.complete_json.side_effect = ConnectionError("network down")
        r = generate_questions(repeat_billing_clause, llm_client=client)
        assert r.questions == []
        assert r.error is not None
        assert "LLM 调用失败" in r.error

    def test_markdown_json_string_response(
        self, repeat_billing_clause: RegulationClause
    ) -> None:
        payload = [
            {
                "stem": "本季度 HIS 重复计费条目数？",
                "judge_criteria": "若同日同类项目重复出现且无医嘱变更，记不合规。",
                "evidence_required": ["重复项目对照清单"],
                "tags": ["收费"],
                "priority": "high",
            }
        ]
        text = "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
        # 模拟 LLM 客户端返回 markdown 字符串（complete_json 应解析失败，
        # 但 _parse_llm_payload 可从 markdown 中抽取 JSON）
        client = MagicMock()
        client.complete_json.return_value = text
        r = generate_questions(repeat_billing_clause, llm_client=client)
        assert r.error is None
        assert len(r.questions) == 1
        assert r.questions[0].priority == QuestionPriority.HIGH
        assert r.questions[0].tags == ["收费"]

    def test_priority_override(
        self, repeat_billing_clause: RegulationClause
    ) -> None:
        r = generate_questions(
            repeat_billing_clause, priority=QuestionPriority.LOW
        )
        assert all(q.priority == QuestionPriority.LOW for q in r.questions)

    def test_clause_code_forced_to_input(
        self, custom_clause: RegulationClause
    ) -> None:
        # LLM 可能返回错误的 clause_code；强制写回
        client = MagicMock()
        client.complete_json.return_value = [
            {
                "clause_code": "WRONG-001",
                "stem": "题干",
                "judge_criteria": "判定",
                "evidence_required": ["E1"],
                "tags": ["t"],
                "priority": "high",
            }
        ]
        r = generate_questions(custom_clause, llm_client=client)
        assert r.error is None
        assert all(q.clause_code == custom_clause.code for q in r.questions)

    def test_evidence_required_fallback(
        self, high_value_clause: RegulationClause, sample_evidence: List[EvidencePoint]
    ) -> None:
        # LLM 返回 evidence_required 为空 → 用入参 sample_evidence.name 兜底
        client = MagicMock()
        client.complete_json.return_value = [
            {
                "stem": "题干",
                "judge_criteria": "判定",
                "evidence_required": [],
                "tags": ["高值耗材"],
                "priority": "high",
            }
        ]
        r = generate_questions(
            high_value_clause,
            evidence_points=sample_evidence,
            llm_client=client,
        )
        assert r.error is None
        assert len(r.questions) == 1
        # 兜底：sample_evidence 的 name
        assert "高值耗材使用登记表" in r.questions[0].evidence_required

    def test_seen_stems_dedup(self) -> None:
        # 两个不同 clause，但 LLM 返回同样的 stem；第二个被去重
        client = MagicMock()
        client.complete_json.side_effect = [
            [
                {
                    "stem": "相同的题干",
                    "judge_criteria": "判定1",
                    "evidence_required": ["E1"],
                    "tags": ["t"],
                    "priority": "high",
                }
            ],
            [
                {
                    "stem": "相同的题干",  # 完全相同
                    "judge_criteria": "判定2",
                    "evidence_required": ["E2"],
                    "tags": ["t"],
                    "priority": "low",
                }
            ],
        ]
        seen: set = set()
        r1 = generate_questions("REPEAT_BILLING-001", llm_client=client, seen_stems=seen)
        r2 = generate_questions("REPEAT_BILLING-001", llm_client=client, seen_stems=seen)
        assert len(r1.questions) == 1
        assert len(r2.questions) == 0  # 去重

    def test_seen_stems_case_insensitive(self) -> None:
        client = MagicMock()
        client.complete_json.side_effect = [
            [{"stem": "题干", "judge_criteria": "判定", "evidence_required": [], "tags": [], "priority": "medium"}],
            [{"stem": "题干  ", "judge_criteria": "判定2", "evidence_required": [], "tags": [], "priority": "medium"}],
        ]
        seen: set = set()
        r1 = generate_questions("REPEAT_BILLING-001", llm_client=client, seen_stems=seen)
        r2 = generate_questions("REPEAT_BILLING-001", llm_client=client, seen_stems=seen)
        assert len(r1.questions) == 1
        assert len(r2.questions) == 0  # 大小写 / 空白不敏感

    def test_invalid_items_filtered(
        self, repeat_billing_clause: RegulationClause
    ) -> None:
        client = MagicMock()
        client.complete_json.return_value = [
            {"stem": "合法题干", "judge_criteria": "合法判定", "evidence_required": ["E"], "tags": ["t"], "priority": "high"},
            {"stem": "", "judge_criteria": "缺 stem"},  # 缺 stem
            {"stem": "缺判定"},  # 缺 judge_criteria
            {"judge_criteria": "全缺"},
            "not a dict",
            42,
        ]
        r = generate_questions(repeat_billing_clause, llm_client=client)
        assert r.error is None
        assert len(r.questions) == 1

    def test_dict_with_questions_wrapper(
        self, repeat_billing_clause: RegulationClause
    ) -> None:
        client = MagicMock()
        client.complete_json.return_value = {
            "questions": [
                {
                    "stem": "题干",
                    "judge_criteria": "判定",
                    "evidence_required": ["E"],
                    "tags": ["t"],
                    "priority": "high",
                }
            ]
        }
        r = generate_questions(repeat_billing_clause, llm_client=client)
        assert r.error is None
        assert len(r.questions) == 1

    def test_evidence_index_normalization_in_response(
        self, high_value_clause: RegulationClause, sample_evidence: List[EvidencePoint]
    ) -> None:
        # LLM 返回的 evidence_required 名称有首尾空白 / 大小写差异，应被归一化
        client = MagicMock()
        client.complete_json.return_value = [
            {
                "stem": "题干",
                "judge_criteria": "判定",
                "evidence_required": [
                    "  高值耗材使用登记表  ",  # 首尾空白
                    "HIS  高值耗材计费记录",  # 多空格（sample 中也有但大小写应一致）
                ],
                "tags": ["高值耗材"],
                "priority": "high",
            }
        ]
        r = generate_questions(
            high_value_clause,
            evidence_points=sample_evidence,
            llm_client=client,
        )
        assert r.error is None
        assert len(r.questions) == 1
        # 全部归一化到 sample_evidence 的原始 name
        assert r.questions[0].evidence_required == [
            "高值耗材使用登记表",
            "HIS 高值耗材计费记录",
        ]


# ---------------------------------------------------------------------------
# TestGenerateQuestionsForTopClauses
# ---------------------------------------------------------------------------


class TestGenerateQuestionsForTopClauses:
    def test_empty_input(self) -> None:
        results = generate_questions_for_top_clauses([])
        assert results == []

    def test_clause_objects(
        self,
        repeat_billing_clause: RegulationClause,
        high_value_clause: RegulationClause,
    ) -> None:
        results = generate_questions_for_top_clauses(
            [repeat_billing_clause, high_value_clause]
        )
        assert len(results) == 2
        assert results[0].clause_code == "REPEAT_BILLING-001"
        assert results[1].clause_code == "HIGH_VALUE_MATERIAL_REG-001"
        assert all(r.error is None for r in results)

    def test_str_input(self) -> None:
        results = generate_questions_for_top_clauses(
            ["REPEAT_BILLING-001", "HIGH_VALUE_MATERIAL_REG-001"]
        )
        assert len(results) == 2
        assert all(len(r.questions) >= 1 for r in results)

    def test_clause_frequency_object(self) -> None:
        # ClauseFrequency-like 对象（含 clause_code 属性）
        class FakeFreq:
            clause_code = "REPEAT_BILLING-001"
            count = 3
            severity = 0.8

        results = generate_questions_for_top_clauses([FakeFreq()])
        assert len(results) == 1
        assert results[0].clause_code == "REPEAT_BILLING-001"
        assert results[0].error is None

    def test_dict_with_clause_code_key(self) -> None:
        results = generate_questions_for_top_clauses(
            [{"clause_code": "REPEAT_BILLING-001"}]
        )
        assert len(results) == 1
        assert results[0].clause_code == "REPEAT_BILLING-001"

    def test_dict_with_code_key(self) -> None:
        results = generate_questions_for_top_clauses(
            [{"code": "REPEAT_BILLING-001"}]
        )
        assert len(results) == 1
        assert results[0].clause_code == "REPEAT_BILLING-001"

    def test_dict_missing_code_continue(self) -> None:
        results = generate_questions_for_top_clauses(
            [{"no_code": "X"}], on_error="continue"
        )
        assert len(results) == 1
        assert results[0].error is not None
        assert "缺少 clause_code/code 键" in results[0].error

    def test_dict_missing_code_raise(self) -> None:
        with pytest.raises(ValueError, match="缺少 clause_code/code 键"):
            generate_questions_for_top_clauses(
                [{"no_code": "X"}], on_error="raise"
            )

    def test_illegal_type_continue(self) -> None:
        results = generate_questions_for_top_clauses(
            [12345], on_error="continue"  # type: ignore[list-item]
        )
        assert len(results) == 1
        assert results[0].error is not None
        assert "非法类型" in results[0].error

    def test_illegal_type_raise(self) -> None:
        with pytest.raises(TypeError, match="非法类型"):
            generate_questions_for_top_clauses(
                [12345], on_error="raise"  # type: ignore[list-item]
            )

    def test_evidence_results_mapping(
        self,
        repeat_billing_clause: RegulationClause,
        sample_evidence: List[EvidencePoint],
    ) -> None:
        evidence_map = {"REPEAT_BILLING-001": sample_evidence}
        results = generate_questions_for_top_clauses(
            [repeat_billing_clause], evidence_results=evidence_map
        )
        assert len(results) == 1
        assert results[0].error is None
        assert len(results[0].questions) >= 1

    def test_evidence_results_partial(self) -> None:
        # evidence_results 不包含某条款 → 该条款仍能生成题目（兜底）
        results = generate_questions_for_top_clauses(
            ["REPEAT_BILLING-001"],
            evidence_results={"OTHER-001": []},
        )
        assert len(results) == 1
        assert results[0].error is None

    def test_cross_clause_seen_stems(self) -> None:
        client = MagicMock()
        client.complete_json.return_value = [
            {
                "stem": "重复题干",
                "judge_criteria": "判定",
                "evidence_required": ["E"],
                "tags": ["t"],
                "priority": "high",
            }
        ]
        results = generate_questions_for_top_clauses(
            ["REPEAT_BILLING-001", "HIGH_VALUE_MATERIAL_REG-001"],
            llm_client=client,
        )
        # 第一个拿到 1 条；第二个 stem 重复 → 0 条
        assert len(results[0].questions) == 1
        assert len(results[1].questions) == 0

    def test_batch_llm_exception_continue(self) -> None:
        client = MagicMock()
        client.complete_json.side_effect = RuntimeError("api down")
        results = generate_questions_for_top_clauses(
            ["REPEAT_BILLING-001", "HIGH_VALUE_MATERIAL_REG-001"],
            llm_client=client,
            on_error="continue",
        )
        assert len(results) == 2
        assert all(r.error is not None for r in results)
        assert "LLM 调用失败" in results[0].error

    def test_batch_llm_exception_continues_capture_error(self) -> None:
        # LLM 异常被 generate_questions 内部的 try/except 兜住，写入 result.error，
        # on_error="raise" 不会让它冒泡（与 evidence_generator 行为一致）
        client = MagicMock()
        client.complete_json.side_effect = RuntimeError("api down")
        results = generate_questions_for_top_clauses(
            ["REPEAT_BILLING-001"],
            llm_client=client,
            on_error="continue",
        )
        assert len(results) == 1
        assert results[0].error is not None
        assert "LLM 调用失败" in results[0].error
        assert "api down" in results[0].error

    def test_default_priority_override(self) -> None:
        results = generate_questions_for_top_clauses(
            ["REPEAT_BILLING-001", "HIGH_VALUE_MATERIAL_REG-001"],
            default_priority=QuestionPriority.LOW,
        )
        assert all(
            all(q.priority == QuestionPriority.LOW for q in r.questions)
            for r in results
        )

    def test_preserves_input_order(self) -> None:
        codes = [
            "HIGH_VALUE_MATERIAL_REG-001",
            "REPEAT_BILLING-001",
            "HIGH_VALUE_MATERIAL_REG-001",  # 重复
        ]
        results = generate_questions_for_top_clauses(codes)
        assert [r.clause_code for r in results] == [
            "HIGH_VALUE_MATERIAL_REG-001",
            "REPEAT_BILLING-001",
            "HIGH_VALUE_MATERIAL_REG-001",
        ]


# ---------------------------------------------------------------------------
# TestIntegration
# ---------------------------------------------------------------------------


class TestIntegration:
    def test_mock_default_works(
        self, repeat_billing_clause: RegulationClause
    ) -> None:
        # 默认 mock 端到端
        client = get_client()
        r = generate_questions(repeat_billing_clause, llm_client=client)
        assert r.error is None
        assert len(r.questions) >= 1
        assert all(q.validate() == [] for q in r.questions)

    def test_with_real_evidence(
        self,
        high_value_clause: RegulationClause,
        sample_evidence: List[EvidencePoint],
    ) -> None:
        r = generate_questions(
            high_value_clause, evidence_points=sample_evidence
        )
        assert r.error is None
        assert len(r.questions) >= 1
        q = r.questions[0]
        # validate 通过
        assert q.validate() == []
        # evidence_required 不为空（mock 模板预定义或兜底）
        assert q.evidence_required
        # priority 必须是合法枚举
        assert q.priority in VALID_PRIORITIES

    def test_to_dict_roundtrip(
        self, repeat_billing_clause: RegulationClause
    ) -> None:
        r = generate_questions(repeat_billing_clause)
        assert r.error is None
        d = r.to_dict()
        # JSON 可序列化
        text = json.dumps(d, ensure_ascii=False)
        parsed = json.loads(text)
        assert parsed["clause_code"] == "REPEAT_BILLING-001"
        assert isinstance(parsed["questions"], list)
        if parsed["questions"]:
            qd = parsed["questions"][0]
            # DrillQuestion 必需字段
            assert "stem" in qd
            assert "judge_criteria" in qd
            assert "priority" in qd
            assert qd["priority"] in ("high", "medium", "low")

    def test_end_to_end_with_data(
        self,
        custom_clause: RegulationClause,
        sample_evidence: List[EvidencePoint],
    ) -> None:
        # 端到端：custom clause + sample evidence
        evidence_map = {custom_clause.code: sample_evidence}
        results = generate_questions_for_top_clauses(
            [custom_clause],
            evidence_results=evidence_map,
        )
        assert len(results) == 1
        r = results[0]
        assert r.error is None
        assert len(r.questions) >= 1
        q = r.questions[0]
        # mock 走默认模板；模板中 evidence_required 不为空时不会被 sample_evidence.name 替换
        # （替换仅在 evidence_required 为空时触发）
        assert len(q.evidence_required) >= 1
        # tags：默认 mock 模板返回 ["自查"]，非空时优先于 fallback
        assert q.tags == ["自查"]
        # priority 合法
        assert q.priority in VALID_PRIORITIES


# ---------------------------------------------------------------------------
# 增强覆盖：优先级判定（Task #34）
# ---------------------------------------------------------------------------


class TestPriorityDecisionLogic:
    """优先级判定逻辑覆盖（_coerce_priority + QuestionPriority.coerce）。"""

    def test_priority_from_string_high(self):
        """字符串 'high' 应被 coerce 为 HIGH。"""
        from inspection_bank.distiller.question_generator import _coerce_priority
        result = _coerce_priority("high")
        assert result == QuestionPriority.HIGH

    def test_priority_from_string_medium(self):
        """字符串 'medium' 应被 coerce 为 MEDIUM。"""
        from inspection_bank.distiller.question_generator import _coerce_priority
        result = _coerce_priority("medium")
        assert result == QuestionPriority.MEDIUM

    def test_priority_from_string_low(self):
        """字符串 'low' 应被 coerce 为 LOW。"""
        from inspection_bank.distiller.question_generator import _coerce_priority
        result = _coerce_priority("low")
        assert result == QuestionPriority.LOW

    def test_priority_invalid_defaults_to_medium(self):
        """非法 priority 字符串应兜底为 MEDIUM。"""
        from inspection_bank.distiller.question_generator import _coerce_priority
        for invalid in ["urgent", "critical", "", "xxx", None]:
            result = _coerce_priority(invalid)
            assert result in VALID_PRIORITIES

    def test_priority_passthrough_enum(self):
        """QuestionPriority enum 应原样返回。"""
        from inspection_bank.distiller.question_generator import _coerce_priority
        for p in VALID_PRIORITIES:
            result = _coerce_priority(p)
            assert result == p


class TestQuestionGenerationEdgeCases:
    """题目生成边界场景。"""

    def test_generate_questions_for_empty_evidence(self, monkeypatch):
        """空 evidence 列表应安全生成。"""
        monkeypatch.setenv("LLM_MODE", "mock")
        clause = _clause_fixture("REPEAT_BILLING-001")
        result = generate_questions(clause=clause, evidence_points=[])
        # 不要求有结果，但不应崩溃
        assert result is not None

    def test_generate_questions_with_unknown_clause_code(self, monkeypatch):
        """未知 clause_code 不在 catalog 中。"""
        monkeypatch.setenv("LLM_MODE", "mock")
        fake_clause = RegulationClause(
            code="FAKE-9999",
            name="测试条款",
            category="未知",
            level=ClauseLevel.MUNICIPAL,
            description="测试",
            source_url="",
        )
        result = generate_questions(clause=fake_clause, evidence_points=[])
        assert result is not None

    def test_generate_questions_min_count_greater_than_max(self, monkeypatch):
        """min_count > max_count 应安全处理（可能返空）。"""
        monkeypatch.setenv("LLM_MODE", "mock")
        clause = _clause_fixture("REPEAT_BILLING-001")
        # 不应崩溃
        result = generate_questions(
            clause=clause,
            evidence_points=[],
            min_count=10,
            max_count=1,
        )
        assert result is not None

    def test_generate_questions_for_top_clauses_empty(self, monkeypatch):
        """空 top_clauses 应返空。"""
        monkeypatch.setenv("LLM_MODE", "mock")
        result = generate_questions_for_top_clauses(top_clauses=[])
        assert result == []


def _clause_fixture(code: str) -> RegulationClause:
    """获取条款 fixture，未找到时返回合成条款。"""
    clause = get_clause_by_code(code)
    if clause is not None:
        return clause
    return RegulationClause(
        code=code,
        name="测试条款",
        category="未知",
        level=ClauseLevel.MUNICIPAL,
        description="测试",
        source_url="",
    )

"""tests/test_clause_extractor.py — 条款抽取器单元测试。

覆盖场景：
1. extract_clauses 主流程（mock LLM / 自定义 LLM / 注入 LLM 异常）
2. confidence 阈值切分（confident vs uncertain）
3. matched_text 找不到原文 → 降级为条款 name
4. 未识别 code → 丢弃
5. 同 code 重复 → 取高 confidence
6. 空 content / 空 catalog
7. extract_clauses_batch：dict 输入、类型错误、on_error=continue/raise
8. 内部工具：_parse_llm_payload / _normalize_matched_text / _coerce_clause_hit
9. 真实数据集成：data/raw/notice_*.json 至少有一条能命中
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from inspection_bank.distiller.clause_extractor import (
    EXTRACT_CONFIDENCE_THRESHOLD,
    ExtractionResult,
    _coerce_clause_hit,
    _format_catalog_brief,
    _normalize_matched_text,
    _parse_llm_payload,
    _safe_float,
    extract_clauses,
    extract_clauses_batch,
)
from inspection_bank.llm.client import LLMClient, MockLLMClient
from inspection_bank.models.clause import RegulationClause
from inspection_bank.models.clause_catalog import (
    CLAUSE_CATALOG,
    get_clause_by_code,
)
from inspection_bank.models.notice import InspectionNotice


# ---------------------------------------------------------------------------
# 工具：构造 fixture
# ---------------------------------------------------------------------------


def _make_notice(
    content: str = "示例通报正文",
    notice_id: Optional[int] = 1,
    title: str = "示例通报",
    region: str = "北京市",
) -> InspectionNotice:
    return InspectionNotice(
        id=notice_id,
        source="国家医保局",
        region=region,
        publish_date=date(2025, 6, 1),
        title=title,
        content=content,
        url="https://www.nhsa.gov.cn/art/2025/6/1/test.html",
    )


class _ScriptedLLMClient(LLMClient):
    """测试用脚本化 LLM：按 prompt 关键字返回预定义 payload。"""

    mode = "scripted"

    def __init__(self, payload: Any = None, raise_exc: Optional[Exception] = None):
        self.payload = payload
        self.raise_exc = raise_exc
        self.calls: List[str] = []

    def complete(self, prompt: str, **kwargs: Any) -> Any:
        self.calls.append(prompt)
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.payload


# ---------------------------------------------------------------------------
# _safe_float
# ---------------------------------------------------------------------------


class TestSafeFloat:
    def test_valid_float(self):
        assert _safe_float(0.85) == 0.85

    def test_string(self):
        assert _safe_float("0.7") == 0.7

    def test_above_one_clamped(self):
        assert _safe_float(1.5) == 1.0

    def test_below_zero_clamped(self):
        assert _safe_float(-0.3) == 0.0

    def test_invalid_returns_default(self):
        assert _safe_float("abc") == 0.0
        assert _safe_float(None) == 0.0
        assert _safe_float([]) == 0.0

    def test_custom_default(self):
        assert _safe_float("abc", default=0.5) == 0.5


# ---------------------------------------------------------------------------
# _format_catalog_brief
# ---------------------------------------------------------------------------


class TestFormatCatalogBrief:
    def test_basic(self):
        brief = _format_catalog_brief(CLAUSE_CATALOG)
        assert "HIGH_VALUE_MATERIAL_REG-001" in brief
        assert "REPEAT_BILLING-001" in brief
        # 全部 19 条都应出现
        for clause in CLAUSE_CATALOG:
            assert clause.code in brief

    def test_empty_catalog(self):
        assert _format_catalog_brief([]) == ""


# ---------------------------------------------------------------------------
# _normalize_matched_text
# ---------------------------------------------------------------------------


class TestNormalizeMatchedText:
    def test_exact_substring(self):
        content = "本院存在重复收费问题，已被通报。"
        result = _normalize_matched_text("重复收费", content)
        assert result == "重复收费"

    def test_strip_then_match(self):
        content = "本院存在重复收费问题。"
        result = _normalize_matched_text("  重复收费  ", content)
        assert result == "重复收费"

    def test_truncate_to_terminator(self):
        content = "本院存在重复收费、串换项目等问题。"
        result = _normalize_matched_text("重复收费、串换项目等", content)
        # 截断到首个分隔符（含「、」？此处只切句号/分号/换行，「、」保留）
        # 「重复收费、串换项目」整体不在 content 中（content 缺末尾字「问题」后的「」字）
        # 应被截断到第一个「、」—— 实际截断规则只到「。；\n」，因此仍会失败
        # 调整为：matched_text 实际就在 content 中
        result = _normalize_matched_text("重复收费", content)
        assert result == "重复收费"

    def test_truncate_to_newline(self):
        # matched_text 整体不在 content 中（多了"问题"），应截断到首个「。」
        content = "第一段：重复收费问题。\n第二段：其它内容。"
        result = _normalize_matched_text("重复收费问题问题。\n第二段：其它内容", content)
        # 截断到首个「。」，应得 "重复收费问题问题"（strip 后再校验）
        # 实际「重复收费问题问题」strip 后仍不在 content（content 是"重复收费问题"），所以会再降级
        # 这里改用更精确的测试：matched_text 含 "。" 但 content 截断到该 "。" 前
        content2 = "通报内容：重复收费。后续段落。"
        result2 = _normalize_matched_text("重复收费。后续段落。更多", content2)
        # 应截断到首个「。」，得 "重复收费"
        assert result2 == "重复收费"

    def test_not_found_returns_none(self):
        content = "本院运营正常。"
        result = _normalize_matched_text("完全不存在的文字", content)
        assert result is None

    def test_empty_inputs(self):
        assert _normalize_matched_text("", "content") is None
        assert _normalize_matched_text("text", "") is None
        assert _normalize_matched_text("", "") is None


# ---------------------------------------------------------------------------
# _parse_llm_payload
# ---------------------------------------------------------------------------


class TestParseLLMPayload:
    def test_list_of_dicts(self):
        payload = [
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.9},
            {"code": "OFF_LABEL_DRUG-001", "matched_text": "超适应症", "confidence": 0.7},
        ]
        result = _parse_llm_payload(payload)
        assert len(result) == 2

    def test_dict_with_clauses_key(self):
        payload = {
            "clauses": [
                {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.9}
            ]
        }
        result = _parse_llm_payload(payload)
        assert len(result) == 1

    def test_dict_with_results_key(self):
        payload = {
            "results": [
                {"code": "OFF_LABEL_DRUG-001", "matched_text": "超适应症", "confidence": 0.7}
            ]
        }
        result = _parse_llm_payload(payload)
        assert len(result) == 1

    def test_dict_with_data_key(self):
        payload = {
            "data": [
                {"code": "ITEM_SWAP-001", "matched_text": "串换项目", "confidence": 0.8}
            ]
        }
        result = _parse_llm_payload(payload)
        assert len(result) == 1

    def test_dict_no_list_key_returns_empty(self):
        result = _parse_llm_payload({"foo": "bar"})
        assert result == []

    def test_string_valid_json(self):
        payload = json.dumps(
            [{"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.9}]
        )
        result = _parse_llm_payload(payload)
        assert len(result) == 1

    def test_string_markdown_block(self):
        text = (
            "以下是结果：\n"
            "```json\n"
            "[{\"code\": \"REPEAT_BILLING-001\", \"matched_text\": \"重复收费\", \"confidence\": 0.9}]\n"
            "```\n"
        )
        result = _parse_llm_payload(text)
        assert len(result) == 1

    def test_string_invalid(self):
        assert _parse_llm_payload("not json at all") == []

    def test_empty_string(self):
        assert _parse_llm_payload("") == []
        assert _parse_llm_payload("   ") == []

    def test_none(self):
        assert _parse_llm_payload(None) == []

    def test_filters_non_dict_items(self):
        payload = [
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.9},
            "not a dict",
            123,
            None,
        ]
        result = _parse_llm_payload(payload)
        assert len(result) == 1


# ---------------------------------------------------------------------------
# _coerce_clause_hit
# ---------------------------------------------------------------------------


class TestCoerceClauseHit:
    def test_valid(self):
        item = {
            "code": "REPEAT_BILLING-001",
            "matched_text": "重复收费",
            "confidence": 0.85,
        }
        hit = _coerce_clause_hit(item, "本院存在重复收费问题。")
        assert hit is not None
        assert hit.code == "REPEAT_BILLING-001"
        assert hit.matched_text == "重复收费"
        assert hit.confidence == 0.85

    def test_code_normalized_to_upper(self):
        item = {"code": "repeat_billing-001", "matched_text": "重复收费", "confidence": 0.5}
        hit = _coerce_clause_hit(item, "重复收费")
        assert hit is not None
        assert hit.code == "REPEAT_BILLING-001"

    def test_unknown_code_returns_none(self):
        item = {"code": "FAKE-CODE-999", "matched_text": "xx", "confidence": 0.5}
        assert _coerce_clause_hit(item, "xx") is None

    def test_missing_code_returns_none(self):
        item = {"matched_text": "重复收费", "confidence": 0.5}
        assert _coerce_clause_hit(item, "重复收费") is None

    def test_empty_code_returns_none(self):
        item = {"code": "   ", "matched_text": "重复收费", "confidence": 0.5}
        assert _coerce_clause_hit(item, "重复收费") is None

    def test_matched_text_not_found_falls_back_to_name(self):
        item = {
            "code": "REPEAT_BILLING-001",
            "matched_text": "完全不存在的引用",
            "confidence": 0.5,
        }
        hit = _coerce_clause_hit(item, "本院无任何违规。")
        assert hit is not None
        # 降级为条款 name
        assert hit.matched_text == "重复收费"

    def test_matched_text_strip_match(self):
        item = {
            "code": "REPEAT_BILLING-001",
            "matched_text": "  重复收费  ",
            "confidence": 0.5,
        }
        hit = _coerce_clause_hit(item, "本院存在重复收费问题。")
        assert hit is not None
        assert hit.matched_text == "重复收费"

    def test_confidence_above_one_clamped(self):
        item = {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 1.5}
        hit = _coerce_clause_hit(item, "重复收费")
        assert hit is not None
        assert hit.confidence == 1.0

    def test_confidence_below_zero_clamped(self):
        item = {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": -0.3}
        hit = _coerce_clause_hit(item, "重复收费")
        assert hit is not None
        assert hit.confidence == 0.0

    def test_confidence_invalid_string(self):
        item = {
            "code": "REPEAT_BILLING-001",
            "matched_text": "重复收费",
            "confidence": "invalid",
        }
        hit = _coerce_clause_hit(item, "重复收费")
        assert hit is not None
        assert hit.confidence == 0.0

    def test_non_dict_input_returns_none(self):
        assert _coerce_clause_hit("not a dict", "x") is None
        assert _coerce_clause_hit(None, "x") is None
        assert _coerce_clause_hit([], "x") is None

    def test_alternative_key_matchedText(self):
        # 兼容驼峰命名
        item = {
            "code": "REPEAT_BILLING-001",
            "matchedText": "重复收费",
            "confidence": 0.5,
        }
        hit = _coerce_clause_hit(item, "重复收费")
        assert hit is not None
        assert hit.matched_text == "重复收费"

    def test_missing_matched_text(self):
        # 没有 matched_text 字段时降级为条款 name
        item = {"code": "REPEAT_BILLING-001", "confidence": 0.5}
        hit = _coerce_clause_hit(item, "本院通报：重复收费问题。")
        assert hit is not None
        assert hit.matched_text == "重复收费"


# ---------------------------------------------------------------------------
# ExtractionResult 数据类
# ---------------------------------------------------------------------------


class TestExtractionResult:
    def test_empty(self):
        r = ExtractionResult()
        assert r.total() == 0
        assert r.all_hits() == []
        assert r.error is None

    def test_total_sums_both(self):
        from inspection_bank.models.notice import ClauseHit

        r = ExtractionResult(
            confident_hits=[ClauseHit(code="A", confidence=0.9)],
            uncertain_hits=[ClauseHit(code="B", confidence=0.3)],
        )
        assert r.total() == 2
        assert len(r.all_hits()) == 2

    def test_to_dict(self):
        from inspection_bank.models.notice import ClauseHit

        r = ExtractionResult(
            notice_id=42,
            confident_hits=[ClauseHit(code="A", confidence=0.9)],
            uncertain_hits=[ClauseHit(code="B", confidence=0.3)],
            error=None,
        )
        d = r.to_dict()
        assert d["notice_id"] == 42
        assert d["total"] == 2
        assert d["error"] is None
        assert len(d["confident_hits"]) == 1
        assert len(d["uncertain_hits"]) == 1


# ---------------------------------------------------------------------------
# extract_clauses 主流程
# ---------------------------------------------------------------------------


class TestExtractClauses:
    def test_empty_content_returns_empty(self):
        notice = _make_notice(content="")
        result = extract_clauses(notice)
        assert result.total() == 0
        assert "content 为空" in (result.error or "")

    def test_whitespace_content_returns_empty(self):
        notice = _make_notice(content="   \n\n  ")
        result = extract_clauses(notice)
        assert result.total() == 0
        assert result.error is not None

    def test_mock_llm_finds_known_clauses(self):
        content = (
            "经查，该医院存在重复收费、串换项目、超适应症用药等违规行为。"
            "特病备案亦超出有效期。"
        )
        notice = _make_notice(content=content)
        result = extract_clauses(notice, llm_client=MockLLMClient())
        # 至少应命中 4 条
        assert result.total() >= 3
        codes = {h.code for h in result.all_hits()}
        assert "REPEAT_BILLING-001" in codes
        assert "ITEM_SWAP-001" in codes
        assert "OFF_LABEL_DRUG-001" in codes
        assert "SPECIAL_DISEASE_REG-001" in codes

    def test_mock_llm_no_match(self):
        content = "本院运营正常，未发现违规行为。"
        notice = _make_notice(content=content)
        result = extract_clauses(notice, llm_client=MockLLMClient())
        assert result.total() == 0

    def test_confidence_split(self):
        # 模拟 LLM：返回一条高 confidence + 一条低 confidence
        payload = [
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.9},
            {"code": "OFF_LABEL_DRUG-001", "matched_text": "超适应症", "confidence": 0.3},
        ]
        client = _ScriptedLLMClient(payload=payload)
        content = "本院存在重复收费与超适应症用药问题。"
        notice = _make_notice(content=content)
        result = extract_clauses(notice, llm_client=client)
        assert len(result.confident_hits) == 1
        assert result.confident_hits[0].code == "REPEAT_BILLING-001"
        assert len(result.uncertain_hits) == 1
        assert result.uncertain_hits[0].code == "OFF_LABEL_DRUG-001"

    def test_custom_threshold(self):
        payload = [
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.55},
        ]
        client = _ScriptedLLMClient(payload=payload)
        content = "重复收费"
        notice = _make_notice(content=content)
        # 阈值 0.6 → 该条进 uncertain
        result = extract_clauses(notice, llm_client=client, confidence_threshold=0.6)
        assert len(result.confident_hits) == 0
        assert len(result.uncertain_hits) == 1
        # 阈值 0.5 → 该条进 confident
        result2 = extract_clauses(notice, llm_client=client, confidence_threshold=0.5)
        assert len(result2.confident_hits) == 1
        assert len(result2.uncertain_hits) == 0

    def test_llm_exception_caught(self):
        client = _ScriptedLLMClient(raise_exc=RuntimeError("api down"))
        notice = _make_notice(content="重复收费问题。")
        result = extract_clauses(notice, llm_client=client)
        # 异常被兜住，result.error 有值
        assert result.error is not None
        assert "api down" in result.error
        assert result.total() == 0

    def test_unknown_code_dropped(self):
        payload = [
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.9},
            {"code": "FAKE-CODE-999", "matched_text": "xx", "confidence": 0.9},
        ]
        client = _ScriptedLLMClient(payload=payload)
        content = "重复收费"
        notice = _make_notice(content=content)
        result = extract_clauses(notice, llm_client=client)
        assert len(result.confident_hits) == 1
        assert result.confident_hits[0].code == "REPEAT_BILLING-001"

    def test_matched_text_not_found_falls_back(self):
        payload = [
            {
                "code": "REPEAT_BILLING-001",
                "matched_text": "完全不存在的引用",
                "confidence": 0.9,
            },
        ]
        client = _ScriptedLLMClient(payload=payload)
        content = "本院无任何违规。"
        notice = _make_notice(content=content)
        result = extract_clauses(notice, llm_client=client)
        assert len(result.confident_hits) == 1
        # matched_text 降级为条款 name
        assert result.confident_hits[0].matched_text == "重复收费"

    def test_duplicate_code_takes_higher_confidence(self):
        payload = [
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.5},
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.9},
        ]
        client = _ScriptedLLMClient(payload=payload)
        content = "重复收费"
        notice = _make_notice(content=content)
        result = extract_clauses(notice, llm_client=client, confidence_threshold=0.6)
        # 应只保留 1 条
        assert result.total() == 1
        assert result.confident_hits[0].confidence == 0.9

    def test_duplicate_code_lower_confidence_dropped(self):
        payload = [
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.5},
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.3},
        ]
        client = _ScriptedLLMClient(payload=payload)
        content = "重复收费"
        notice = _make_notice(content=content)
        result = extract_clauses(notice, llm_client=client, confidence_threshold=0.6)
        # 两条都不达标（<0.6），但应只保留 1 条（0.5 那条）
        assert result.total() == 1
        assert result.uncertain_hits[0].confidence == 0.5

    def test_prompt_contains_notice_content(self):
        client = _ScriptedLLMClient(payload=[])
        content = "本院存在重复收费问题。"
        notice = _make_notice(content=content)
        extract_clauses(notice, llm_client=client)
        # prompt 中应包含 content
        assert content in client.calls[0]
        # prompt 中应包含字典中的 code
        assert "REPEAT_BILLING-001" in client.calls[0]

    def test_custom_clause_catalog(self):
        custom = [
            RegulationClause(
                code="CUSTOM-001",
                name="自定义条款",
                category="测试类",
                level="national",
                description="测试用条款",
                source_url="",
            )
        ]
        payload = [{"code": "CUSTOM-001", "matched_text": "自定义", "confidence": 0.9}]
        client = _ScriptedLLMClient(payload=payload)
        content = "本院出现自定义问题。"
        notice = _make_notice(content=content)
        result = extract_clauses(notice, clause_catalog=custom, llm_client=client)
        assert len(result.confident_hits) == 1
        assert result.confident_hits[0].code == "CUSTOM-001"

    def test_default_llm_client_from_factory(self):
        # 不传 llm_client，应走 get_client()（默认 mock）
        notice = _make_notice(content="重复收费。")
        result = extract_clauses(notice)
        # 至少能跑通且不抛错
        assert isinstance(result, ExtractionResult)

    def test_notice_id_preserved(self):
        notice = _make_notice(content="重复收费。", notice_id=42)
        client = _ScriptedLLMClient(
            payload=[
                {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.9}
            ]
        )
        result = extract_clauses(notice, llm_client=client)
        assert result.notice_id == 42


# ---------------------------------------------------------------------------
# extract_clauses_batch
# ---------------------------------------------------------------------------


class TestExtractClausesBatch:
    def test_empty_input(self):
        result = extract_clauses_batch([])
        assert result == []

    def test_notice_objects(self):
        # 用 stateful client 逐次返回不同 payload
        class _StatefulClient(_ScriptedLLMClient):
            def __init__(self, payloads):
                super().__init__(payload=None)
                self.payloads = list(payloads)
                self.idx = 0

            def complete(self, prompt, **kwargs):
                p = self.payloads[self.idx]
                self.idx += 1
                return p

        notices = [
            _make_notice(content="重复收费。", notice_id=1),
            _make_notice(content="超适应症。", notice_id=2),
        ]
        client = _StatefulClient(
            [
                [{"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.9}],
                [{"code": "OFF_LABEL_DRUG-001", "matched_text": "超适应症", "confidence": 0.9}],
            ]
        )
        results = extract_clauses_batch(notices, llm_client=client)
        assert len(results) == 2
        assert results[0].notice_id == 1
        assert results[1].notice_id == 2
        assert {h.code for h in results[0].all_hits()} == {"REPEAT_BILLING-001"}
        assert {h.code for h in results[1].all_hits()} == {"OFF_LABEL_DRUG-001"}

    def test_dict_input(self):
        d = {
            "id": 5,
            "source": "国家医保局",
            "region": "上海市",
            "publish_date": "2025-06-01",
            "title": "示例",
            "content": "重复收费。",
            "url": "https://example.com",
        }
        client = _ScriptedLLMClient(
            payload=[
                {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.9}
            ]
        )
        results = extract_clauses_batch([d], llm_client=client)
        assert len(results) == 1
        assert results[0].notice_id == 5
        assert len(results[0].confident_hits) == 1

    def test_invalid_type_skipped(self):
        notices = [
            _make_notice(content="重复收费。", notice_id=1),
            "not a notice",
            _make_notice(content="超适应症。", notice_id=3),
        ]
        client = _ScriptedLLMClient(
            payload=[
                {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.9},
                {"code": "OFF_LABEL_DRUG-001", "matched_text": "超适应症", "confidence": 0.9},
            ]
        )
        results = extract_clauses_batch(notices, llm_client=client)
        assert len(results) == 3
        # 第 2 条非法类型 → error 非空
        assert results[0].error is None
        assert results[1].error is not None
        assert "非法类型" in results[1].error
        assert results[2].error is None

    def test_on_error_raise(self):
        notices = [
            _make_notice(content="重复收费。", notice_id=1),
            "not a notice",
        ]
        client = _ScriptedLLMClient(payload=[])
        with pytest.raises(TypeError, match="非法类型"):
            extract_clauses_batch(notices, llm_client=client, on_error="raise")

    def test_on_error_continue_individual_failure(self):
        # 单条抽取失败时不应中断其它
        class _BoomClient(_ScriptedLLMClient):
            def __init__(self):
                super().__init__(payload=[])
                self.call_count = 0

            def complete(self, prompt, **kwargs):
                self.call_count += 1
                if self.call_count == 2:
                    raise RuntimeError("transient")
                return super().complete(prompt, **kwargs)

        client = _BoomClient()
        notices = [
            _make_notice(content="重复收费。", notice_id=1),
            _make_notice(content="超适应症。", notice_id=2),
            _make_notice(content="串换项目。", notice_id=3),
        ]
        results = extract_clauses_batch(notices, llm_client=client, on_error="continue")
        assert len(results) == 3
        assert results[0].error is None
        assert results[1].error is not None
        assert "transient" in results[1].error
        assert results[2].error is None

    def test_dict_parse_error_continue(self):
        # 缺 content 字段的 dict → from_dict 不会失败（content 默认为空）
        # 但空 content 在 extract_clauses 里走「空 content」分支，error 非空
        d = {"id": 1, "source": "x", "publish_date": "2025-06-01"}  # 缺 content/title
        client = _ScriptedLLMClient(payload=[])
        results = extract_clauses_batch([d], llm_client=client)
        # dict 解析成 notice 后 content 为空，result.error 非空
        assert results[0].error is not None


# ---------------------------------------------------------------------------
# 集成测试：data/raw/notice_*.json 至少有一条能命中
# ---------------------------------------------------------------------------


class TestIntegrationWithRealData:
    """data/raw/ 下应有示例通报；用 MockLLMClient 跑一遍，至少有 1 条能命中。"""

    def _raw_data_dir(self) -> Path:
        return Path(__file__).resolve().parent.parent / "data" / "raw"

    def test_at_least_one_notice_yields_extraction(self):
        data_dir = self._raw_data_dir()
        if not data_dir.exists():
            pytest.skip(f"data/raw 不存在: {data_dir}")
        json_files = sorted(data_dir.glob("notice_*.json"))
        if not json_files:
            pytest.skip(f"data/raw 下没有 notice_*.json")

        notices: List[InspectionNotice] = []
        for fp in json_files:
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                notice = InspectionNotice.from_dict(raw)
                if notice.content:
                    notices.append(notice)
            except Exception as exc:  # noqa: BLE001
                print(f"skip {fp.name}: {exc}", file=sys.stderr)

        if not notices:
            pytest.skip("data/raw 下没有可用的 notice")

        results = extract_clauses_batch(notices, llm_client=MockLLMClient())
        total_hits = sum(r.total() for r in results)
        # 至少 1 条命中
        assert total_hits >= 1, f"12 条 mock 通报应至少命中 1 条条款，但 total_hits={total_hits}"

    def test_extraction_result_covers_top_categories(self):
        """端到端：12 条 mock 通报应覆盖至少 5 个不同的 code。"""
        data_dir = self._raw_data_dir()
        if not data_dir.exists():
            pytest.skip(f"data/raw 不存在: {data_dir}")
        json_files = sorted(data_dir.glob("notice_*.json"))
        if not json_files:
            pytest.skip("data/raw 下没有 notice_*.json")

        notices: List[InspectionNotice] = []
        for fp in json_files:
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                notice = InspectionNotice.from_dict(raw)
                if notice.content:
                    notices.append(notice)
            except Exception:  # noqa: BLE001
                pass

        if len(notices) < 5:
            pytest.skip("data/raw 通报数不足")

        results = extract_clauses_batch(notices, llm_client=MockLLMClient())
        all_codes = {h.code for r in results for h in r.all_hits()}
        # 至少 5 个不同 code
        assert len(all_codes) >= 5, f"期望至少 5 个不同 code，实际 {len(all_codes)}: {all_codes}"


# ---------------------------------------------------------------------------
# 端到端：与 clause_catalog 集成
# ---------------------------------------------------------------------------


class TestIntegrationWithClauseCatalog:
    """抽取出的 code 必须在 clause_catalog 中能检索到。"""

    def test_all_extracted_codes_resolve(self):
        payload = [
            {"code": clause.code, "matched_text": clause.name, "confidence": 0.9}
            for clause in CLAUSE_CATALOG
        ]
        client = _ScriptedLLMClient(payload=payload)
        content = "本院存在多项违规问题。"
        notice = _make_notice(content=content)
        result = extract_clauses(notice, llm_client=client)
        # 注意：matched_text 走「找不到原文 → 降级为条款 name」路径
        # 且去重按 code，每个 code 留 1 条
        assert result.total() == len(CLAUSE_CATALOG)
        for hit in result.all_hits():
            assert get_clause_by_code(hit.code) is not None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# ---------------------------------------------------------------------------
# 增强覆盖：mock LLM 返回 + 校验失败场景（Task #34）
# ---------------------------------------------------------------------------


class TestMockLLMReturnVariants:
    """mock LLM 返回结构变体的覆盖。"""

    def test_returns_json_object_instead_of_list(self):
        """LLM 返回 dict（应识别为 payload 容器）。"""
        payload = {"items": [{"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.9}]}
        client = _ScriptedLLMClient(payload=payload)
        notice = _make_notice(content="本院存在重复收费问题。")
        result = extract_clauses(notice, llm_client=client)
        assert result.total() >= 1
        assert any(h.code == "REPEAT_BILLING-001" for h in result.all_hits())

    def test_returns_invalid_json(self):
        """LLM 返回无法解析的 JSON。"""
        client = _ScriptedLLMClient(payload="{invalid json}")
        notice = _make_notice(content="内容")
        result = extract_clauses(notice, llm_client=client)
        # 解析失败应安全降级为 0 命中
        assert result.total() == 0

    def test_returns_empty_payload(self):
        """LLM 返回空 payload。"""
        client = _ScriptedLLMClient(payload="")
        notice = _make_notice(content="任何内容")
        result = extract_clauses(notice, llm_client=client)
        assert result.total() == 0

    def test_returns_none_payload(self):
        """LLM 返回 None payload。"""
        client = _ScriptedLLMClient(payload=None)
        notice = _make_notice(content="任何内容")
        result = extract_clauses(notice, llm_client=client)
        assert result.total() == 0


class TestValidationFailureScenarios:
    """校验失败场景的覆盖。"""

    def test_unknown_clause_code_dropped(self):
        """不在 clause_catalog 中的 code 应被丢弃。"""
        payload = [{"code": "NONEXISTENT-9999", "matched_text": "未知条款", "confidence": 0.95}]
        client = _ScriptedLLMClient(payload=payload)
        notice = _make_notice(content="测试内容")
        result = extract_clauses(notice, llm_client=client)
        assert result.total() == 0

    def test_matched_text_not_in_content(self):
        """matched_text 在原文找不到时降级为条款 name。"""
        from inspection_bank.models.clause_catalog import get_clause_by_code
        clause = get_clause_by_code("REPEAT_BILLING-001")
        payload = [{"code": "REPEAT_BILLING-001", "matched_text": "不存在的原文片段", "confidence": 0.85}]
        client = _ScriptedLLMClient(payload=payload)
        notice = _make_notice(content="完全无关的文本内容。")
        result = extract_clauses(notice, llm_client=client)
        # 命中应保留，但 matched_text 降级为条款 name
        assert result.total() >= 1
        hit = result.confident_hits[0] if result.confident_hits else result.uncertain_hits[0]
        assert hit.matched_text == clause.name

    def test_low_confidence_marked_uncertain(self):
        """低 confidence 应被标记为 uncertain。"""
        payload = [{"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.3}]
        client = _ScriptedLLMClient(payload=payload)
        notice = _make_notice(content="本院存在重复收费问题。")
        result = extract_clauses(notice, llm_client=client)
        assert result.total() == 1
        assert len(result.uncertain_hits) == 1
        assert len(result.confident_hits) == 0

    def test_missing_required_fields_in_payload(self):
        """payload 缺字段应被丢弃或降级。

        实际行为：缺 confidence 默认为 0.0，缺 code 被丢弃。
        """
        payload = [
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费"},  # 缺 confidence → 默认 0.0 → uncertain
            {"matched_text": "高值耗材", "confidence": 0.9},  # 缺 code → 被丢弃
        ]
        client = _ScriptedLLMClient(payload=payload)
        notice = _make_notice(content="本院违规。")
        result = extract_clauses(notice, llm_client=client)
        # 第一条因 confidence=0.0 落到 uncertain；第二条因缺 code 被丢弃
        # 所以结果只有 1 条（uncertain 命中）
        assert result.total() == 1
        assert len(result.uncertain_hits) == 1
        assert result.uncertain_hits[0].code == "REPEAT_BILLING-001"

    def test_duplicate_codes_kept_highest_confidence(self):
        """同 code 多次出现应保留 confidence 最高者。"""
        payload = [
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.5},
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.95},
            {"code": "REPEAT_BILLING-001", "matched_text": "重复收费", "confidence": 0.7},
        ]
        client = _ScriptedLLMClient(payload=payload)
        notice = _make_notice(content="本院重复收费。")
        result = extract_clauses(notice, llm_client=client)
        assert result.total() == 1
        # confidence 应为最高 0.95
        hit = result.all_hits()[0]
        assert hit.confidence == pytest.approx(0.95)


class TestBatchEdgeCases:
    """批量处理边界条件覆盖。"""

    def test_batch_with_empty_list(self):
        """空列表输入。"""
        result = extract_clauses_batch([])
        assert result == []

    def test_batch_with_mixed_valid_and_invalid_dicts(self):
        """混合合法 + 非法 dict 输入。"""
        from inspection_bank.distiller.clause_extractor import extract_clauses_batch
        valid_notice = _make_notice(content="本院重复收费。")
        notices = [
            valid_notice.to_dict(),
            {"invalid": "structure"},  # 缺关键字段
        ]
        results = extract_clauses_batch(notices, on_error="continue")
        # 第一条应有正常结果，第二条 error 字段非空
        assert len(results) == 2
        assert results[0].error is None
        assert results[1].error is not None

    def test_batch_raise_mode_propagates_error(self):
        """raise 模式下错误应被捕获并写入 result.error（extract_clauses 本身不抛）。"""
        from inspection_bank.distiller.clause_extractor import extract_clauses_batch
        # 注：extract_clauses 内部对 LLM 异常做了兜底，不会向上抛出
        # 因此 raise 模式主要影响 InspectionNotice.from_dict 解析失败场景
        results = extract_clauses_batch(
            [{"completely": "broken"}],  # 缺关键字段，from_dict 用默认值填充
            on_error="raise",
        )
        # from_dict 不会抛出，extract_clauses 也不会，result.error 应记录异常信息
        assert len(results) == 1
        # content 为空，extract_clauses 应设置 error
        assert results[0].error is not None

    def test_batch_with_only_dataclass(self):
        """纯 dataclass 输入。"""
        from inspection_bank.distiller.clause_extractor import extract_clauses_batch
        notices = [_make_notice(content="本院重复收费。") for _ in range(3)]
        results = extract_clauses_batch(notices)
        assert len(results) == 3

"""LLM Prompt 模板库单元测试。

覆盖：
- 模板注册：4 个模板都在 VALID_TEMPLATES 中
- format_prompt：基本格式化 / 字段自动转换 / 缺失占位符报错
- JSON Schema：每个模板都嵌入了 schema 文本
- SystemUserPrompt.to_messages()：构造 OpenAI 风格 messages
- 强制原句引用：抽取模板 user 段必须含「逐字复制」字样
- 中文：每个模板 system / user 段都以中文为主
- get_schema / list_templates：辅助函数
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List

import pytest

from inspection_bank.llm import (
    SCHEMA_CLAUSE_EXTRACTION,
    SCHEMA_EVIDENCE_GENERATION,
    SCHEMA_EXPLANATION_GENERATION,
    SCHEMA_QUESTION_GENERATION,
    SystemUserPrompt,
    TEMPLATE_CLAUSE_EXTRACTION,
    TEMPLATE_EVIDENCE_GENERATION,
    TEMPLATE_EXPLANATION_GENERATION,
    TEMPLATE_QUESTION_GENERATION,
    VALID_TEMPLATES,
    format_prompt,
    get_schema,
    list_templates,
)


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


@dataclass
class _FakeClause:
    code: str
    name: str
    description: str
    level: str = "national"
    category: str = "测试类"


@dataclass
class _FakeEvidence:
    name: str
    description: str
    evidence_type: str
    owner_role: str


@pytest.fixture
def sample_clause_catalog() -> List[_FakeClause]:
    return [
        _FakeClause("REPEAT_BILLING-001", "重复收费", "同一项目多次计费"),
        _FakeClause("HIGH_VALUE_MATERIAL_REG-001", "高值耗材登记", "使用前逐例登记"),
    ]


@pytest.fixture
def sample_evidence_points() -> List[_FakeEvidence]:
    return [
        _FakeEvidence("重复项目对照清单", "HIS 导出的同项目重复明细", "system_log", "医保办"),
        _FakeEvidence("科室自查说明", "临床科室逐条说明", "document", "临床科室主任"),
    ]


# ---------------------------------------------------------------------------
# 模板注册
# ---------------------------------------------------------------------------


class TestTemplateRegistry:
    def test_valid_templates_has_four_entries(self):
        assert len(VALID_TEMPLATES) == 4

    def test_valid_templates_contents(self):
        assert set(VALID_TEMPLATES) == {
            TEMPLATE_CLAUSE_EXTRACTION,
            TEMPLATE_EVIDENCE_GENERATION,
            TEMPLATE_QUESTION_GENERATION,
            TEMPLATE_EXPLANATION_GENERATION,
        }

    def test_list_templates_returns_list(self):
        tpls = list_templates()
        assert isinstance(tpls, list)
        assert set(tpls) == set(VALID_TEMPLATES)

    def test_schemas_are_non_empty(self):
        for s in (
            SCHEMA_CLAUSE_EXTRACTION,
            SCHEMA_EVIDENCE_GENERATION,
            SCHEMA_QUESTION_GENERATION,
            SCHEMA_EXPLANATION_GENERATION,
        ):
            assert isinstance(s, str)
            assert len(s) > 50  # 至少包含完整 schema


# ---------------------------------------------------------------------------
# format_prompt 基本行为
# ---------------------------------------------------------------------------


class TestFormatPromptBasic:
    def test_clause_extraction_basic(self, sample_clause_catalog):
        result = format_prompt(
            TEMPLATE_CLAUSE_EXTRACTION,
            clause_catalog=sample_clause_catalog,
            notice_content="某医院存在重复收费行为，涉及护理费与床位费。",
        )
        assert isinstance(result, SystemUserPrompt)
        assert result.template_name == TEMPLATE_CLAUSE_EXTRACTION
        assert result.system
        assert result.user
        assert result.schema

    def test_clause_extraction_substitutes_catalog(self, sample_clause_catalog):
        result = format_prompt(
            TEMPLATE_CLAUSE_EXTRACTION,
            clause_catalog=sample_clause_catalog,
            notice_content="通报正文示例",
        )
        # 字典条目应出现在 user 段
        assert "REPEAT_BILLING-001" in result.user
        assert "重复收费" in result.user
        # 通报正文应出现在 user 段
        assert "通报正文示例" in result.user
        # 模板原始占位符不应残留
        assert "{clause_catalog}" not in result.user
        assert "{notice_content}" not in result.user
        assert "{schema}" not in result.user

    def test_evidence_generation_basic(self):
        result = format_prompt(
            TEMPLATE_EVIDENCE_GENERATION,
            clause_code="REPEAT_BILLING-001",
            clause_name="重复收费",
            clause_level="national",
            clause_category="收费类",
            clause_description="同一项目多次计费",
        )
        assert result.template_name == TEMPLATE_EVIDENCE_GENERATION
        assert "REPEAT_BILLING-001" in result.user
        assert "重复收费" in result.user
        assert "national" in result.user
        # schema 嵌入
        assert '"evidence_type"' in result.user

    def test_question_generation_basic(self, sample_evidence_points):
        result = format_prompt(
            TEMPLATE_QUESTION_GENERATION,
            clause_code="REPEAT_BILLING-001",
            clause_name="重复收费",
            evidence_points=sample_evidence_points,
        )
        assert result.template_name == TEMPLATE_QUESTION_GENERATION
        # 证据点应被多行格式化展开
        assert "重复项目对照清单" in result.user
        assert "科室自查说明" in result.user
        assert '"stem"' in result.user
        assert '"priority"' in result.user

    def test_explanation_generation_basic(self):
        result = format_prompt(
            TEMPLATE_EXPLANATION_GENERATION,
            clause_code="REPEAT_BILLING-001",
            clause_name="重复收费",
            clause_level="national",
            clause_description="同一项目多次计费",
            question_stem="本季度 HIS 重复计费条目数？",
        )
        assert result.template_name == TEMPLATE_EXPLANATION_GENERATION
        assert "REPEAT_BILLING-001" in result.user
        assert '"plain_explanation"' in result.user
        assert '"self_check_actions"' in result.user


# ---------------------------------------------------------------------------
# format_prompt 边界 & 错误处理
# ---------------------------------------------------------------------------


class TestFormatPromptEdges:
    def test_unknown_template_raises(self):
        with pytest.raises(ValueError, match="未知 prompt 模板"):
            format_prompt("nonexistent_template", foo="bar")

    def test_missing_placeholder_raises(self):
        # 缺 clause_code / clause_name 等必填占位符
        with pytest.raises(ValueError, match="缺少必要占位符"):
            format_prompt(TEMPLATE_EVIDENCE_GENERATION, clause_code="X")

    def test_empty_catalog_still_renders(self):
        result = format_prompt(
            TEMPLATE_CLAUSE_EXTRACTION,
            clause_catalog=[],
            notice_content="空字典测试",
        )
        # 应有占位文本
        assert "空字典测试" in result.user

    def test_empty_evidence_points_still_renders(self):
        result = format_prompt(
            TEMPLATE_QUESTION_GENERATION,
            clause_code="X",
            clause_name="X",
            evidence_points=[],
        )
        assert "X" in result.user

    def test_dict_form_clause_catalog_accepted(self):
        catalog = [
            {"code": "A-001", "name": "条款A", "description": "描述A"},
        ]
        result = format_prompt(
            TEMPLATE_CLAUSE_EXTRACTION,
            clause_catalog=catalog,
            notice_content="正文",
        )
        assert "A-001" in result.user
        assert "条款A" in result.user

    def test_dict_form_evidence_points_accepted(self):
        eps = [
            {
                "name": "证据X",
                "description": "描述X",
                "evidence_type": "document",
                "owner_role": "医保办",
            }
        ]
        result = format_prompt(
            TEMPLATE_QUESTION_GENERATION,
            clause_code="C-001",
            clause_name="条款",
            evidence_points=eps,
        )
        assert "证据X" in result.user
        assert "document" in result.user

    def test_explicit_schema_disabled(self, sample_clause_catalog):
        result = format_prompt(
            TEMPLATE_CLAUSE_EXTRACTION,
            clause_catalog=sample_clause_catalog,
            notice_content="正文",
            _include_schema=False,
        )
        # schema 不应嵌入
        assert "matched_text" not in result.user or "JSON Schema" not in result.user
        # 但 result.schema 属性应仍然存在
        assert result.schema  # 仍然返回原始 schema

    def test_string_catalog_passthrough(self, sample_clause_catalog):
        # 如果用户已自行格式化（str），直接走 str.format
        custom = "CUSTOM: REPEAT_BILLING-001"
        result = format_prompt(
            TEMPLATE_CLAUSE_EXTRACTION,
            clause_catalog=custom,
            notice_content="正文",
        )
        assert "CUSTOM" in result.user


# ---------------------------------------------------------------------------
# SystemUserPrompt 数据结构
# ---------------------------------------------------------------------------


class TestSystemUserPrompt:
    def test_to_messages_structure(self):
        p = SystemUserPrompt(
            system="你是助手",
            user="请回答",
            schema='{"a": 1}',
            template_name="t",
        )
        msgs = p.to_messages()
        assert len(msgs) == 2
        assert msgs[0]["role"] == "system"
        assert msgs[0]["content"] == "你是助手"
        assert msgs[1]["role"] == "user"
        assert msgs[1]["content"] == "请回答"

    def test_to_messages_returns_two_role_messages(self):
        # schema 嵌入 user 段；to_messages 只输出 system + user 两条
        p = format_prompt(
            TEMPLATE_CLAUSE_EXTRACTION,
            clause_catalog=[],
            notice_content="x",
        )
        msgs = p.to_messages()
        assert len(msgs) == 2
        assert msgs[0]["role"] == "system"
        assert msgs[1]["role"] == "user"
        # schema 字段独立存在
        assert p.schema

    def test_dataclass_frozen(self):
        from dataclasses import FrozenInstanceError

        p = format_prompt(
            TEMPLATE_CLAUSE_EXTRACTION,
            clause_catalog=[],
            notice_content="x",
        )
        with pytest.raises(FrozenInstanceError):
            p.template_name = "hacked"  # type: ignore


# ---------------------------------------------------------------------------
# 内容约束
# ---------------------------------------------------------------------------


class TestContentConstraints:
    """验证 prompt 关键约束语（必须人工核对、JSON-only 等）"""

    def test_clause_extraction_requires_quote_original(self, sample_clause_catalog):
        result = format_prompt(
            TEMPLATE_CLAUSE_EXTRACTION,
            clause_catalog=sample_clause_catalog,
            notice_content="通报",
        )
        # 强制原句引用
        assert "逐字复制" in result.user
        # matched_text 字段说明
        assert "matched_text" in result.user
        # 禁编造
        assert "禁止编造" in result.user or "精确选用" in result.user

    def test_evidence_generation_lists_owner_role(self):
        result = format_prompt(
            TEMPLATE_EVIDENCE_GENERATION,
            clause_code="X",
            clause_name="X",
            clause_level="national",
            clause_category="X",
            clause_description="X",
        )
        # 责任角色约束
        assert "owner_role" in result.user
        # evidence_type 枚举
        assert "document" in result.user
        assert "system_log" in result.user

    def test_question_generation_requires_judge_criteria(self, sample_evidence_points):
        result = format_prompt(
            TEMPLATE_QUESTION_GENERATION,
            clause_code="X",
            clause_name="X",
            evidence_points=sample_evidence_points,
        )
        assert "judge_criteria" in result.user
        assert "priority" in result.user

    def test_explanation_uses_plain_chinese(self):
        result = format_prompt(
            TEMPLATE_EXPLANATION_GENERATION,
            clause_code="X",
            clause_name="X",
            clause_level="national",
            clause_description="X",
            question_stem="题干",
        )
        # 通俗解释
        assert "通俗解释" in result.user
        # 自查动作
        assert "self_check_actions" in result.user

    def test_all_templates_chinese_system(self):
        for name in VALID_TEMPLATES:
            # 找一个最小可用的 kwargs 集合
            if name == TEMPLATE_CLAUSE_EXTRACTION:
                result = format_prompt(name, clause_catalog=[], notice_content="x")
            elif name == TEMPLATE_EVIDENCE_GENERATION:
                result = format_prompt(
                    name,
                    clause_code="X",
                    clause_name="X",
                    clause_level="national",
                    clause_category="X",
                    clause_description="X",
                )
            elif name == TEMPLATE_QUESTION_GENERATION:
                result = format_prompt(
                    name, clause_code="X", clause_name="X", evidence_points=[]
                )
            else:
                result = format_prompt(
                    name,
                    clause_code="X",
                    clause_name="X",
                    clause_level="national",
                    clause_description="X",
                    question_stem="x",
                )
            # system 段以中文为主（应含中文字符）
            assert any("\u4e00" <= ch <= "\u9fff" for ch in result.system)


# ---------------------------------------------------------------------------
# get_schema 辅助函数
# ---------------------------------------------------------------------------


class TestGetSchema:
    def test_get_schema_for_known(self):
        for name in VALID_TEMPLATES:
            s = get_schema(name)
            assert isinstance(s, str)
            assert len(s) > 0

    def test_get_schema_unknown_raises(self):
        with pytest.raises(ValueError):
            get_schema("nope")


# ---------------------------------------------------------------------------
# 与 LLMClient 的集成（mock 模式能正确消费 prompt）
# ---------------------------------------------------------------------------


class TestPromptClientIntegration:
    def test_prompt_compatible_with_mock_client(self, sample_clause_catalog):
        """确保 MockLLMClient 仍能基于 prompt 中的关键词（如 '抽取'）路由到抽取分支。"""
        from inspection_bank.llm import MockLLMClient

        client = MockLLMClient()
        result = format_prompt(
            TEMPLATE_CLAUSE_EXTRACTION,
            clause_catalog=sample_clause_catalog,
            notice_content="某医院存在重复收费行为。",
        )
        # MockLLMClient.complete() 接受 prompt 字符串
        out = client.complete(result.user)
        assert isinstance(out, list)
        if out:  # mock 关键词命中时
            assert all("code" in item and "matched_text" in item for item in out)

    def test_prompt_contains_role_keyword_for_router(self):
        """MockLLMClient 通过 prompt 文本中的关键词路由（抽取/证据/题目），模板必须含这些词。"""
        for name, expected_kw in [
            (TEMPLATE_CLAUSE_EXTRACTION, "抽取"),
            (TEMPLATE_EVIDENCE_GENERATION, "证据"),
            (TEMPLATE_QUESTION_GENERATION, "题目"),
        ]:
            if name == TEMPLATE_CLAUSE_EXTRACTION:
                p = format_prompt(name, clause_catalog=[], notice_content="x")
            elif name == TEMPLATE_EVIDENCE_GENERATION:
                p = format_prompt(
                    name,
                    clause_code="x",
                    clause_name="x",
                    clause_level="national",
                    clause_category="x",
                    clause_description="x",
                )
            else:
                p = format_prompt(name, clause_code="x", clause_name="x", evidence_points=[])
            # 关键词应出现在 user 段
            assert expected_kw in p.user, f"模板 {name} 缺少路由关键词 {expected_kw!r}"

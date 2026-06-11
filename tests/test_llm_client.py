"""LLM 客户端单元测试。

覆盖：
- MockLLMClient：抽取 / 证据 / 题目 / 兜底 / 模拟失败
- APILLMClient：API key 缺失降级 / 网络异常降级 / 响应格式异常降级
- get_client() 工厂：mode 切换 / 未知 mode 回退 / 显式参数优先级
- LLMMode 常量 / LLMResponse 类型
"""

from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

from inspection_bank.llm import (
    APILLMClient,
    LLMClient,
    LLMMode,
    MockLLMClient,
    get_client,
    read_env_config,
)
from inspection_bank.llm.client import LLMResponse


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    """每个测试前清空 LLM 相关环境变量，避免外部污染。"""
    for k in (
        "LLM_MODE",
        "LLM_PROVIDER",
        "LLM_API_KEY",
        "LLM_BASE_URL",
        "LLM_MODEL",
        "LLM_TEMPERATURE",
        "LLM_MAX_TOKENS",
    ):
        monkeypatch.delenv(k, raising=False)
    yield


# ---------------------------------------------------------------------------
# LLMMode / LLMResponse
# ---------------------------------------------------------------------------


class TestLLMMode:
    def test_valid_modes(self):
        assert LLMMode.MOCK == "mock"
        assert LLMMode.API == "api"
        assert LLMMode.VALID == ("mock", "api")


# ---------------------------------------------------------------------------
# MockLLMClient
# ---------------------------------------------------------------------------


class TestMockLLMClientBasic:
    def test_instantiation_default(self):
        client = MockLLMClient()
        assert client.mode == "mock"
        assert client.fail_probability == 0.0

    def test_instantiation_invalid_prob(self):
        with pytest.raises(ValueError):
            MockLLMClient(fail_probability=1.5)
        with pytest.raises(ValueError):
            MockLLMClient(fail_probability=-0.1)

    def test_repr(self):
        assert "MockLLMClient" in repr(MockLLMClient())

    def test_subclass_of_llm_client(self):
        assert issubclass(MockLLMClient, LLMClient)


class TestMockExtractClauses:
    def test_extract_repeat_billing_keyword(self):
        client = MockLLMClient()
        content = "经查，该院存在重复收费问题，涉及护理费与床位费。共追回 12,340 元。"
        result = client._mock_extract_clauses(content)
        assert isinstance(result, list)
        assert any(r["code"] == "REPEAT_BILLING-001" for r in result)
        for r in result:
            assert "matched_text" in r
            assert "confidence" in r
            assert r["confidence"] == 0.85

    def test_extract_high_value_material(self):
        client = MockLLMClient()
        content = "骨科手术中高值耗材使用登记信息不全，无法追溯。"
        result = client._mock_extract_clauses(content)
        assert any(r["code"] == "HIGH_VALUE_MATERIAL_REG-001" for r in result)

    def test_extract_off_label_drug(self):
        client = MockLLMClient()
        content = "该院存在超适应症用药情况，涉及 23 例患者。追回金额 5678 元。"
        result = client._mock_extract_clauses(content)
        assert any(r["code"] == "OFF_LABEL_DRUG-001" for r in result)

    def test_extract_no_match(self):
        client = MockLLMClient()
        content = "该院制度完善，执行情况良好，未发现明显违规。"
        result = client._mock_extract_clauses(content)
        assert result == []

    def test_extract_empty_content(self):
        client = MockLLMClient()
        assert client._mock_extract_clauses("") == []
        assert client._mock_extract_clauses(None) == []  # type: ignore[arg-type]

    def test_extract_quote_real_sentence(self):
        """matched_text 必须是原文中能找到的子串。"""
        client = MockLLMClient()
        content = "经查实，存在重复收费问题。具体情形：护理费与床位费同日计费。"
        result = client._mock_extract_clauses(content)
        for r in result:
            assert r["matched_text"] in content

    def test_extract_dedup_same_code(self):
        """同一 code 多次关键词命中时只保留第一条。"""
        client = MockLLMClient()
        content = "高值耗材登记不全；高值耗材条码缺失；高值耗材超医保限价。"
        result = client._mock_extract_clauses(content)
        codes = [r["code"] for r in result]
        # 至少 HIGH_VALUE_MATERIAL_REG-001 / 002 / 003 各出现一次，但同一 code 不重复
        assert codes.count("HIGH_VALUE_MATERIAL_REG-001") <= 1
        assert codes.count("HIGH_VALUE_MATERIAL_REG-002") <= 1
        assert codes.count("HIGH_VALUE_MATERIAL_REG-003") <= 1


class TestMockEvidenceGeneration:
    def test_generate_for_known_clause(self):
        client = MockLLMClient()
        result = client._mock_generate_evidence("REPEAT_BILLING-001")
        assert isinstance(result, list)
        assert len(result) >= 1
        for e in result:
            assert "name" in e
            assert "description" in e
            assert "evidence_type" in e
            assert "owner_role" in e

    def test_generate_for_high_value_material(self):
        client = MockLLMClient()
        result = client._mock_generate_evidence("HIGH_VALUE_MATERIAL_REG-001")
        assert any("登记表" in e["name"] for e in result)

    def test_generate_fallback_for_unknown_clause(self):
        client = MockLLMClient()
        result = client._mock_generate_evidence("UNKNOWN_CLAUSE-999")
        assert isinstance(result, list)
        assert len(result) >= 1
        # 兜底模板至少包含 document / system_log
        types = {e["evidence_type"] for e in result}
        assert "document" in types or "system_log" in types

    def test_generate_returns_independent_copies(self):
        """两次调用返回 list 互不影响。"""
        client = MockLLMClient()
        r1 = client._mock_generate_evidence("REPEAT_BILLING-001")
        r2 = client._mock_generate_evidence("REPEAT_BILLING-001")
        r1[0]["name"] = "MUTATED"
        assert r2[0]["name"] != "MUTATED"


class TestMockQuestionGeneration:
    def test_generate_for_known_clause(self):
        client = MockLLMClient()
        result = client._mock_generate_questions("REPEAT_BILLING-001")
        assert isinstance(result, list)
        assert len(result) >= 1
        for q in result:
            assert "stem" in q
            assert "judge_criteria" in q
            assert "evidence_required" in q
            assert "tags" in q
            assert "priority" in q
            assert q["priority"] in ("high", "medium", "low")

    def test_generate_fallback_uses_evidence_points(self):
        client = MockLLMClient()
        evps = [
            {"name": "测试证据A", "description": "x", "evidence_type": "document", "owner_role": "医保办"},
            {"name": "测试证据B", "description": "y", "evidence_type": "system_log", "owner_role": "信息科"},
        ]
        result = client._mock_generate_questions("UNKNOWN_CLAUSE-XYZ", evps)
        assert len(result) == 1
        assert "测试证据A" in result[0]["evidence_required"]
        assert "测试证据B" in result[0]["evidence_required"]

    def test_generate_fallback_no_evidence(self):
        client = MockLLMClient()
        result = client._mock_generate_questions("UNKNOWN_CLAUSE-XYZ", [])
        assert len(result) == 1
        assert "evidence_required" in result[0]


class TestMockCompleteRouting:
    def test_complete_extract_routes_to_extract(self):
        client = MockLLMClient()
        prompt = "请从以下通报中抽取被通报的条款：通报正文：发现重复收费 12,340 元。"
        result = client.complete(prompt)
        assert isinstance(result, list)
        assert any(r["code"] == "REPEAT_BILLING-001" for r in result)

    def test_complete_evidence_routes_to_evidence(self):
        client = MockLLMClient()
        prompt = "请为以下条款生成证据点列表：clause_code：REPEAT_BILLING-001"
        result = client.complete(prompt)
        assert isinstance(result, list)
        assert all("evidence_type" in e for e in result)

    def test_complete_question_routes_to_question(self):
        client = MockLLMClient()
        prompt = "请为以下条款生成压力测试题目：clause_code：HIGH_VALUE_MATERIAL_REG-001"
        result = client.complete(prompt)
        assert isinstance(result, list)
        assert all("stem" in q for q in result)

    def test_complete_with_kwargs_passthrough(self):
        client = MockLLMClient()
        result = client.complete(
            "请抽取",
            notice_content="发现重复收费，涉及 23 例患者。",
        )
        assert any(r["code"] == "REPEAT_BILLING-001" for r in result)

    def test_complete_fallback_string(self):
        client = MockLLMClient()
        result = client.complete("你好")
        assert isinstance(result, str)
        assert "[MOCK]" in result

    def test_complete_with_non_string_prompt(self):
        client = MockLLMClient()
        result = client.complete(12345)  # type: ignore[arg-type]
        assert isinstance(result, str)

    def test_complete_with_empty_prompt(self):
        client = MockLLMClient()
        result = client.complete("")
        assert isinstance(result, str)

    def test_complete_simulated_failure(self):
        client = MockLLMClient(fail_probability=1.0)
        with pytest.raises(RuntimeError, match="simulated failure"):
            client.complete("请抽取条款")


class TestCompleteJsonHelper:
    def test_complete_json_with_dict_response(self):
        client = MockLLMClient()
        # 使用 base 类的 complete_json 走 mock 后转 JSON
        result = client.complete_json('请抽取条款，clause_code：REPEAT_BILLING-001')
        # 该 prompt 走 evidence 分支返回 list，complete_json 应原样返回
        assert isinstance(result, list)

    def test_complete_json_with_string_json(self):
        class _Stub(LLMClient):
            mode = "stub"

            def complete(self, prompt, **kwargs):
                return '{"k": "v"}'

        assert _Stub().complete_json("x") == {"k": "v"}

    def test_complete_json_with_markdown_block(self):
        class _Stub(LLMClient):
            mode = "stub"

            def complete(self, prompt, **kwargs):
                return "```json\n[1, 2, 3]\n```"

        assert _Stub().complete_json("x") == [1, 2, 3]

    def test_complete_json_with_invalid_string(self):
        class _Stub(LLMClient):
            mode = "stub"

            def complete(self, prompt, **kwargs):
                return "not json at all"

        assert _Stub().complete_json("x") is None

    def test_complete_json_with_empty_string(self):
        class _Stub(LLMClient):
            mode = "stub"

            def complete(self, prompt, **kwargs):
                return "   "

        assert _Stub().complete_json("x") is None


# ---------------------------------------------------------------------------
# APILLMClient
# ---------------------------------------------------------------------------


class TestAPILLMClientInit:
    def test_default_init(self):
        client = APILLMClient()
        assert client.mode == "api"
        assert client.api_key == ""
        assert "openai.com" in client.base_url
        assert client.model == "gpt-4o-mini"
        assert client.temperature == 0.2
        assert client.max_tokens == 2048
        assert client.timeout == 30.0
        assert isinstance(client.fallback, MockLLMClient)

    def test_strip_api_key(self):
        client = APILLMClient(api_key="  sk-abc  ")
        assert client.api_key == "sk-abc"

    def test_strip_base_url_trailing_slash(self):
        client = APILLMClient(base_url="https://api.openai.com/v1/")
        assert client.base_url == "https://api.openai.com/v1"

    def test_custom_fallback(self):
        fb = MockLLMClient()
        client = APILLMClient(api_key="k", fallback=fb)
        assert client.fallback is fb


class TestAPILLMClientFallback:
    def test_no_api_key_falls_back_to_mock(self, caplog):
        client = APILLMClient(api_key="")
        with caplog.at_level("WARNING"):
            result = client.complete("请抽取条款，clause_code：REPEAT_BILLING-001")
        assert isinstance(result, list)  # mock 走 evidence 路径
        assert any("API key 为空" in rec.message for rec in caplog.records)

    def test_network_error_falls_back(self):
        client = APILLMClient(api_key="sk-test", base_url="http://127.0.0.1:1")
        # 连接被拒 → 异常 → 降级
        result = client.complete("请抽取条款，clause_code：REPEAT_BILLING-001")
        assert isinstance(result, list)  # 来自 fallback mock

    def test_http_error_falls_back(self):
        client = APILLMClient(api_key="sk-test")

        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.text = "Unauthorized"
        mock_resp.json.side_effect = ValueError()

        with patch("requests.post", return_value=mock_resp):
            result = client.complete("请抽取条款，clause_code：REPEAT_BILLING-001")

        assert isinstance(result, list)

    def test_bad_response_format_falls_back(self):
        client = APILLMClient(api_key="sk-test")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"unexpected": "structure"}

        with patch("requests.post", return_value=mock_resp):
            result = client.complete("请抽取条款，clause_code：REPEAT_BILLING-001")

        assert isinstance(result, list)

    def test_successful_api_response_returns_string(self):
        client = APILLMClient(api_key="sk-test", base_url="https://api.example.com/v1")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": "hello world"}}]
        }

        with patch("requests.post", return_value=mock_resp) as mock_post:
            result = client.complete("任意 prompt")

        assert result == "hello world"
        # 验证 URL / headers / body
        called_url = mock_post.call_args.args[0]
        assert called_url == "https://api.example.com/v1/chat/completions"
        body = mock_post.call_args.kwargs["json"]
        assert body["model"] == "gpt-4o-mini"
        assert body["messages"][-1]["content"] == "任意 prompt"

    def test_system_prompt_passed_through(self):
        client = APILLMClient(api_key="sk-test")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"choices": [{"message": {"content": "ok"}}]}

        with patch("requests.post", return_value=mock_resp) as mock_post:
            client.complete("user prompt", system_prompt="you are a helper")

        body = mock_post.call_args.kwargs["json"]
        assert body["messages"][0] == {"role": "system", "content": "you are a helper"}
        assert body["messages"][1] == {"role": "user", "content": "user prompt"}

    def test_requests_missing_falls_back(self, monkeypatch):
        client = APILLMClient(api_key="sk-test")
        # 强制 _call_api 走 requests ImportError 路径
        import builtins
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "requests":
                raise ImportError("simulated missing requests")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        result = client.complete("请抽取条款，clause_code：REPEAT_BILLING-001")
        assert isinstance(result, list)  # 降级 mock

    def test_custom_temperature_and_max_tokens(self):
        client = APILLMClient(
            api_key="sk-test", temperature=0.7, max_tokens=512
        )
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"choices": [{"message": {"content": "ok"}}]}

        with patch("requests.post", return_value=mock_resp) as mock_post:
            client.complete("x")

        body = mock_post.call_args.kwargs["json"]
        assert body["temperature"] == 0.7
        assert body["max_tokens"] == 512


# ---------------------------------------------------------------------------
# get_client 工厂
# ---------------------------------------------------------------------------


class TestGetClient:
    def test_default_mode_mock(self, monkeypatch):
        monkeypatch.delenv("LLM_MODE", raising=False)
        client = get_client()
        assert isinstance(client, MockLLMClient)
        assert client.mode == "mock"

    def test_explicit_mode_mock(self):
        client = get_client(mode="mock")
        assert isinstance(client, MockLLMClient)

    def test_explicit_mode_api(self, monkeypatch):
        monkeypatch.setenv("LLM_API_KEY", "sk-test")
        client = get_client(mode="api")
        assert isinstance(client, APILLMClient)

    def test_env_mode_api(self, monkeypatch):
        monkeypatch.setenv("LLM_MODE", "api")
        monkeypatch.setenv("LLM_API_KEY", "sk-test")
        client = get_client()
        assert isinstance(client, APILLMClient)

    def test_env_mode_case_insensitive(self, monkeypatch):
        monkeypatch.setenv("LLM_MODE", "MOCK")
        client = get_client()
        assert isinstance(client, MockLLMClient)

    def test_invalid_mode_falls_back_to_mock(self, monkeypatch):
        monkeypatch.setenv("LLM_MODE", "nonsense")
        client = get_client()
        assert isinstance(client, MockLLMClient)

    def test_explicit_overrides_env(self, monkeypatch):
        monkeypatch.setenv("LLM_MODE", "api")
        monkeypatch.setenv("LLM_API_KEY", "sk-test")
        client = get_client(mode="mock")
        assert isinstance(client, MockLLMClient)

    def test_explicit_api_params_override_env(self, monkeypatch):
        monkeypatch.setenv("LLM_API_KEY", "sk-env")
        monkeypatch.setenv("LLM_MODEL", "gpt-4")
        client = get_client(
            mode="api",
            api_key="sk-explicit",
            model="gpt-3.5-turbo",
        )
        assert client.api_key == "sk-explicit"
        assert client.model == "gpt-3.5-turbo"

    def test_api_mode_without_key_uses_empty(self, monkeypatch):
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        client = get_client(mode="api")
        assert isinstance(client, APILLMClient)
        assert client.api_key == ""

    def test_api_mode_with_custom_fallback(self, monkeypatch):
        monkeypatch.setenv("LLM_API_KEY", "sk-test")
        fb = MockLLMClient()
        client = get_client(mode="api", fallback=fb)
        assert client.fallback is fb


# ---------------------------------------------------------------------------
# read_env_config
# ---------------------------------------------------------------------------


class TestReadEnvConfig:
    def test_defaults(self, monkeypatch):
        for k in (
            "LLM_MODE",
            "LLM_PROVIDER",
            "LLM_API_KEY",
            "LLM_BASE_URL",
            "LLM_MODEL",
            "LLM_TEMPERATURE",
            "LLM_MAX_TOKENS",
        ):
            monkeypatch.delenv(k, raising=False)
        cfg = read_env_config()
        assert cfg["mode"] == "mock"
        assert cfg["provider"] == "openai"
        assert cfg["api_key"] == ""
        assert cfg["base_url"] == "https://api.openai.com/v1"
        assert cfg["model"] == "gpt-4o-mini"
        assert cfg["temperature"] == 0.2
        assert cfg["max_tokens"] == 2048

    def test_overrides(self, monkeypatch):
        monkeypatch.setenv("LLM_MODE", "API")
        monkeypatch.setenv("LLM_PROVIDER", "zhipu")
        monkeypatch.setenv("LLM_API_KEY", "  sk-z  ")
        monkeypatch.setenv("LLM_BASE_URL", "https://api.zhipu.cn/v1")
        monkeypatch.setenv("LLM_MODEL", "glm-4")
        monkeypatch.setenv("LLM_TEMPERATURE", "0.7")
        monkeypatch.setenv("LLM_MAX_TOKENS", "4096")
        cfg = read_env_config()
        assert cfg["mode"] == "api"
        assert cfg["provider"] == "zhipu"
        assert cfg["api_key"] == "sk-z"
        assert cfg["base_url"] == "https://api.zhipu.cn/v1"
        assert cfg["model"] == "glm-4"
        assert cfg["temperature"] == 0.7
        assert cfg["max_tokens"] == 4096


# ---------------------------------------------------------------------------
# 集成：与 clause_catalog 配合
# ---------------------------------------------------------------------------


class TestIntegrationWithClauseCatalog:
    def test_extract_codes_align_with_catalog(self):
        """Mock 抽取的 code 必须能在条款字典中检索到。"""
        from inspection_bank.models import get_clause_by_code

        client = MockLLMClient()
        content = (
            "经查，该院存在重复收费与超适应症用药问题，"
            "高值耗材登记不全，特病备案超有效期。"
        )
        result = client._mock_extract_clauses(content)
        assert result, "应至少抽到一条"
        for r in result:
            clause = get_clause_by_code(r["code"])
            assert clause is not None, f"code {r['code']} 不在字典中"
            assert clause.name  # 名称非空

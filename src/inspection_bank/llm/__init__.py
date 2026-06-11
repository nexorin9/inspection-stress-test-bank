"""LLM 客户端模块：统一封装 mock / api 两种调用模式。

设计原则：
- 默认 mock 模式：基于关键词字典与预定义模板返回结构化结果，离线可用。
- 可选 api 模式：调用 OpenAI 兼容 chat/completions 接口；网络/认证异常自动降级。
- 统一 complete(prompt, **kwargs) 接口：返回 dict 或字符串（依据 prompt 类型）。
- 通过 LLM_MODE 环境变量切换（mock / api）。
- 不直接 raise 网络异常：失败时降级到 mock 并写入日志，便于本地离线运行。

子模块：
- client.py：LLMClient 基类 / MockLLMClient / APILLMClient / get_client() 工厂
- prompts.py：Prompt 模板库（任务 36 单独实现）
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Union

from .client import (
    APILLMClient,
    LLMClient,
    LLMMode,
    MockLLMClient,
    get_client,
)
from .prompts import (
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

__all__ = [
    # client
    "LLMClient",
    "LLMMode",
    "MockLLMClient",
    "APILLMClient",
    "get_client",
    # prompts
    "SystemUserPrompt",
    "TEMPLATE_CLAUSE_EXTRACTION",
    "TEMPLATE_EVIDENCE_GENERATION",
    "TEMPLATE_QUESTION_GENERATION",
    "TEMPLATE_EXPLANATION_GENERATION",
    "VALID_TEMPLATES",
    "format_prompt",
    "get_schema",
    "list_templates",
    "SCHEMA_CLAUSE_EXTRACTION",
    "SCHEMA_EVIDENCE_GENERATION",
    "SCHEMA_QUESTION_GENERATION",
    "SCHEMA_EXPLANATION_GENERATION",
]


def get_default_mode() -> str:
    """读取 LLM_MODE 环境变量并规范化为小写字符串。

    返回值：
        "mock"（默认）或 "api"
    """
    raw = os.environ.get("LLM_MODE", "mock")
    return (raw or "mock").strip().lower() or "mock"


def read_env_config() -> Dict[str, Any]:
    """读取 LLM 相关环境变量并返回 dict，便于 APILLMClient 初始化。

    返回字段：
        mode / provider / api_key / base_url / model / temperature / max_tokens
    """
    return {
        "mode": get_default_mode(),
        "provider": os.environ.get("LLM_PROVIDER", "openai").strip() or "openai",
        "api_key": os.environ.get("LLM_API_KEY", "").strip(),
        "base_url": os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").strip()
        or "https://api.openai.com/v1",
        "model": os.environ.get("LLM_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini",
        "temperature": float(os.environ.get("LLM_TEMPERATURE", "0.2") or 0.2),
        "max_tokens": int(os.environ.get("LLM_MAX_TOKENS", "2048") or 2048),
    }

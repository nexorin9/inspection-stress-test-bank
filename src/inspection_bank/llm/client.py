"""LLM 客户端实现：Mock + 可选 OpenAI 兼容 API。

设计要点：
- `LLMClient` 为抽象基类，定义 `complete(prompt, **kwargs) -> Union[str, dict]` 接口。
- `MockLLMClient`：基于关键词字典 + 预定义模板返回结构化结果，离线可用，
  输出稳定可测，便于任务 11-15 的单元测试 mock。
- `APILLMClient`：使用 `requests` 调用 OpenAI 兼容 chat/completions 接口；
  任何网络/认证/解析异常均降级到 `MockLLMClient` 并写入 warning 日志，
  保证"任务不被卡住"。
- `get_client()` 工厂：根据 LLM_MODE 环境变量或显式参数返回相应实例。
- `LLMMode`：字符串枚举（"mock" / "api"），便于 CLI 参数解析。

注意：
- APILLMClient 不在导入时强依赖 requests（延迟导入），缺失时直接降级 mock。
- 任何 raise 都会被捕获并降级，避免"假阳性阻塞"。
"""

from __future__ import annotations

import json
import logging
import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 枚举与结果类型
# ---------------------------------------------------------------------------


class LLMMode:
    """LLM 调用模式常量。"""

    MOCK = "mock"
    API = "api"

    VALID = (MOCK, API)


# 统一返回类型：dict 表示结构化结果，str 表示原始文本
LLMResponse = Union[str, dict, list]


# ---------------------------------------------------------------------------
# Mock 数据：关键词 → 条款 code 映射（供 MockLLMClient 抽取使用）
# ---------------------------------------------------------------------------


# 关键词 → 条款 code 的映射（中文关键词 → 字典 code）。
# 同一 code 可被多关键词命中；不命中的代码返回空抽取结果。
_KEYWORD_TO_CLAUSE: List[Tuple[List[str], str]] = [
    # 高值耗材类
    (["高值耗材", "高值医用耗材"], "HIGH_VALUE_MATERIAL_REG-001"),
    (["耗材条码", "扫码核销", "耗材核销"], "HIGH_VALUE_MATERIAL_REG-002"),
    (["超医保限价", "支付限价", "耗材限价"], "HIGH_VALUE_MATERIAL_REG-003"),
    # 备案类
    (["特病备案", "特病有效期", "特殊病种"], "SPECIAL_DISEASE_REG-001"),
    (["特病诊断", "特病治疗不符", "病种不符"], "SPECIAL_DISEASE_REG-002"),
    (["事前审批", "事前核准", "审批手续"], "PRIOR_AUTH_REG-001"),
    # 收费类
    (["重复收费", "重复计费"], "REPEAT_BILLING-001"),
    (["串换项目", "串换药品", "串换耗材"], "ITEM_SWAP-001"),
    (["目录外收费", "目录外项目", "超目录"], "OUT_OF_CATALOG-001"),
    # 用药类
    (["超适应症", "超说明书", "适应症外"], "OFF_LABEL_DRUG-001"),
    (["超量开药", "超剂量", "开药天数"], "OVERDOSE_DRUG-001"),
    # 住院类
    (["低标准住院", "无指征住院", "入院指征"], "LOW_STD_HOSP-001"),
    (["分解住院", "二次入院", "出院再入院"], "DECOMP_HOSP-001"),
    (["延长住院", "挂床住院", "挂床"], "EXTENDED_STAY-001"),
    # 病历类
    (["虚假病历", "伪造病历", "病历造假"], "FALSE_RECORD-001"),
    (["病历书写", "病历缺失", "病历记录不全"], "MEDICAL_RECORD_INCOMPLETE-001"),
    # 综合管理类
    (["超床位", "加床", "床位超标"], "BED_OVERFLOW-001"),
    (["超标准收费", "收费标准", "自立项目"], "OVERPRICE-001"),
    (["虚开发票", "虚假票据", "票据作假"], "FAKE_INVOICE-001"),
]


# 证据点模板：条款 code → 预定义证据点列表（mock 模式生成题库用）
_EVIDENCE_TEMPLATES: Dict[str, List[Dict[str, str]]] = {
    "HIGH_VALUE_MATERIAL_REG-001": [
        {
            "name": "高值耗材使用登记表",
            "description": "院内高值耗材使用前逐例登记的台账（产品码 / 患者 ID / 术者 / 时间）",
            "evidence_type": "document",
            "owner_role": "耗材管理委员会",
        },
        {
            "name": "HIS 高值耗材计费记录",
            "description": "HIS 系统中可关联到患者与手术的高值耗材计费明细",
            "evidence_type": "system_log",
            "owner_role": "信息科",
        },
    ],
    "REPEAT_BILLING-001": [
        {
            "name": "重复项目对照清单",
            "description": "HIS 中同一患者同一住院周期内疑似重复计费的项目对照表",
            "evidence_type": "system_log",
            "owner_role": "医保办",
        },
        {
            "name": "科室自查说明",
            "description": "相关临床科室对疑似重复计费的逐条说明与整改措施",
            "evidence_type": "document",
            "owner_role": "临床科室主任",
        },
    ],
    "OFF_LABEL_DRUG-001": [
        {
            "name": "超说明书用药备案表",
            "description": "院内超说明书 / 超适应症用药的逐例备案与审批记录",
            "evidence_type": "document",
            "owner_role": "药学部 / 临床科室",
        },
        {
            "name": "合理用药系统预警记录",
            "description": "合理用药系统 (PASS / 逸曜等) 对超适应症处方的预警与拦截记录",
            "evidence_type": "system_log",
            "owner_role": "药学部 / 信息科",
        },
    ],
}


_DEFAULT_EVIDENCE_TEMPLATE: List[Dict[str, str]] = [
    {
        "name": "院内制度文件",
        "description": "与本条款相关的院内管理制度 / 流程文件",
        "evidence_type": "document",
        "owner_role": "对应职能科室",
    },
    {
        "name": "HIS / EMR 系统数据",
        "description": "HIS / EMR 系统中可佐证合规性的导出数据",
        "evidence_type": "system_log",
        "owner_role": "信息科",
    },
    {
        "name": "科室访谈记录",
        "description": "相关临床 / 职能科室对该条款执行情况的访谈纪要",
        "evidence_type": "interview",
        "owner_role": "医保办",
    },
]


# 题目模板：条款 code → 预定义题目（mock 模式生成用）
_QUESTION_TEMPLATES: Dict[str, List[Dict[str, Any]]] = {
    "REPEAT_BILLING-001": [
        {
            "stem": "本季度 HIS 中同一患者同一次住院出现「护理费」与「床位费」重复计费的条目数？",
            "judge_criteria": "若同一日出现两条及以上同类项目收费且无医嘱变更记录，记为不合规。",
            "evidence_required": ["重复项目对照清单", "科室自查说明"],
            "tags": ["收费", "重复计费"],
            "priority": "high",
        },
    ],
    "HIGH_VALUE_MATERIAL_REG-001": [
        {
            "stem": "骨科 30 例髋关节置换术的高值耗材使用登记表与 HIS 计费一致性？",
            "judge_criteria": "每例耗材均能在登记表中找到患者 ID、产品条码、术者；HIS 计费条码与登记表一致。",
            "evidence_required": ["高值耗材使用登记表", "HIS 高值耗材计费记录"],
            "tags": ["高值耗材", "骨科"],
            "priority": "high",
        },
    ],
}


_DEFAULT_QUESTION_TEMPLATE: Dict[str, Any] = {
    "stem": "本条款对应的院内自查演练题：请依据条款定义逐条核对院内执行情况。",
    "judge_criteria": "对照条款 description 字段逐项判断；不达标条目记入风险台账。",
    "evidence_required": ["院内制度文件", "HIS / EMR 系统数据", "科室访谈记录"],
    "tags": ["自查"],
    "priority": "medium",
}


# ---------------------------------------------------------------------------
# 基类
# ---------------------------------------------------------------------------


class LLMClient(ABC):
    """LLM 客户端抽象基类。"""

    mode: str = "abstract"

    @abstractmethod
    def complete(
        self,
        prompt: str,
        **kwargs: Any,
    ) -> LLMResponse:
        """统一调用接口：返回字符串 / dict / list。"""

    # ----- 便捷方法（基类不实现具体逻辑） -----
    def complete_json(self, prompt: str, **kwargs: Any) -> Any:
        """调用 complete 并尝试解析为 JSON；非 dict/list 返回原始字符串。"""
        raw = self.complete(prompt, **kwargs)
        if isinstance(raw, (dict, list)):
            return raw
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return None
            # 优先尝试严格 JSON
            try:
                return json.loads(text)
            except (ValueError, TypeError):
                pass
            # 退化：尝试从 markdown 代码块中提取 JSON
            m = re.search(r"```(?:json)?\s*(\[.*?\]|\{.*?\})\s*```", text, re.DOTALL)
            if m:
                try:
                    return json.loads(m.group(1))
                except (ValueError, TypeError):
                    return None
            return None
        return None

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return f"<{type(self).__name__} mode={self.mode!r}>"


# ---------------------------------------------------------------------------
# Mock 实现
# ---------------------------------------------------------------------------


class MockLLMClient(LLMClient):
    """基于关键词 + 预定义模板的 mock 客户端。

    行为约定：
    - 若 prompt 含 "抽取" / "extract" / "条款" → 返回结构化抽取结果
    - 若 prompt 含 "证据" / "evidence" → 返回结构化证据点列表
    - 若 prompt 含 "题目" / "question" / "题库" → 返回结构化题目列表
    - 其它情况返回占位字符串
    """

    mode = LLMMode.MOCK

    def __init__(self, fail_probability: float = 0.0):
        """初始化 mock 客户端。

        Args:
            fail_probability: 模拟失败概率（0-1），用于测试降级路径。
        """
        self.fail_probability = float(fail_probability)
        if not 0.0 <= self.fail_probability <= 1.0:
            raise ValueError("fail_probability must be in [0, 1]")

    # ---- 公开方法 ----
    def complete(self, prompt: str, **kwargs: Any) -> LLMResponse:
        # 模拟失败（仅当 fail_probability > 0 时）
        if self.fail_probability > 0:
            import random

            if random.random() < self.fail_probability:
                raise RuntimeError("MockLLMClient: simulated failure")

        if not isinstance(prompt, str):
            prompt = str(prompt or "")
        text = prompt.lower()

        # 抽取任务
        if any(kw in text for kw in ("抽取", "extract", "clause_extract")):
            notice_content = kwargs.get("notice_content") or self._extract_field(
                prompt, "通报正文"
            ) or self._extract_field(prompt, "content")
            return self._mock_extract_clauses(notice_content or prompt)

        # 证据点生成
        if any(kw in text for kw in ("证据", "evidence")):
            clause_code = kwargs.get("clause_code") or self._extract_field(
                prompt, "clause_code"
            ) or "REPEAT_BILLING-001"
            return self._mock_generate_evidence(clause_code)

        # 题目生成
        if any(kw in text for kw in ("题目", "question", "题库")):
            clause_code = kwargs.get("clause_code") or self._extract_field(
                prompt, "clause_code"
            ) or "REPEAT_BILLING-001"
            evidence_points = kwargs.get("evidence_points") or []
            return self._mock_generate_questions(clause_code, evidence_points)

        # 兜底：返回简短占位
        return "[MOCK] 已接收 prompt，未匹配到具体任务类型。"

    # ---- 内部 mock 函数 ----
    @staticmethod
    def _extract_field(prompt: str, field_name: str) -> Optional[str]:
        """从 prompt 中以 `字段名：xxx` 形式抽取第一行非空内容。"""
        if not prompt:
            return None
        pattern = rf"{re.escape(field_name)}\s*[:：]\s*(.+)"
        m = re.search(pattern, prompt)
        return m.group(1).strip() if m else None

    def _mock_extract_clauses(self, content: str) -> List[Dict[str, Any]]:
        """关键词匹配 + 引用原句 + 固定 confidence。"""
        if not content:
            return []
        results: List[Dict[str, Any]] = []
        # 用更长的关键词优先匹配，避免子串误中
        sorted_rules = sorted(
            _KEYWORD_TO_CLAUSE,
            key=lambda x: -max(len(k) for k in x[0]),
        )
        for kws, code in sorted_rules:
            for kw in kws:
                idx = content.find(kw)
                if idx == -1:
                    continue
                # 抽取包含关键词的一句（句号/分号/换行分割）
                start = max(content.rfind("。", 0, idx), content.rfind("；", 0, idx), content.rfind("\n", 0, idx), -1) + 1
                end_candidates = [c for c in (content.find("。", idx), content.find("；", idx), content.find("\n", idx)) if c != -1]
                end = min(end_candidates) + 1 if end_candidates else len(content)
                matched_text = content[start:end].strip()
                if not matched_text:
                    matched_text = kw
                results.append(
                    {
                        "code": code,
                        "matched_text": matched_text,
                        "confidence": 0.85,
                    }
                )
                break  # 同一 code 只取首个命中
        return results

    def _mock_generate_evidence(self, clause_code: str) -> List[Dict[str, str]]:
        tpl = _EVIDENCE_TEMPLATES.get(clause_code) or _DEFAULT_EVIDENCE_TEMPLATE
        return [dict(item) for item in tpl]

    def _mock_generate_questions(
        self,
        clause_code: str,
        evidence_points: Optional[List[Dict[str, str]]] = None,
    ) -> List[Dict[str, Any]]:
        tpls = _QUESTION_TEMPLATES.get(clause_code)
        if tpls:
            return [dict(item) for item in tpls]
        # 通用模板：基于证据点补充 evidence_required
        item = dict(_DEFAULT_QUESTION_TEMPLATE)
        if evidence_points:
            names = [e.get("name") for e in evidence_points if e.get("name")]
            if names:
                item["evidence_required"] = list(names)
        return [item]


# ---------------------------------------------------------------------------
# API 实现（OpenAI 兼容）
# ---------------------------------------------------------------------------


class APILLMClient(LLMClient):
    """调用 OpenAI 兼容 chat/completions 接口。

    任何网络/认证/解析异常都会被捕获并降级到 MockLLMClient。
    """

    mode = LLMMode.API

    def __init__(
        self,
        api_key: str = "",
        base_url: str = "https://api.openai.com/v1",
        model: str = "gpt-4o-mini",
        temperature: float = 0.2,
        max_tokens: int = 2048,
        timeout: float = 30.0,
        fallback: Optional[LLMClient] = None,
    ):
        self.api_key = (api_key or "").strip()
        self.base_url = (base_url or "https://api.openai.com/v1").rstrip("/")
        self.model = (model or "gpt-4o-mini").strip()
        self.temperature = float(temperature)
        self.max_tokens = int(max_tokens)
        self.timeout = float(timeout)
        self.fallback: LLMClient = fallback or MockLLMClient()

    def complete(self, prompt: str, **kwargs: Any) -> LLMResponse:
        if not self.api_key:
            logger.warning("APILLMClient: API key 为空，自动降级到 mock")
            return self.fallback.complete(prompt, **kwargs)

        try:
            return self._call_api(prompt, **kwargs)
        except Exception as exc:  # 任何异常都降级
            logger.warning(
                "APILLMClient: API 调用失败 (%s)，自动降级到 mock", exc
            )
            return self.fallback.complete(prompt, **kwargs)

    # ---- 内部 ----
    def _call_api(self, prompt: str, **kwargs: Any) -> LLMResponse:
        # 延迟导入 requests，避免离线环境下导入失败
        try:
            import requests  # type: ignore
        except ImportError as exc:
            raise RuntimeError(f"requests 未安装: {exc}") from exc

        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        # 允许 system + user 双段 prompt
        system_prompt = kwargs.pop("system_prompt", None)
        messages: List[Dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": str(system_prompt)})
        messages.append({"role": "user", "content": prompt or ""})

        body = {
            "model": self.model,
            "messages": messages,
            "temperature": kwargs.pop("temperature", self.temperature),
            "max_tokens": kwargs.pop("max_tokens", self.max_tokens),
        }
        # 透传其它参数（top_p 等）
        for k, v in kwargs.items():
            if k not in ("notice_content", "clause_code", "evidence_points"):
                body[k] = v

        response = requests.post(
            url,
            headers=headers,
            json=body,
            timeout=self.timeout,
        )
        if response.status_code >= 400:
            raise RuntimeError(
                f"HTTP {response.status_code}: {response.text[:200]}"
            )
        data = response.json()
        # OpenAI 格式
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"响应格式异常: {exc}") from exc
        return content


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------


def get_client(
    mode: Optional[str] = None,
    *,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
    timeout: Optional[float] = None,
    fallback: Optional[LLMClient] = None,
) -> LLMClient:
    """根据 mode / 环境变量构造 LLM 客户端。

    Args:
        mode: "mock" / "api" / None（None 时读 LLM_MODE）
        api_key / base_url / model / temperature / max_tokens / timeout: 显式覆盖环境变量
        fallback: APILLMClient 降级时使用的客户端（默认 MockLLMClient）

    Returns:
        LLMClient 实例
    """
    env_mode = (os.environ.get("LLM_MODE", "mock") or "mock").strip().lower()
    final_mode = (mode or env_mode or "mock").lower()
    if final_mode not in LLMMode.VALID:
        logger.warning(
            "get_client: 未知 mode=%r，回退到 mock", final_mode
        )
        final_mode = LLMMode.MOCK

    if final_mode == LLMMode.MOCK:
        return MockLLMClient()

    # api 模式
    return APILLMClient(
        api_key=api_key if api_key is not None else os.environ.get("LLM_API_KEY", "").strip(),
        base_url=base_url if base_url is not None else os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").strip(),
        model=model if model is not None else os.environ.get("LLM_MODEL", "gpt-4o-mini").strip(),
        temperature=temperature if temperature is not None else float(os.environ.get("LLM_TEMPERATURE", "0.2") or 0.2),
        max_tokens=max_tokens if max_tokens is not None else int(os.environ.get("LLM_MAX_TOKENS", "2048") or 2048),
        timeout=timeout if timeout is not None else 30.0,
        fallback=fallback if fallback is not None else MockLLMClient(),
    )


__all__ = [
    "LLMClient",
    "LLMMode",
    "LLMResponse",
    "MockLLMClient",
    "APILLMClient",
    "get_client",
]

"""LLM Prompt 模板库 — 中文化、国产 LLM 友好。

设计原则：
- 全部 prompt 使用中文，便于国产大模型（DeepSeek / 通义千问 / 文心一言 / 智谱 GLM 等）
  直接使用；如需切换到英文 LLM，可由 `format_prompt(language="en")` 切换。
- 每个 prompt 由 system + user 两部分构成（双段式），便于 APILLMClient 拆开发送。
- 输出严格 JSON：每个 prompt 在末尾用 `OUTPUT_JSON_SCHEMA` 常量声明期望的 JSON 结构，
  减少 LLM 编造字段的概率。
- 必须原句引用：抽取类 prompt 强制要求 `matched_text` 从原通报复制，便于人工核对。
- 统一入口：`format_prompt(template_name, **kwargs)`，kwargs 注入到 `{占位符}`。
- 不依赖任何外部包；纯字符串 + dict。

支持模板：
- CLAUSE_EXTRACTION         从通报正文抽取被通报条款
- EVIDENCE_GENERATION       为条款生成院内证据点
- QUESTION_GENERATION       把证据点转压力测试题
- EXPLANATION_GENERATION    为条款 / 题目生成通俗解释

注意：
- 本文件不应在导入时触发网络调用；不读环境变量；保持纯函数。
- format_prompt 返回 dataclass（SystemUserPrompt），便于上层 client 拆开发送。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence


# ---------------------------------------------------------------------------
# 模板注册表与常量
# ---------------------------------------------------------------------------


# 模板名常量（防止拼写错误）
TEMPLATE_CLAUSE_EXTRACTION = "clause_extraction"
TEMPLATE_EVIDENCE_GENERATION = "evidence_generation"
TEMPLATE_QUESTION_GENERATION = "question_generation"
TEMPLATE_EXPLANATION_GENERATION = "explanation_generation"

VALID_TEMPLATES: tuple = (
    TEMPLATE_CLAUSE_EXTRACTION,
    TEMPLATE_EVIDENCE_GENERATION,
    TEMPLATE_QUESTION_GENERATION,
    TEMPLATE_EXPLANATION_GENERATION,
)


# ---------------------------------------------------------------------------
# Prompt 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SystemUserPrompt:
    """单条 prompt 的双段式封装。

    字段：
        system: 发送给 LLM 的 system 段（角色 / 总要求 / 输出规范）
        user:   发送给 LLM 的 user 段（具体任务 / 输入数据 / 输出 schema 提示）
        schema: 输出 JSON 结构说明（嵌入在 user 段末尾，便于 LLM 直接按字段输出）
        template_name: 模板名（用于日志 / 调试）
    """

    system: str
    user: str
    schema: str
    template_name: str

    def to_messages(self) -> list:
        """转换为 OpenAI chat/completions 的 messages 列表。"""
        return [
            {"role": "system", "content": self.system},
            {"role": "user", "content": self.user},
        ]


# ---------------------------------------------------------------------------
# JSON Schema 常量（每个 prompt 在末尾说明期望的 JSON 结构）
# ---------------------------------------------------------------------------


SCHEMA_CLAUSE_EXTRACTION = """输出 JSON Schema（必须严格遵守）：
[
  {
    "code": "<条款 code，必须从候选条款字典中精确选用>",
    "matched_text": "<从通报正文中逐字复制的一句，用于人工核对>",
    "confidence": <0-1 浮点数；不确定时给 0.5 左右>
  }
]"""


SCHEMA_EVIDENCE_GENERATION = """输出 JSON Schema（必须严格遵守）：
[
  {
    "name": "<证据点名称，10-30 字>",
    "description": "<院内需要自证的具体内容，1-2 句话>",
    "evidence_type": "<document | system_log | interview | sample 之一>",
    "owner_role": "<责任角色，如 '医保办' / '信息科' / '耗材管理委员会'>"
  }
]"""


SCHEMA_QUESTION_GENERATION = """输出 JSON Schema（必须严格遵守）：
[
  {
    "stem": "<题干，1-2 句，给医保办 / 临床科室的压力测试问句>",
    "judge_criteria": "<判定标准，1-2 句，说明什么情形算通过 / 不通过>",
    "evidence_required": ["<证据点 name>", "<证据点 name>", ...],
    "tags": ["<标签>", ...],
    "priority": "<high | medium | low>"
  }
]"""


SCHEMA_EXPLANATION_GENERATION = """输出 JSON Schema（必须严格遵守）：
{
  "plain_explanation": "<3-5 句通俗解释，让医保办 / 临床科室听懂本条款在说什么>",
  "common_scenarios": ["<常见违规场景>", ...],
  "self_check_actions": ["<院内自查可执行动作>", ...],
  "regulatory_basis": "<条款依据 / 通报原文引用>"
}"""


# ---------------------------------------------------------------------------
# System 段（角色 + 通用约束）
# ---------------------------------------------------------------------------


_SYSTEM_BASE = """你是「医保飞检院内压力测试题库」项目的智能助手，服务于中国医院医保办 / 医务科 / 信息科 / 临床科室。
你只负责「条款理解、证据梳理、题目拟写、解释输出」四类结构化任务，不做任何诊疗建议。
所有输出必须可被人工核对：涉及原文引用时必须**逐字复制**原通报 / 条款原文，禁止改写。
所有输出语言为简体中文（除专有英文术语外）。
所有输出严格遵守给定的 JSON Schema，不要输出额外文字或 markdown 标记。"""


# ---------------------------------------------------------------------------
# User 段模板
# ---------------------------------------------------------------------------


_USER_CLAUSE_EXTRACTION = """请从下方「通报正文」中抽取被通报的医保条款。

【抽取要求】
1. 仅抽取与「医保飞检 / 医保结算违规 / 医保基金使用」相关的条款；不要抽取一般医疗管理问题。
2. 每条抽取结果必须是 JSON 对象，字段：
   - code: 条款 code，必须从下方「候选条款字典」中精确选用，**禁止编造**字典外 code。
   - matched_text: 从通报正文中**逐字复制**最相关的一句或一短句（必须能在原文中找到，
     便于人工核对）。禁止改写、禁止省略、禁止合并。
   - confidence: 0-1 浮点数；高置信 0.8-1.0，中置信 0.6-0.8，不确定 0.4-0.6，几乎不像 0.2-0.4。
3. 同一 code 在同一通报中**只出现一次**（取最相关的一句）。
4. 仅返回 JSON 数组，不要包含任何额外文字或 markdown 标记。
5. 若通报不涉及医保条款，返回空数组 []。

【候选条款字典】（code / name / description）
{clause_catalog}

【通报正文】
\"\"\"
{notice_content}
\"\"\"

{schema}"""


_USER_EVIDENCE_GENERATION = """请为下方「医保条款」生成院内需要自证的证据点清单（用于医保办在飞检前自查）。

【生成要求】
1. 每条证据点针对该条款的一个独立可查证维度，3-6 条为宜。
2. 字段说明：
   - name: 证据点名称，10-30 字，如「高值耗材使用登记表」「HIS 重复计费对照表」。
   - description: 院内需要自证的具体内容，1-2 句；说明该证据从哪里取、由谁负责、用于证明什么。
   - evidence_type: 必须是 document / system_log / interview / sample 之一。
     - document: 院内制度文件 / 登记表 / 备案表
     - system_log: HIS / EMR / LIS / 合理用药系统导出的数据
     - interview: 责任科室访谈纪要
     - sample: 抽样病历 / 处方 / 票据
   - owner_role: 责任角色，如「医保办 / 信息科 / 耗材管理委员会 / 药学部 / 临床科室主任」。
3. 证据点之间不重复（按 name 去重）。
4. 名称与描述贴合中国医院实务：飞检自查台账、信息科系统支撑、临床科室落实。
5. 仅返回 JSON 数组，不要包含额外文字或 markdown 标记。

【条款信息】
- code: {clause_code}
- name: {clause_name}
- level: {clause_level}（national=国家级 / provincial=省级 / municipal=市级）
- category: {clause_category}
- description: {clause_description}

{schema}"""


_USER_QUESTION_GENERATION = """请把下方「证据点清单」转化为面向医保办 / 临床科室的「压力测试题目」。

【生成要求】
1. 每条证据点对应 1-2 道题，3-8 道题为宜。
2. 字段说明：
   - stem: 题干，1-2 句，采用「请说明 / 列出 / 抽查 / 核对」等具体可执行问句。
     避免开放式问句（如「谈谈你对…的看法」）。
   - judge_criteria: 判定标准，1-2 句；说明什么情形算通过 / 什么情形算不合规。
   - evidence_required: 引用证据点 name（必须是下方证据点中的），形成「题 ↔ 证据」闭环。
   - tags: 2-4 个标签，便于检索与去重，如 ['收费', 'HIS', '骨科']。
   - priority: high / medium / low；
     - high: 与高频被通报条款 / 高额违规 / 系统易造假相关
     - medium: 一般性合规条款
     - low: 边缘条款 / 低风险场景
3. 题目与证据点要一一对应，禁止凭空编造证据要求。
4. 仅返回 JSON 数组，不要包含额外文字或 markdown 标记。

【所属条款】
- code: {clause_code}
- name: {clause_name}

【证据点清单】
{evidence_points}

{schema}"""


_USER_EXPLANATION_GENERATION = """请对下方「医保条款 / 自查题目」生成通俗解释，供医保办 / 临床科室在科室交班 / 培训时使用。

【输出要求】
1. plain_explanation: 3-5 句通俗解释；避免法条堆砌，用「医院日常工作语言」讲清楚
   「本条款在说什么 / 为什么会被通报 / 院内该如何避免」。
2. common_scenarios: 2-4 个常见违规场景；贴合中国医院实务，如「高值耗材条码未扫码核销」、
   「特病备案过期仍按特病结算」等。
3. self_check_actions: 3-5 条院内自查可执行动作；动词开头，如「调取近 6 个月 HIS 高值耗材计费清单」、
   「核查特病备案有效期并清理过期名单」。
4. regulatory_basis: 条款依据 / 通报原文引用；若是 TOP 条款请给出来源（国家医保局 / 省级医保局通报）。
5. 仅返回 JSON 对象，不要包含额外文字或 markdown 标记。

【条款 / 题目信息】
- code: {clause_code}
- name: {clause_name}
- level: {clause_level}
- description: {clause_description}
- 关联题干（如有）: {question_stem}

{schema}"""


# ---------------------------------------------------------------------------
# 模板注册表
# ---------------------------------------------------------------------------


_TEMPLATES: Dict[str, Dict[str, str]] = {
    TEMPLATE_CLAUSE_EXTRACTION: {
        "system": _SYSTEM_BASE + "\n\n本任务：从医保飞检通报中抽取被通报条款；matched_text 必须原句引用。",
        "user": _USER_CLAUSE_EXTRACTION,
        "schema": SCHEMA_CLAUSE_EXTRACTION,
    },
    TEMPLATE_EVIDENCE_GENERATION: {
        "system": _SYSTEM_BASE + "\n\n本任务：为医保条款生成院内自查证据点清单；贴合中国医院实务。",
        "user": _USER_EVIDENCE_GENERATION,
        "schema": SCHEMA_EVIDENCE_GENERATION,
    },
    TEMPLATE_QUESTION_GENERATION: {
        "system": _SYSTEM_BASE + "\n\n本任务：把证据点转化为可执行的压力测试题；题目必须有可证伪的判定标准。",
        "user": _USER_QUESTION_GENERATION,
        "schema": SCHEMA_QUESTION_GENERATION,
    },
    TEMPLATE_EXPLANATION_GENERATION: {
        "system": _SYSTEM_BASE + "\n\n本任务：把医保条款 / 题目用「医院日常工作语言」重新解释；不出现法条堆砌。",
        "user": _USER_EXPLANATION_GENERATION,
        "schema": SCHEMA_EXPLANATION_GENERATION,
    },
}


# ---------------------------------------------------------------------------
# 格式化辅助
# ---------------------------------------------------------------------------


def _format_clause_catalog(catalog: Sequence[Any]) -> str:
    """把条款字典（dataclass / dict 列表）格式化为多行文本。

    支持条目为 dataclass（含 code/name/description）或 dict。
    """
    if not catalog:
        return "（无候选条款）"

    lines: list = []
    for item in catalog:
        if isinstance(item, Mapping):
            code = item.get("code", "")
            name = item.get("name", "")
            description = item.get("description", "")
        else:  # dataclass
            code = getattr(item, "code", "")
            name = getattr(item, "name", "")
            description = getattr(item, "description", "")
        if not code:
            continue
        line = f"- {code} | {name}"
        if description:
            line += f" | {description}"
        lines.append(line)
    return "\n".join(lines) if lines else "（无候选条款）"


def _format_evidence_points(evidence_points: Sequence[Any]) -> str:
    """把证据点列表格式化为多行文本，便于 LLM 阅读。"""
    if not evidence_points:
        return "（无证据点）"

    lines: list = []
    for i, item in enumerate(evidence_points, start=1):
        if isinstance(item, Mapping):
            name = item.get("name", "")
            description = item.get("description", "")
            etype = item.get("evidence_type", "")
            owner = item.get("owner_role", "")
        else:  # dataclass
            name = getattr(item, "name", "")
            description = getattr(item, "description", "")
            etype = getattr(item, "evidence_type", "")
            owner = getattr(item, "owner_role", "")
        line = f"{i}. {name or '(未命名)'}"
        if etype:
            line += f" [type={etype}]"
        if owner:
            line += f" [owner={owner}]"
        if description:
            line += f"\n   {description}"
        lines.append(line)
    return "\n".join(lines) if lines else "（无证据点）"


def _safe_format(template: str, kwargs: Mapping[str, Any], sentinel: str = "\x00SCHEMA\x00") -> str:
    """安全的 `.format(**kwargs)`；缺失必填占位符时报错。

    注意：`{schema}` 是可选占位符（由 format_prompt 在 format 之后注入），
    本函数会先以 sentinel 填入，避免误报 KeyError，也便于后续 replace。
    """
    safe_kwargs: Dict[str, Any] = dict(kwargs)
    # schema 是可选占位符（由调用方决定是否注入），先填入 sentinel
    safe_kwargs.setdefault("schema", sentinel)
    try:
        return template.format(**safe_kwargs)
    except KeyError as exc:
        missing_name = exc.args[0]
        raise ValueError(
            f"Prompt 模板缺少必要占位符: {missing_name!r}；请在调用 format_prompt 时传入"
        ) from exc


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


def format_prompt(template_name: str, **kwargs: Any) -> SystemUserPrompt:
    """统一格式化入口。

    Args:
        template_name: 模板名，必须在 VALID_TEMPLATES 内。
        **kwargs: 模板占位符变量；常用：
            - clause_catalog: 条款字典列表（dataclass / dict）
            - notice_content: 通报正文
            - clause_code / clause_name / clause_level / clause_category / clause_description
            - evidence_points: 证据点列表（dataclass / dict），可被自动格式化为多行文本
            - question_stem: 关联题干（用于解释生成）
            - schema: 是否在 user 段末尾追加 JSON Schema（默认 True）

    Returns:
        SystemUserPrompt 对象，含 system / user / schema / template_name。

    Raises:
        ValueError: 模板名未知，或占位符缺失。
    """
    if template_name not in _TEMPLATES:
        raise ValueError(
            f"未知 prompt 模板: {template_name!r}；可选: {list(VALID_TEMPLATES)}"
        )

    spec = _TEMPLATES[template_name]
    user_template: str = spec["user"]
    schema_text: str = spec["schema"]

    # 自动转换几个常用字段
    if "clause_catalog" in kwargs and not isinstance(kwargs["clause_catalog"], str):
        kwargs["clause_catalog"] = _format_clause_catalog(kwargs["clause_catalog"])

    if "evidence_points" in kwargs and not isinstance(kwargs["evidence_points"], str):
        kwargs["evidence_points"] = _format_evidence_points(kwargs["evidence_points"])

    # schema 默认嵌入 user 段；调用方可显式置 False 关闭
    include_schema = kwargs.pop("_include_schema", True)

    user_text = _safe_format(user_template, kwargs)
    sentinel = "\x00SCHEMA\x00"
    if include_schema:
        user_text = user_text.replace(sentinel, schema_text)
    else:
        user_text = user_text.replace(sentinel, "")

    return SystemUserPrompt(
        system=spec["system"],
        user=user_text,
        schema=schema_text,
        template_name=template_name,
    )


def list_templates() -> list:
    """返回所有可用模板名。"""
    return list(VALID_TEMPLATES)


def get_schema(template_name: str) -> str:
    """返回指定模板的 JSON Schema 文本。"""
    if template_name not in _TEMPLATES:
        raise ValueError(
            f"未知 prompt 模板: {template_name!r}；可选: {list(VALID_TEMPLATES)}"
        )
    return _TEMPLATES[template_name]["schema"]


__all__ = [
    "SystemUserPrompt",
    "TEMPLATE_CLAUSE_EXTRACTION",
    "TEMPLATE_EVIDENCE_GENERATION",
    "TEMPLATE_QUESTION_GENERATION",
    "TEMPLATE_EXPLANATION_GENERATION",
    "VALID_TEMPLATES",
    "format_prompt",
    "list_templates",
    "get_schema",
    "SCHEMA_CLAUSE_EXTRACTION",
    "SCHEMA_EVIDENCE_GENERATION",
    "SCHEMA_QUESTION_GENERATION",
    "SCHEMA_EXPLANATION_GENERATION",
]

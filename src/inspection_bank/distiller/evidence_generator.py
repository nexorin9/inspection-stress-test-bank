"""证据点生成器 — 把 TOP 条款转化为「院内需要自证的证据点清单」。

设计要点：
- 输入：单个 RegulationClause（条款字典条目）。
- 输出：List[EvidencePoint]（来自 models.evidence），含 name / description /
  evidence_type / owner_role。
- LLM 客户端：默认走 MockLLMClient（基于预定义模板），可注入 APILLMClient。
- Prompt 设计：要求 LLM 输出 JSON 数组 [{name, description, evidence_type, owner_role}]，
  evidence_type 限定为 document / system_log / interview / sample 四类，
  owner_role 用「医保办 / 医务科 / 信息科 / 药学部 / 临床科室 / 护理部 / 财务科」等
  国内医院常见职能角色。
- 校验：
  1. name / description 必填，非空。
  2. evidence_type 必须能 coerce 到 EvidenceType 枚举。
  3. owner_role 兜底为「对应职能科室」。
- 去重：同一 clause_code 下 evidence.name 不重复（中文 name 完全相等忽略大小写空白）。
- 批量接口：generate_evidence_for_top_clauses()，对多条条款逐条生成，错误聚合到末尾。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Union

from ..llm.client import LLMClient, get_client
from ..models.clause import RegulationClause
from ..models.clause_catalog import get_clause_by_code
from ..models.evidence import EvidencePoint, EvidenceType

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------


# 证据类型白名单（与 EvidenceType 枚举一致，便于 prompt 提示 LLM）
VALID_EVIDENCE_TYPES: Set[str] = {t.value for t in EvidenceType}

# 国内医院常见职能角色（owner_role 兜底词典 + 归一化目标）
# 注意：owner_role 不强制枚举，自由文本更贴合医院实际（科主任 / 护士长 / 班组长等）
DEFAULT_OWNER_ROLE: str = "对应职能科室"

# Mock 模式下默认每个条款生成的证据点数（含默认模板）
DEFAULT_EVIDENCE_COUNT: int = 3


# Prompt 模板：要求 LLM 输出结构化 JSON，便于解析
# - 输出语言：中文
# - name / description 必须为中文，且与院内实务贴合
# - evidence_type 限定为四类之一
# - owner_role 优先使用国内医院常见职能角色
_EVIDENCE_GENERATION_PROMPT = """你是医保飞检备战助手。请基于下方「医保飞检条款」，生成院内需要自证的证据点清单。

要求：
1. 输出必须是 JSON 数组，每个元素是 JSON 对象，字段如下：
   - name: 证据点简称，10-30 字，贴院内实务（如「高值耗材使用登记表」「HIS 重复计费日志」）
   - description: 一句话说明（什么场景下需要 / 怎么取证），30-80 字
   - evidence_type: 四选一，且必须精确选用：
       document（纸质 / 电子档案：病历 / 处方 / 备案表 / 知情同意书 / 院内制度文件）
       system_log（HIS / LIS / EMR / 医保结算系统 / 合理用药系统 的后台记录或导出数据）
       interview（科室晨会 / 交班 / 询问笔录 / 现场访谈记录）
       sample（盘点 / 比对 / 现场抽查 / 抽样核查）
   - owner_role: 责任角色，国内医院常见职能名（如「医保办」「医务科」「信息科」「药学部」
       「临床科室主任」「耗材管理委员会」「护理部」「财务科」「病案室」等）
2. 至少生成 3 条，最多 5 条；按重要性排序。
3. 院内实务优先：不要写「数据库表 T_HIS_ORDER」这类技术字段名；用业务人员能看懂的称呼。
4. 仅返回 JSON 数组，不要包含其它文字或 markdown 标记。

条款信息：
- code: {clause_code}
- name: {clause_name}
- category: {clause_category}
- description: {clause_description}
- level: {clause_level}

请输出 JSON 数组。"""


# ---------------------------------------------------------------------------
# 生成结果封装
# ---------------------------------------------------------------------------


@dataclass
class EvidenceGenerationResult:
    """单条款的证据点生成结果。

    字段：
        clause_code: 条款 code（必有）
        clause_name: 条款 name（冗余，便于报表展示）
        evidence_points: 生成的 EvidencePoint 列表（不带 question_id，调用方按需绑定）
        error: 处理过程中发生的错误（如果有）
    """

    clause_code: str = ""
    clause_name: str = ""
    evidence_points: List[EvidencePoint] = field(default_factory=list)
    error: Optional[str] = None

    def total(self) -> int:
        return len(self.evidence_points)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "clause_code": self.clause_code,
            "clause_name": self.clause_name,
            "evidence_points": [e.to_dict() for e in self.evidence_points],
            "error": self.error,
            "total": self.total(),
        }


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _coerce_evidence_type(value: Any) -> EvidenceType:
    """把任意值转 EvidenceType 枚举；非法值兜底为 DOCUMENT。"""
    if isinstance(value, EvidenceType):
        return value
    return EvidenceType.coerce(value)


def _normalize_name(name: Any) -> str:
    """规范化 evidence name：strip + collapse 内部空白。"""
    if name is None:
        return ""
    s = str(name).strip()
    # collapse 多个空白为一个
    s = re.sub(r"\s+", " ", s)
    return s


def _normalize_owner_role(owner_role: Any) -> str:
    """规范化 owner_role：strip；为空则兜底为 DEFAULT_OWNER_ROLE。"""
    if owner_role is None:
        return DEFAULT_OWNER_ROLE
    s = str(owner_role).strip()
    return s or DEFAULT_OWNER_ROLE


def _normalize_description(description: Any) -> str:
    """规范化 description：strip + collapse。"""
    if description is None:
        return ""
    s = str(description).strip()
    s = re.sub(r"\s+", " ", s)
    return s


def _parse_llm_payload(raw: Any) -> List[Dict[str, Any]]:
    """从 LLM 返回中抽取 evidence 列表，支持 dict / list / str（含 markdown 块）。"""
    if raw is None:
        return []
    # 已经是 list
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    # dict 包一层（如 {"evidence_points": [...]} / {"items": [...]} / {"data": [...]}）
    if isinstance(raw, dict):
        for key in ("evidence_points", "evidence", "results", "items", "data"):
            v = raw.get(key)
            if isinstance(v, list):
                return [item for item in v if isinstance(item, dict)]
        return []
    # 字符串：尝试解析为 JSON
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        # 1. 严格 JSON
        try:
            data = json.loads(text)
            return _parse_llm_payload(data)
        except (ValueError, TypeError):
            pass
        # 2. markdown 代码块 ```json [...] ```
        m = re.search(r"```(?:json)?\s*(\[.*?\]|\{.*?\})\s*```", text, re.DOTALL)
        if m:
            try:
                return _parse_llm_payload(json.loads(m.group(1)))
            except (ValueError, TypeError):
                return []
    return []


def _coerce_evidence_item(item: Dict[str, Any]) -> Optional[EvidencePoint]:
    """把 LLM 返回的 dict 转换为 EvidencePoint；非法输入返 None。

    校验：
    - name 必填（strip 后非空）
    - description 必填（strip 后非空）
    - evidence_type 必须能 coerce 到 EvidenceType
    - owner_role 兜底为 DEFAULT_OWNER_ROLE

    注意：question_id 不在此处设置，由调用方按需绑定。
    """
    if not isinstance(item, dict):
        return None

    name = _normalize_name(item.get("name"))
    if not name:
        logger.debug("evidence_generator: name 为空，已忽略")
        return None

    description = _normalize_description(item.get("description"))
    if not description:
        logger.debug("evidence_generator: description 为空，已忽略 name=%r", name)
        return None

    evidence_type = _coerce_evidence_type(item.get("evidence_type", "document"))
    owner_role = _normalize_owner_role(item.get("owner_role"))

    return EvidencePoint(
        name=name,
        description=description,
        evidence_type=evidence_type,
        owner_role=owner_role,
    )


def _dedup_evidence(
    items: List[EvidencePoint],
    seen_names: Optional[Set[str]] = None,
) -> List[EvidencePoint]:
    """按 name 去重（不区分大小写、首尾空白）；返回保留顺序的列表。

    Args:
        items: 候选 evidence 列表
        seen_names: 跨调用方共享的已见 name 集合（用于批量接口中跨条款去重，
                    当前主要在单条款内部去重，外部按需传入）
    """
    if seen_names is None:
        seen_names = set()
    result: List[EvidencePoint] = []
    for item in items:
        # strip + lower 归一化，避免 "A" / " a " / "A " 被视为不同
        key = item.name.strip().lower()
        if not key:
            # 防御：空 name 应在 _coerce_evidence_item 阶段就被丢弃
            continue
        if key in seen_names:
            logger.debug(
                "evidence_generator: 去重 evidence name=%r (key=%r)",
                item.name,
                key,
            )
            continue
        seen_names.add(key)
        result.append(item)
    return result


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


def generate_evidence_points(
    clause: Union[RegulationClause, str],
    llm_client: Optional[LLMClient] = None,
    min_count: int = 1,
    max_count: int = DEFAULT_EVIDENCE_COUNT,
    seen_names: Optional[Set[str]] = None,
) -> EvidenceGenerationResult:
    """为单个条款生成证据点列表。

    Args:
        clause: RegulationClause 对象，或条款 code 字符串（按 get_clause_by_code 检索）
        llm_client: LLM 客户端（默认走 get_client()）
        min_count: 最少生成证据点数（< min_count 时 result.error 标 warning，不抛错）
        max_count: 最多生成证据点数（超出截断）
        seen_names: 跨调用去重 name 集合（批量接口共享）

    Returns:
        EvidenceGenerationResult：含 evidence_points / error
    """
    # 解析 clause（支持 str 入口）
    if isinstance(clause, str):
        code = clause.strip().upper()
        if not code:
            return EvidenceGenerationResult(error="clause code 不能为空")
        resolved = get_clause_by_code(code)
        if resolved is None:
            return EvidenceGenerationResult(
                clause_code=code,
                error=f"条款 code={code!r} 不在条款字典中",
            )
        clause_obj = resolved
    elif isinstance(clause, RegulationClause):
        clause_obj = clause
    else:
        return EvidenceGenerationResult(
            error=f"非法 clause 类型：{type(clause).__name__}",
        )

    if llm_client is None:
        llm_client = get_client()

    result = EvidenceGenerationResult(
        clause_code=clause_obj.code,
        clause_name=clause_obj.name,
    )

    # 构造 prompt
    prompt = _EVIDENCE_GENERATION_PROMPT.format(
        clause_code=clause_obj.code,
        clause_name=clause_obj.name,
        clause_category=clause_obj.category,
        clause_description=clause_obj.description,
        clause_level=clause_obj.level.value if hasattr(clause_obj.level, "value") else str(clause_obj.level),
    )

    # 调用 LLM（任何异常都被兜住，写入 result.error）
    try:
        raw = llm_client.complete_json(
            prompt,
            clause_code=clause_obj.code,
            clause_name=clause_obj.name,
        )
    except Exception as exc:  # noqa: BLE001 - 任何异常都兜底
        logger.warning("generate_evidence_points: LLM 调用失败 (%s)，使用空结果", exc)
        result.error = f"LLM 调用失败: {exc}"
        raw = None

    items = _parse_llm_payload(raw)

    # 转 EvidencePoint
    parsed: List[EvidencePoint] = []
    for item in items:
        ep = _coerce_evidence_item(item)
        if ep is None:
            continue
        parsed.append(ep)

    # 去重
    deduped = _dedup_evidence(parsed, seen_names=seen_names)

    # 截断到 max_count
    if max_count and max_count > 0:
        deduped = deduped[:max_count]

    result.evidence_points = deduped

    if len(deduped) < min_count:
        # 追加 warning（不覆盖已有 error，便于排查根因）
        warning = (
            f"生成的证据点不足：{len(deduped)} < {min_count}"
            f"（可能 LLM 返回为空或全部非法）"
        )
        if result.error:
            result.error = f"{result.error}; {warning}"
        else:
            result.error = warning

    return result


def generate_evidence_for_top_clauses(
    top_clauses: Iterable[Union[RegulationClause, str, Any]],
    llm_client: Optional[LLMClient] = None,
    min_count: int = 1,
    max_count: int = DEFAULT_EVIDENCE_COUNT,
    on_error: str = "continue",
) -> List[EvidenceGenerationResult]:
    """批量为 TOP 条款生成证据点；按 on_error 决定单条失败时是否中断。

    支持的输入元素类型：
    - RegulationClause（直接使用）
    - str（按 code 检索）
    - ClauseFrequency（来自 frequency_aggregator，自动取 .clause_code）
    - dict（含 code 键，按 code 检索）

    Args:
        top_clauses: 条款 / code / ClauseFrequency / dict 列表
        llm_client: LLM 客户端（默认走 get_client()）
        min_count: 每条款最少证据点数
        max_count: 每条款最多证据点数
        on_error: "continue" / "raise"
            - continue: 单条失败不中断
            - raise: 单条失败时直接抛出

    Returns:
        List[EvidenceGenerationResult]，与输入顺序一致
    """
    results: List[EvidenceGenerationResult] = []
    # 跨调用去重集合（批量接口下不同条款的 evidence name 也不重复）
    seen_names: Set[str] = set()

    for idx, item in enumerate(top_clauses):
        # 解析为 RegulationClause 或 str
        clause_obj: Optional[RegulationClause] = None
        clause_code_str: Optional[str] = None

        if isinstance(item, RegulationClause):
            clause_obj = item
        elif isinstance(item, str):
            clause_code_str = item
        elif isinstance(item, dict):
            # 兼容 ClauseFrequency.to_dict() 与 {'code': '...'}
            code_raw = item.get("clause_code") or item.get("code")
            if not code_raw:
                if on_error == "raise":
                    raise ValueError(
                        f"非法类型：第 {idx} 条 dict 缺少 clause_code/code 键"
                    )
                logger.warning(
                    "generate_evidence_for_top_clauses: 第 %d 条 dict 缺少 clause_code/code，跳过",
                    idx,
                )
                results.append(
                    EvidenceGenerationResult(error="dict 缺少 clause_code/code 键")
                )
                continue
            clause_code_str = str(code_raw)
        elif hasattr(item, "clause_code"):
            # 兼容 ClauseFrequency 等有 clause_code 属性的对象
            clause_code_str = str(getattr(item, "clause_code"))
        else:
            if on_error == "raise":
                raise TypeError(
                    f"非法类型：第 {idx} 条必须是 RegulationClause / str / ClauseFrequency / dict，收到 {type(item).__name__}"
                )
            logger.warning(
                "generate_evidence_for_top_clauses: 第 %d 条类型非法 (%s)，跳过",
                idx,
                type(item).__name__,
            )
            results.append(
                EvidenceGenerationResult(error=f"非法类型: {type(item).__name__}")
            )
            continue

        try:
            if clause_obj is not None:
                results.append(
                    generate_evidence_points(
                        clause=clause_obj,
                        llm_client=llm_client,
                        min_count=min_count,
                        max_count=max_count,
                        seen_names=seen_names,
                    )
                )
            else:
                # str 入口：传给 generate_evidence_points 自行检索
                results.append(
                    generate_evidence_points(
                        clause=clause_code_str,  # type: ignore[arg-type]
                        llm_client=llm_client,
                        min_count=min_count,
                        max_count=max_count,
                        seen_names=seen_names,
                    )
                )
        except Exception as exc:  # noqa: BLE001
            if on_error == "raise":
                raise
            logger.warning(
                "generate_evidence_for_top_clauses: 第 %d 条 evidence 生成失败 (%s)",
                idx,
                exc,
            )
            results.append(
                EvidenceGenerationResult(
                    clause_code=clause_code_str or "",
                    error=f"生成失败: {exc}",
                )
            )

    return results


__all__ = [
    "VALID_EVIDENCE_TYPES",
    "DEFAULT_OWNER_ROLE",
    "DEFAULT_EVIDENCE_COUNT",
    "EvidenceGenerationResult",
    "generate_evidence_points",
    "generate_evidence_for_top_clauses",
]
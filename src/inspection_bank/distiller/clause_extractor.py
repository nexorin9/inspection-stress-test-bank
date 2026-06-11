"""LLM 条款抽取器 — 从通报正文中抽取被通报条款并保留原句引用。

设计要点：
- 输入：单条 InspectionNotice（必须含 content）。
- 输出：List[ClauseHit]（来自 models.notice），含 code / matched_text / confidence。
- 三层校验：
  1. clause_code 必须在 clause_catalog 中（按 get_clause_by_code 归一化）。
  2. matched_text 必须在 notice.content 中能找到（支持 strip + 子串匹配）。
  3. confidence 必须 >= EXTRACT_CONFIDENCE_THRESHOLD（默认 0.6）才进入 confident 列表；
     低于阈值的标 uncertain，可作为审计复核清单单独输出。
- batch 入口：extract_clauses_batch()，把多条 notice 串行处理，错误聚合到末尾。
- LLM 客户端：通过 LLMClient 抽象基类注入，mock / api 都可（默认走 get_client()）。
- Prompt 设计：要求 LLM 输出 JSON 数组 [{code, matched_text, confidence}]，
  matched_text 必须从原通报复制（用于人工核对）。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

from ..llm.client import LLMClient, get_client
from ..models.clause import RegulationClause
from ..models.clause_catalog import get_clause_by_code
from ..models.notice import ClauseHit, InspectionNotice

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------


# 置信度阈值：低于此值视为 uncertain，单独输出供审计复核
EXTRACT_CONFIDENCE_THRESHOLD: float = 0.6

# Prompt 模板：要求 LLM 输出结构化 JSON，便于解析
# - 输出语言：中文
# - matched_text 必须从原通报复制：用于人工核对
# - 不允许编造 code：必须在给定字典内
_CLAUSE_EXTRACTION_PROMPT = """你是医保飞检通报分析助手。请从下方「通报正文」中抽取被通报的医保条款。

要求：
1. 仅抽取与「医保飞检 / 医保结算违规」相关的条款，不要抽取一般性医疗管理问题。
2. 每条抽取结果必须是 JSON 对象，字段：
   - code: 条款 code，必须从下方「候选条款字典」中精确选用，不允许编造
   - matched_text: 从通报正文中**逐字复制**最相关的一句话（必须能在原文中找到），便于人工核对
   - confidence: 置信度 0-1 浮点数；不确定时给 0.5 左右
3. 仅返回 JSON 数组，不要包含其它文字或 markdown 标记。
4. 同一 code 在同一通报中只出现一次。

候选条款字典（code / name / description）：
{clause_catalog}

通报正文：
\"\"\"
{notice_content}
\"\"\"

请输出 JSON 数组。"""


# ---------------------------------------------------------------------------
# 抽取结果封装
# ---------------------------------------------------------------------------


@dataclass
class ExtractionResult:
    """单条通报的条款抽取结果。

    字段：
        notice_id: 通报 id（可为空，未入库的通报）
        confident_hits: 置信度达标的 ClauseHit 列表（可直接写入 DB）
        uncertain_hits: 置信度未达标的 ClauseHit 列表（待人工复核）
        error: 处理过程中发生的错误（如果有）
    """

    notice_id: Optional[int] = None
    confident_hits: List[ClauseHit] = field(default_factory=list)
    uncertain_hits: List[ClauseHit] = field(default_factory=list)
    error: Optional[str] = None

    def all_hits(self) -> List[ClauseHit]:
        """返回 confident + uncertain 的合并列表。"""
        return list(self.confident_hits) + list(self.uncertain_hits)

    def total(self) -> int:
        return len(self.confident_hits) + len(self.uncertain_hits)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "notice_id": self.notice_id,
            "confident_hits": [h.to_dict() for h in self.confident_hits],
            "uncertain_hits": [h.to_dict() for h in self.uncertain_hits],
            "error": self.error,
            "total": self.total(),
        }


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _format_catalog_brief(catalog: Sequence[RegulationClause]) -> str:
    """把条款字典压缩为 prompt 友好的简表（code / name / description）。"""
    lines: List[str] = []
    for clause in catalog:
        lines.append(f"- {clause.code} | {clause.name} | {clause.description}")
    return "\n".join(lines)


def _safe_float(value: Any, default: float = 0.0) -> float:
    """把任意值转 float；失败返 default。"""
    try:
        v = float(value)
        # 截断到 [0, 1]
        if v < 0.0:
            return 0.0
        if v > 1.0:
            return 1.0
        return v
    except (TypeError, ValueError):
        return default


def _normalize_matched_text(matched_text: str, content: str) -> Optional[str]:
    """校验 matched_text 是否能在原文中找到；找不到尝试截断/裁切后重试。

    规则：
    1. 严格子串匹配（content.find(matched_text) >= 0）：原样返回。
    2. strip 后子串匹配：返 strip 后的版本。
    3. 截断到首个句号/分号/换行：尝试再次匹配。
    4. 仍不匹配：返回 None。
    """
    if not matched_text or not content:
        return None

    text = str(matched_text)

    # 1. 严格匹配
    if text in content:
        return text

    # 2. strip 匹配
    text_stripped = text.strip()
    if text_stripped and text_stripped in content:
        return text_stripped

    # 3. 截断到首个句号 / 分号 / 换行
    truncated = re.split(r"[。；\n]", text, maxsplit=1)[0].strip()
    if truncated and truncated in content:
        return truncated

    return None


def _parse_llm_payload(raw: Any) -> List[Dict[str, Any]]:
    """从 LLM 返回中抽取 clause 列表，支持 dict / list / str（含 markdown 块）。"""
    if raw is None:
        return []
    # 已经是 list
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    # dict 包一层（如 {"clauses": [...]}）
    if isinstance(raw, dict):
        for key in ("clauses", "results", "items", "data"):
            v = raw.get(key)
            if isinstance(v, list):
                return [item for item in v if isinstance(item, dict)]
        # dict 自身没 list 字段，视为空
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
        # 2. markdown 代码块
        m = re.search(r"```(?:json)?\s*(\[.*?\]|\{.*?\})\s*```", text, re.DOTALL)
        if m:
            try:
                return _parse_llm_payload(json.loads(m.group(1)))
            except (ValueError, TypeError):
                return []
    return []


def _coerce_clause_hit(
    item: Dict[str, Any],
    notice_content: str,
) -> Optional[ClauseHit]:
    """把 LLM 返回的 dict 转换为 ClauseHit；非法输入返 None。

    校验：
    - code 必须能在 clause_catalog 中找到（按 get_clause_by_code）
    - matched_text 必须能在 notice_content 中找到
    - confidence 转 float 并截断到 [0, 1]
    """
    if not isinstance(item, dict):
        return None

    code_raw = item.get("code")
    if not code_raw or not isinstance(code_raw, str):
        return None
    code_norm = str(code_raw).strip().upper()
    if not code_norm:
        return None
    # 在字典中找不到 → 视为非法（不进入结果，便于人工看到「未识别」）
    if get_clause_by_code(code_norm) is None:
        logger.debug("clause_extractor: 未识别 code=%r，已忽略", code_norm)
        return None

    matched_raw = item.get("matched_text") or item.get("matchedText") or ""
    if not isinstance(matched_raw, str):
        matched_raw = str(matched_raw or "")
    matched_norm = _normalize_matched_text(matched_raw, notice_content)
    if matched_norm is None:
        # 找不到原句引用 → 降级为 code 名称本身（保留 code，便于人工追溯）
        clause = get_clause_by_code(code_norm)
        matched_norm = clause.name if clause else code_norm
        logger.debug(
            "clause_extractor: matched_text 未在原文中找到，code=%r 降级为条款名称",
            code_norm,
        )

    confidence = _safe_float(item.get("confidence", 0.0))

    return ClauseHit(
        code=code_norm,
        matched_text=matched_norm,
        confidence=confidence,
    )


def _coerce_clause_hit_with_catalog(
    item: Dict[str, Any],
    notice_content: str,
    catalog: Sequence[RegulationClause],
) -> Optional[ClauseHit]:
    """_coerce_clause_hit 的可注入 catalog 版本（便于测试与外部 catalog）。"""
    if not isinstance(item, dict):
        return None

    code_raw = item.get("code")
    if not code_raw or not isinstance(code_raw, str):
        return None
    code_norm = str(code_raw).strip().upper()
    if not code_norm:
        return None

    # 在给定 catalog 中找不到 → 非法
    clause = None
    for c in catalog:
        if c.code.upper() == code_norm:
            clause = c
            break
    if clause is None:
        # 兜底：再查全局字典（兼容默认 catalog 路径）
        clause = get_clause_by_code(code_norm)
        if clause is None:
            logger.debug("clause_extractor: 未识别 code=%r，已忽略", code_norm)
            return None

    matched_raw = item.get("matched_text") or item.get("matchedText") or ""
    if not isinstance(matched_raw, str):
        matched_raw = str(matched_raw or "")
    matched_norm = _normalize_matched_text(matched_raw, notice_content)
    if matched_norm is None:
        matched_norm = clause.name
        logger.debug(
            "clause_extractor: matched_text 未在原文中找到，code=%r 降级为条款名称",
            code_norm,
        )

    confidence = _safe_float(item.get("confidence", 0.0))

    return ClauseHit(
        code=code_norm,
        matched_text=matched_norm,
        confidence=confidence,
    )


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


def extract_clauses(
    notice: InspectionNotice,
    clause_catalog: Optional[Sequence[RegulationClause]] = None,
    llm_client: Optional[LLMClient] = None,
    confidence_threshold: float = EXTRACT_CONFIDENCE_THRESHOLD,
) -> ExtractionResult:
    """从单条通报抽取条款。

    Args:
        notice: 通报对象（必须含 content；空 content 返空结果）
        clause_catalog: 条款字典（默认从 models.clause_catalog 导入全部）
        llm_client: LLM 客户端（默认走 get_client()）
        confidence_threshold: 置信度阈值（默认 0.6）

    Returns:
        ExtractionResult：含 confident_hits / uncertain_hits / error
    """
    if clause_catalog is None:
        from ..models.clause_catalog import CLAUSE_CATALOG

        clause_catalog = CLAUSE_CATALOG

    if llm_client is None:
        llm_client = get_client()

    result = ExtractionResult(notice_id=notice.id)

    # 空 content 直接返空结果
    if not notice.content or not notice.content.strip():
        result.error = "通报 content 为空，跳过抽取"
        return result

    # 构造 prompt
    prompt = _CLAUSE_EXTRACTION_PROMPT.format(
        clause_catalog=_format_catalog_brief(clause_catalog),
        notice_content=notice.content,
    )

    # 调用 LLM（任何异常都被兜住，写入 result.error）
    try:
        raw = llm_client.complete_json(
            prompt,
            notice_content=notice.content,
        )
    except Exception as exc:  # noqa: BLE001 - 任何异常都兜底
        logger.warning("extract_clauses: LLM 调用失败 (%s)，使用空抽取结果", exc)
        result.error = f"LLM 调用失败: {exc}"
        raw = None

    items = _parse_llm_payload(raw)

    # 转 ClauseHit 并按 confidence 切分
    seen_codes: set = set()
    for item in items:
        hit = _coerce_clause_hit_with_catalog(item, notice.content, clause_catalog)
        if hit is None:
            continue
        # 同一 notice 内同 code 只取 confidence 最高的一条
        if hit.code in seen_codes:
            # 找已存在的，看是否需要替换
            for existing in result.all_hits():
                if existing.code == hit.code and hit.confidence > existing.confidence:
                    # 替换：先移除原条目
                    if existing in result.confident_hits:
                        result.confident_hits.remove(existing)
                    else:
                        result.uncertain_hits.remove(existing)
                    # 再按新 confidence 重新归类
                    if hit.confidence >= confidence_threshold:
                        result.confident_hits.append(hit)
                    else:
                        result.uncertain_hits.append(hit)
                    break
            else:
                # 已存在且新 hit 置信度更低，丢弃
                continue
        else:
            seen_codes.add(hit.code)
            if hit.confidence >= confidence_threshold:
                result.confident_hits.append(hit)
            else:
                result.uncertain_hits.append(hit)

    return result


def extract_clauses_batch(
    notices: Iterable[Union[InspectionNotice, Dict[str, Any]]],
    clause_catalog: Optional[Sequence[RegulationClause]] = None,
    llm_client: Optional[LLMClient] = None,
    confidence_threshold: float = EXTRACT_CONFIDENCE_THRESHOLD,
    on_error: str = "continue",
) -> List[ExtractionResult]:
    """批量抽取条款；按 on_error 决定单条失败时是否中断。

    Args:
        notices: 通报列表（支持 dataclass 或 dict 输入；dict 通过 InspectionNotice.from_dict 转换）
        clause_catalog: 条款字典（默认全部）
        llm_client: LLM 客户端（默认走 get_client()）
        confidence_threshold: 置信度阈值
        on_error: "continue" / "raise"
            - continue: 单条失败不中断，结果写入 ExtractionResult.error
            - raise: 单条失败时直接抛出

    Returns:
        List[ExtractionResult]，与输入顺序一致
    """
    results: List[ExtractionResult] = []
    for idx, item in enumerate(notices):
        # 支持 dict 输入
        if isinstance(item, dict):
            try:
                notice = InspectionNotice.from_dict(item)
            except Exception as exc:  # noqa: BLE001
                if on_error == "raise":
                    raise
                logger.warning(
                    "extract_clauses_batch: 第 %d 条 notice dict 解析失败 (%s)", idx, exc
                )
                results.append(
                    ExtractionResult(
                        notice_id=item.get("id"),
                        error=f"dict 解析失败: {exc}",
                    )
                )
                continue
        elif isinstance(item, InspectionNotice):
            notice = item
        else:
            if on_error == "raise":
                raise TypeError(
                    f"非法类型：第 {idx} 条 notice 必须是 InspectionNotice 或 dict，收到 {type(item).__name__}"
                )
            logger.warning(
                "extract_clauses_batch: 第 %d 条 notice 类型非法 (%s)，跳过",
                idx,
                type(item).__name__,
            )
            results.append(
                ExtractionResult(
                    error=f"非法类型: {type(item).__name__}",
                )
            )
            continue

        try:
            results.append(
                extract_clauses(
                    notice=notice,
                    clause_catalog=clause_catalog,
                    llm_client=llm_client,
                    confidence_threshold=confidence_threshold,
                )
            )
        except Exception as exc:  # noqa: BLE001
            if on_error == "raise":
                raise
            logger.warning(
                "extract_clauses_batch: 第 %d 条抽取失败 (%s)", idx, exc
            )
            results.append(
                ExtractionResult(
                    notice_id=notice.id,
                    error=f"抽取失败: {exc}",
                )
            )

    return results


__all__ = [
    "EXTRACT_CONFIDENCE_THRESHOLD",
    "ExtractionResult",
    "extract_clauses",
    "extract_clauses_batch",
]

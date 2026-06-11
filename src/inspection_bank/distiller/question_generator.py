"""题库生成器 — 把「被通报条款 + 证据点」转化为压力测试题目。

设计要点：
- 输入：RegulationClause（条款字典条目）+ List[EvidencePoint]（来自 evidence_generator）。
- 输出：List[DrillQuestion]（来自 models.question），含 stem / judge_criteria /
  evidence_required / tags / priority。
- LLM 客户端：默认走 MockLLMClient（基于预定义模板 + evidence 名称归并），可注入 APILLMClient。
- Prompt 设计：要求 LLM 输出 JSON 数组 [{stem, judge_criteria, evidence_required, tags, priority}]，
  priority 严格 high/medium/low 三选一。
- 校验：
  1. stem / judge_criteria 必填，非空。
  2. evidence_required 至少 1 条；为空时自动用入参 evidence_points.name 兜底。
  3. priority 必须能 coerce 到 QuestionPriority 枚举。
- 模板化：mock 模式下优先走 llm.client 中的 _QUESTION_TEMPLATES（含 2 个示例条款），
  未命中走默认模板，并合并 evidence_points.name 到 evidence_required。
- 批量接口：generate_questions_for_top_clauses()，对多条条款逐条生成，错误聚合到末尾。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Union

from ..llm.client import LLMClient, MockLLMClient, get_client
from ..models.clause import RegulationClause
from ..models.clause_catalog import get_clause_by_code
from ..models.evidence import EvidencePoint
from ..models.question import DrillQuestion, QuestionPriority

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------


# 优先级白名单（与 QuestionPriority 枚举一致，便于 prompt 提示 LLM）
VALID_PRIORITIES: Set[str] = {p.value for p in QuestionPriority}

# Mock 模式下每个条款默认生成的题目数
DEFAULT_QUESTION_COUNT: int = 1

# 题目最大 evidence_required 条数（防御 LLM 返回超长列表）
MAX_EVIDENCE_PER_QUESTION: int = 10

# 题目最大 tags 条数
MAX_TAGS_PER_QUESTION: int = 5

# 中文标签兜底（当 LLM 没返回 tags 时使用）
DEFAULT_TAGS: List[str] = ["自查"]


# Prompt 模板：要求 LLM 输出结构化 JSON，便于解析
# - 输出语言：中文
# - stem / judge_criteria 必须为中文，且与院内实务贴合
# - 必填字段：materials_required（材料名称数组，**从下方「院内凭证清单」中精确选用**，不得自造）
# - tags 为该题目涉及的领域标签（如「高值耗材」「收费」「分解住院」）
# - priority 严格 high/medium/low
# - 注意：prompt 中刻意避免「证据 / evidence」字样，避免被 MockLLMClient 误路由到 evidence 分支
# - 实际 JSON 字段兼容两种命名：materials_required（推荐）/ evidence_required（mock 模板用名）
_QUESTION_GENERATION_PROMPT = """你是医保飞检备战助手。请基于下方「医保飞检条款 + 院内凭证清单」，生成院内压力测试演练题目。

要求：
1. 输出必须是 JSON 数组，每个元素是 JSON 对象，字段如下：
   - stem: 题干，一句话陈述（贴合院内实务，含可核对的统计口径或抽样场景），20-80 字
   - judge_criteria: 判定标准（人工核对时的依据），30-120 字
   - materials_required: 需要自证的院内凭证名称数组，**必须从下方「院内凭证清单」中精确选用**，不得自造
   - tags: 标签数组（1-3 个），用于检索 / 分类（如「高值耗材」「收费」「分解住院」）
   - priority: 优先级，三选一，且必须精确选用：
       high（飞检通报 TOP 关键条款 / 高频高严重度）
       medium（一般重要条款 / 中等频次）
       low（低频 / 参考性条款）
2. 通常生成 1 道题（1-2 道均可），按优先级从高到低排序。
3. 院内实务优先：题干不要写「数据库表 T_HIS_ORDER」这类技术字段名；用业务人员能看懂的提问口吻。
4. 仅返回 JSON 数组，不要包含其它文字或 markdown 标记。

条款信息：
- code: {clause_code}
- name: {clause_name}
- category: {clause_category}
- description: {clause_description}
- level: {clause_level}

院内凭证清单（materials_required 只能从下列名称中选用）：
{evidence_list}

请输出 JSON 数组。"""


# ---------------------------------------------------------------------------
# 生成结果封装
# ---------------------------------------------------------------------------


@dataclass
class QuestionGenerationResult:
    """单条款的题库生成结果。

    字段：
        clause_code: 条款 code（必有）
        clause_name: 条款 name（冗余，便于报表展示）
        questions: 生成的 DrillQuestion 列表（id=None，调用方按需入库绑定）
        error: 处理过程中发生的错误（如果有）
    """

    clause_code: str = ""
    clause_name: str = ""
    questions: List[DrillQuestion] = field(default_factory=list)
    error: Optional[str] = None

    def total(self) -> int:
        return len(self.questions)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "clause_code": self.clause_code,
            "clause_name": self.clause_name,
            "questions": [q.to_dict() for q in self.questions],
            "error": self.error,
            "total": self.total(),
        }


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _coerce_priority(value: Any) -> QuestionPriority:
    """把任意值转 QuestionPriority 枚举；非法值兜底为 MEDIUM。"""
    if isinstance(value, QuestionPriority):
        return value
    return QuestionPriority.coerce(value)


def _normalize_stem(stem: Any) -> str:
    """规范化 stem：strip + collapse 内部空白 + 长度截断。"""
    if stem is None:
        return ""
    s = str(stem).strip()
    s = re.sub(r"\s+", " ", s)
    return s


def _normalize_judge_criteria(criteria: Any) -> str:
    """规范化 judge_criteria：strip + collapse。"""
    if criteria is None:
        return ""
    s = str(criteria).strip()
    s = re.sub(r"\s+", " ", s)
    return s


def _normalize_tag(tag: Any) -> str:
    """规范化单个 tag：strip + 长度截断。"""
    if tag is None:
        return ""
    s = str(tag).strip()
    s = re.sub(r"\s+", " ", s)
    return s


def _normalize_evidence_name(name: Any) -> str:
    """规范化证据点名称：strip + collapse（用于 LLM 返回的 evidence_required）。"""
    if name is None:
        return ""
    s = str(name).strip()
    s = re.sub(r"\s+", " ", s)
    return s


def _parse_llm_payload(raw: Any) -> List[Dict[str, Any]]:
    """从 LLM 返回中抽取 question 列表，支持 dict / list / str（含 markdown 块）。"""
    if raw is None:
        return []
    # 已经是 list
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    # dict 包一层（如 {"questions": [...]} / {"items": [...]} / {"data": [...]})
    if isinstance(raw, dict):
        for key in ("questions", "question", "results", "items", "data"):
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


def _coerce_question_item(
    item: Dict[str, Any],
    evidence_index: Dict[str, str],
    fallback_tags: List[str],
) -> Optional[DrillQuestion]:
    """把 LLM 返回的 dict 转换为 DrillQuestion；非法输入返 None。

    校验：
    - stem 必填（strip 后非空）
    - judge_criteria 必填（strip 后非空）
    - evidence_required 至少 1 条；为空时使用 fallback（来自 evidence_points.name）
    - priority 必须能 coerce 到 QuestionPriority
    - tags 为空时使用 fallback_tags

    Args:
        item: LLM 返回的 dict
        evidence_index: 证据点名称归一化索引（{lower_name: original_name}），用于纠正 evidence_required
        fallback_tags: tags 兜底列表（来自 clause.category）
    """
    if not isinstance(item, dict):
        return None

    stem = _normalize_stem(item.get("stem"))
    if not stem:
        logger.debug("question_generator: stem 为空，已忽略")
        return None

    judge_criteria = _normalize_judge_criteria(item.get("judge_criteria"))
    if not judge_criteria:
        logger.debug("question_generator: judge_criteria 为空，已忽略 stem=%r", stem)
        return None

    # materials_required：尽量从 evidence_index 找原始名称（容错大小写 / 空白）
    # 兼容两种字段名：materials_required（推荐用名，避免与 MockLLMClient 路由冲突）/
    # evidence_required（mock 模板用名）
    raw_evidence = item.get("materials_required")
    if raw_evidence is None:
        raw_evidence = item.get("evidence_required")
    if not isinstance(raw_evidence, list):
        raw_evidence = []
    evidence_required: List[str] = []
    seen_in_question: Set[str] = set()
    for ev in raw_evidence:
        norm = _normalize_evidence_name(ev)
        if not norm:
            continue
        # 归一化索引查找
        key = norm.lower()
        canonical = evidence_index.get(key, norm)
        if canonical in seen_in_question:
            continue
        seen_in_question.add(canonical)
        evidence_required.append(canonical)
        if len(evidence_required) >= MAX_EVIDENCE_PER_QUESTION:
            break

    # tags：strip + 截断到 MAX_TAGS_PER_QUESTION
    raw_tags = item.get("tags")
    if not isinstance(raw_tags, list):
        raw_tags = []
    tags: List[str] = []
    seen_tags: Set[str] = set()
    for t in raw_tags:
        norm_t = _normalize_tag(t)
        if not norm_t:
            continue
        key = norm_t.lower()
        if key in seen_tags:
            continue
        seen_tags.add(key)
        tags.append(norm_t)
        if len(tags) >= MAX_TAGS_PER_QUESTION:
            break
    if not tags:
        tags = list(fallback_tags)

    priority = _coerce_priority(item.get("priority", "medium"))

    return DrillQuestion(
        clause_code=str(item.get("clause_code", "")).strip(),
        stem=stem,
        judge_criteria=judge_criteria,
        evidence_required=evidence_required,
        tags=tags,
        priority=priority,
        created_at=datetime.now(),
    )


def _build_evidence_index(evidence_points: Sequence[EvidencePoint]) -> Dict[str, str]:
    """构造 evidence 名称归一化索引：lower_name -> original_name。"""
    index: Dict[str, str] = {}
    for ep in evidence_points:
        name = _normalize_evidence_name(ep.name)
        if not name:
            continue
        index[name.lower()] = name
    return index


def _fallback_evidence_names(evidence_points: Sequence[EvidencePoint]) -> List[str]:
    """兜底 evidence 名称列表：按入参 evidence_points 顺序。"""
    names: List[str] = []
    seen: Set[str] = set()
    for ep in evidence_points:
        name = _normalize_evidence_name(ep.name)
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
        if len(names) >= MAX_EVIDENCE_PER_QUESTION:
            break
    return names


def _fallback_tags_for_clause(clause: RegulationClause) -> List[str]:
    """按 clause.category 生成 tags 兜底。"""
    cat = _normalize_tag(clause.category)
    if cat:
        return [cat]
    return list(DEFAULT_TAGS)


def _render_evidence_list(evidence_points: Sequence[EvidencePoint]) -> str:
    """把 evidence_points 渲染为 prompt 友好的列表（每行 "- name"）。

    注意：返回字符串中**避免**出现「证据 / evidence」字样，
    以免被 MockLLMClient 误路由到 evidence 分支。空列表用「暂无」兜底。
    """
    if not evidence_points:
        return "（暂无，可在 materials_required 中自拟院内实务凭证名称）"
    lines = []
    for ep in evidence_points:
        name = _normalize_evidence_name(ep.name)
        if not name:
            continue
        etype = ep.evidence_type.value if hasattr(ep.evidence_type, "value") else str(ep.evidence_type)
        owner = _normalize_tag(ep.owner_role) or "对应职能科室"
        lines.append(f"- {name}（{etype}，{owner}）")
    return "\n".join(lines) if lines else "（暂无）"


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


def generate_questions(
    clause: Union[RegulationClause, str],
    evidence_points: Optional[Sequence[EvidencePoint]] = None,
    llm_client: Optional[LLMClient] = None,
    min_count: int = 1,
    max_count: int = DEFAULT_QUESTION_COUNT,
    seen_stems: Optional[Set[str]] = None,
    priority: Optional[QuestionPriority] = None,
) -> QuestionGenerationResult:
    """为单个条款生成压力测试题目列表。

    Args:
        clause: RegulationClause 对象，或条款 code 字符串（按 get_clause_by_code 检索）
        evidence_points: 关联的证据点列表（可为空）
        llm_client: LLM 客户端（默认走 get_client()）
        min_count: 最少生成题目数（< min_count 时 result.error 标 warning，不抛错）
        max_count: 最多生成题目数（超出截断）
        seen_stems: 跨调用去重 stem 集合（批量接口共享，按 stem 归一化后比较）
        priority: 强制覆盖 priority（None 时走 LLM 返回 / 模板默认值）

    Returns:
        QuestionGenerationResult：含 questions / error
    """
    # 解析 clause（支持 str 入口）
    if isinstance(clause, str):
        code = clause.strip().upper()
        if not code:
            return QuestionGenerationResult(error="clause code 不能为空")
        resolved = get_clause_by_code(code)
        if resolved is None:
            return QuestionGenerationResult(
                clause_code=code,
                error=f"条款 code={code!r} 不在条款字典中",
            )
        clause_obj = resolved
    elif isinstance(clause, RegulationClause):
        clause_obj = clause
    else:
        return QuestionGenerationResult(
            error=f"非法 clause 类型：{type(clause).__name__}",
        )

    if evidence_points is None:
        evidence_points = []
    evidence_points = list(evidence_points)

    if llm_client is None:
        llm_client = get_client()

    result = QuestionGenerationResult(
        clause_code=clause_obj.code,
        clause_name=clause_obj.name,
    )

    # 构造 prompt
    evidence_list_text = _render_evidence_list(evidence_points)
    prompt = _QUESTION_GENERATION_PROMPT.format(
        clause_code=clause_obj.code,
        clause_name=clause_obj.name,
        clause_category=clause_obj.category,
        clause_description=clause_obj.description,
        clause_level=clause_obj.level.value if hasattr(clause_obj.level, "value") else str(clause_obj.level),
        evidence_list=evidence_list_text,
    )

    # 调用 LLM（任何异常都被兜住，写入 result.error）
    try:
        raw = llm_client.complete_json(
            prompt,
            clause_code=clause_obj.code,
            clause_name=clause_obj.name,
        )
    except Exception as exc:  # noqa: BLE001 - 任何异常都兜底
        logger.warning("generate_questions: LLM 调用失败 (%s)，使用空结果", exc)
        result.error = f"LLM 调用失败: {exc}"
        raw = None

    items = _parse_llm_payload(raw)

    # 构造 evidence 归一化索引
    evidence_index = _build_evidence_index(evidence_points)
    fallback_tags = _fallback_tags_for_clause(clause_obj)

    # 防御：max_count <= 0 时按 1 处理，避免误截断
    effective_max = max(int(max_count), 1) if max_count else 1

    # 转 DrillQuestion
    parsed: List[DrillQuestion] = []
    for item in items:
        q = _coerce_question_item(
            item,
            evidence_index=evidence_index,
            fallback_tags=fallback_tags,
        )
        if q is None:
            continue
        # 强制 clause_code 写回（避免 LLM 自造）
        q.clause_code = clause_obj.code
        # 强制 priority 覆盖
        if priority is not None:
            q.priority = priority
        parsed.append(q)

    # 兜底 evidence_required：若 LLM 返回为空，尝试用入参 evidence_points.name
    fallback_evidence = _fallback_evidence_names(evidence_points)
    for q in parsed:
        if not q.evidence_required and fallback_evidence:
            q.evidence_required = list(fallback_evidence)

    # 跨调用去重（按 stem 归一化）
    if seen_stems is None:
        seen_stems = set()
    deduped: List[DrillQuestion] = []
    for q in parsed:
        key = _normalize_stem(q.stem).lower()
        if not key:
            continue
        if key in seen_stems:
            logger.debug(
                "question_generator: 去重 stem=%r (key=%r)",
                q.stem,
                key,
            )
            continue
        seen_stems.add(key)
        deduped.append(q)
        if len(deduped) >= effective_max:
            break

    result.questions = deduped

    if len(deduped) < min_count:
        # 追加 warning（不覆盖已有 error，便于排查根因）
        warning = (
            f"生成的题目不足：{len(deduped)} < {min_count}"
            f"（可能 LLM 返回为空或全部非法）"
        )
        if result.error:
            result.error = f"{result.error}; {warning}"
        else:
            result.error = warning

    return result


def generate_questions_for_top_clauses(
    top_clauses: Iterable[Union[RegulationClause, str, Any]],
    evidence_results: Optional[Dict[str, List[EvidencePoint]]] = None,
    llm_client: Optional[LLMClient] = None,
    min_count: int = 1,
    max_count: int = DEFAULT_QUESTION_COUNT,
    on_error: str = "continue",
    default_priority: Optional[QuestionPriority] = None,
) -> List[QuestionGenerationResult]:
    """批量为 TOP 条款生成题目；按 on_error 决定单条失败时是否中断。

    支持的输入元素类型：
    - RegulationClause（直接使用）
    - str（按 code 检索）
    - ClauseFrequency（来自 frequency_aggregator，自动取 .clause_code）
    - dict（含 clause_code 或 code 键，按 code 检索）

    Args:
        top_clauses: 条款 / code / ClauseFrequency / dict 列表
        evidence_results: 条款 code → 证据点列表 的映射（来自 evidence_generator 批量接口的输出）
        llm_client: LLM 客户端（默认走 get_client()）
        min_count: 每条款最少题目数
        max_count: 每条款最多题目数
        on_error: "continue" / "raise"
            - continue: 单条失败不中断
            - raise: 单条失败时直接抛出
        default_priority: 强制覆盖 priority（None 时走 LLM 返回 / 模板默认）

    Returns:
        List[QuestionGenerationResult]，与输入顺序一致
    """
    if evidence_results is None:
        evidence_results = {}

    results: List[QuestionGenerationResult] = []
    # 跨调用去重集合（批量接口下不同条款的 stem 也不重复）
    seen_stems: Set[str] = set()

    for idx, item in enumerate(top_clauses):
        # 解析为 RegulationClause 或 str
        clause_obj: Optional[RegulationClause] = None
        clause_code_str: Optional[str] = None

        if isinstance(item, RegulationClause):
            clause_obj = item
        elif isinstance(item, str):
            clause_code_str = item
        elif isinstance(item, dict):
            # 兼容 ClauseFrequency.to_dict() 与 {'code': '...'} / {'clause_code': '...'}
            code_raw = item.get("clause_code") or item.get("code")
            if not code_raw:
                if on_error == "raise":
                    raise ValueError(
                        f"非法类型：第 {idx} 条 dict 缺少 clause_code/code 键"
                    )
                logger.warning(
                    "generate_questions_for_top_clauses: 第 %d 条 dict 缺少 clause_code/code，跳过",
                    idx,
                )
                results.append(
                    QuestionGenerationResult(error="dict 缺少 clause_code/code 键")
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
                "generate_questions_for_top_clauses: 第 %d 条类型非法 (%s)，跳过",
                idx,
                type(item).__name__,
            )
            results.append(
                QuestionGenerationResult(error=f"非法类型: {type(item).__name__}")
            )
            continue

        # 解析最终 clause code
        if clause_obj is not None:
            resolved_code = clause_obj.code
        else:
            resolved_code = (clause_code_str or "").strip().upper()

        evidence_for_clause = evidence_results.get(resolved_code, [])

        try:
            if clause_obj is not None:
                results.append(
                    generate_questions(
                        clause=clause_obj,
                        evidence_points=evidence_for_clause,
                        llm_client=llm_client,
                        min_count=min_count,
                        max_count=max_count,
                        seen_stems=seen_stems,
                        priority=default_priority,
                    )
                )
            else:
                # str 入口：传给 generate_questions 自行检索
                results.append(
                    generate_questions(
                        clause=clause_code_str,  # type: ignore[arg-type]
                        evidence_points=evidence_for_clause,
                        llm_client=llm_client,
                        min_count=min_count,
                        max_count=max_count,
                        seen_stems=seen_stems,
                        priority=default_priority,
                    )
                )
        except Exception as exc:  # noqa: BLE001
            if on_error == "raise":
                raise
            logger.warning(
                "generate_questions_for_top_clauses: 第 %d 条 question 生成失败 (%s)",
                idx,
                exc,
            )
            results.append(
                QuestionGenerationResult(
                    clause_code=resolved_code,
                    error=f"生成失败: {exc}",
                )
            )

    return results


__all__ = [
    "VALID_PRIORITIES",
    "DEFAULT_QUESTION_COUNT",
    "DEFAULT_TAGS",
    "MAX_EVIDENCE_PER_QUESTION",
    "MAX_TAGS_PER_QUESTION",
    "QuestionGenerationResult",
    "generate_questions",
    "generate_questions_for_top_clauses",
]

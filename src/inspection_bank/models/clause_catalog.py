"""医保飞检常见条款分类字典（mock 数据，覆盖 TOP10 条款类别）。

设计原则：
- 数据驱动：把"被通报条款"做成一份可枚举、可检索、可归一化的字典。
- 类别（category）覆盖高值耗材 / 备案 / 收费 / 用药 / 住院 / 病历六大常见被通报方向。
- 每条条款独立 code，便于 LLM 抽取结果按 code 归一化校验。
- 中文 name + 一句话 description，贴近医保办、信息科日常用语。

注意：本字典为示例性 mock 数据，仅用于本地开发与离线演示。
接入真实通报后，应按实际条款原文重新维护。
"""

from __future__ import annotations

from typing import Dict, List, Optional

from .clause import ClauseLevel, RegulationClause


# ---------------------------------------------------------------------------
# 条款字典 — 覆盖医保飞检 TOP10 常见被通报条款类别
# ---------------------------------------------------------------------------

CLAUSE_CATALOG: List[RegulationClause] = [
    # ==================== 高值耗材类 ====================
    RegulationClause(
        code="HIGH_VALUE_MATERIAL_REG-001",
        name="高值耗材使用登记不规范",
        category="高值耗材类",
        level=ClauseLevel.NATIONAL,
        description="高值医用耗材使用前未逐例登记或登记信息不全，无法追溯到患者与术者。",
        source_url="https://www.nhsa.gov.cn/",
    ),
    RegulationClause(
        code="HIGH_VALUE_MATERIAL_REG-002",
        name="高值耗材条码未扫码入库/核销",
        category="高值耗材类",
        level=ClauseLevel.NATIONAL,
        description="高值耗材未通过唯一条码完成入库、计费、核销的全流程闭环管理。",
        source_url="https://www.nhsa.gov.cn/",
    ),
    RegulationClause(
        code="HIGH_VALUE_MATERIAL_REG-003",
        name="高值耗材超医保支付限价",
        category="高值耗材类",
        level=ClauseLevel.PROVINCIAL,
        description="高值耗材实际收费超过医保目录规定的支付限价或限额。",
        source_url="",
    ),

    # ==================== 备案类 ====================
    RegulationClause(
        code="SPECIAL_DISEASE_REG-001",
        name="特病备案超有效期",
        category="备案类",
        level=ClauseLevel.NATIONAL,
        description="门诊特殊病种备案超出医保规定的有效期限仍继续按特病结算。",
        source_url="https://www.nhsa.gov.cn/",
    ),
    RegulationClause(
        code="SPECIAL_DISEASE_REG-002",
        name="特病诊断与治疗不符",
        category="备案类",
        level=ClauseLevel.PROVINCIAL,
        description="实际诊疗项目与备案特病病种诊断不匹配，存在串换嫌疑。",
        source_url="",
    ),
    RegulationClause(
        code="PRIOR_AUTH_REG-001",
        name="事前审批手续缺失",
        category="备案类",
        level=ClauseLevel.NATIONAL,
        description="需要事前审批的诊疗、用药或材料未取得医保审批同意即予结算。",
        source_url="",
    ),

    # ==================== 收费类 ====================
    RegulationClause(
        code="REPEAT_BILLING-001",
        name="重复收费",
        category="收费类",
        level=ClauseLevel.NATIONAL,
        description="同一服务项目或耗材在同一次诊疗中重复计费。",
        source_url="https://www.nhsa.gov.cn/",
    ),
    RegulationClause(
        code="ITEM_SWAP-001",
        name="串换项目",
        category="收费类",
        level=ClauseLevel.NATIONAL,
        description="将医保目录外或低支付标准的项目串换为目录内或高支付标准项目结算。",
        source_url="https://www.nhsa.gov.cn/",
    ),
    RegulationClause(
        code="OUT_OF_CATALOG-001",
        name="目录外收费",
        category="收费类",
        level=ClauseLevel.NATIONAL,
        description="医保目录明确不予支付的项目向参保人收取或纳入医保结算。",
        source_url="",
    ),

    # ==================== 用药类 ====================
    RegulationClause(
        code="OFF_LABEL_DRUG-001",
        name="超适应症用药",
        category="用药类",
        level=ClauseLevel.NATIONAL,
        description="药品使用超出药品说明书规定的适应症、用法用量或疗程。",
        source_url="https://www.nhsa.gov.cn/",
    ),
    RegulationClause(
        code="OVERDOSE_DRUG-001",
        name="超量开药",
        category="用药类",
        level=ClauseLevel.NATIONAL,
        description="单次或累计处方量超出医保规定的单次/单日/单月开药上限。",
        source_url="",
    ),
    RegulationClause(
        code="ANTIBIOTIC_USE-001",
        name="抗菌药物使用不规范",
        category="用药类",
        level=ClauseLevel.PROVINCIAL,
        description="抗菌药物未按分级管理、越级使用或无指征使用。",
        source_url="",
    ),

    # ==================== 住院类 ====================
    RegulationClause(
        code="LOW_STD_HOSP-001",
        name="低标准住院",
        category="住院类",
        level=ClauseLevel.NATIONAL,
        description="病情达不到住院指征或可通过门诊治疗而收治住院。",
        source_url="https://www.nhsa.gov.cn/",
    ),
    RegulationClause(
        code="DECOMP_HOSP-001",
        name="分解住院",
        category="住院类",
        level=ClauseLevel.NATIONAL,
        description="将本应一次完成的住院诊疗拆分为多次住院结算，规避起付线或限额。",
        source_url="",
    ),
    RegulationClause(
        code="EXTENDED_STAY-001",
        name="挂床住院",
        category="住院类",
        level=ClauseLevel.PROVINCIAL,
        description="参保人住院期间无实际诊疗行为或不在床，构成挂床违规。",
        source_url="",
    ),

    # ==================== 病历类 ====================
    RegulationClause(
        code="FALSE_RECORD-001",
        name="虚假病历",
        category="病历类",
        level=ClauseLevel.NATIONAL,
        description="病历记录与实际诊疗行为不符，存在虚构、伪造诊疗信息。",
        source_url="https://www.nhsa.gov.cn/",
    ),
    RegulationClause(
        code="INCOMPLETE_RECORD-001",
        name="病历记录不完整",
        category="病历类",
        level=ClauseLevel.PROVINCIAL,
        description="首次病程、手术记录、知情同意、医嘱单等关键文书缺失或未及时完成。",
        source_url="",
    ),

    # ==================== 综合管理类 ====================
    RegulationClause(
        code="INSUFFICIENT_REVIEW-001",
        name="院内审核不到位",
        category="综合管理类",
        level=ClauseLevel.MUNICIPAL,
        description="医院内部医保审核、处方点评、病历质控等环节未有效拦截异常。",
        source_url="",
    ),
    RegulationClause(
        code="INFO_SYSTEM_GAP-001",
        name="信息系统数据不一致",
        category="综合管理类",
        level=ClauseLevel.MUNICIPAL,
        description="HIS / 电子病历 / 医保结算系统间关键字段不一致，源头数据质量不达标。",
        source_url="",
    ),
]


# ---------------------------------------------------------------------------
# 内部索引 — 启动时按 code 建一份字典，便于 O(1) 检索
# ---------------------------------------------------------------------------

_CATALOG_INDEX: Dict[str, RegulationClause] = {clause.code: clause for clause in CLAUSE_CATALOG}


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


def get_clause_by_code(code: str) -> Optional[RegulationClause]:
    """按 code 精确检索条款，未命中返回 None。

    code 大小写不敏感：自动 strip + upper 后再查表。
    """
    if not code:
        return None
    normalized = str(code).strip().upper()
    return _CATALOG_INDEX.get(normalized)


def search_clauses(keyword: str) -> List[RegulationClause]:
    """按关键词检索条款，匹配字段：code / name / category / description。

    - 关键词为空时返回全部条款。
    - 大小写不敏感，匹配任一字段即返回。
    - 返回顺序与 CLAUSE_CATALOG 定义顺序一致，便于按重要性排序。
    """
    if not keyword or not str(keyword).strip():
        return list(CLAUSE_CATALOG)

    needle = str(keyword).strip().lower()
    results: List[RegulationClause] = []
    for clause in CLAUSE_CATALOG:
        haystack = " ".join(
            [
                clause.code.lower(),
                clause.name.lower(),
                clause.category.lower(),
                clause.description.lower(),
            ]
        )
        if needle in haystack:
            results.append(clause)
    return results


def list_clauses_by_category(category: str) -> List[RegulationClause]:
    """按 category 过滤条款（精确匹配，大小写不敏感）。"""
    if not category:
        return list(CLAUSE_CATALOG)
    needle = str(category).strip().lower()
    return [c for c in CLAUSE_CATALOG if c.category.lower() == needle]


def list_clauses_by_level(level: ClauseLevel) -> List[RegulationClause]:
    """按 level 过滤条款。"""
    target = ClauseLevel.coerce(level)
    return [c for c in CLAUSE_CATALOG if c.level == target]


def catalog_size() -> int:
    """返回字典条目总数，便于健康检查 / 单元测试。"""
    return len(CLAUSE_CATALOG)


__all__ = [
    "CLAUSE_CATALOG",
    "get_clause_by_code",
    "search_clauses",
    "list_clauses_by_category",
    "list_clauses_by_level",
    "catalog_size",
]
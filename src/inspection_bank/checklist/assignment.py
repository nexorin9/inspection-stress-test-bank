"""责任分配引擎 — 把「被通报条款 → 责任科室 / 责任人角色 / 默认责任人」做成可配置引擎。

设计原则
--------

- 责任分配在医院实务中**不是** 1-to-1 的「A 条款 → A 科室」硬编码，而是一张分层
  映射表：
  - **clause_code 级**：精确到具体条款编码（``HIGH_VALUE_MATERIAL_REG-001`` →
    耗材管理委员会 / 耗材管理员 / 张主任）。
  - **category 级**：条款 category（``高值耗材类`` → 耗材管理委员会）。
  - **prefix 级**：clause_code 前缀（``HIGH_VALUE_MATERIAL`` → 耗材管理委员会）。
  - **fallback**：以上都未命中时，落到 ``DEFAULT_FALLBACK_DEPT``（医保办）。

- 三层覆盖关系：**clause_code > category > prefix > fallback**。其中 clause_code
  可选「完全覆盖」或「合并 category 默认 + clause_code 覆写」。

- **可配置**：YAML 文件可覆盖内置映射，便于医院根据内部组织架构（如「高值耗材」
  实际归口在「设备科」而非「耗材管理委员会」）调整。YAML 缺省字段（owner_role /
  owner_name）会回退到内置默认。

- **角色 vs 姓名分离**：``owner_role`` 是岗位描述（如 ``"耗材管理员"``），
  ``owner_name`` 是默认占位人名（如 ``"张主任"``）。医院落地时 ``owner_name``
  一般由医保办「一键替换」为实际经办人，模块只提供默认占位，避免硬编码。

- **批量接口**：``batch_assign_for_top_clauses`` 接受 ``ClauseFrequency`` 列表
  （来自 frequency_aggregator.aggregate_clause_frequency），按 score 降序逐条
  生成 ``Assignment``，便于「一键生成 TOP10 条款的责任清单给医保办」。

- **不依赖 LLM**：本模块纯确定性映射，避免 LLM 幻觉导致责任科室错配。
  ``ASSIGNMENT_RATIONALE`` 字段给出一句话人工可读的「为什么是这个科室」，便于
  医保办向科室交办时直接复制。

中式实务考量
-----------

- 责任部门名称贴近国内医院常见组织：医保办、医务科、病案室、信息科、药学部、
  财务科、耗材管理委员会、临床科室、设备科、物价办、监察审计科等。
- 责任岗位区分：医保专管员 / 临床科室主任 / 主治医师 / 病案编码员 / 信息科
  接口工程师 / 临床药师 / 物价管理员 / 审计员等，便于「按岗位找人」。
- 对**多部门协同**的条款（如「重复收费」需要医务科 + 物价办 + 信息科三方共
  同整改），提供 ``co_depts`` 列表 + ``primary_dept`` 字段，便于清单展开。
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from inspection_bank.models.clause import ClauseLevel
from inspection_bank.models.clause_catalog import (
    CLAUSE_CATALOG,
    get_clause_by_code,
)
from inspection_bank.models.question import DrillQuestion

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 兜底责任部门（任何条款/分类/前缀都未命中时使用）。
DEFAULT_FALLBACK_DEPT = "医保办"
DEFAULT_FALLBACK_OWNER_ROLE = "医保专管员"
DEFAULT_FALLBACK_OWNER_NAME = "未分配"

# 用于 prefix → category 反查（prefix 是 clause_code 中连字符前的子串）
_PREFIX_RE = re.compile(r"^[A-Z0-9_]+")


# ---------------------------------------------------------------------------
# 数据类
# ---------------------------------------------------------------------------


@dataclass
class Assignment:
    """单条责任分配结果。

    字段含义
    --------
    - clause_code: 条款编码（与 ``RegulationClause.code`` 对齐）
    - clause_name: 条款简称（来自条款字典）
    - category: 条款类别
    - level: 条款级别（national / provincial / municipal）
    - dept: 主责任部门（用于 ``ChecklistItem.dept``）
    - owner_role: 主责任人岗位（"耗材管理员" / "医保专管员" 等）
    - owner_name: 默认责任人姓名（占位，便于替换）
    - co_depts: 协同部门列表（不展开为独立条目，仅在报告中列出）
    - source: 映射来源（``"clause_code"`` / ``"category"`` / ``"prefix"`` /
      ``"fallback"`` / ``"yaml_override"``）
    - rationale: 分配理由（中文一句话，便于向科室交办时复制）
    - priority_hint: 优先级提示（high / medium / low），由条款频次 + 严重度推导
    """

    clause_code: str
    clause_name: str = ""
    category: str = ""
    level: ClauseLevel = ClauseLevel.NATIONAL
    dept: str = DEFAULT_FALLBACK_DEPT
    owner_role: str = DEFAULT_FALLBACK_OWNER_ROLE
    owner_name: str = DEFAULT_FALLBACK_OWNER_NAME
    co_depts: List[str] = field(default_factory=list)
    source: str = "fallback"
    rationale: str = ""
    priority_hint: str = "medium"

    def __post_init__(self) -> None:
        if not isinstance(self.level, ClauseLevel):
            self.level = ClauseLevel.coerce(self.level)
        # clause_code 归一化（strip + upper）— 与 AssignmentEngine 内部 key 保持一致
        self.clause_code = str(self.clause_code or "").strip().upper()
        # dept / owner_role / owner_name 归一化
        self.dept = str(self.dept or DEFAULT_FALLBACK_DEPT).strip() or DEFAULT_FALLBACK_DEPT
        self.owner_role = str(self.owner_role or DEFAULT_FALLBACK_OWNER_ROLE).strip() or DEFAULT_FALLBACK_OWNER_ROLE
        self.owner_name = str(self.owner_name or DEFAULT_FALLBACK_OWNER_NAME).strip() or DEFAULT_FALLBACK_OWNER_NAME
        if not isinstance(self.co_depts, list):
            self.co_depts = list(self.co_depts or [])
        # priority_hint 兜底
        p = str(self.priority_hint or "medium").strip().lower()
        if p not in ("high", "medium", "low"):
            p = "medium"
        self.priority_hint = p

    # ---- 序列化 ----

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["level"] = self.level.value
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Assignment":
        return cls(
            clause_code=str(data.get("clause_code", "")).strip(),
            clause_name=str(data.get("clause_name", "")).strip(),
            category=str(data.get("category", "")).strip(),
            level=ClauseLevel.coerce(data.get("level", "national")),
            dept=str(data.get("dept", DEFAULT_FALLBACK_DEPT)).strip() or DEFAULT_FALLBACK_DEPT,
            owner_role=str(data.get("owner_role", DEFAULT_FALLBACK_OWNER_ROLE)).strip()
            or DEFAULT_FALLBACK_OWNER_ROLE,
            owner_name=str(data.get("owner_name", DEFAULT_FALLBACK_OWNER_NAME)).strip()
            or DEFAULT_FALLBACK_OWNER_NAME,
            co_depts=list(data.get("co_depts") or []),
            source=str(data.get("source", "fallback")).strip() or "fallback",
            rationale=str(data.get("rationale", "")).strip(),
            priority_hint=str(data.get("priority_hint", "medium")).strip() or "medium",
        )


@dataclass
class AssignmentResult:
    """批量分配结果汇总。"""

    assignments: List[Assignment] = field(default_factory=list)
    by_source: Dict[str, int] = field(default_factory=dict)
    by_dept: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "assignments": [a.to_dict() for a in self.assignments],
            "total": len(self.assignments),
            "by_source": dict(self.by_source),
            "by_dept": dict(self.by_dept),
        }

    @property
    def total(self) -> int:
        return len(self.assignments)


# ---------------------------------------------------------------------------
# 内置默认映射
# ---------------------------------------------------------------------------

# 三层结构：
#   1. clause_code 级（精确到编码）：{code: {dept, owner_role, owner_name, co_depts, rationale}}
#   2. category 级（条款分类）：{category_name: {dept, owner_role, owner_name, co_depts, rationale}}
#   3. prefix 级（clause_code 前缀）：{prefix: dept, owner_role, owner_name, co_depts, rationale}}
# 注：clause_code 与 category 命中时返回完整 Assignment；仅 prefix 命中时
#     owner_name 用通用占位（如 "科室主任"），不绑定具体人。

DEFAULT_CLAUSE_ASSIGNMENT: Dict[str, Dict[str, Any]] = {
    # ==================== 高值耗材类（细粒度）====================
    "HIGH_VALUE_MATERIAL_REG-001": {
        "dept": "耗材管理委员会",
        "owner_role": "耗材管理员",
        "owner_name": "科室主任",
        "co_depts": ["医保办", "临床科室", "信息科"],
        "rationale": "高值耗材使用登记是耗材管理委员会主责，医保办负责对账、临床科室负责使用、信息科负责扫码系统。",
    },
    "HIGH_VALUE_MATERIAL_REG-002": {
        "dept": "信息科",
        "owner_role": "接口工程师",
        "owner_name": "系统管理员",
        "co_depts": ["耗材管理委员会", "医保办"],
        "rationale": "条码扫码闭环主要由信息科系统实现，耗材管理委员会负责制度与台账。",
    },
    "HIGH_VALUE_MATERIAL_REG-003": {
        "dept": "物价办",
        "owner_role": "物价管理员",
        "owner_name": "物价专管员",
        "co_depts": ["耗材管理委员会", "医保办"],
        "rationale": "超限价收费由物价办对照医保目录与医院物价库核查，耗材管理委员会复核。",
    },
    # ==================== 备案类 ====================
    "SPECIAL_DISEASE_REG-001": {
        "dept": "医保办",
        "owner_role": "医保专管员",
        "owner_name": "医保办主任",
        "co_depts": ["门诊办公室", "信息科"],
        "rationale": "特病备案有效期管理由医保办扎口，门诊办公室负责接诊与续期提醒。",
    },
    "SPECIAL_DISEASE_REG-002": {
        "dept": "医保办",
        "owner_role": "医保专管员",
        "owner_name": "医保办主任",
        "co_depts": ["临床科室", "病案室"],
        "rationale": "特病诊断与治疗一致性需医保办牵头复核，临床科室负责整改、病案室负责编码。",
    },
    "PRIOR_AUTH_REG-001": {
        "dept": "医保办",
        "owner_role": "医保专管员",
        "owner_name": "医保办主任",
        "co_depts": ["临床科室", "信息科"],
        "rationale": "事前审批手续由医保办负责审批流程与台账，临床科室负责申请、信息科负责系统拦截。",
    },
    # ==================== 收费类 ====================
    "REPEAT_BILLING-001": {
        "dept": "物价办",
        "owner_role": "物价管理员",
        "owner_name": "物价专管员",
        "co_depts": ["医务科", "信息科", "财务科"],
        "rationale": "重复收费核查需物价办对照收费目录，医务科负责规范、信息科负责系统去重、财务科负责退费。",
    },
    "ITEM_SWAP-001": {
        "dept": "物价办",
        "owner_role": "物价管理员",
        "owner_name": "物价专管员",
        "co_depts": ["医保办", "医务科"],
        "rationale": "串换项目属物价违规，由物价办牵头核查，医保办参与定性。",
    },
    "OUT_OF_CATALOG-001": {
        "dept": "医保办",
        "owner_role": "医保专管员",
        "owner_name": "医保办主任",
        "co_depts": ["物价办", "财务科"],
        "rationale": "目录外收费由医保办对照目录边界，物价办核对编码、财务科负责退费。",
    },
    # ==================== 用药类 ====================
    "OFF_LABEL_DRUG-001": {
        "dept": "药学部",
        "owner_role": "临床药师",
        "owner_name": "药剂科主任",
        "co_depts": ["临床科室", "医保办"],
        "rationale": "超适应症用药合理性由临床药师点评，临床科室负责整改，医保办参与定性。",
    },
    "OVERDOSE_DRUG-001": {
        "dept": "药学部",
        "owner_role": "临床药师",
        "owner_name": "药剂科主任",
        "co_depts": ["临床科室", "信息科"],
        "rationale": "超量开药由药学部负责处方点评与限量配置，临床科室负责执行、信息科负责系统拦截。",
    },
    "ANTIBIOTIC_USE-001": {
        "dept": "药学部",
        "owner_role": "临床药师",
        "owner_name": "药剂科主任",
        "co_depts": ["院感科", "临床科室", "医务科"],
        "rationale": "抗菌药物分级管理由药学部与院感科联合监管，临床科室负责执行、医务科负责规范。",
    },
    # ==================== 住院类 ====================
    "LOW_STD_HOSP-001": {
        "dept": "医务科",
        "owner_role": "医务科专管员",
        "owner_name": "医务科主任",
        "co_depts": ["临床科室", "医保办"],
        "rationale": "低标准住院指征由医务科把关，临床科室负责整改，医保办参与审核。",
    },
    "DECOMP_HOSP-001": {
        "dept": "医务科",
        "owner_role": "医务科专管员",
        "owner_name": "医务科主任",
        "co_depts": ["医保办", "信息科"],
        "rationale": "分解住院由医务科对照入出院记录排查，医保办参与定性、信息科提供数据。",
    },
    "EXTENDED_STAY-001": {
        "dept": "医务科",
        "owner_role": "医务科专管员",
        "owner_name": "医务科主任",
        "co_depts": ["临床科室", "医保办"],
        "rationale": "挂床住院由医务科现场核查，临床科室负责整改，医保办参与审核。",
    },
    # ==================== 病历类 ====================
    "FALSE_RECORD-001": {
        "dept": "病案室",
        "owner_role": "病案编码员",
        "owner_name": "病案室主任",
        "co_depts": ["临床科室", "医务科", "监察审计科"],
        "rationale": "虚假病历属严重违规，由病案室牵头核对编码，临床科室负责整改、医务科负责规范、监察审计科负责追责。",
    },
    "INCOMPLETE_RECORD-001": {
        "dept": "病案室",
        "owner_role": "病案编码员",
        "owner_name": "病案室主任",
        "co_depts": ["临床科室", "医务科"],
        "rationale": "病历完整性由病案室日常质控，临床科室负责整改、医务科负责规范。",
    },
    # ==================== 综合管理类 ====================
    "INSUFFICIENT_REVIEW-001": {
        "dept": "医保办",
        "owner_role": "医保专管员",
        "owner_name": "医保办主任",
        "co_depts": ["医务科", "病案室", "药学部"],
        "rationale": "院内审核不到位是综合管理问题，由医保办牵头整改，多部门协同。",
    },
    "INFO_SYSTEM_GAP-001": {
        "dept": "信息科",
        "owner_role": "接口工程师",
        "owner_name": "信息科主任",
        "co_depts": ["医保办", "医务科"],
        "rationale": "系统间数据不一致由信息科负责接口与数据治理，医保办提供业务规则。",
    },
}

DEFAULT_CATEGORY_ASSIGNMENT: Dict[str, Dict[str, Any]] = {
    "高值耗材类": {
        "dept": "耗材管理委员会",
        "owner_role": "耗材管理员",
        "owner_name": "科室主任",
        "co_depts": ["医保办", "信息科"],
        "rationale": "高值耗材类条款由耗材管理委员会主责，医保办对账、信息科系统支持。",
    },
    "备案类": {
        "dept": "医保办",
        "owner_role": "医保专管员",
        "owner_name": "医保办主任",
        "co_depts": ["临床科室"],
        "rationale": "备案类条款（特病/事前审批）由医保办统一管理。",
    },
    "收费类": {
        "dept": "物价办",
        "owner_role": "物价管理员",
        "owner_name": "物价专管员",
        "co_depts": ["医保办", "医务科"],
        "rationale": "收费类条款由物价办对照医保目录与医院物价库核查。",
    },
    "用药类": {
        "dept": "药学部",
        "owner_role": "临床药师",
        "owner_name": "药剂科主任",
        "co_depts": ["临床科室", "医务科"],
        "rationale": "用药类条款由药学部处方点评与抗菌药物管理。",
    },
    "住院类": {
        "dept": "医务科",
        "owner_role": "医务科专管员",
        "owner_name": "医务科主任",
        "co_depts": ["医保办", "临床科室"],
        "rationale": "住院类条款（低标/分解/挂床）由医务科指征把关。",
    },
    "病历类": {
        "dept": "病案室",
        "owner_role": "病案编码员",
        "owner_name": "病案室主任",
        "co_depts": ["临床科室", "医务科"],
        "rationale": "病历类条款由病案室编码与质控。",
    },
    "综合管理类": {
        "dept": "医保办",
        "owner_role": "医保专管员",
        "owner_name": "医保办主任",
        "co_depts": ["信息科", "医务科"],
        "rationale": "综合管理类条款（审核/系统）由医保办牵头、多部门协同。",
    },
}

DEFAULT_PREFIX_ASSIGNMENT: Dict[str, Dict[str, Any]] = {
    "HIGH_VALUE_MATERIAL": {
        "dept": "耗材管理委员会",
        "owner_role": "耗材管理员",
        "owner_name": "科室主任",
        "co_depts": ["医保办", "信息科"],
        "rationale": "高值耗材条款前缀统一归口耗材管理委员会。",
    },
    "SPECIAL_DISEASE": {
        "dept": "医保办",
        "owner_role": "医保专管员",
        "owner_name": "医保办主任",
        "co_depts": ["临床科室"],
        "rationale": "特病条款前缀统一归口医保办。",
    },
    "PRIOR_AUTH": {
        "dept": "医保办",
        "owner_role": "医保专管员",
        "owner_name": "医保办主任",
        "co_depts": ["临床科室", "信息科"],
        "rationale": "事前审批条款前缀统一归口医保办。",
    },
    "REPEAT_BILLING": {
        "dept": "物价办",
        "owner_role": "物价管理员",
        "owner_name": "物价专管员",
        "co_depts": ["医务科", "信息科"],
        "rationale": "重复收费条款前缀统一归口物价办。",
    },
    "ITEM_SWAP": {
        "dept": "物价办",
        "owner_role": "物价管理员",
        "owner_name": "物价专管员",
        "co_depts": ["医保办"],
        "rationale": "串换项目条款前缀统一归口物价办。",
    },
    "OUT_OF_CATALOG": {
        "dept": "医保办",
        "owner_role": "医保专管员",
        "owner_name": "医保办主任",
        "co_depts": ["物价办", "财务科"],
        "rationale": "目录外收费条款前缀统一归口医保办。",
    },
    "OFF_LABEL_DRUG": {
        "dept": "药学部",
        "owner_role": "临床药师",
        "owner_name": "药剂科主任",
        "co_depts": ["临床科室"],
        "rationale": "超适应症用药条款前缀统一归口药学部。",
    },
    "OVERDOSE_DRUG": {
        "dept": "药学部",
        "owner_role": "临床药师",
        "owner_name": "药剂科主任",
        "co_depts": ["临床科室", "信息科"],
        "rationale": "超量开药条款前缀统一归口药学部。",
    },
    "ANTIBIOTIC_USE": {
        "dept": "药学部",
        "owner_role": "临床药师",
        "owner_name": "药剂科主任",
        "co_depts": ["院感科", "医务科"],
        "rationale": "抗菌药物使用条款前缀统一归口药学部。",
    },
    "LOW_STD_HOSP": {
        "dept": "医务科",
        "owner_role": "医务科专管员",
        "owner_name": "医务科主任",
        "co_depts": ["临床科室"],
        "rationale": "低标准住院条款前缀统一归口医务科。",
    },
    "DECOMP_HOSP": {
        "dept": "医务科",
        "owner_role": "医务科专管员",
        "owner_name": "医务科主任",
        "co_depts": ["医保办", "信息科"],
        "rationale": "分解住院条款前缀统一归口医务科。",
    },
    "EXTENDED_STAY": {
        "dept": "医务科",
        "owner_role": "医务科专管员",
        "owner_name": "医务科主任",
        "co_depts": ["临床科室"],
        "rationale": "挂床住院条款前缀统一归口医务科。",
    },
    "FALSE_RECORD": {
        "dept": "病案室",
        "owner_role": "病案编码员",
        "owner_name": "病案室主任",
        "co_depts": ["临床科室", "医务科", "监察审计科"],
        "rationale": "虚假病历条款前缀统一归口病案室。",
    },
    "INCOMPLETE_RECORD": {
        "dept": "病案室",
        "owner_role": "病案编码员",
        "owner_name": "病案室主任",
        "co_depts": ["临床科室", "医务科"],
        "rationale": "病历不完整条款前缀统一归口病案室。",
    },
    "INSUFFICIENT_REVIEW": {
        "dept": "医保办",
        "owner_role": "医保专管员",
        "owner_name": "医保办主任",
        "co_depts": ["医务科", "病案室", "药学部"],
        "rationale": "院内审核不到位条款前缀统一归口医保办。",
    },
    "INFO_SYSTEM_GAP": {
        "dept": "信息科",
        "owner_role": "接口工程师",
        "owner_name": "信息科主任",
        "co_depts": ["医保办", "医务科"],
        "rationale": "信息系统数据不一致条款前缀统一归口信息科。",
    },
}

# 内置映射组合（用于 AssignmentEngine 初始化时的 fallback）
DEFAULT_ASSIGNMENT: Dict[str, Dict[str, Any]] = {
    "by_clause_code": DEFAULT_CLAUSE_ASSIGNMENT,
    "by_category": DEFAULT_CATEGORY_ASSIGNMENT,
    "by_prefix": DEFAULT_PREFIX_ASSIGNMENT,
}


# ---------------------------------------------------------------------------
# 纯函数：clause_code → prefix 抽取
# ---------------------------------------------------------------------------


def _extract_prefix(clause_code: str) -> str:
    """从 clause_code 中抽取 prefix（**第一个**连字符前的大写子串）。

    例：``HIGH_VALUE_MATERIAL_REG-001`` → ``HIGH_VALUE_MATERIAL_REG``
        ``OUT_OF_CATALOG-001`` → ``OUT_OF_CATALOG``
        ``REPEAT_BILLING-001`` → ``REPEAT_BILLING``
        ``STANDALONE``（无连字符）→ ``STANDALONE``
    空值或格式异常时返回空串。
    """
    if not clause_code:
        return ""
    s = str(clause_code).strip().upper()
    if not s:
        return ""
    # 找到第一个连字符或下划线分隔符之前的部分
    for sep in ("-",):
        idx = s.find(sep)
        if idx > 0:
            candidate = s[:idx]
            if candidate:
                return candidate
    # 没找到连字符时整段作为 prefix
    return s


# ---------------------------------------------------------------------------
# 纯函数：规范化（部门/角色/姓名）
# ---------------------------------------------------------------------------


def _normalize_text(value: Any, default: str = "") -> str:
    """strip + 折叠句内多余空白；空值返 default。"""
    if value is None:
        return default
    s = str(value).strip()
    if not s:
        return default
    return re.sub(r"[\t ]+", " ", s)


def _normalize_mapping_value(
    raw: Any,
    default_dept: str = DEFAULT_FALLBACK_DEPT,
    default_role: str = DEFAULT_FALLBACK_OWNER_ROLE,
    default_name: str = DEFAULT_FALLBACK_OWNER_NAME,
) -> Dict[str, Any]:
    """把 YAML/字典里的 mapping value 归一化为标准结构。

    输入格式：可以是 dict（含 dept/owner_role/owner_name/co_depts/rationale）
    也可以是 str（仅 dept 名称，role/name 走默认）。
    """
    if raw is None:
        return {
            "dept": default_dept,
            "owner_role": default_role,
            "owner_name": default_name,
            "co_depts": [],
            "rationale": "",
        }
    if isinstance(raw, str):
        return {
            "dept": _normalize_text(raw, default=default_dept),
            "owner_role": default_role,
            "owner_name": default_name,
            "co_depts": [],
            "rationale": "",
        }
    if isinstance(raw, Mapping):
        dept = _normalize_text(raw.get("dept"), default=default_dept)
        role = _normalize_text(raw.get("owner_role"), default=default_role)
        name = _normalize_text(raw.get("owner_name"), default=default_name)
        co_raw = raw.get("co_depts") or raw.get("co_dept") or []
        if isinstance(co_raw, str):
            co_depts = [c.strip() for c in re.split(r"[,，;；/／\n]", co_raw) if c.strip()]
        else:
            co_depts = [_normalize_text(c, default="") for c in (co_raw or []) if c is not None]
            co_depts = [c for c in co_depts if c]
        rationale = _normalize_text(raw.get("rationale") or raw.get("reason") or "", default="")
        return {
            "dept": dept or default_dept,
            "owner_role": role or default_role,
            "owner_name": name or default_name,
            "co_depts": co_depts,
            "rationale": rationale,
        }
    return {
        "dept": default_dept,
        "owner_role": default_role,
        "owner_name": default_name,
        "co_depts": [],
        "rationale": "",
    }


def _priority_hint_from_severity(severity: Any) -> str:
    """由 severity（0-1）推导 priority_hint。

    - severity >= 0.75 → high
    - severity >= 0.45 → medium
    - 其他 → low
    非数值返回 medium（默认）。
    """
    try:
        s = float(severity)
    except (TypeError, ValueError):
        return "medium"
    if s >= 0.75:
        return "high"
    if s >= 0.45:
        return "medium"
    return "low"


# ---------------------------------------------------------------------------
# YAML 加载
# ---------------------------------------------------------------------------


def load_assignment_from_yaml(file_path: str) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """从 YAML 文件加载责任分配配置。

    YAML 格式示例::

        by_clause_code:
          HIGH_VALUE_MATERIAL_REG-001:
            dept: 设备科
            owner_role: 设备管理员
            owner_name: 李主任
            co_depts: [医保办, 临床科室]
            rationale: 我院高值耗材归口设备科。
        by_category:
          高值耗材类:
            dept: 设备科
            owner_role: 设备管理员
        by_prefix:
          HIGH_VALUE_MATERIAL:
            dept: 设备科

    返回
    ----
    ``Dict[str, Dict[str, Dict[str, Any]]]``，结构与 ``DEFAULT_ASSIGNMENT`` 一致。
    顶层 key 限定为 ``by_clause_code`` / ``by_category`` / ``by_prefix``；其它
    key 会被忽略并记录 warning。

    抛出
    ----
    FileNotFoundError
        文件不存在。
    RuntimeError
        PyYAML 未安装或 YAML 解析失败。
    ValueError
        YAML 顶层不是 dict。
    """
    if not file_path:
        raise ValueError("file_path 不能为空")
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"YAML 文件不存在: {file_path}")

    try:
        import yaml  # type: ignore
    except ImportError as exc:  # pragma: no cover - 已在 requirements.txt
        raise RuntimeError(
            "加载责任分配 YAML 需要 PyYAML（pyyaml>=6.0），请先安装。"
        ) from exc

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except Exception as exc:  # pragma: no cover - yaml 解析异常
        raise RuntimeError(f"YAML 解析失败: {exc}") from exc

    if raw is None:
        return {"by_clause_code": {}, "by_category": {}, "by_prefix": {}}
    if not isinstance(raw, Mapping):
        raise ValueError("YAML 顶层必须是 mapping（dict）")

    result: Dict[str, Dict[str, Dict[str, Any]]] = {
        "by_clause_code": {},
        "by_category": {},
        "by_prefix": {},
    }
    for top_key in ("by_clause_code", "by_category", "by_prefix"):
        section = raw.get(top_key)
        if section is None:
            continue
        if not isinstance(section, Mapping):
            logger.warning("YAML %r 段不是 mapping，已忽略", top_key)
            continue
        for code, value in section.items():
            key = _normalize_text(code, default="")
            if not key:
                logger.warning("YAML %r 含空 key，已忽略", top_key)
                continue
            normalized = _normalize_mapping_value(value)
            result[top_key][key.upper()] = normalized
    return result


# ---------------------------------------------------------------------------
# 主类：AssignmentEngine
# ---------------------------------------------------------------------------


class AssignmentEngine:
    """责任分配引擎 — 按 ``clause_code > category > prefix > fallback`` 顺序解析。

    使用方式
    --------

    >>> engine = AssignmentEngine()  # 使用内置默认映射
    >>> assignment = engine.assign_for_question(question)
    >>> # 或带 YAML 覆盖：
    >>> engine = AssignmentEngine.from_yaml("/path/to/assignment.yaml")
    >>> result = engine.batch_assign_for_top_clauses(top_clauses)

    参数
    ----
    by_clause_code : Mapping | None
        clause_code → 映射值 字典。
    by_category : Mapping | None
        category → 映射值 字典。
    by_prefix : Mapping | None
        prefix → 映射值 字典。
    fallback_dept / fallback_role / fallback_name : str
        全部未命中时的兜底值。
    """

    def __init__(
        self,
        by_clause_code: Optional[Mapping[str, Any]] = None,
        by_category: Optional[Mapping[str, Any]] = None,
        by_prefix: Optional[Mapping[str, Any]] = None,
        *,
        fallback_dept: str = DEFAULT_FALLBACK_DEPT,
        fallback_role: str = DEFAULT_FALLBACK_OWNER_ROLE,
        fallback_name: str = DEFAULT_FALLBACK_OWNER_NAME,
    ) -> None:
        # 归一化并以大写 key 存储
        self._by_clause_code: Dict[str, Dict[str, Any]] = {}
        for code, val in (by_clause_code or {}).items():
            key = _normalize_text(code, default="").upper()
            if key:
                self._by_clause_code[key] = _normalize_mapping_value(val)

        self._by_category: Dict[str, Dict[str, Any]] = {}
        for cat, val in (by_category or {}).items():
            key = _normalize_text(cat, default="")
            if key:
                self._by_category[key] = _normalize_mapping_value(val)

        self._by_prefix: Dict[str, Dict[str, Any]] = {}
        for pre, val in (by_prefix or {}).items():
            key = _normalize_text(pre, default="").upper()
            if key:
                self._by_prefix[key] = _normalize_mapping_value(val)

        self.fallback_dept = _normalize_text(fallback_dept, default=DEFAULT_FALLBACK_DEPT)
        self.fallback_role = _normalize_text(fallback_role, default=DEFAULT_FALLBACK_OWNER_ROLE)
        self.fallback_name = _normalize_text(fallback_name, default=DEFAULT_FALLBACK_OWNER_NAME)

    # ---- 工厂 ----

    @classmethod
    def from_defaults(cls) -> "AssignmentEngine":
        """从内置默认映射构造（医保办、医务科、病案室、信息科、药学部、物价办、耗材管理委员会）。"""
        return cls(
            by_clause_code=DEFAULT_CLAUSE_ASSIGNMENT,
            by_category=DEFAULT_CATEGORY_ASSIGNMENT,
            by_prefix=DEFAULT_PREFIX_ASSIGNMENT,
        )

    @classmethod
    def from_yaml(cls, file_path: str) -> "AssignmentEngine":
        """从 YAML 文件构造（缺省字段回退到内置默认映射）。"""
        overrides = load_assignment_from_yaml(file_path)
        # 基础用内置默认，再用 overrides 覆盖
        engine = cls.from_defaults()
        if overrides.get("by_clause_code"):
            for k, v in overrides["by_clause_code"].items():
                engine._by_clause_code[k] = v
        if overrides.get("by_category"):
            for k, v in overrides["by_category"].items():
                engine._by_category[k] = v
        if overrides.get("by_prefix"):
            for k, v in overrides["by_prefix"].items():
                engine._by_prefix[k] = v
        return engine

    @classmethod
    def merge(
        cls,
        *engines: "AssignmentEngine",
    ) -> "AssignmentEngine":
        """把多个 engine 的映射合并：后出现的优先级更高（覆盖前者）。

        至少需要一个 engine；fallback 取第一个 engine 的值。
        """
        if not engines:
            raise ValueError("merge 至少需要一个 AssignmentEngine 实例")
        first = engines[0]
        merged = cls(
            fallback_dept=first.fallback_dept,
            fallback_role=first.fallback_role,
            fallback_name=first.fallback_name,
        )
        for eng in engines:
            merged._by_clause_code.update(eng._by_clause_code)
            merged._by_category.update(eng._by_category)
            merged._by_prefix.update(eng._by_prefix)
        return merged

    # ---- 状态查询 ----

    def stats(self) -> Dict[str, int]:
        """返回映射表条目数，便于健康检查 / 单元测试。"""
        return {
            "by_clause_code": len(self._by_clause_code),
            "by_category": len(self._by_category),
            "by_prefix": len(self._by_prefix),
        }

    def has_clause(self, code: str) -> bool:
        return _normalize_text(code, default="").upper() in self._by_clause_code

    def has_category(self, category: str) -> bool:
        return _normalize_text(category, default="") in self._by_category

    def has_prefix(self, prefix: str) -> bool:
        return _normalize_text(prefix, default="").upper() in self._by_prefix

    # ---- 单条分配 ----

    def assign_for_clause_code(
        self,
        clause_code: str,
        *,
        clause_name: str = "",
        category: str = "",
        level: Any = ClauseLevel.NATIONAL,
    ) -> Assignment:
        """按 clause_code 精确分配（不级联 category/prefix）。"""
        code_n = _normalize_text(clause_code, default="").upper()
        lv = level if isinstance(level, ClauseLevel) else ClauseLevel.coerce(level)
        if code_n and code_n in self._by_clause_code:
            m = self._by_clause_code[code_n]
            return Assignment(
                clause_code=code_n,
                clause_name=_normalize_text(clause_name, default=""),
                category=_normalize_text(category, default=""),
                level=lv,
                dept=m["dept"],
                owner_role=m["owner_role"],
                owner_name=m["owner_name"],
                co_depts=list(m.get("co_depts") or []),
                source="clause_code",
                rationale=m.get("rationale", ""),
                priority_hint="high" if lv == ClauseLevel.NATIONAL else "medium",
            )
        return Assignment(
            clause_code=code_n,
            clause_name=_normalize_text(clause_name, default=""),
            category=_normalize_text(category, default=""),
            level=lv,
            dept=self.fallback_dept,
            owner_role=self.fallback_role,
            owner_name=self.fallback_name,
            co_depts=[],
            source="fallback",
            rationale="条款编码未命中任何映射，使用兜底责任部门。",
            priority_hint="high" if lv == ClauseLevel.NATIONAL else "medium",
        )

    def assign(
        self,
        clause_code: str,
        *,
        clause_name: str = "",
        category: str = "",
        level: Any = ClauseLevel.NATIONAL,
    ) -> Assignment:
        """按 ``clause_code > category > prefix > fallback`` 顺序解析责任部门。

        命中 clause_code 时直接返回精确映射；否则尝试 category；否则按 prefix；
        否则用 fallback。
        """
        code_n = _normalize_text(clause_code, default="").upper()
        cat_n = _normalize_text(category, default="")
        lv = level if isinstance(level, ClauseLevel) else ClauseLevel.coerce(level)
        priority_hint = "high" if lv == ClauseLevel.NATIONAL else (
            "medium" if lv == ClauseLevel.PROVINCIAL else "low"
        )

        # 1. clause_code 精确命中
        if code_n and code_n in self._by_clause_code:
            m = self._by_clause_code[code_n]
            return Assignment(
                clause_code=code_n,
                clause_name=_normalize_text(clause_name, default=""),
                category=cat_n,
                level=lv,
                dept=m["dept"],
                owner_role=m["owner_role"],
                owner_name=m["owner_name"],
                co_depts=list(m.get("co_depts") or []),
                source="clause_code",
                rationale=m.get("rationale", ""),
                priority_hint=priority_hint,
            )

        # 2. category 命中
        if cat_n and cat_n in self._by_category:
            m = self._by_category[cat_n]
            return Assignment(
                clause_code=code_n,
                clause_name=_normalize_text(clause_name, default=""),
                category=cat_n,
                level=lv,
                dept=m["dept"],
                owner_role=m["owner_role"],
                owner_name=m["owner_name"],
                co_depts=list(m.get("co_depts") or []),
                source="category",
                rationale=m.get("rationale", ""),
                priority_hint=priority_hint,
            )

        # 3. prefix 命中
        prefix = _extract_prefix(code_n)
        if prefix and prefix in self._by_prefix:
            m = self._by_prefix[prefix]
            return Assignment(
                clause_code=code_n,
                clause_name=_normalize_text(clause_name, default=""),
                category=cat_n,
                level=lv,
                dept=m["dept"],
                owner_role=m["owner_role"],
                owner_name=m["owner_name"],
                co_depts=list(m.get("co_depts") or []),
                source="prefix",
                rationale=m.get("rationale", ""),
                priority_hint=priority_hint,
            )

        # 4. fallback
        return Assignment(
            clause_code=code_n,
            clause_name=_normalize_text(clause_name, default=""),
            category=cat_n,
            level=lv,
            dept=self.fallback_dept,
            owner_role=self.fallback_role,
            owner_name=self.fallback_name,
            co_depts=[],
            source="fallback",
            rationale="条款编码、category、prefix 均未命中，使用兜底责任部门。",
            priority_hint=priority_hint,
        )

    def assign_for_question(
        self,
        question: DrillQuestion,
    ) -> Assignment:
        """根据题目的 ``clause_code`` 推断责任分配（推荐入口）。

        通过 ``get_clause_by_code`` 反查条款字典，补齐 name / category / level，
        然后调用 ``assign()``。
        """
        if not isinstance(question, DrillQuestion):
            raise TypeError(
                f"question 必须是 DrillQuestion 实例，得到 {type(question).__name__}"
            )
        code = _normalize_text(question.clause_code, default="").upper()
        name = ""
        category = ""
        level: Any = ClauseLevel.NATIONAL
        if code:
            clause = get_clause_by_code(code)
            if clause is not None:
                name = clause.name
                category = clause.category
                level = clause.level
        return self.assign(
            code,
            clause_name=name,
            category=category,
            level=level,
        )

    # ---- 批量分配 ----

    def batch_assign_for_top_clauses(
        self,
        top_clauses: Sequence[Any],
    ) -> AssignmentResult:
        """对 frequency_aggregator 输出的 TOP-N 条款批量生成责任分配。

        接受的对象需具备 ``clause_code`` / ``name`` / ``category`` / ``level``
        属性（dataclass 或普通对象）。dict 输入也支持（取 ``clause_code`` /
        ``name`` / ``category`` / ``level`` 字段）。

        priority_hint 会按 severity 二次修正（高 severity → high）。
        """
        result = AssignmentResult()
        for idx, item in enumerate(top_clauses or []):
            try:
                code = self._extract_attr(item, "clause_code")
                name = self._extract_attr(item, "name", default="")
                category = self._extract_attr(item, "category", default="")
                level = self._extract_attr(item, "level", default=ClauseLevel.NATIONAL)
                severity = self._extract_attr(item, "severity", default=0.0)
            except AttributeError as exc:
                logger.warning("第 %d 条 TOP 条款字段缺失: %s", idx, exc)
                continue

            assignment = self.assign(
                code,
                clause_name=name,
                category=category,
                level=level,
            )
            # 二次修正 priority_hint
            severity_hint = _priority_hint_from_severity(severity)
            if severity == "high" or severity_hint == "high":
                assignment.priority_hint = "high"
            elif assignment.priority_hint == "low" and severity_hint == "medium":
                assignment.priority_hint = "medium"

            result.assignments.append(assignment)
            result.by_source[assignment.source] = result.by_source.get(assignment.source, 0) + 1
            result.by_dept[assignment.dept] = result.by_dept.get(assignment.dept, 0) + 1
        return result

    @staticmethod
    def _extract_attr(obj: Any, name: str, default: Any = None) -> Any:
        """从 dataclass / dict / 普通对象中抽取属性值。"""
        if obj is None:
            return default
        if isinstance(obj, Mapping):
            return obj.get(name, default)
        return getattr(obj, name, default)


# ---------------------------------------------------------------------------
# 模块级便捷函数
# ---------------------------------------------------------------------------


_default_engine: Optional[AssignmentEngine] = None


def get_default_engine() -> AssignmentEngine:
    """获取进程级单例 AssignmentEngine（懒加载）。"""
    global _default_engine
    if _default_engine is None:
        _default_engine = AssignmentEngine.from_defaults()
    return _default_engine


def assign_for_question(question: DrillQuestion) -> Assignment:
    """使用默认引擎给单条题目分配责任（便捷函数）。"""
    return get_default_engine().assign_for_question(question)


def batch_assign_for_top_clauses(top_clauses: Sequence[Any]) -> AssignmentResult:
    """使用默认引擎对 TOP 条款批量分配责任（便捷函数）。"""
    return get_default_engine().batch_assign_for_top_clauses(top_clauses)

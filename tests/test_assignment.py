"""责任分配引擎（``checklist.assignment``）单元测试。

覆盖范围
--------

- ``Assignment`` 数据类：to_dict / from_dict / 字段归一化
- ``AssignmentEngine`` 默认映射：clause_code / category / prefix / fallback 四级命中
- ``AssignmentEngine`` 自定义映射：构造时注入 + YAML 覆盖 + merge
- ``load_assignment_from_yaml``：合法 / 非法 / 缺字段
- ``assign_for_question``：单题目 → 反查条款字典 → 生成 Assignment
- ``batch_assign_for_top_clauses``：dataclass / dict / 普通对象输入
- 便捷函数（``get_default_engine`` / ``assign_for_question`` / ``batch_assign_for_top_clauses``）
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from typing import Any, Dict, List
from unittest import mock

import pytest

from inspection_bank.checklist.assignment import (
    DEFAULT_ASSIGNMENT,
    DEFAULT_CATEGORY_ASSIGNMENT,
    DEFAULT_CLAUSE_ASSIGNMENT,
    DEFAULT_FALLBACK_DEPT,
    DEFAULT_FALLBACK_OWNER_NAME,
    DEFAULT_FALLBACK_OWNER_ROLE,
    DEFAULT_PREFIX_ASSIGNMENT,
    Assignment,
    AssignmentEngine,
    AssignmentResult,
    assign_for_question as module_assign_for_question,
    batch_assign_for_top_clauses as module_batch_assign_for_top_clauses,
    get_default_engine,
    load_assignment_from_yaml,
)
from inspection_bank.models.clause import ClauseLevel
from inspection_bank.models.clause_catalog import CLAUSE_CATALOG, get_clause_by_code
from inspection_bank.models.question import DrillQuestion, QuestionPriority


# ---------------------------------------------------------------------------
# Test data builders
# ---------------------------------------------------------------------------


def _make_question(
    qid: int = 1,
    clause_code: str = "HIGH_VALUE_MATERIAL_REG-001",
    stem: str = "测试题干：高值耗材是否扫码登记？",
    priority: QuestionPriority = QuestionPriority.HIGH,
) -> DrillQuestion:
    return DrillQuestion(
        id=qid,
        clause_code=clause_code,
        stem=stem,
        judge_criteria="耗材扫码闭环",
        evidence_required=["耗材使用登记本", "扫码核销日志"],
        tags=["高值耗材"],
        priority=priority,
    )


@dataclass
class _FakeTopClause:
    """模拟 frequency_aggregator.ClauseFrequency 的对象。"""
    clause_code: str
    name: str = ""
    category: str = ""
    level: ClauseLevel = ClauseLevel.NATIONAL
    count: int = 1
    severity: float = 0.5


# ---------------------------------------------------------------------------
# Assignment 数据类
# ---------------------------------------------------------------------------


class TestAssignmentDataclass:
    def test_minimal_construction(self):
        a = Assignment(clause_code="X-001")
        assert a.clause_code == "X-001"
        assert a.dept == DEFAULT_FALLBACK_DEPT
        assert a.owner_role == DEFAULT_FALLBACK_OWNER_ROLE
        assert a.owner_name == DEFAULT_FALLBACK_OWNER_NAME
        assert a.source == "fallback"
        assert a.priority_hint == "medium"
        assert a.co_depts == []

    def test_construction_normalizes_empty_strings(self):
        a = Assignment(
            clause_code="X-001",
            dept="",
            owner_role="",
            owner_name="",
        )
        assert a.dept == DEFAULT_FALLBACK_DEPT
        assert a.owner_role == DEFAULT_FALLBACK_OWNER_ROLE
        assert a.owner_name == DEFAULT_FALLBACK_OWNER_NAME

    def test_construction_strips_strings(self):
        a = Assignment(
            clause_code="  X-001  ",
            dept="  医保办  ",
            owner_role="  医保专管员  ",
            owner_name="  张主任  ",
        )
        assert a.clause_code == "X-001"
        assert a.dept == "医保办"
        assert a.owner_role == "医保专管员"
        assert a.owner_name == "张主任"

    def test_construction_coerces_level(self):
        a = Assignment(clause_code="X-001", level="provincial")
        assert a.level == ClauseLevel.PROVINCIAL

    def test_construction_normalizes_priority_hint(self):
        a = Assignment(clause_code="X-001", priority_hint="xyz")
        assert a.priority_hint == "medium"
        a2 = Assignment(clause_code="X-001", priority_hint="HIGH")
        assert a2.priority_hint == "high"

    def test_to_dict_from_dict_roundtrip(self):
        original = Assignment(
            clause_code="X-001",
            clause_name="测试条款",
            category="测试类",
            level=ClauseLevel.NATIONAL,
            dept="测试科",
            owner_role="测试员",
            owner_name="张三",
            co_depts=["协同A", "协同B"],
            source="clause_code",
            rationale="测试理由",
            priority_hint="high",
        )
        d = original.to_dict()
        assert d["level"] == "national"
        assert d["clause_code"] == "X-001"
        assert d["co_depts"] == ["协同A", "协同B"]

        restored = Assignment.from_dict(d)
        assert restored.clause_code == "X-001"
        assert restored.dept == "测试科"
        assert restored.level == ClauseLevel.NATIONAL
        assert restored.co_depts == ["协同A", "协同B"]
        assert restored.priority_hint == "high"

    def test_from_dict_uses_defaults(self):
        a = Assignment.from_dict({"clause_code": "X-001"})
        assert a.dept == DEFAULT_FALLBACK_DEPT
        assert a.owner_role == DEFAULT_FALLBACK_OWNER_ROLE
        assert a.owner_name == DEFAULT_FALLBACK_OWNER_NAME

    def test_validate_is_not_strict_but_construction_succeeds(self):
        a = Assignment(clause_code="")
        # 数据类本身不抛错；上层 API（assign）会兜底
        assert a.clause_code == ""


# ---------------------------------------------------------------------------
# AssignmentResult 数据类
# ---------------------------------------------------------------------------


class TestAssignmentResult:
    def test_empty_result(self):
        r = AssignmentResult()
        assert r.assignments == []
        assert r.total == 0
        assert r.by_source == {}
        assert r.by_dept == {}

    def test_result_to_dict(self):
        a = Assignment(clause_code="X-001", dept="A", source="clause_code")
        r = AssignmentResult(assignments=[a])
        r.by_source["clause_code"] = 1
        r.by_dept["A"] = 1
        d = r.to_dict()
        assert d["total"] == 1
        assert d["assignments"][0]["clause_code"] == "X-001"
        assert d["by_source"] == {"clause_code": 1}
        assert d["by_dept"] == {"A": 1}


# ---------------------------------------------------------------------------
# 内置默认映射数据完整性
# ---------------------------------------------------------------------------


class TestDefaultAssignmentData:
    def test_default_assignment_structure(self):
        assert "by_clause_code" in DEFAULT_ASSIGNMENT
        assert "by_category" in DEFAULT_ASSIGNMENT
        assert "by_prefix" in DEFAULT_ASSIGNMENT
        assert len(DEFAULT_CLAUSE_ASSIGNMENT) >= 10
        assert len(DEFAULT_CATEGORY_ASSIGNMENT) >= 5
        assert len(DEFAULT_PREFIX_ASSIGNMENT) >= 10

    def test_clause_assignment_covers_top10(self):
        """内置映射覆盖任务规范点名的 TOP10 条款类别。"""
        expected_categories = [
            "高值耗材类", "备案类", "收费类", "用药类", "住院类",
            "病历类", "综合管理类",
        ]
        for cat in expected_categories:
            assert cat in DEFAULT_CATEGORY_ASSIGNMENT, f"category 缺 {cat}"

    def test_clause_assignment_required_fields(self):
        for code, m in DEFAULT_CLAUSE_ASSIGNMENT.items():
            assert m.get("dept"), f"{code} 缺 dept"
            assert m.get("owner_role"), f"{code} 缺 owner_role"
            assert m.get("owner_name"), f"{code} 缺 owner_name"

    def test_catalog_codes_covered_or_fallback(self):
        """条款字典里的 code 至少有 by_clause_code 命中或 prefix 兜底。"""
        for clause in CLAUSE_CATALOG:
            # 1. 精确 code 命中（首选路径）
            if clause.code in DEFAULT_CLAUSE_ASSIGNMENT:
                continue
            # 2. 否则必须有 prefix 兜底
            prefix = clause.code.split("-")[0]
            assert prefix in DEFAULT_PREFIX_ASSIGNMENT, (
                f"条款 {clause.code} 既不在 by_clause_code 也不在 by_prefix 中"
            )

    def test_known_responsibilities(self):
        """关键条款 → 责任部门在默认映射中正确。"""
        assert DEFAULT_CLAUSE_ASSIGNMENT["HIGH_VALUE_MATERIAL_REG-001"]["dept"] == "耗材管理委员会"
        assert DEFAULT_CLAUSE_ASSIGNMENT["REPEAT_BILLING-001"]["dept"] == "物价办"
        assert DEFAULT_CLAUSE_ASSIGNMENT["OFF_LABEL_DRUG-001"]["dept"] == "药学部"
        assert DEFAULT_CLAUSE_ASSIGNMENT["LOW_STD_HOSP-001"]["dept"] == "医务科"
        assert DEFAULT_CLAUSE_ASSIGNMENT["FALSE_RECORD-001"]["dept"] == "病案室"
        assert DEFAULT_CLAUSE_ASSIGNMENT["SPECIAL_DISEASE_REG-001"]["dept"] == "医保办"


# ---------------------------------------------------------------------------
# AssignmentEngine — clause_code 精确命中
# ---------------------------------------------------------------------------


class TestEngineClauseCodeHit:
    def test_known_code_returns_engineered_mapping(self):
        eng = AssignmentEngine.from_defaults()
        a = eng.assign("HIGH_VALUE_MATERIAL_REG-001")
        assert a.dept == "耗材管理委员会"
        assert a.source == "clause_code"
        assert a.owner_role == "耗材管理员"
        assert "医保办" in a.co_depts

    def test_code_is_case_insensitive(self):
        eng = AssignmentEngine.from_defaults()
        a = eng.assign("high_value_material_reg-001")
        assert a.dept == "耗材管理委员会"
        assert a.source == "clause_code"

    def test_code_with_whitespace_stripped(self):
        eng = AssignmentEngine.from_defaults()
        a = eng.assign("  REPEAT_BILLING-001  ")
        assert a.dept == "物价办"
        assert a.source == "clause_code"

    def test_assign_with_metadata(self):
        eng = AssignmentEngine.from_defaults()
        a = eng.assign(
            "REPEAT_BILLING-001",
            clause_name="重复收费",
            category="收费类",
            level=ClauseLevel.NATIONAL,
        )
        assert a.clause_name == "重复收费"
        assert a.category == "收费类"
        assert a.level == ClauseLevel.NATIONAL
        # national 级别 → high
        assert a.priority_hint == "high"


# ---------------------------------------------------------------------------
# AssignmentEngine — category / prefix / fallback 级联
# ---------------------------------------------------------------------------


class TestEngineCascadeResolution:
    def test_category_hit_when_code_miss(self):
        """clause_code 未命中时，按 category 兜底。"""
        eng = AssignmentEngine(
            by_category=DEFAULT_CATEGORY_ASSIGNMENT,
            by_prefix=DEFAULT_PREFIX_ASSIGNMENT,
        )
        a = eng.assign("UNKNOWN-001", category="收费类")
        assert a.dept == "物价办"
        assert a.source == "category"

    def test_prefix_hit_when_code_and_category_miss(self):
        eng = AssignmentEngine(
            by_prefix={
                "TEST_PREFIX": {
                    "dept": "测试科",
                    "owner_role": "测试员",
                    "owner_name": "占位",
                    "co_depts": [],
                    "rationale": "测试",
                }
            },
        )
        a = eng.assign("TEST_PREFIX-001")
        assert a.dept == "测试科"
        assert a.source == "prefix"

    def test_fallback_when_all_miss(self):
        eng = AssignmentEngine()
        a = eng.assign("COMPLETELY_UNKNOWN-001")
        assert a.dept == DEFAULT_FALLBACK_DEPT
        assert a.owner_role == DEFAULT_FALLBACK_OWNER_ROLE
        assert a.source == "fallback"

    def test_fallback_with_custom_values(self):
        eng = AssignmentEngine(
            fallback_dept="应急办",
            fallback_role="应急专员",
            fallback_name="待分配",
        )
        a = eng.assign("UNKNOWN-001")
        assert a.dept == "应急办"
        assert a.owner_role == "应急专员"
        assert a.owner_name == "待分配"
        assert a.source == "fallback"

    def test_clause_code_overrides_category(self):
        """clause_code 命中优先级 > category 命中。"""
        eng = AssignmentEngine(
            by_clause_code={
                "X-001": {
                    "dept": "特例科",
                    "owner_role": "特例员",
                    "owner_name": "特例",
                    "co_depts": [],
                    "rationale": "",
                }
            },
            by_category={
                "测试类": {
                    "dept": "默认科",
                    "owner_role": "默认员",
                    "owner_name": "默认",
                    "co_depts": [],
                    "rationale": "",
                }
            },
        )
        a = eng.assign("X-001", category="测试类")
        assert a.dept == "特例科"
        assert a.source == "clause_code"

    def test_category_overrides_prefix(self):
        eng = AssignmentEngine(
            by_category={
                "测试类": {
                    "dept": "类科",
                    "owner_role": "类员",
                    "owner_name": "类名",
                    "co_depts": [],
                    "rationale": "",
                }
            },
            by_prefix={
                "X": {
                    "dept": "前缀科",
                    "owner_role": "前缀员",
                    "owner_name": "前缀名",
                    "co_depts": [],
                    "rationale": "",
                }
            },
        )
        a = eng.assign("X-001", category="测试类")
        assert a.dept == "类科"
        assert a.source == "category"


# ---------------------------------------------------------------------------
# AssignmentEngine — priority_hint 推导
# ---------------------------------------------------------------------------


class TestPriorityHint:
    def test_national_is_high(self):
        eng = AssignmentEngine()
        a = eng.assign("X-001", level=ClauseLevel.NATIONAL)
        assert a.priority_hint == "high"

    def test_provincial_is_medium(self):
        eng = AssignmentEngine()
        a = eng.assign("X-001", level=ClauseLevel.PROVINCIAL)
        assert a.priority_hint == "medium"

    def test_municipal_is_low(self):
        eng = AssignmentEngine()
        a = eng.assign("X-001", level=ClauseLevel.MUNICIPAL)
        assert a.priority_hint == "low"


# ---------------------------------------------------------------------------
# AssignmentEngine — assign_for_question
# ---------------------------------------------------------------------------


class TestAssignForQuestion:
    def test_question_with_known_clause(self):
        eng = AssignmentEngine.from_defaults()
        q = _make_question(clause_code="REPEAT_BILLING-001")
        a = eng.assign_for_question(q)
        assert a.clause_code == "REPEAT_BILLING-001"
        # 通过 get_clause_by_code 反查 name / category
        assert a.clause_name == "重复收费"
        assert a.category == "收费类"
        assert a.dept == "物价办"
        assert a.source == "clause_code"

    def test_question_with_unknown_clause_falls_back(self):
        eng = AssignmentEngine.from_defaults()
        q = _make_question(clause_code="UNKNOWN-999")
        a = eng.assign_for_question(q)
        # 反查失败 → name/category 为空
        assert a.clause_name == ""
        assert a.category == ""
        # prefix 不命中（UNKNOWN）→ fallback
        assert a.dept == DEFAULT_FALLBACK_DEPT
        assert a.source == "fallback"

    def test_question_with_prefix_match(self):
        """clause_code 不在字典但 prefix 在 → prefix 命中。"""
        eng = AssignmentEngine(
            by_prefix={
                "FAKE": {
                    "dept": "假科室",
                    "owner_role": "假员",
                    "owner_name": "假名",
                    "co_depts": [],
                    "rationale": "测试",
                }
            },
        )
        q = _make_question(clause_code="FAKE-001")
        a = eng.assign_for_question(q)
        # 反查会失败（FAKE-001 不在字典），但 prefix 命中
        assert a.dept == "假科室"
        assert a.source == "prefix"

    def test_assign_for_question_rejects_non_drill_question(self):
        eng = AssignmentEngine.from_defaults()
        with pytest.raises(TypeError):
            eng.assign_for_question("not a question")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            eng.assign_for_question({"clause_code": "X-001"})  # type: ignore[arg-type]

    def test_assign_for_clause_code(self):
        """assign_for_clause_code 跳过级联。"""
        eng = AssignmentEngine(
            by_category=DEFAULT_CATEGORY_ASSIGNMENT,
        )
        a = eng.assign_for_clause_code(
            "UNKNOWN-001", category="收费类"
        )
        # 即使 category 命中，assign_for_clause_code 仍走 fallback
        assert a.source == "fallback"
        assert a.dept == DEFAULT_FALLBACK_DEPT


# ---------------------------------------------------------------------------
# AssignmentEngine — batch_assign_for_top_clauses
# ---------------------------------------------------------------------------


class TestBatchAssignForTopClauses:
    def test_batch_with_dataclass_input(self):
        eng = AssignmentEngine.from_defaults()
        top = [
            _FakeTopClause(
                clause_code="HIGH_VALUE_MATERIAL_REG-001",
                name="高值耗材使用登记不规范",
                category="高值耗材类",
                level=ClauseLevel.NATIONAL,
                severity=0.9,
            ),
            _FakeTopClause(
                clause_code="REPEAT_BILLING-001",
                name="重复收费",
                category="收费类",
                level=ClauseLevel.NATIONAL,
                severity=0.8,
            ),
            _FakeTopClause(
                clause_code="UNKNOWN-999",
                name="未知条款",
                category="",
                level=ClauseLevel.PROVINCIAL,
                severity=0.3,
            ),
        ]
        result = eng.batch_assign_for_top_clauses(top)
        assert result.total == 3
        assert result.assignments[0].dept == "耗材管理委员会"
        assert result.assignments[0].source == "clause_code"
        assert result.assignments[0].priority_hint == "high"
        assert result.assignments[1].dept == "物价办"
        assert result.assignments[1].source == "clause_code"
        assert result.assignments[2].source == "fallback"
        # 统计
        assert result.by_source.get("clause_code", 0) == 2
        assert result.by_source.get("fallback", 0) == 1
        assert result.by_dept.get("耗材管理委员会", 0) == 1
        assert result.by_dept.get("物价办", 0) == 1

    def test_batch_with_dict_input(self):
        eng = AssignmentEngine.from_defaults()
        top = [
            {
                "clause_code": "REPEAT_BILLING-001",
                "name": "重复收费",
                "category": "收费类",
                "level": ClauseLevel.NATIONAL,
                "severity": 0.5,
            },
        ]
        result = eng.batch_assign_for_top_clauses(top)
        assert result.total == 1
        assert result.assignments[0].dept == "物价办"

    def test_batch_severity_upgrades_priority(self):
        """severity 高时把 municipal 的 priority_hint 提升为 high。"""
        eng = AssignmentEngine()
        top = [
            _FakeTopClause(
                clause_code="UNKNOWN-001",
                level=ClauseLevel.MUNICIPAL,
                severity=0.9,
            ),
        ]
        result = eng.batch_assign_for_top_clauses(top)
        assert result.assignments[0].priority_hint == "high"

    def test_batch_empty_input(self):
        eng = AssignmentEngine()
        result = eng.batch_assign_for_top_clauses([])
        assert result.total == 0
        assert result.assignments == []
        assert result.by_source == {}
        assert result.by_dept == {}

    def test_batch_with_none_input(self):
        eng = AssignmentEngine()
        result = eng.batch_assign_for_top_clauses(None)  # type: ignore[arg-type]
        assert result.total == 0

    def test_batch_with_real_clause_frequency(self):
        """与 frequency_aggregator 真实 ClauseFrequency 集成。"""
        from inspection_bank.distiller.frequency_aggregator import (
            ClauseFrequency,
            aggregate_clause_frequency,
        )
        from inspection_bank.distiller.clause_extractor import ExtractionResult
        from inspection_bank.models.notice import ClauseHit

        # 构造 mock 抽取结果（用 ClauseHit dataclass）
        results = [
            ExtractionResult(
                notice_id=1,
                confident_hits=[
                    ClauseHit(code="REPEAT_BILLING-001", matched_text="重复收费", confidence=0.9)
                ],
                uncertain_hits=[],
            ),
            ExtractionResult(
                notice_id=2,
                confident_hits=[
                    ClauseHit(code="REPEAT_BILLING-001", matched_text="重复收费", confidence=0.85)
                ],
                uncertain_hits=[],
            ),
        ]
        report = aggregate_clause_frequency(results)
        assert len(report.top_clauses) >= 1
        top = report.top_clauses
        # top[0] 应当是 ClauseFrequency dataclass
        eng = AssignmentEngine.from_defaults()
        result = eng.batch_assign_for_top_clauses(top)
        assert result.total >= 1
        assert result.assignments[0].dept == "物价办"


# ---------------------------------------------------------------------------
# AssignmentEngine — 自定义 / YAML / merge
# ---------------------------------------------------------------------------


class TestEngineCustomization:
    def test_custom_clause_code_overrides_default(self):
        custom = {
            "HIGH_VALUE_MATERIAL_REG-001": {
                "dept": "设备科",
                "owner_role": "设备管理员",
                "owner_name": "李主任",
                "co_depts": ["医保办"],
                "rationale": "我院高值耗材归口设备科。",
            }
        }
        eng = AssignmentEngine(
            by_clause_code=custom,
            by_category=DEFAULT_CATEGORY_ASSIGNMENT,
            by_prefix=DEFAULT_PREFIX_ASSIGNMENT,
        )
        a = eng.assign("HIGH_VALUE_MATERIAL_REG-001")
        assert a.dept == "设备科"
        assert a.owner_name == "李主任"
        assert "医保办" in a.co_depts

    def test_custom_category_overrides_default(self):
        custom = {
            "收费类": {
                "dept": "财务科",
                "owner_role": "财务专管员",
                "owner_name": "王主任",
                "co_depts": [],
                "rationale": "我院收费由财务科扎口。",
            }
        }
        eng = AssignmentEngine(
            by_clause_code={},
            by_category=custom,
            by_prefix={},
        )
        a = eng.assign("UNKNOWN-001", category="收费类")
        assert a.dept == "财务科"
        assert a.source == "category"

    def test_string_value_treated_as_dept(self):
        eng = AssignmentEngine(
            by_clause_code={"X-001": "设备科"},
        )
        a = eng.assign("X-001")
        assert a.dept == "设备科"
        # 角色/姓名走默认
        assert a.owner_role == DEFAULT_FALLBACK_OWNER_ROLE
        assert a.owner_name == DEFAULT_FALLBACK_OWNER_NAME

    def test_string_value_with_whitespace_normalized(self):
        eng = AssignmentEngine(
            by_clause_code={"X-001": "  设备科  "},
        )
        a = eng.assign("X-001")
        assert a.dept == "设备科"

    def test_merge_two_engines(self):
        eng1 = AssignmentEngine(
            by_clause_code={
                "X-001": {
                    "dept": "科1",
                    "owner_role": "员1",
                    "owner_name": "名1",
                    "co_depts": [],
                    "rationale": "",
                }
            },
        )
        eng2 = AssignmentEngine(
            by_clause_code={
                "X-001": {
                    "dept": "科2",
                    "owner_role": "员2",
                    "owner_name": "名2",
                    "co_depts": [],
                    "rationale": "",
                },
                "Y-001": {
                    "dept": "科Y",
                    "owner_role": "员Y",
                    "owner_name": "名Y",
                    "co_depts": [],
                    "rationale": "",
                },
            },
        )
        merged = AssignmentEngine.merge(eng1, eng2)
        # 后者覆盖前者
        assert merged.assign("X-001").dept == "科2"
        # 后者独有
        assert merged.assign("Y-001").dept == "科Y"
        # 都不覆盖：fallback
        assert merged.assign("Z-001").source == "fallback"

    def test_merge_requires_at_least_one_engine(self):
        with pytest.raises(ValueError):
            AssignmentEngine.merge()

    def test_merge_uses_first_engine_fallback(self):
        eng1 = AssignmentEngine(fallback_dept="科1")
        eng2 = AssignmentEngine(fallback_dept="科2")
        merged = AssignmentEngine.merge(eng1, eng2)
        assert merged.fallback_dept == "科1"


# ---------------------------------------------------------------------------
# load_assignment_from_yaml
# ---------------------------------------------------------------------------


class TestLoadAssignmentFromYaml:
    def _write_yaml(self, tmp_path, content: str) -> str:
        path = os.path.join(str(tmp_path), "assignment.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def test_load_valid_yaml(self, tmp_path):
        content = """
by_clause_code:
  HIGH_VALUE_MATERIAL_REG-001:
    dept: 设备科
    owner_role: 设备管理员
    owner_name: 李主任
    co_depts:
      - 医保办
      - 临床科室
    rationale: 我院高值耗材归口设备科。
by_category:
  收费类:
    dept: 财务科
    owner_role: 财务专管员
by_prefix:
  REPEAT_BILLING:
    dept: 财务科
"""
        path = self._write_yaml(tmp_path, content)
        result = load_assignment_from_yaml(path)
        assert "HIGH_VALUE_MATERIAL_REG-001" in result["by_clause_code"]
        assert result["by_clause_code"]["HIGH_VALUE_MATERIAL_REG-001"]["dept"] == "设备科"
        assert "收费类" in result["by_category"]
        assert result["by_category"]["收费类"]["dept"] == "财务科"
        assert "REPEAT_BILLING" in result["by_prefix"]
        # 缺省字段走默认
        assert result["by_category"]["收费类"]["owner_role"] == "财务专管员"
        assert result["by_category"]["收费类"]["owner_name"] == DEFAULT_FALLBACK_OWNER_NAME

    def test_load_yaml_with_string_value(self, tmp_path):
        content = """
by_clause_code:
  X-001: 设备科
"""
        path = self._write_yaml(tmp_path, content)
        result = load_assignment_from_yaml(path)
        assert result["by_clause_code"]["X-001"]["dept"] == "设备科"
        assert result["by_clause_code"]["X-001"]["owner_role"] == DEFAULT_FALLBACK_OWNER_ROLE

    def test_load_yaml_with_co_dept_string(self, tmp_path):
        content = """
by_clause_code:
  X-001:
    dept: 设备科
    co_depts: 医保办, 临床科室, 医务科
"""
        path = self._write_yaml(tmp_path, content)
        result = load_assignment_from_yaml(path)
        co_depts = result["by_clause_code"]["X-001"]["co_depts"]
        assert "医保办" in co_depts
        assert "临床科室" in co_depts
        assert "医务科" in co_depts

    def test_load_yaml_file_not_found(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            load_assignment_from_yaml(os.path.join(str(tmp_path), "missing.yaml"))

    def test_load_yaml_empty_path(self):
        with pytest.raises(ValueError):
            load_assignment_from_yaml("")

    def test_load_yaml_empty_file(self, tmp_path):
        path = self._write_yaml(tmp_path, "")
        result = load_assignment_from_yaml(path)
        assert result == {"by_clause_code": {}, "by_category": {}, "by_prefix": {}}

    def test_load_yaml_top_level_not_dict(self, tmp_path):
        path = self._write_yaml(tmp_path, "- item1\n- item2\n")
        with pytest.raises(ValueError):
            load_assignment_from_yaml(path)

    def test_load_yaml_unknown_top_key_ignored(self, tmp_path):
        content = """
by_clause_code:
  X-001:
    dept: 设备科
unknown_section:
  foo: bar
"""
        path = self._write_yaml(tmp_path, content)
        result = load_assignment_from_yaml(path)
        assert "X-001" in result["by_clause_code"]
        # unknown_section 被静默忽略
        assert "unknown_section" not in result

    def test_load_yaml_non_dict_section_ignored(self, tmp_path):
        content = """
by_clause_code:
  - not a dict
"""
        path = self._write_yaml(tmp_path, content)
        result = load_assignment_from_yaml(path)
        # by_clause_code 段不是 mapping，被忽略
        assert result["by_clause_code"] == {}

    def test_load_yaml_omits_pyyaml_raises_runtime(self, tmp_path, monkeypatch):
        path = self._write_yaml(tmp_path, "by_clause_code:\n  X-001:\n    dept: 设备科\n")
        with mock.patch.dict("sys.modules", {"yaml": None}):
            with pytest.raises(RuntimeError):
                load_assignment_from_yaml(path)

    def test_from_yaml_uses_yaml_overrides(self, tmp_path):
        content = """
by_clause_code:
  HIGH_VALUE_MATERIAL_REG-001:
    dept: 设备科
    owner_name: 李主任
"""
        path = self._write_yaml(tmp_path, content)
        eng = AssignmentEngine.from_yaml(path)
        a = eng.assign("HIGH_VALUE_MATERIAL_REG-001")
        assert a.dept == "设备科"
        assert a.owner_name == "李主任"
        # 其他条款仍走默认
        b = eng.assign("REPEAT_BILLING-001")
        assert b.dept == "物价办"


# ---------------------------------------------------------------------------
# 便捷函数 / 默认引擎单例
# ---------------------------------------------------------------------------


class TestConvenienceFunctions:
    def test_get_default_engine_singleton(self):
        e1 = get_default_engine()
        e2 = get_default_engine()
        assert e1 is e2

    def test_module_assign_for_question(self):
        q = _make_question(clause_code="REPEAT_BILLING-001")
        a = module_assign_for_question(q)
        assert a.dept == "物价办"
        assert a.source == "clause_code"

    def test_module_batch_assign_for_top_clauses(self):
        top = [
            _FakeTopClause(
                clause_code="REPEAT_BILLING-001",
                name="重复收费",
                category="收费类",
                level=ClauseLevel.NATIONAL,
                severity=0.7,
            ),
        ]
        result = module_batch_assign_for_top_clauses(top)
        assert result.total == 1
        assert result.assignments[0].dept == "物价办"

    def test_default_engine_uses_defaults(self):
        eng = get_default_engine()
        a = eng.assign("HIGH_VALUE_MATERIAL_REG-001")
        assert a.dept == "耗材管理委员会"


# ---------------------------------------------------------------------------
# engine.stats / has_* 查询
# ---------------------------------------------------------------------------


class TestEngineStats:
    def test_stats_default_engine(self):
        eng = AssignmentEngine.from_defaults()
        s = eng.stats()
        assert s["by_clause_code"] >= 10
        assert s["by_category"] >= 5
        assert s["by_prefix"] >= 10

    def test_has_clause(self):
        eng = AssignmentEngine.from_defaults()
        assert eng.has_clause("HIGH_VALUE_MATERIAL_REG-001")
        assert eng.has_clause("high_value_material_reg-001")
        assert not eng.has_clause("UNKNOWN-001")
        assert not eng.has_clause("")
        assert not eng.has_clause(None)  # type: ignore[arg-type]

    def test_has_category(self):
        eng = AssignmentEngine.from_defaults()
        assert eng.has_category("高值耗材类")
        assert not eng.has_category("不存在类")
        assert not eng.has_category("")

    def test_has_prefix(self):
        eng = AssignmentEngine.from_defaults()
        assert eng.has_prefix("HIGH_VALUE_MATERIAL")
        assert eng.has_prefix("high_value_material")
        assert not eng.has_prefix("UNKNOWN")
        assert not eng.has_prefix("")


# ---------------------------------------------------------------------------
# _extract_prefix 单元测试
# ---------------------------------------------------------------------------


class TestExtractPrefix:
    def test_standard_format(self):
        from inspection_bank.checklist.assignment import _extract_prefix
        # _extract_prefix 取第一个连字符前的大写子串
        assert _extract_prefix("HIGH_VALUE_MATERIAL_REG-001") == "HIGH_VALUE_MATERIAL_REG"
        assert _extract_prefix("REPEAT_BILLING-001") == "REPEAT_BILLING"
        assert _extract_prefix("OUT_OF_CATALOG-001") == "OUT_OF_CATALOG"

    def test_no_dash(self):
        from inspection_bank.checklist.assignment import _extract_prefix
        assert _extract_prefix("STANDALONE") == "STANDALONE"

    def test_empty(self):
        from inspection_bank.checklist.assignment import _extract_prefix
        assert _extract_prefix("") == ""
        assert _extract_prefix(None) == ""  # type: ignore[arg-type]
        assert _extract_prefix("  ") == ""

    def test_case_normalization(self):
        from inspection_bank.checklist.assignment import _extract_prefix
        assert _extract_prefix("high_value_material_reg-001") == "HIGH_VALUE_MATERIAL_REG"


# ---------------------------------------------------------------------------
# 端到端：从 question 到 ChecklistItem 的整条链路
# ---------------------------------------------------------------------------


class TestEndToEndPipeline:
    def test_question_to_assignment_to_checklist_item(self):
        """完整链路：DrillQuestion → Assignment → ChecklistItem 字段。"""
        from inspection_bank.checklist.items import (
            ChecklistItem,
            expand_to_checklist,
        )

        eng = AssignmentEngine.from_defaults()
        q = _make_question(clause_code="REPEAT_BILLING-001")
        a = eng.assign_for_question(q)
        assert a.dept == "物价办"
        assert a.source == "clause_code"

        item = expand_to_checklist(q, dept=a.dept, owner=a.owner_name)
        assert item.dept == "物价办"
        assert item.owner == a.owner_name
        assert item.clause_code == "REPEAT_BILLING-001"
        assert item.question_id == q.id

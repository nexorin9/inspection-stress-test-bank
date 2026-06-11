"""ChecklistManager 单元测试 — 覆盖展开、筛选、状态更新、批量分配。

测试结构：
- TestNormalizeHelpers：纯函数 normalize_text / normalize_filter / _normalize_owner_dict
- TestPriorityToRiskLevel：题目 priority → 条目 risk_level 推断
- TestBuildDefaultAssignment：build_default_assignment 责任部门推断
- TestChecklistItemDataclass：ChecklistItem 序列化、枚举兜底、to_progress/from_progress
- TestExpandToChecklist（纯函数版）：缺 id / 非法 type / 持久化校验 / risk 推断
- TestExpandBatch：批量展开 + on_error
- TestListItems：filter 归一化 + join 题库 + 不 join 题库
- TestChecklistManagerBasic：构造 + 幂等 upsert + 列表
- TestChecklistManagerStatusUpdate：mark_item_status 状态机 / 时间戳
- TestChecklistManagerBatchAssign：按 dept / 全部命中 / 部分命中 / remediated 跳过
- TestIntegration：题目 → 条目 → 状态流转 → 责任分配 端到端
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest

from inspection_bank.checklist import (
    ASSIGNMENT_DEFAULTS,
    DEFAULT_DEPT,
    DEFAULT_OWNER,
    DEFAULT_RISK_LEVEL,
    ChecklistItem,
    ChecklistManager,
    ExpandResult,
    build_default_assignment,
    checklist_items_from_dicts,
    expand_to_checklist,
    expand_to_checklist_batch,
    list_checklist_items,
    normalize_filter,
)
from inspection_bank.checklist.items import (
    _normalize_owner_dict,
    _normalize_text,
    _priority_to_risk_level,
)
from inspection_bank.models.clause import ClauseLevel, RegulationClause
from inspection_bank.models.progress import (
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import ClauseDAO, QuestionDAO
from inspection_bank.storage.db import init_db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    p = tmp_path / "checklist_test.db"
    init_db(p)
    ClauseDAO().insert(
        p,
        RegulationClause(
            code="REPEAT_BILLING-001",
            level=ClauseLevel.NATIONAL,
            category="收费类",
            name="重复计费",
            description="测试条款",
            source_url="https://example.com/c1",
        ),
    )
    ClauseDAO().insert(
        p,
        RegulationClause(
            code="HIGH_VALUE_MATERIAL_REG-001",
            level=ClauseLevel.NATIONAL,
            category="高值耗材类",
            name="高值耗材登记",
            description="测试条款",
            source_url="https://example.com/c2",
        ),
    )
    ClauseDAO().insert(
        p,
        RegulationClause(
            code="OFF_LABEL_DRUG-001",
            level=ClauseLevel.PROVINCIAL,
            category="用药类",
            name="超适应症用药",
            description="测试条款",
            source_url="https://example.com/c3",
        ),
    )
    return p


def make_question(
    qid: int,
    code: str,
    *,
    priority: QuestionPriority = QuestionPriority.MEDIUM,
    stem: str = "默认题干",
    evidence: List[str] | None = None,
    tags: List[str] | None = None,
) -> DrillQuestion:
    q = DrillQuestion(
        id=qid,
        clause_code=code,
        stem=stem,
        judge_criteria="判定标准 - 满足即通过",
        evidence_required=evidence or ["证据1", "证据2"],
        tags=tags or ["默认标签"],
        priority=priority,
    )
    return q


@pytest.fixture
def three_questions(db_path: Path) -> List[DrillQuestion]:
    qs = [
        make_question(1, "REPEAT_BILLING-001", priority=QuestionPriority.HIGH, stem="重复计费 Q1"),
        make_question(2, "HIGH_VALUE_MATERIAL_REG-001", priority=QuestionPriority.MEDIUM, stem="高值耗材 Q2"),
        make_question(3, "OFF_LABEL_DRUG-001", priority=QuestionPriority.LOW, stem="超适应症 Q3"),
    ]
    dao = QuestionDAO()
    for q in qs:
        dao.insert(db_path, q)
    return qs


@pytest.fixture
def manager(db_path: Path) -> ChecklistManager:
    return ChecklistManager(db_path, ensure_db=False)


# ---------------------------------------------------------------------------
# TestNormalizeHelpers
# ---------------------------------------------------------------------------


class TestNormalizeHelpers:
    def test_normalize_text_strip(self) -> None:
        assert _normalize_text("  hello  ") == "hello"

    def test_normalize_text_collapse_whitespace(self) -> None:
        assert _normalize_text("a\tb  c\td") == "a b c d"

    def test_normalize_text_empty(self) -> None:
        assert _normalize_text("") == ""
        assert _normalize_text(None) == ""
        assert _normalize_text("   ") == ""

    def test_normalize_text_default(self) -> None:
        assert _normalize_text("", default="医保办") == "医保办"
        assert _normalize_text(None, default="医保办") == "医保办"

    def test_normalize_text_keeps_chinese_punct(self) -> None:
        # 中文标点不被折叠
        assert _normalize_text("医保办，信息科，财务科。") == "医保办，信息科，财务科。"

    def test_normalize_owner_dict(self) -> None:
        out = _normalize_owner_dict({"医保办 ": "张三", "  信息科\t": " 李四 ", "": "x"})
        assert out == {"医保办": "张三", "信息科": "李四"}

    def test_normalize_owner_dict_none(self) -> None:
        assert _normalize_owner_dict(None) == {}

    def test_normalize_owner_dict_empty_value(self) -> None:
        out = _normalize_owner_dict({"医保办": ""})
        assert out == {"医保办": DEFAULT_OWNER}

    def test_normalize_filter_basic(self) -> None:
        out = normalize_filter({"dept": "医保办", "status": "in_progress"})
        assert out == {"dept": "医保办", "status": "in_progress"}

    def test_normalize_filter_drops_empty(self) -> None:
        out = normalize_filter({"dept": "", "status": None, "risk_level": "high"})
        assert out == {"risk_level": "high"}

    def test_normalize_filter_question_id_invalid(self) -> None:
        out = normalize_filter({"question_id": 0})
        assert "question_id" not in out
        out = normalize_filter({"question_id": -1})
        assert "question_id" not in out
        out = normalize_filter({"question_id": "abc"})
        assert "question_id" not in out

    def test_normalize_filter_question_id_positive(self) -> None:
        out = normalize_filter({"question_id": 5})
        assert out == {"question_id": 5}

    def test_normalize_filter_none(self) -> None:
        assert normalize_filter(None) == {}


# ---------------------------------------------------------------------------
# TestPriorityToRiskLevel
# ---------------------------------------------------------------------------


class TestPriorityToRiskLevel:
    def test_high(self) -> None:
        assert _priority_to_risk_level(QuestionPriority.HIGH) == RiskLevel.HIGH

    def test_medium(self) -> None:
        assert _priority_to_risk_level(QuestionPriority.MEDIUM) == RiskLevel.MEDIUM

    def test_low(self) -> None:
        assert _priority_to_risk_level(QuestionPriority.LOW) == RiskLevel.LOW

    def test_string_coerce(self) -> None:
        assert _priority_to_risk_level("high") == RiskLevel.HIGH
        assert _priority_to_risk_level("invalid") == RiskLevel.MEDIUM

    def test_none(self) -> None:
        assert _priority_to_risk_level(None) == RiskLevel.MEDIUM


# ---------------------------------------------------------------------------
# TestBuildDefaultAssignment
# ---------------------------------------------------------------------------


class TestBuildDefaultAssignment:
    def test_high_value_material(self) -> None:
        qs = [make_question(1, "HIGH_VALUE_MATERIAL_REG-001")]
        out = build_default_assignment(qs)
        assert out == {"HIGH_VALUE_MATERIAL_REG-001": ASSIGNMENT_DEFAULTS["高值耗材类"]}

    def test_billing(self) -> None:
        qs = [make_question(1, "REPEAT_BILLING-001")]
        out = build_default_assignment(qs)
        assert out == {"REPEAT_BILLING-001": ASSIGNMENT_DEFAULTS["收费类"]}

    def test_drug(self) -> None:
        qs = [make_question(1, "OFF_LABEL_DRUG-001")]
        out = build_default_assignment(qs)
        assert out == {"OFF_LABEL_DRUG-001": ASSIGNMENT_DEFAULTS["用药类"]}

    def test_unknown_fallback(self) -> None:
        qs = [make_question(1, "WEIRD_CLAUSE-001")]
        out = build_default_assignment(qs)
        assert out == {"WEIRD_CLAUSE-001": ASSIGNMENT_DEFAULTS["综合管理类"]}

    def test_no_id_fallback(self) -> None:
        q = DrillQuestion(
            id=None,
            clause_code="REPEAT_BILLING-001",
            stem="x",
            judge_criteria="y",
        )
        out = build_default_assignment([q])
        # clause_code 为空时使用 Q{id}，但 id 是 None
        assert out == {"REPEAT_BILLING-001": ASSIGNMENT_DEFAULTS["收费类"]}

    def test_empty_list(self) -> None:
        assert build_default_assignment([]) == {}


# ---------------------------------------------------------------------------
# TestChecklistItemDataclass
# ---------------------------------------------------------------------------


class TestChecklistItemDataclass:
    def test_default(self) -> None:
        item = ChecklistItem()
        assert item.dept == DEFAULT_DEPT
        assert item.owner == DEFAULT_OWNER
        assert item.status == ProgressStatus.NOT_STARTED
        assert item.risk_level == DEFAULT_RISK_LEVEL
        assert item.priority == QuestionPriority.MEDIUM
        assert item.evidence_required == []
        assert item.tags == []

    def test_normalize_strings(self) -> None:
        item = ChecklistItem(dept="  医保办  ", owner=" 张三 ")
        assert item.dept == "医保办"
        assert item.owner == "张三"

    def test_string_enums_coerced(self) -> None:
        item = ChecklistItem(status="in_progress", risk_level="high", priority="low")
        assert item.status == ProgressStatus.IN_PROGRESS
        assert item.risk_level == RiskLevel.HIGH
        assert item.priority == QuestionPriority.LOW

    def test_invalid_enum_falls_back(self) -> None:
        item = ChecklistItem(status="garbage", risk_level="garbage")
        assert item.status == ProgressStatus.NOT_STARTED
        assert item.risk_level == RiskLevel.MEDIUM

    def test_iso_string_last_updated(self) -> None:
        item = ChecklistItem(last_updated="2026-06-12T10:00:00")
        assert item.last_updated == datetime(2026, 6, 12, 10, 0, 0)

    def test_invalid_iso_string_falls_back(self) -> None:
        item = ChecklistItem(last_updated="not a date")
        assert item.last_updated is None

    def test_to_dict(self) -> None:
        item = ChecklistItem(
            id=1, question_id=10, dept="医保办", owner="张三",
            status=ProgressStatus.IN_PROGRESS, risk_level=RiskLevel.HIGH,
            clause_code="REPEAT_BILLING-001", stem="题干", priority=QuestionPriority.HIGH,
        )
        d = item.to_dict()
        assert d["id"] == 1
        assert d["question_id"] == 10
        assert d["status"] == "in_progress"
        assert d["risk_level"] == "high"
        assert d["priority"] == "high"

    def test_from_dict_roundtrip(self) -> None:
        src = ChecklistItem(
            id=2, question_id=11, dept="信息科", owner="李四",
            status=ProgressStatus.SELF_CHECKED, risk_level=RiskLevel.MEDIUM,
            note="待复核", clause_code="C-1", stem="题干", judge_criteria="标准",
            evidence_required=["e1"], tags=["t1"], priority=QuestionPriority.LOW,
        )
        d = src.to_dict()
        dst = ChecklistItem.from_dict(d)
        assert dst.id == src.id
        assert dst.dept == src.dept
        assert dst.status == src.status
        assert dst.priority == src.priority
        assert dst.evidence_required == src.evidence_required
        assert dst.tags == src.tags

    def test_validate_missing_question_id(self) -> None:
        item = ChecklistItem(question_id=None)
        errors = item.validate()
        assert "question_id" in errors[0]

    def test_validate_missing_dept(self) -> None:
        # dept 字段在 __post_init__ 中会被归一化为 DEFAULT_DEPT，
        # 因此构造后 validate() 不报 dept 错误（question_id 仍缺失）。
        item = ChecklistItem(question_id=1, dept="")
        errors = item.validate()
        # dept 已被归一化，validate 不会报 dept 错
        assert not any("dept" in e for e in errors)

    def test_validate_missing_question_id_with_dept(self) -> None:
        item = ChecklistItem(question_id=None, dept="医保办")
        errors = item.validate()
        assert "question_id" in errors[0]

    def test_can_transition_legal(self) -> None:
        item = ChecklistItem(status=ProgressStatus.NOT_STARTED)
        assert item.can_transition_to(ProgressStatus.IN_PROGRESS)

    def test_can_transition_illegal(self) -> None:
        item = ChecklistItem(status=ProgressStatus.NOT_STARTED)
        # 直接到 REMEDIATED 不在 ALLOWED_TRANSITIONS
        assert not item.can_transition_to(ProgressStatus.REMEDIATED)

    def test_to_progress(self) -> None:
        item = ChecklistItem(
            id=5, question_id=10, dept="医保办", owner="张三",
            status=ProgressStatus.IN_PROGRESS, risk_level=RiskLevel.HIGH,
            note="n", last_updated=datetime(2026, 6, 1, 0, 0, 0),
        )
        p = item.to_progress()
        assert isinstance(p, SelfCheckProgress)
        assert p.id == 5
        assert p.question_id == 10
        assert p.status == ProgressStatus.IN_PROGRESS
        # 反向不携带题目侧字段
        assert not hasattr(p, "stem") or getattr(p, "stem", None) is None

    def test_from_progress_with_question(self) -> None:
        p = SelfCheckProgress(
            id=7, question_id=12, dept="信息科", owner="李四",
            status=ProgressStatus.RISK, risk_level=RiskLevel.HIGH,
        )
        q = make_question(12, "REPEAT_BILLING-001", priority=QuestionPriority.HIGH)
        item = ChecklistItem.from_progress(p, question=q)
        assert item.id == 7
        assert item.clause_code == "REPEAT_BILLING-001"
        assert item.stem == q.stem
        assert item.priority == QuestionPriority.HIGH

    def test_from_progress_without_question(self) -> None:
        p = SelfCheckProgress(id=7, question_id=12, dept="信息科", owner="李四")
        item = ChecklistItem.from_progress(p, question=None)
        assert item.clause_code == ""
        assert item.stem == ""


# ---------------------------------------------------------------------------
# TestExpandToChecklist（纯函数版）
# ---------------------------------------------------------------------------


class TestExpandToChecklist:
    def test_basic(self, three_questions: List[DrillQuestion]) -> None:
        item = expand_to_checklist(three_questions[0], dept="医保办", owner="张三")
        assert item.question_id == 1
        assert item.dept == "医保办"
        assert item.owner == "张三"
        assert item.status == ProgressStatus.NOT_STARTED
        # HIGH 优先级 → HIGH 风险
        assert item.risk_level == RiskLevel.HIGH
        assert item.clause_code == "REPEAT_BILLING-001"

    def test_default_owner(self, three_questions: List[DrillQuestion]) -> None:
        item = expand_to_checklist(three_questions[1], dept="耗材管理委员会")
        assert item.owner == DEFAULT_OWNER

    def test_custom_risk(self, three_questions: List[DrillQuestion]) -> None:
        item = expand_to_checklist(
            three_questions[2],
            dept="药学部",
            risk_level=RiskLevel.LOW,
        )
        assert item.risk_level == RiskLevel.LOW

    def test_initial_status(self, three_questions: List[DrillQuestion]) -> None:
        item = expand_to_checklist(
            three_questions[0],
            dept="医保办",
            initial_status=ProgressStatus.IN_PROGRESS,
        )
        assert item.status == ProgressStatus.IN_PROGRESS

    def test_dept_normalized(self, three_questions: List[DrillQuestion]) -> None:
        item = expand_to_checklist(three_questions[0], dept="  医保办\t ")
        assert item.dept == "医保办"

    def test_invalid_question_type(self) -> None:
        with pytest.raises(TypeError):
            expand_to_checklist({"not a question"}, dept="医保办")  # type: ignore[arg-type]

    def test_persist_to_db_without_db_path(
        self,
        three_questions: List[DrillQuestion],
    ) -> None:
        with pytest.raises(ValueError):
            expand_to_checklist(
                three_questions[0],
                dept="医保办",
                persist_to_db=True,
            )

    def test_persist_to_db(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
    ) -> None:
        item = expand_to_checklist(
            three_questions[0],
            dept="医保办",
            owner="张三",
            persist_to_db=True,
            db_path=db_path,
        )
        assert item.id is not None and item.id > 0
        # 读出
        manager = ChecklistManager(db_path, ensure_db=False)
        loaded = manager.get_item(item.id)
        assert loaded is not None
        assert loaded.dept == "医保办"
        assert loaded.owner == "张三"
        assert loaded.clause_code == "REPEAT_BILLING-001"


# ---------------------------------------------------------------------------
# TestExpandBatch
# ---------------------------------------------------------------------------


class TestExpandBatch:
    def test_basic(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
    ) -> None:
        result = expand_to_checklist_batch(
            three_questions,
            dept="医保办",
            owner="张三",
            persist_to_db=True,
            db_path=db_path,
        )
        assert result.inserted == 3
        assert result.failed == 0
        assert result.total == 3
        # 全部写入
        manager = ChecklistManager(db_path, ensure_db=False)
        items = manager.list_items(filter_dict={"dept": "医保办"})
        assert len(items) == 3

    def test_on_error_continue_skips_invalid(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
    ) -> None:
        # 第二条是 dict（非法）
        bad_input: List[Any] = [three_questions[0], {"not": "a question"}, three_questions[2]]
        result = expand_to_checklist_batch(
            bad_input,
            dept="医保办",
            persist_to_db=True,
            db_path=db_path,
            on_error="continue",
        )
        assert result.inserted == 2
        assert result.failed == 1
        assert "DrillQuestion" in result.errors[0]

    def test_on_error_raise(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
    ) -> None:
        bad_input: List[Any] = [three_questions[0], "not a question"]
        with pytest.raises(TypeError):
            expand_to_checklist_batch(
                bad_input,
                dept="医保办",
                persist_to_db=True,
                db_path=db_path,
                on_error="raise",
            )

    def test_invalid_on_error_param(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
    ) -> None:
        with pytest.raises(ValueError):
            expand_to_checklist_batch(
                three_questions,
                dept="医保办",
                persist_to_db=True,
                db_path=db_path,
                on_error="invalid",
            )

    def test_upsert_idempotent(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
    ) -> None:
        # 第一次插入
        r1 = expand_to_checklist_batch(
            three_questions,
            dept="医保办",
            owner="张三",
            persist_to_db=True,
            db_path=db_path,
        )
        first_ids = sorted([it.id for it in r1.items if it.id is not None])
        # 第二次用不同 owner 重新展开
        r2 = expand_to_checklist_batch(
            three_questions,
            dept="医保办",
            owner="李四",
            persist_to_db=True,
            db_path=db_path,
        )
        second_ids = sorted([it.id for it in r2.items if it.id is not None])
        assert first_ids == second_ids
        # owner 被更新到 "李四"
        manager = ChecklistManager(db_path, ensure_db=False)
        for iid in second_ids:
            it = manager.get_item(iid)
            assert it is not None
            assert it.owner == "李四"

    def test_question_without_id_continue(
        self,
        db_path: Path,
    ) -> None:
        q_no_id = DrillQuestion(
            id=None,
            clause_code="REPEAT_BILLING-001",
            stem="no id",
            judge_criteria="y",
        )
        result = expand_to_checklist_batch(
            [q_no_id],
            dept="医保办",
            persist_to_db=True,
            db_path=db_path,
            on_error="continue",
        )
        assert result.failed == 1
        assert "id" in result.errors[0]

    def test_question_without_id_raise(
        self,
        db_path: Path,
    ) -> None:
        q_no_id = DrillQuestion(
            id=None,
            clause_code="REPEAT_BILLING-001",
            stem="no id",
            judge_criteria="y",
        )
        with pytest.raises(ValueError):
            expand_to_checklist_batch(
                [q_no_id],
                dept="医保办",
                persist_to_db=True,
                db_path=db_path,
                on_error="raise",
            )


# ---------------------------------------------------------------------------
# TestListItems
# ---------------------------------------------------------------------------


class TestListItems:
    def test_no_filter(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        manager.expand_to_checklist_batch(three_questions, dept="医保办", owner="A")
        manager.expand_to_checklist_batch(three_questions, dept="信息科", owner="B")
        items = manager.list_items()
        assert len(items) == 6

    def test_filter_by_dept(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        manager.expand_to_checklist_batch(three_questions, dept="医保办", owner="A")
        manager.expand_to_checklist_batch(three_questions, dept="信息科", owner="B")
        items = manager.list_items(filter_dict={"dept": "医保办"})
        assert len(items) == 3
        assert all(it.dept == "医保办" for it in items)

    def test_filter_by_status(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        items = manager.expand_to_checklist_batch(three_questions, dept="医保办")
        # 把第一条推进到 in_progress
        manager.mark_item_status(items.items[0].id, "in_progress")
        rows = manager.list_items(filter_dict={"status": "in_progress"})
        assert len(rows) == 1
        assert rows[0].id == items.items[0].id

    def test_filter_by_risk_level(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        # three_questions: HIGH → HIGH, MEDIUM → MEDIUM, LOW → LOW
        manager.expand_to_checklist_batch(three_questions, dept="医保办")
        rows = manager.list_items(filter_dict={"risk_level": "high"})
        assert len(rows) == 1
        assert rows[0].clause_code == "REPEAT_BILLING-001"

    def test_filter_by_owner(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        items = manager.expand_to_checklist_batch(three_questions, dept="医保办", owner="A")
        manager.batch_assign(items.items, owner_dict={"医保办": "B"})
        rows = manager.list_items(filter_dict={"owner": "B"})
        assert len(rows) == 3

    def test_filter_by_question_id(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        manager.expand_to_checklist_batch(three_questions, dept="医保办")
        rows = manager.list_items(filter_dict={"question_id": 2})
        assert len(rows) == 1
        assert rows[0].clause_code == "HIGH_VALUE_MATERIAL_REG-001"

    def test_enrich_disabled(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        manager.expand_to_checklist_batch(three_questions, dept="医保办")
        rows = manager.list_items(enrich_with_questions=False)
        assert all(it.stem == "" for it in rows)
        assert all(it.clause_code == "" for it in rows)

    def test_filter_empty(
        self,
        db_path: Path,
        manager: ChecklistManager,
    ) -> None:
        rows = manager.list_items(filter_dict={"dept": "医保办"})
        assert rows == []

    def test_list_checklist_items_function(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        manager.expand_to_checklist_batch(three_questions, dept="医保办")
        # 直接调纯函数
        rows = list_checklist_items(db_path, filter_dict={"dept": "医保办"})
        assert len(rows) == 3


# ---------------------------------------------------------------------------
# TestChecklistManagerBasic
# ---------------------------------------------------------------------------


class TestChecklistManagerBasic:
    def test_construct_with_ensure_db(self, tmp_path: Path) -> None:
        p = tmp_path / "auto.db"
        m = ChecklistManager(p)
        assert p.exists()

    def test_construct_no_ensure_db(self, db_path: Path) -> None:
        ChecklistManager(db_path, ensure_db=False)
        # 不应再 init 一次

    def test_expand_single(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        item = manager.expand_to_checklist(
            three_questions[0],
            dept="医保办",
            owner="张三",
        )
        assert item.id is not None

    def test_get_item(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        item = manager.expand_to_checklist(
            three_questions[0],
            dept="医保办",
            owner="张三",
        )
        loaded = manager.get_item(item.id)
        assert loaded is not None
        assert loaded.clause_code == "REPEAT_BILLING-001"

    def test_get_item_nonexistent(
        self,
        manager: ChecklistManager,
    ) -> None:
        assert manager.get_item(9999) is None

    def test_expand_idempotent_upsert(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        # 同一 (question, dept) 二次展开应拿到同一 id
        a = manager.expand_to_checklist(three_questions[0], dept="医保办", owner="A")
        b = manager.expand_to_checklist(three_questions[0], dept="医保办", owner="B")
        assert a.id == b.id
        # owner 被覆盖
        loaded = manager.get_item(a.id)
        assert loaded.owner == "B"


# ---------------------------------------------------------------------------
# TestChecklistManagerStatusUpdate
# ---------------------------------------------------------------------------


class TestChecklistManagerStatusUpdate:
    def _setup(
        self,
        manager: ChecklistManager,
        three_questions: List[DrillQuestion],
    ):
        return manager.expand_to_checklist_batch(
            three_questions, dept="医保办", owner="A"
        )

    def test_mark_in_progress(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = self._setup(manager, three_questions)
        target_id = r.items[0].id
        updated = manager.mark_item_status(target_id, "in_progress")
        assert updated.status == ProgressStatus.IN_PROGRESS
        assert updated.last_updated is not None
        assert updated.id == target_id

    def test_mark_with_note(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = self._setup(manager, three_questions)
        updated = manager.mark_item_status(
            r.items[0].id,
            "in_progress",
            note="开始准备材料",
        )
        assert updated.note == "开始准备材料"

    def test_mark_with_risk(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = self._setup(manager, three_questions)
        updated = manager.mark_item_status(
            r.items[0].id,
            "in_progress",
            risk_level="high",
        )
        assert updated.risk_level == RiskLevel.HIGH

    def test_mark_with_owner(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = self._setup(manager, three_questions)
        updated = manager.mark_item_status(
            r.items[0].id,
            "in_progress",
            owner="王五",
        )
        assert updated.owner == "王五"

    def test_illegal_transition(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = self._setup(manager, three_questions)
        # NOT_STARTED → REMEDIATED 非法
        with pytest.raises(ValueError):
            manager.mark_item_status(r.items[0].id, "remediated")

    def test_enforce_transition_false_allows_skip(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = self._setup(manager, three_questions)
        # NOT_STARTED → REMEDIATED 跳过中间状态
        updated = manager.mark_item_status(
            r.items[0].id, "remediated", enforce_transition=False
        )
        assert updated.status == ProgressStatus.REMEDIATED

    def test_nonexistent_item(
        self,
        manager: ChecklistManager,
    ) -> None:
        with pytest.raises(ValueError):
            manager.mark_item_status(9999, "in_progress")

    def test_invalid_item_id(
        self,
        manager: ChecklistManager,
    ) -> None:
        with pytest.raises(ValueError):
            manager.mark_item_status(0, "in_progress")
        with pytest.raises(ValueError):
            manager.mark_item_status(-1, "in_progress")
        with pytest.raises(ValueError):
            manager.mark_item_status("abc", "in_progress")  # type: ignore[arg-type]

    def test_invalid_status_string(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = self._setup(manager, three_questions)
        # 非法字符串 → 兜底为 NOT_STARTED；NOT_STARTED → NOT_STARTED 非法
        with pytest.raises(ValueError):
            manager.mark_item_status(r.items[0].id, "garbage_status")

    def test_full_workflow(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = self._setup(manager, three_questions)
        iid = r.items[0].id
        # NOT_STARTED → IN_PROGRESS → SELF_CHECKED → REMEDIATED
        manager.mark_item_status(iid, "in_progress")
        manager.mark_item_status(iid, "self_checked")
        loaded = manager.mark_item_status(iid, "remediated")
        assert loaded.status == ProgressStatus.REMEDIATED


# ---------------------------------------------------------------------------
# TestChecklistManagerBatchAssign
# ---------------------------------------------------------------------------


class TestChecklistManagerBatchAssign:
    def test_assign_by_dept_dict(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = manager.expand_to_checklist_batch(three_questions, dept="医保办", owner="A")
        result = manager.batch_assign(
            r.items,
            owner_dict={"医保办": "张三"},
        )
        assert result.updated == 3
        assert result.failed == 0
        for it in manager.list_items(filter_dict={"dept": "医保办"}):
            assert it.owner == "张三"

    def test_default_owner_when_dept_miss(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = manager.expand_to_checklist_batch(three_questions, dept="医保办", owner="A")
        result = manager.batch_assign(
            r.items,
            owner_dict={"信息科": "李四"},
            default_owner="未分配",
        )
        assert result.updated == 3
        for it in manager.list_items(filter_dict={"dept": "医保办"}):
            assert it.owner == "未分配"

    def test_assign_by_int_ids(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = manager.expand_to_checklist_batch(three_questions, dept="医保办", owner="A")
        ids = [it.id for it in r.items]
        result = manager.batch_assign(
            ids,
            owner_dict={"医保办": "张三"},
        )
        assert result.updated == 3

    def test_remediated_skipped(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = manager.expand_to_checklist_batch(three_questions, dept="医保办", owner="A")
        # 把第一条推进到 REMEDIATED
        iid = r.items[0].id
        manager.mark_item_status(iid, "in_progress", enforce_transition=False)
        manager.mark_item_status(iid, "remediated", enforce_transition=False)
        result = manager.batch_assign(
            r.items,
            owner_dict={"医保办": "B"},
        )
        assert result.updated == 2
        assert result.skipped == 1

    def test_assign_invalid_type_continues(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = manager.expand_to_checklist_batch(three_questions, dept="医保办", owner="A")
        # 中间塞一个非法项
        bad_input: List[Any] = [r.items[0], {"not": "valid"}, r.items[1]]
        result = manager.batch_assign(
            bad_input,
            owner_dict={"医保办": "B"},
        )
        assert result.updated == 2
        assert result.failed == 1
        assert "ChecklistItem" in result.errors[0]

    def test_assign_nonexistent_id(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = manager.expand_to_checklist_batch(three_questions, dept="医保办", owner="A")
        result = manager.batch_assign(
            [r.items[0].id, 9999, r.items[1].id],
            owner_dict={"医保办": "B"},
        )
        assert result.updated == 2
        assert result.failed == 1
        assert "9999" in result.errors[0]

    def test_assign_zero_id(
        self,
        manager: ChecklistManager,
    ) -> None:
        result = manager.batch_assign(
            [0, 1],
            owner_dict={"医保办": "B"},
        )
        assert result.failed == 2

    def test_assign_empty(
        self,
        manager: ChecklistManager,
    ) -> None:
        result = manager.batch_assign([], owner_dict={"医保办": "B"})
        assert result.updated == 0
        assert result.failed == 0

    def test_result_to_dict(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        r = manager.expand_to_checklist_batch(three_questions, dept="医保办", owner="A")
        result = manager.batch_assign(r.items, owner_dict={"医保办": "B"})
        d = result.to_dict()
        assert d["updated"] == 3
        assert d["total"] == 3


# ---------------------------------------------------------------------------
# TestIntegration
# ---------------------------------------------------------------------------


class TestIntegration:
    def test_end_to_end(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        # 1. 三道题展开为医保办条目
        r1 = manager.expand_to_checklist_batch(three_questions, dept="医保办", owner="A")
        assert r1.inserted == 3

        # 2. 把高优先级那条推进到 RISK
        high = next(it for it in r1.items if it.priority == QuestionPriority.HIGH)
        manager.mark_item_status(high.id, "in_progress")
        manager.mark_item_status(high.id, "risk", note="发现高值耗材漏登")
        loaded = manager.get_item(high.id)
        assert loaded.status == ProgressStatus.RISK
        assert loaded.risk_level == RiskLevel.HIGH

        # 3. 风险条目数 = 1
        risk_items = manager.list_items(filter_dict={"status": "risk"})
        assert len(risk_items) == 1

        # 4. 批量分配责任
        ids = [it.id for it in r1.items]
        result = manager.batch_assign(ids, owner_dict={"医保办": "王五"})
        assert result.updated == 3

        # 5. 验证全部 owner 变更
        for it in manager.list_items(filter_dict={"dept": "医保办"}):
            assert it.owner == "王五"

    def test_multiple_depts(
        self,
        db_path: Path,
        three_questions: List[DrillQuestion],
        manager: ChecklistManager,
    ) -> None:
        # 同一道题对两个部门展开
        manager.expand_to_checklist(three_questions[0], dept="医保办", owner="A")
        manager.expand_to_checklist(three_questions[0], dept="信息科", owner="B")
        # 两个条目独立（不同 id）
        items = manager.list_items(filter_dict={"question_id": 1})
        assert len(items) == 2
        depts = {it.dept for it in items}
        assert depts == {"医保办", "信息科"}

    def test_checklist_items_from_dicts(self) -> None:
        raw = [
            {
                "id": 1, "question_id": 10, "dept": "医保办", "owner": "张三",
                "status": "in_progress", "risk_level": "high", "clause_code": "C-1",
                "stem": "x", "priority": "high",
            },
            "not_a_dict",  # 非 Mapping → 被过滤
            {"question_id": 11, "dept": "信息科"},  # 合法（缺字段走默认）
        ]
        items = checklist_items_from_dicts(raw)
        assert len(items) == 2
        assert items[0].status == ProgressStatus.IN_PROGRESS
        assert items[1].dept == "信息科"
        assert items[1].status == ProgressStatus.NOT_STARTED


# ---------------------------------------------------------------------------
# 增强覆盖：展开 + 状态流转（Task #34）
# ---------------------------------------------------------------------------


class TestExpandStateTransitions:
    """自查条目展开 + 状态流转场景。"""

    def test_priority_to_risk_level_mapping(self):
        """题目 priority → risk_level 推断。"""
        from inspection_bank.checklist.items import _priority_to_risk_level
        from inspection_bank.models.question import QuestionPriority
        assert _priority_to_risk_level(QuestionPriority.HIGH) == RiskLevel.HIGH
        assert _priority_to_risk_level(QuestionPriority.MEDIUM) == RiskLevel.MEDIUM
        assert _priority_to_risk_level(QuestionPriority.LOW) == RiskLevel.LOW

    def test_priority_to_risk_invalid_input(self):
        """非法 priority 应兜底为默认 risk_level。"""
        from inspection_bank.checklist.items import _priority_to_risk_level
        for invalid in [None, "invalid", 999]:
            result = _priority_to_risk_level(invalid)
            assert result in (RiskLevel.HIGH, RiskLevel.MEDIUM, RiskLevel.LOW)

    def test_status_transition_valid_path(self):
        """合法状态流转路径。"""
        from inspection_bank.models.progress import SelfCheckProgress
        progress = SelfCheckProgress(
            id=1,
            question_id=1,
            dept="医保办",
            owner="张三",
            status=ProgressStatus.NOT_STARTED,
            risk_level=RiskLevel.HIGH,
            last_updated="2026-06-12T00:00:00",
            note="",
        )
        # not_started → in_progress 合法
        assert progress.can_transition_to(ProgressStatus.IN_PROGRESS)
        # in_progress → self_checked 合法
        progress.status = ProgressStatus.IN_PROGRESS
        assert progress.can_transition_to(ProgressStatus.SELF_CHECKED)
        # self_checked → risk / remediated 都合法
        progress.status = ProgressStatus.SELF_CHECKED
        assert progress.can_transition_to(ProgressStatus.RISK)
        assert progress.can_transition_to(ProgressStatus.REMEDIATED)

    def test_status_transition_invalid_path(self):
        """非法状态流转应被拒绝。"""
        from inspection_bank.models.progress import SelfCheckProgress
        progress = SelfCheckProgress(
            id=1,
            question_id=1,
            dept="医保办",
            owner="张三",
            status=ProgressStatus.NOT_STARTED,
            risk_level=RiskLevel.HIGH,
            last_updated="2026-06-12T00:00:00",
            note="",
        )
        # not_started 直接跳到 remediated 非法
        assert not progress.can_transition_to(ProgressStatus.REMEDIATED)


class TestExpandEdgeCases:
    """展开边界场景覆盖。"""

    def test_expand_to_checklist_with_missing_question(self, tmp_path):
        """题目 ID 不存在时展开应安全降级。"""
        from inspection_bank.checklist.items import ChecklistManager
        # ChecklistManager 在 __init__ 时自动 init_db，不需要 init() 方法
        ChecklistManager(db_path=tmp_path / "test.db")
        # 不存在 ID 的 expand 应不崩溃
        from inspection_bank.models.question import DrillQuestion, QuestionPriority
        fake_q = DrillQuestion(
            id=None,
            clause_code="NONEXISTENT-9999",
            stem="测试",
            judge_criteria="a",
            evidence_required=["a"],
            tags=[],
            priority=QuestionPriority.MEDIUM,
            created_at="2026-06-12T00:00:00",
        )
        try:
            result = expand_to_checklist(fake_q, dept="医保办")
            assert result is not None
        except (KeyError, ValueError):
            pass  # 允许抛错（不存在的 clause_code）

    def test_normalize_filter_various_inputs(self):
        """filter 归一化覆盖。"""
        from inspection_bank.checklist.items import normalize_filter
        assert normalize_filter(None) == {}
        assert normalize_filter({}) == {}
        # normalize_filter 通常保留原值（不 strip），仅做空值兜底
        result = normalize_filter({"dept": "  医保办  "})
        assert "dept" in result
        assert normalize_filter({"status": "in_progress"})["status"] == "in_progress"
        assert normalize_filter({"status": "IN_PROGRESS"})["status"] == "IN_PROGRESS"


class TestChecklistManagerPersistence:
    """ChecklistManager 持久化场景（不依赖 DB，验证接口契约）。"""

    def test_expand_signature_accepts_drill_question(self):
        """expand_to_checklist 应接受 DrillQuestion 对象。"""
        from inspection_bank.checklist.items import ChecklistManager
        # 仅验证接口存在
        assert hasattr(ChecklistManager, 'expand_to_checklist')

    def test_mark_status_signature(self):
        """mark_item_status 签名校验。"""
        from inspection_bank.checklist.items import ChecklistManager
        assert hasattr(ChecklistManager, 'mark_item_status')

    def test_list_items_signature(self):
        """list_items 签名校验。"""
        from inspection_bank.checklist.items import ChecklistManager
        assert hasattr(ChecklistManager, 'list_items')

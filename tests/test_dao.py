"""DAO 层单元测试。

覆盖：
- 5 个 DAO 的 insert / get / list / update / delete
- 边界条件：空查询、重复主键、不存在的 id
- 多条件检索：search_questions 关键词+条款+标签+优先级
- ProgressDAO 的 upsert 复合键（question_id + dept）
- 列表型字段（evidence_required / tags / clause_hits）的 JSON 序列化往返
- 删除题目时外键级联（evidence_points / self_check_progress 自动清空）
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

from inspection_bank.models.clause import ClauseLevel, RegulationClause
from inspection_bank.models.evidence import EvidencePoint, EvidenceType
from inspection_bank.models.notice import ClauseHit, InspectionNotice
from inspection_bank.models.progress import (
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import (
    ClauseDAO,
    EvidenceDAO,
    NoticeDAO,
    ProgressDAO,
    QuestionDAO,
)
from inspection_bank.storage.db import DEFAULT_DB_FILENAME, init_db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    p = tmp_path / DEFAULT_DB_FILENAME
    init_db(p)
    return p


def make_notice(
    *,
    source: str = "国家医保局",
    region: str = "北京",
    pub: str = "2025-08-01",
    title: str = "某院高值耗材登记不规范被通报",
    content: str = "通报全文内容……",
    url: str = "https://example.com/notice/1",
    hits: list | None = None,
) -> InspectionNotice:
    return InspectionNotice(
        source=source,
        region=region,
        publish_date=date.fromisoformat(pub),
        title=title,
        content=content,
        url=url,
        clause_hits=hits or [],
    )


def make_clause(
    *,
    code: str = "HIGH_VALUE_MATERIAL_REG-001",
    level=ClauseLevel.NATIONAL,
    category: str = "高值耗材类",
    name: str = "高值耗材使用登记",
) -> RegulationClause:
    return RegulationClause(
        code=code,
        level=level,
        category=category,
        name=name,
        description="高值耗材使用需登记备案",
        source_url="https://example.com/clause/1",
    )


def make_question(
    *,
    clause_code: str = "HIGH_VALUE_MATERIAL_REG-001",
    stem: str = "院内高值耗材是否建立使用登记台账？",
    judge: str = "查看 HIS 库存模块 + 纸质登记本，至少包含患者 / 耗材条码 / 术者 / 日期。",
    evidence: list | None = None,
    tags: list | None = None,
    priority=QuestionPriority.HIGH,
) -> DrillQuestion:
    return DrillQuestion(
        clause_code=clause_code,
        stem=stem,
        judge_criteria=judge,
        evidence_required=evidence or ["高值耗材使用登记表", "HIS 库存模块截图"],
        tags=tags or ["高值耗材", "耗材管理"],
        priority=priority,
    )


def make_evidence(
    *,
    question_id: int,
    name: str = "高值耗材使用登记表",
    description: str = "纸质台账，含患者 / 耗材条码 / 术者 / 日期",
    etype=EvidenceType.DOCUMENT,
    owner_role: str = "耗材管理委员会",
) -> EvidencePoint:
    return EvidencePoint(
        question_id=question_id,
        name=name,
        description=description,
        evidence_type=etype,
        owner_role=owner_role,
    )


def make_progress(
    *,
    question_id: int,
    dept: str = "医保办",
    owner: str = "张三",
    status=ProgressStatus.NOT_STARTED,
    risk=RiskLevel.MEDIUM,
    note: str = "",
) -> SelfCheckProgress:
    return SelfCheckProgress(
        question_id=question_id,
        dept=dept,
        owner=owner,
        status=status,
        risk_level=risk,
        note=note,
    )


# ===========================================================================
# NoticeDAO
# ===========================================================================


class TestNoticeDAO:
    def test_insert_returns_int_id(self, db_path: Path) -> None:
        dao = NoticeDAO()
        nid = dao.insert(db_path, make_notice())
        assert isinstance(nid, int)
        assert nid >= 1

    def test_insert_sets_id_on_model(self, db_path: Path) -> None:
        dao = NoticeDAO()
        n = make_notice()
        assert n.id is None
        dao.insert(db_path, n)
        assert n.id is not None
        assert isinstance(n.id, int)

    def test_get_returns_same_notice(self, db_path: Path) -> None:
        dao = NoticeDAO()
        nid = dao.insert(db_path, make_notice(title="T1"))
        got = dao.get(db_path, nid)
        assert got is not None
        assert got.id == nid
        assert got.title == "T1"
        assert got.source == "国家医保局"
        assert got.region == "北京"
        assert got.publish_date == date(2025, 8, 1)

    def test_get_missing_returns_none(self, db_path: Path) -> None:
        dao = NoticeDAO()
        assert dao.get(db_path, 9999) is None

    def test_list_default_orders_desc_by_date(self, db_path: Path) -> None:
        dao = NoticeDAO()
        dao.insert(db_path, make_notice(pub="2025-01-01", title="old"))
        dao.insert(db_path, make_notice(pub="2025-09-01", title="new"))
        dao.insert(db_path, make_notice(pub="2025-05-01", title="mid"))
        items = dao.list(db_path)
        assert [n.title for n in items] == ["new", "mid", "old"]

    def test_list_filter_by_source(self, db_path: Path) -> None:
        dao = NoticeDAO()
        dao.insert(db_path, make_notice(source="国家医保局", pub="2025-01-01", title="A"))
        dao.insert(db_path, make_notice(source="省医保局", pub="2025-02-01", title="B"))
        items = dao.list(db_path, source="省医保局")
        assert [n.title for n in items] == ["B"]

    def test_list_filter_by_region(self, db_path: Path) -> None:
        dao = NoticeDAO()
        dao.insert(db_path, make_notice(region="北京", pub="2025-01-01", title="A"))
        dao.insert(db_path, make_notice(region="上海", pub="2025-02-01", title="B"))
        items = dao.list(db_path, region="上海")
        assert len(items) == 1 and items[0].title == "B"

    def test_list_filter_by_date_range(self, db_path: Path) -> None:
        dao = NoticeDAO()
        dao.insert(db_path, make_notice(pub="2024-12-01", title="A"))
        dao.insert(db_path, make_notice(pub="2025-06-01", title="B"))
        dao.insert(db_path, make_notice(pub="2025-12-01", title="C"))
        items = dao.list(db_path, since="2025-01-01", until="2025-09-30")
        assert [n.title for n in items] == ["B"]

    def test_list_limit(self, db_path: Path) -> None:
        dao = NoticeDAO()
        for i in range(5):
            dao.insert(db_path, make_notice(pub=f"2025-0{i+1}-01", title=f"T{i}"))
        items = dao.list(db_path, limit=2)
        assert len(items) == 2

    def test_list_empty_table(self, db_path: Path) -> None:
        dao = NoticeDAO()
        assert dao.list(db_path) == []

    def test_update_partial(self, db_path: Path) -> None:
        dao = NoticeDAO()
        nid = dao.insert(db_path, make_notice(title="old"))
        ok = dao.update(db_path, nid, title="new", region="上海")
        assert ok
        got = dao.get(db_path, nid)
        assert got is not None
        assert got.title == "new"
        assert got.region == "上海"
        assert got.source == "国家医保局"  # 未更新字段保留

    def test_update_no_fields_returns_false(self, db_path: Path) -> None:
        dao = NoticeDAO()
        nid = dao.insert(db_path, make_notice())
        assert dao.update(db_path, nid) is False

    def test_update_missing_returns_false(self, db_path: Path) -> None:
        dao = NoticeDAO()
        assert dao.update(db_path, 9999, title="x") is False

    def test_delete(self, db_path: Path) -> None:
        dao = NoticeDAO()
        nid = dao.insert(db_path, make_notice())
        assert dao.delete(db_path, nid) is True
        assert dao.get(db_path, nid) is None
        assert dao.delete(db_path, nid) is False

    def test_count(self, db_path: Path) -> None:
        dao = NoticeDAO()
        assert dao.count(db_path) == 0
        dao.insert(db_path, make_notice(title="A"))
        dao.insert(db_path, make_notice(title="B"))
        assert dao.count(db_path) == 2

    def test_clause_hits_roundtrip(self, db_path: Path) -> None:
        dao = NoticeDAO()
        hits = [
            ClauseHit(code="HIGH_VALUE_MATERIAL_REG-001", matched_text="高值耗材登记", confidence=0.92),
            ClauseHit(code="REPEAT_BILLING-002", matched_text="重复收费", confidence=0.81),
        ]
        nid = dao.insert(db_path, make_notice(hits=hits))
        got = dao.get(db_path, nid)
        assert got is not None
        assert len(got.clause_hits) == 2
        assert got.clause_hits[0].code == "HIGH_VALUE_MATERIAL_REG-001"
        assert got.clause_hits[0].matched_text == "高值耗材登记"
        assert abs(got.clause_hits[0].confidence - 0.92) < 1e-6


# ===========================================================================
# ClauseDAO
# ===========================================================================


class TestClauseDAO:
    def test_insert_returns_code(self, db_path: Path) -> None:
        dao = ClauseDAO()
        c = make_clause()
        out = dao.insert(db_path, c)
        assert out == c.code

    def test_insert_duplicate_raises(self, db_path: Path) -> None:
        dao = ClauseDAO()
        dao.insert(db_path, make_clause(code="X-1"))
        with pytest.raises(Exception):
            dao.insert(db_path, make_clause(code="X-1"))

    def test_get(self, db_path: Path) -> None:
        dao = ClauseDAO()
        dao.insert(db_path, make_clause(code="X-1", name="clause 1"))
        got = dao.get(db_path, "X-1")
        assert got is not None
        assert got.code == "X-1"
        assert got.name == "clause 1"
        assert got.level == ClauseLevel.NATIONAL

    def test_get_missing(self, db_path: Path) -> None:
        dao = ClauseDAO()
        assert dao.get(db_path, "NOPE") is None

    def test_list_all(self, db_path: Path) -> None:
        dao = ClauseDAO()
        dao.insert(db_path, make_clause(code="A-1"))
        dao.insert(db_path, make_clause(code="B-1"))
        items = dao.list(db_path)
        assert {c.code for c in items} == {"A-1", "B-1"}

    def test_list_filter_by_level(self, db_path: Path) -> None:
        dao = ClauseDAO()
        dao.insert(db_path, make_clause(code="A-1", level=ClauseLevel.NATIONAL))
        dao.insert(db_path, make_clause(code="B-1", level=ClauseLevel.PROVINCIAL))
        dao.insert(db_path, make_clause(code="C-1", level=ClauseLevel.MUNICIPAL))
        items = dao.list(db_path, level="provincial")
        assert [c.code for c in items] == ["B-1"]

    def test_list_filter_by_category(self, db_path: Path) -> None:
        dao = ClauseDAO()
        dao.insert(db_path, make_clause(code="A-1", category="高值耗材类"))
        dao.insert(db_path, make_clause(code="B-1", category="收费类"))
        items = dao.list(db_path, category="收费类")
        assert [c.code for c in items] == ["B-1"]

    def test_search_keyword_in_name(self, db_path: Path) -> None:
        dao = ClauseDAO()
        a = make_clause(code="A-1", name="高值耗材登记", category="耗材类")
        a.description = "登记台账"  # 隔离 description 中的无关关键词
        dao.insert(db_path, a)
        b = make_clause(code="B-1", name="特病备案", category="备案类")
        b.description = "有效期与续期"
        dao.insert(db_path, b)
        items = dao.search(db_path, "高值")
        assert [c.code for c in items] == ["A-1"]

    def test_search_keyword_in_description(self, db_path: Path) -> None:
        dao = ClauseDAO()
        c = make_clause(code="A-1", name="登记")
        c.description = "需建立台账"
        dao.insert(db_path, c)
        items = dao.search(db_path, "台账")
        assert [c.code for c in items] == ["A-1"]

    def test_search_empty_returns_all(self, db_path: Path) -> None:
        dao = ClauseDAO()
        dao.insert(db_path, make_clause(code="A-1"))
        dao.insert(db_path, make_clause(code="B-1"))
        items = dao.search(db_path, "")
        assert len(items) == 2

    def test_update_partial(self, db_path: Path) -> None:
        dao = ClauseDAO()
        dao.insert(db_path, make_clause(code="A-1", name="old", category="X类"))
        ok = dao.update(db_path, "A-1", name="new", level="provincial")
        assert ok
        got = dao.get(db_path, "A-1")
        assert got is not None
        assert got.name == "new"
        assert got.level == ClauseLevel.PROVINCIAL
        assert got.category == "X类"  # 保留

    def test_update_no_fields_returns_false(self, db_path: Path) -> None:
        dao = ClauseDAO()
        dao.insert(db_path, make_clause())
        assert dao.update(db_path, "X-1") is False

    def test_delete(self, db_path: Path) -> None:
        dao = ClauseDAO()
        dao.insert(db_path, make_clause(code="A-1"))
        assert dao.delete(db_path, "A-1") is True
        assert dao.delete(db_path, "A-1") is False

    def test_count(self, db_path: Path) -> None:
        dao = ClauseDAO()
        assert dao.count(db_path) == 0
        dao.insert(db_path, make_clause(code="A-1"))
        dao.insert(db_path, make_clause(code="B-1"))
        assert dao.count(db_path) == 2

    def test_cascade_delete_questions(self, db_path: Path) -> None:
        """删除条款 → 关联题目 + 证据点 + 进度自动级联删除。"""
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        edao = EvidenceDAO()
        pdao = ProgressDAO()

        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        edao.insert(db_path, make_evidence(question_id=qid))
        pdao.insert(db_path, make_progress(question_id=qid))

        # 验证三个子表都有数据
        assert qdao.count(db_path, clause_code="X-1") == 1
        assert len(edao.list(db_path, question_id=qid)) == 1
        assert len(pdao.list(db_path, question_id=qid)) == 1

        cdao.delete(db_path, "X-1")

        assert qdao.count(db_path, clause_code="X-1") == 0
        assert len(edao.list(db_path, question_id=qid)) == 0
        assert len(pdao.list(db_path, question_id=qid)) == 0


# ===========================================================================
# QuestionDAO
# ===========================================================================


class TestQuestionDAO:
    def test_insert_returns_id(self, db_path: Path) -> None:
        dao = QuestionDAO()
        cdao = ClauseDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = dao.insert(db_path, make_question(clause_code="X-1"))
        assert isinstance(qid, int)
        assert qid >= 1

    def test_get_roundtrip_lists(self, db_path: Path) -> None:
        dao = QuestionDAO()
        cdao = ClauseDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = dao.insert(
            db_path,
            make_question(
                clause_code="X-1",
                evidence=["E1", "E2"],
                tags=["T1", "T2"],
            ),
        )
        got = dao.get(db_path, qid)
        assert got is not None
        assert got.evidence_required == ["E1", "E2"]
        assert got.tags == ["T1", "T2"]
        assert got.priority == QuestionPriority.HIGH

    def test_get_missing(self, db_path: Path) -> None:
        dao = QuestionDAO()
        assert dao.get(db_path, 9999) is None

    def test_list_filter_by_clause(self, db_path: Path) -> None:
        dao = QuestionDAO()
        cdao = ClauseDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        cdao.insert(db_path, make_clause(code="X-2"))
        dao.insert(db_path, make_question(clause_code="X-1"))
        dao.insert(db_path, make_question(clause_code="X-1"))
        dao.insert(db_path, make_question(clause_code="X-2"))
        items = dao.list(db_path, clause_code="X-1")
        assert len(items) == 2

    def test_list_filter_by_priority(self, db_path: Path) -> None:
        dao = QuestionDAO()
        cdao = ClauseDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        dao.insert(db_path, make_question(clause_code="X-1", priority=QuestionPriority.HIGH))
        dao.insert(db_path, make_question(clause_code="X-1", priority=QuestionPriority.LOW))
        items = dao.list(db_path, priority="high")
        assert len(items) == 1

    def test_list_limit(self, db_path: Path) -> None:
        dao = QuestionDAO()
        cdao = ClauseDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        for i in range(5):
            dao.insert(db_path, make_question(clause_code="X-1", stem=f"q{i}"))
        items = dao.list(db_path, limit=3)
        assert len(items) == 3

    def test_search_by_keyword(self, db_path: Path) -> None:
        dao = QuestionDAO()
        cdao = ClauseDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        dao.insert(db_path, make_question(clause_code="X-1", stem="高值耗材登记是否完整？"))
        dao.insert(db_path, make_question(clause_code="X-1", stem="特病备案是否齐全？"))
        items = dao.search(db_path, keyword="高值")
        assert len(items) == 1
        assert "高值" in items[0].stem

    def test_search_by_keyword_in_judge(self, db_path: Path) -> None:
        dao = QuestionDAO()
        cdao = ClauseDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        dao.insert(
            db_path,
            make_question(clause_code="X-1", judge="需查看 HIS 系统截图"),
        )
        dao.insert(
            db_path,
            make_question(clause_code="X-1", judge="查看纸质台账"),
        )
        items = dao.search(db_path, keyword="HIS")
        assert len(items) == 1

    def test_search_by_tag(self, db_path: Path) -> None:
        dao = QuestionDAO()
        cdao = ClauseDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        dao.insert(db_path, make_question(clause_code="X-1", tags=["高值耗材"]))
        dao.insert(db_path, make_question(clause_code="X-1", tags=["收费"]))
        items = dao.search(db_path, tag="高值耗材")
        assert len(items) == 1

    def test_search_combined(self, db_path: Path) -> None:
        dao = QuestionDAO()
        cdao = ClauseDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        cdao.insert(db_path, make_clause(code="X-2"))
        dao.insert(
            db_path,
            make_question(
                clause_code="X-1",
                stem="高值耗材登记",
                tags=["高值耗材"],
                priority=QuestionPriority.HIGH,
            ),
        )
        dao.insert(
            db_path,
            make_question(
                clause_code="X-1",
                stem="高值耗材盘点",
                tags=["收费"],
                priority=QuestionPriority.LOW,
            ),
        )
        dao.insert(
            db_path,
            make_question(
                clause_code="X-2",
                stem="高值耗材备案",
                tags=["高值耗材"],
                priority=QuestionPriority.HIGH,
            ),
        )
        items = dao.search(
            db_path,
            keyword="高值",
            tag="高值耗材",
            priority="high",
        )
        assert len(items) == 2

    def test_update_partial(self, db_path: Path) -> None:
        dao = QuestionDAO()
        cdao = ClauseDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = dao.insert(db_path, make_question(clause_code="X-1"))
        ok = dao.update(
            db_path,
            qid,
            priority=QuestionPriority.LOW,
            tags=["新标签"],
        )
        assert ok
        got = dao.get(db_path, qid)
        assert got is not None
        assert got.priority == QuestionPriority.LOW
        assert got.tags == ["新标签"]
        assert got.stem  # 保留

    def test_delete(self, db_path: Path) -> None:
        dao = QuestionDAO()
        cdao = ClauseDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = dao.insert(db_path, make_question(clause_code="X-1"))
        assert dao.delete(db_path, qid) is True
        assert dao.delete(db_path, qid) is False

    def test_count(self, db_path: Path) -> None:
        dao = QuestionDAO()
        cdao = ClauseDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        assert dao.count(db_path) == 0
        dao.insert(db_path, make_question(clause_code="X-1"))
        dao.insert(db_path, make_question(clause_code="X-1"))
        assert dao.count(db_path) == 2
        assert dao.count(db_path, clause_code="X-1") == 2

    def test_delete_cascades_evidence_and_progress(self, db_path: Path) -> None:
        """删除题目 → evidence_points / self_check_progress 自动级联。"""
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        edao = EvidenceDAO()
        pdao = ProgressDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        edao.insert(db_path, make_evidence(question_id=qid))
        pdao.insert(db_path, make_progress(question_id=qid))

        qdao.delete(db_path, qid)

        assert edao.list(db_path, question_id=qid) == []
        assert pdao.list(db_path, question_id=qid) == []


# ===========================================================================
# EvidenceDAO
# ===========================================================================


class TestEvidenceDAO:
    def test_insert_returns_id(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        edao = EvidenceDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        eid = edao.insert(db_path, make_evidence(question_id=qid))
        assert isinstance(eid, int)
        assert eid >= 1

    def test_get(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        edao = EvidenceDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        eid = edao.insert(
            db_path,
            make_evidence(question_id=qid, name="登记台账", etype=EvidenceType.SYSTEM_LOG),
        )
        got = edao.get(db_path, eid)
        assert got is not None
        assert got.name == "登记台账"
        assert got.evidence_type == EvidenceType.SYSTEM_LOG
        assert got.question_id == qid

    def test_list_by_question(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        edao = EvidenceDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        q1 = qdao.insert(db_path, make_question(clause_code="X-1", stem="q1"))
        q2 = qdao.insert(db_path, make_question(clause_code="X-1", stem="q2"))
        edao.insert(db_path, make_evidence(question_id=q1, name="A"))
        edao.insert(db_path, make_evidence(question_id=q1, name="B"))
        edao.insert(db_path, make_evidence(question_id=q2, name="C"))
        assert len(edao.list(db_path, question_id=q1)) == 2
        assert len(edao.list(db_path, question_id=q2)) == 1

    def test_list_all(self, db_path: Path) -> None:
        edao = EvidenceDAO()
        assert edao.list(db_path) == []
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        edao.insert(db_path, make_evidence(question_id=qid))
        edao.insert(db_path, make_evidence(question_id=qid))
        assert len(edao.list(db_path)) == 2

    def test_update(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        edao = EvidenceDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        eid = edao.insert(db_path, make_evidence(question_id=qid, name="old"))
        ok = edao.update(db_path, eid, name="new", owner_role="信息科")
        assert ok
        got = edao.get(db_path, eid)
        assert got is not None
        assert got.name == "new"
        assert got.owner_role == "信息科"
        assert got.evidence_type == EvidenceType.DOCUMENT  # 保留

    def test_delete(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        edao = EvidenceDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        eid = edao.insert(db_path, make_evidence(question_id=qid))
        assert edao.delete(db_path, eid) is True
        assert edao.delete(db_path, eid) is False


# ===========================================================================
# ProgressDAO
# ===========================================================================


class TestProgressDAO:
    def test_insert_returns_id(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        pdao = ProgressDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        pid = pdao.insert(db_path, make_progress(question_id=qid))
        assert isinstance(pid, int)
        assert pid >= 1

    def test_get_roundtrip(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        pdao = ProgressDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        p = make_progress(
            question_id=qid,
            dept="医保办",
            owner="张三",
            status=ProgressStatus.IN_PROGRESS,
            risk=RiskLevel.HIGH,
            note="发现 3 例高值耗材无登记",
        )
        pid = pdao.insert(db_path, p)
        got = pdao.get(db_path, pid)
        assert got is not None
        assert got.dept == "医保办"
        assert got.owner == "张三"
        assert got.status == ProgressStatus.IN_PROGRESS
        assert got.risk_level == RiskLevel.HIGH
        assert got.note == "发现 3 例高值耗材无登记"

    def test_list_by_dept(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        pdao = ProgressDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        pdao.insert(db_path, make_progress(question_id=qid, dept="医保办"))
        pdao.insert(db_path, make_progress(question_id=qid, dept="信息科"))
        items = pdao.list_by_dept(db_path, "医保办")
        assert len(items) == 1
        assert items[0].dept == "医保办"

    def test_list_by_status(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        pdao = ProgressDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        pdao.insert(db_path, make_progress(question_id=qid, status=ProgressStatus.NOT_STARTED))
        pdao.insert(db_path, make_progress(question_id=qid, status=ProgressStatus.RISK))
        items = pdao.list_by_status(db_path, ProgressStatus.RISK)
        assert len(items) == 1
        assert items[0].status == ProgressStatus.RISK

    def test_list_by_risk(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        pdao = ProgressDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        pdao.insert(db_path, make_progress(question_id=qid, risk=RiskLevel.HIGH))
        pdao.insert(db_path, make_progress(question_id=qid, risk=RiskLevel.LOW))
        items = pdao.list(db_path, risk_level="high")
        assert len(items) == 1

    def test_list_by_question(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        pdao = ProgressDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        q1 = qdao.insert(db_path, make_question(clause_code="X-1", stem="q1"))
        q2 = qdao.insert(db_path, make_question(clause_code="X-1", stem="q2"))
        pdao.insert(db_path, make_progress(question_id=q1))
        pdao.insert(db_path, make_progress(question_id=q2))
        pdao.insert(db_path, make_progress(question_id=q2))
        items = pdao.list(db_path, question_id=q2)
        assert len(items) == 2

    def test_upsert_inserts_when_missing(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        pdao = ProgressDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        pid = pdao.upsert(
            db_path,
            make_progress(question_id=qid, dept="医保办", status=ProgressStatus.RISK),
        )
        items = pdao.list(db_path, dept="医保办")
        assert len(items) == 1
        assert items[0].status == ProgressStatus.RISK
        assert items[0].id == pid

    def test_upsert_updates_when_existing(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        pdao = ProgressDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        # 第一次插入
        pid1 = pdao.upsert(
            db_path,
            make_progress(question_id=qid, dept="医保办", status=ProgressStatus.NOT_STARTED),
        )
        # 第二次同 (question_id, dept) → 更新
        pid2 = pdao.upsert(
            db_path,
            make_progress(
                question_id=qid,
                dept="医保办",
                status=ProgressStatus.SELF_CHECKED,
                note="已自查通过",
            ),
        )
        assert pid1 == pid2
        items = pdao.list(db_path, dept="医保办")
        assert len(items) == 1
        assert items[0].status == ProgressStatus.SELF_CHECKED
        assert items[0].note == "已自查通过"

    def test_update_partial(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        pdao = ProgressDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        pid = pdao.insert(db_path, make_progress(question_id=qid, owner="张三"))
        ok = pdao.update(
            db_path,
            pid,
            status=ProgressStatus.REMEDIATED,
            risk_level=RiskLevel.LOW,
        )
        assert ok
        got = pdao.get(db_path, pid)
        assert got is not None
        assert got.status == ProgressStatus.REMEDIATED
        assert got.risk_level == RiskLevel.LOW
        assert got.owner == "张三"  # 保留

    def test_delete(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        pdao = ProgressDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        pid = pdao.insert(db_path, make_progress(question_id=qid))
        assert pdao.delete(db_path, pid) is True
        assert pdao.delete(db_path, pid) is False

    def test_list_depts(self, db_path: Path) -> None:
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        pdao = ProgressDAO()
        cdao.insert(db_path, make_clause(code="X-1"))
        qid = qdao.insert(db_path, make_question(clause_code="X-1"))
        pdao.insert(db_path, make_progress(question_id=qid, dept="医保办"))
        pdao.insert(db_path, make_progress(question_id=qid, dept="信息科"))
        pdao.insert(db_path, make_progress(question_id=qid, dept="医保办"))  # 重复
        depts = pdao.list_depts(db_path)
        # SQLite BINARY 排序按 Unicode 码点；信 (U+4FE1) < 医 (U+533B)，
        # 故 '信息科' < '医保办'
        assert depts == ["信息科", "医保办"]


# ===========================================================================
# 端到端集成（最小闭环）
# ===========================================================================


class TestEndToEnd:
    def test_full_workflow(self, db_path: Path) -> None:
        """条款 → 题目 → 证据点 → 进度，全流程贯通。"""
        cdao = ClauseDAO()
        qdao = QuestionDAO()
        edao = EvidenceDAO()
        pdao = ProgressDAO()
        ndao = NoticeDAO()

        # 1) 录入条款
        cdao.insert(db_path, make_clause(code="X-1"))
        cdao.insert(db_path, make_clause(code="X-2"))

        # 2) 录入通报
        nid = ndao.insert(db_path, make_notice(title="XX 医院被通报"))
        assert nid >= 1

        # 3) 生成题目
        q1 = qdao.insert(db_path, make_question(clause_code="X-1", stem="登记是否齐全"))
        q2 = qdao.insert(db_path, make_question(clause_code="X-1", stem="台账是否可追溯"))
        q3 = qdao.insert(db_path, make_question(clause_code="X-2", stem="备案是否有效"))

        # 4) 题目下挂证据点
        edao.insert(db_path, make_evidence(question_id=q1, name="登记台账"))
        edao.insert(db_path, make_evidence(question_id=q1, name="HIS 截图"))
        edao.insert(db_path, make_evidence(question_id=q3, name="特病备案表"))

        # 5) 分配自查进度
        pdao.insert(db_path, make_progress(question_id=q1, dept="医保办"))
        pdao.insert(db_path, make_progress(question_id=q2, dept="信息科"))
        pdao.insert(db_path, make_progress(question_id=q3, dept="医保办"))

        # 6) 检索
        assert len(qdao.list(db_path, clause_code="X-1")) == 2
        assert len(qdao.list(db_path, clause_code="X-2")) == 1
        assert len(edao.list(db_path, question_id=q1)) == 2
        assert len(pdao.list(db_path, dept="医保办")) == 2

        # 7) 全部汇总
        assert cdao.count(db_path) == 2
        assert ndao.count(db_path) == 1
        assert qdao.count(db_path) == 3
        assert len(edao.list(db_path)) == 3
        assert len(pdao.list(db_path)) == 3

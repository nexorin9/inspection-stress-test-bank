"""数据模型单元测试 — Task #3。

覆盖：
- 5 个模型（Notice / Clause / Question / Evidence / Progress）的 to_dict / from_dict 往返
- validate() 与 is_valid()
- 枚举值 coerce
- 状态流转合法性
- 日期 / 时间字符串解析
"""

from __future__ import annotations

import sys
from datetime import date, datetime
from pathlib import Path

# 把 src/ 加入 import 路径（避免依赖 pip install -e .）
SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from inspection_bank.models import (  # noqa: E402
    ClauseHit,
    ClauseLevel,
    DrillQuestion,
    EvidencePoint,
    EvidenceType,
    InspectionNotice,
    ProgressStatus,
    QuestionPriority,
    RegulationClause,
    RiskLevel,
    SelfCheckProgress,
)


# ---- InspectionNotice ----

class TestInspectionNotice:
    def test_valid_notice(self):
        n = InspectionNotice(
            source="国家医保局",
            region="江苏省",
            publish_date=date(2024, 8, 15),
            title="某院高值耗材使用登记不规范",
            content="经查，该院2024年5月部分高值耗材使用登记缺失医生签字。",
            url="https://www.nhsa.gov.cn/notice/001",
        )
        assert n.is_valid()
        assert n.validate() == []

    def test_publish_date_accepts_iso_string(self):
        n = InspectionNotice(
            source="省医保局",
            region="浙江省",
            publish_date="2024-08-15",
            title="测试",
            content="内容",
            url="https://example.com/1",
        )
        assert n.publish_date == date(2024, 8, 15)
        assert n.is_valid()

    def test_roundtrip(self):
        n = InspectionNotice(
            id=1,
            source="国家医保局",
            region="江苏省",
            publish_date=date(2024, 8, 15),
            title="某院高值耗材使用登记不规范",
            content="经查，部分高值耗材使用登记缺失医生签字。",
            url="https://www.nhsa.gov.cn/notice/001",
            clause_hits=[ClauseHit(code="HIGH_VALUE_MATERIAL_REG-001", matched_text="高值耗材使用登记", confidence=0.92)],
        )
        d = n.to_dict()
        n2 = InspectionNotice.from_dict(d)
        assert n2.id == n.id
        assert n2.title == n.title
        assert n2.publish_date == date(2024, 8, 15)
        assert n2.clause_hits[0].code == "HIGH_VALUE_MATERIAL_REG-001"
        assert n2.clause_hits[0].confidence == 0.92

    def test_invalid_url(self):
        n = InspectionNotice(
            source="x", region="y", publish_date="2024-01-01",
            title="t", content="c", url="not-a-url",
        )
        assert not n.is_valid()
        errors = n.validate()
        assert any("url" in e for e in errors)

    def test_missing_required_fields(self):
        n = InspectionNotice()
        errors = n.validate()
        assert "title 不能为空" in errors
        assert "content 不能为空" in errors
        assert any("publish_date" in e for e in errors)
        assert any("source" in e for e in errors)

    def test_publish_date_none(self):
        n = InspectionNotice.from_dict({"publish_date": None})
        assert n.publish_date is None

    def test_publish_date_iso_with_time(self):
        n = InspectionNotice.from_dict({"publish_date": "2024-09-01T12:00:00"})
        assert n.publish_date == date(2024, 9, 1)


# ---- RegulationClause ----

class TestRegulationClause:
    def test_valid(self):
        c = RegulationClause(
            code="HIGH_VALUE_MATERIAL_REG-001",
            name="高值耗材使用登记",
            category="高值耗材类",
            level=ClauseLevel.NATIONAL,
            description="高值耗材使用需有完整使用登记表",
        )
        assert c.is_valid()

    def test_level_coercion(self):
        c = RegulationClause(code="X", name="Y", level="provincial")
        assert c.level == ClauseLevel.PROVINCIAL
        c2 = RegulationClause(code="X", name="Y", level="MUNICIPAL")
        assert c2.level == ClauseLevel.MUNICIPAL
        c3 = RegulationClause(code="X", name="Y", level="unknown")
        assert c3.level == ClauseLevel.NATIONAL

    def test_roundtrip(self):
        c = RegulationClause(
            code="X-001", name="测试", category="测试类",
            level=ClauseLevel.PROVINCIAL, description="说明",
        )
        c2 = RegulationClause.from_dict(c.to_dict())
        assert c2.code == c.code
        assert c2.level == ClauseLevel.PROVINCIAL

    def test_missing_code_or_name(self):
        c = RegulationClause(code="", name="")
        errors = c.validate()
        assert "code 不能为空" in errors
        assert "name 不能为空" in errors


# ---- DrillQuestion ----

class TestDrillQuestion:
    def test_valid(self):
        q = DrillQuestion(
            clause_code="X-001",
            stem="题干",
            judge_criteria="判定标准",
            evidence_required=["证据1"],
            tags=["tag1"],
            priority=QuestionPriority.HIGH,
        )
        assert q.is_valid()

    def test_priority_coercion(self):
        q = DrillQuestion(clause_code="X", stem="s", judge_criteria="j", priority="low")
        assert q.priority == QuestionPriority.LOW
        q2 = DrillQuestion(clause_code="X", stem="s", judge_criteria="j", priority="HIGH")
        assert q2.priority == QuestionPriority.HIGH

    def test_roundtrip(self):
        q = DrillQuestion(
            id=10,
            clause_code="X-001",
            stem="题干",
            judge_criteria="判定",
            evidence_required=["e1", "e2"],
            tags=["t1"],
            priority=QuestionPriority.HIGH,
            created_at=datetime(2024, 8, 15, 10, 0, 0),
        )
        d = q.to_dict()
        q2 = DrillQuestion.from_dict(d)
        assert q2.id == 10
        assert q2.priority == QuestionPriority.HIGH
        assert q2.created_at == datetime(2024, 8, 15, 10, 0, 0)
        assert q2.evidence_required == ["e1", "e2"]

    def test_missing_evidence(self):
        q = DrillQuestion(clause_code="X", stem="s", judge_criteria="j", evidence_required=[])
        errors = q.validate()
        assert any("evidence_required" in e for e in errors)


# ---- EvidencePoint ----

class TestEvidencePoint:
    def test_valid(self):
        e = EvidencePoint(
            question_id=1, name="证据1", description="描述",
            evidence_type=EvidenceType.DOCUMENT, owner_role="医保办",
        )
        assert e.is_valid()

    def test_type_coercion(self):
        e = EvidencePoint(question_id=1, name="n", description="d", evidence_type="system_log")
        assert e.evidence_type == EvidenceType.SYSTEM_LOG
        e2 = EvidencePoint(question_id=1, name="n", description="d", evidence_type="SAMPLE")
        assert e2.evidence_type == EvidenceType.SAMPLE

    def test_roundtrip(self):
        e = EvidencePoint(
            id=1, question_id=10, name="证据", description="描述",
            evidence_type=EvidenceType.INTERVIEW, owner_role="医务科",
        )
        e2 = EvidencePoint.from_dict(e.to_dict())
        assert e2.id == 1
        assert e2.evidence_type == EvidenceType.INTERVIEW

    def test_missing_question_id(self):
        e = EvidencePoint(question_id=None, name="n", description="d")
        errors = e.validate()
        assert any("question_id" in e for e in errors)


# ---- SelfCheckProgress ----

class TestSelfCheckProgress:
    def test_valid(self):
        p = SelfCheckProgress(
            question_id=1, dept="医保办", owner="张三",
            status=ProgressStatus.IN_PROGRESS, risk_level=RiskLevel.HIGH,
        )
        assert p.is_valid()

    def test_status_coercion(self):
        p = SelfCheckProgress(question_id=1, dept="x", status="risk")
        assert p.status == ProgressStatus.RISK
        p2 = SelfCheckProgress(question_id=1, dept="x", risk_level="low")
        assert p2.risk_level == RiskLevel.LOW

    def test_iso_string_last_updated(self):
        p = SelfCheckProgress(
            question_id=1, dept="x", last_updated="2024-09-01T10:30:00",
        )
        assert p.last_updated == datetime(2024, 9, 1, 10, 30, 0)

    def test_roundtrip(self):
        p = SelfCheckProgress(
            id=1, question_id=10, dept="心内科", owner="张三",
            status=ProgressStatus.IN_PROGRESS, risk_level=RiskLevel.HIGH,
            last_updated=datetime(2024, 9, 1, 10, 30, 0),
            note="准备中",
        )
        d = p.to_dict()
        p2 = SelfCheckProgress.from_dict(d)
        assert p2.id == 1
        assert p2.status == ProgressStatus.IN_PROGRESS
        assert p2.risk_level == RiskLevel.HIGH
        assert p2.last_updated == datetime(2024, 9, 1, 10, 30, 0)
        assert p2.note == "准备中"

    def test_state_transitions(self):
        p = SelfCheckProgress(question_id=1, dept="x", status=ProgressStatus.NOT_STARTED)
        assert p.can_transition_to(ProgressStatus.IN_PROGRESS)
        assert p.can_transition_to(ProgressStatus.RISK)
        assert not p.can_transition_to(ProgressStatus.REMEDIATED)
        assert not p.can_transition_to(ProgressStatus.SELF_CHECKED)

        p2 = SelfCheckProgress(question_id=1, dept="x", status=ProgressStatus.IN_PROGRESS)
        assert p2.can_transition_to(ProgressStatus.SELF_CHECKED)
        assert p2.can_transition_to(ProgressStatus.RISK)

        p3 = SelfCheckProgress(question_id=1, dept="x", status=ProgressStatus.SELF_CHECKED)
        assert p3.can_transition_to(ProgressStatus.REMEDIATED)
        assert p3.can_transition_to(ProgressStatus.RISK)

        p4 = SelfCheckProgress(question_id=1, dept="x", status=ProgressStatus.RISK)
        assert p4.can_transition_to(ProgressStatus.REMEDIATED)
        assert p4.can_transition_to(ProgressStatus.IN_PROGRESS)
        assert not p4.can_transition_to(ProgressStatus.NOT_STARTED)

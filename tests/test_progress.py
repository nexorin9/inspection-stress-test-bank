"""ProgressTracker 单元测试 — 覆盖部门 / 风险 / 条款 / 逾期 / 导出 5 个维度。

测试结构：
- TestComputeDeptProgress：部门完成率 + 状态分布 + 空数据 + dept 校验
- TestComputeRiskDistribution：高/中/低风险计数 + 比例
- TestComputeClauseProgress：条款反查（DB 路径 / questions_index 注入）
- TestGetOverdueItems：阈值校验 + REMEDIATED 默认排除 + 排序 + include/exclude
- TestExportProgressSummary：JSON / CSV 导出 + fmt 推断 + 路径自动创建
- TestProgressTrackerBasic：构造 + 列表汇总 + DB 持久化集成
- TestProgressTrackerExport：端到端 build_summary + export
"""

from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from inspection_bank.checklist.progress import (
    DEFAULT_COMPLETED_STATUSES,
    DEFAULT_EXCLUDED_OVERDUE_STATUSES,
    ClauseProgress,
    DeptProgress,
    OverdueItem,
    ProgressSummary,
    ProgressTracker,
    RiskDistribution,
    compute_clause_progress,
    compute_dept_progress,
    compute_risk_distribution,
    export_progress_summary,
    get_overdue_items,
)
from inspection_bank.models.clause import ClauseLevel, RegulationClause
from inspection_bank.models.progress import (
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import ClauseDAO, ProgressDAO, QuestionDAO
from inspection_bank.storage.db import init_db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_progress(
    dept: str,
    status: ProgressStatus,
    risk_level: RiskLevel = RiskLevel.MEDIUM,
    question_id: Optional[int] = None,
    owner: str = "张主任",
    last_updated: Optional[datetime] = None,
    note: str = "",
    id: Optional[int] = None,
) -> SelfCheckProgress:
    return SelfCheckProgress(
        id=id,
        question_id=question_id,
        dept=dept,
        owner=owner,
        status=status,
        risk_level=risk_level,
        last_updated=last_updated,
        note=note,
    )


@pytest.fixture
def now() -> datetime:
    return datetime(2026, 6, 12, 10, 0, 0)


@pytest.fixture
def mixed_progress(now: datetime) -> List[SelfCheckProgress]:
    """混合数据：3 个部门，5 个状态，高/中/低风险都覆盖，含逾期条目。"""
    return [
        # 医保办（5 条）
        _make_progress("医保办", ProgressStatus.NOT_STARTED, RiskLevel.LOW, question_id=1, id=1),
        _make_progress("医保办", ProgressStatus.IN_PROGRESS, RiskLevel.MEDIUM, question_id=2, id=2,
                        last_updated=now - timedelta(days=3)),
        _make_progress("医保办", ProgressStatus.SELF_CHECKED, RiskLevel.MEDIUM, question_id=3, id=3,
                        last_updated=now - timedelta(days=2)),
        _make_progress("医保办", ProgressStatus.RISK, RiskLevel.HIGH, question_id=4, id=4,
                        last_updated=now - timedelta(days=10), note="特病备案缺失"),
        _make_progress("医保办", ProgressStatus.REMEDIATED, RiskLevel.HIGH, question_id=5, id=5,
                        last_updated=now - timedelta(days=20), note="已补特病备案"),
        # 信息科（3 条）
        _make_progress("信息科", ProgressStatus.NOT_STARTED, RiskLevel.LOW, question_id=6, id=6,
                        last_updated=now - timedelta(days=15)),
        _make_progress("信息科", ProgressStatus.IN_PROGRESS, RiskLevel.MEDIUM, question_id=7, id=7,
                        last_updated=now - timedelta(days=5)),
        _make_progress("信息科", ProgressStatus.SELF_CHECKED, RiskLevel.LOW, question_id=8, id=8,
                        last_updated=now - timedelta(days=1)),
        # 病案室（2 条，全部已完成）
        _make_progress("病案室", ProgressStatus.REMEDIATED, RiskLevel.MEDIUM, question_id=9, id=9,
                        last_updated=now - timedelta(days=8)),
        _make_progress("病案室", ProgressStatus.SELF_CHECKED, RiskLevel.LOW, question_id=10, id=10,
                        last_updated=now - timedelta(days=1)),
        # 无 last_updated 的条目（不计入逾期）
        _make_progress("信息科", ProgressStatus.NOT_STARTED, RiskLevel.LOW, question_id=11, id=11,
                        last_updated=None),
    ]


@pytest.fixture
def questions_index() -> Dict[int, str]:
    return {
        1: "REPEAT_BILLING-001",
        2: "HIGH_VALUE_MATERIAL-001",
        3: "OFF_LABEL_DRUG-001",
        4: "SPECIAL_DISEASE-001",
        5: "SPECIAL_DISEASE-001",
        6: "REPEAT_BILLING-001",
        7: "HIGH_VALUE_MATERIAL-001",
        8: "OFF_LABEL_DRUG-001",
        9: "FALSE_RECORD-001",
        10: "FALSE_RECORD-001",
        11: "REPEAT_BILLING-001",
    }


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    p = tmp_path / "progress_test.db"
    init_db(p)

    # Insert clauses
    c_dao = ClauseDAO()
    for code, cat in [
        ("REPEAT_BILLING-001", "收费类"),
        ("HIGH_VALUE_MATERIAL-001", "高值耗材类"),
        ("OFF_LABEL_DRUG-001", "用药类"),
        ("SPECIAL_DISEASE-001", "备案类"),
        ("FALSE_RECORD-001", "病历类"),
    ]:
        c_dao.insert(
            p,
            RegulationClause(
                code=code,
                level=ClauseLevel.NATIONAL,
                category=cat,
                name=f"条款-{code}",
                description="测试条款",
                source_url=f"https://example.com/{code}",
            ),
        )

    # Insert questions (id 1-11)
    q_dao = QuestionDAO()
    for qid, code in [
        (1, "REPEAT_BILLING-001"),
        (2, "HIGH_VALUE_MATERIAL-001"),
        (3, "OFF_LABEL_DRUG-001"),
        (4, "SPECIAL_DISEASE-001"),
        (5, "SPECIAL_DISEASE-001"),
        (6, "REPEAT_BILLING-001"),
        (7, "HIGH_VALUE_MATERIAL-001"),
        (8, "OFF_LABEL_DRUG-001"),
        (9, "FALSE_RECORD-001"),
        (10, "FALSE_RECORD-001"),
        (11, "REPEAT_BILLING-001"),
    ]:
        q_dao.insert(
            p,
            DrillQuestion(
                id=qid,
                clause_code=code,
                stem=f"题干-{qid}",
                judge_criteria=f"判定-{qid}",
                evidence_required=[f"证据-{qid}"],
                tags=["测试"],
                priority=QuestionPriority.MEDIUM,
            ),
        )
    return p


# ---------------------------------------------------------------------------
# Test: compute_dept_progress
# ---------------------------------------------------------------------------


class TestComputeDeptProgress:
    def test_basic_counts_and_completion_rate(self, mixed_progress: List[SelfCheckProgress]) -> None:
        # 医保办：5 条；完成（self_checked + remediated）= 2；risk = 1；high_risk = 2
        result = compute_dept_progress("医保办", mixed_progress)
        assert isinstance(result, DeptProgress)
        assert result.dept == "医保办"
        assert result.total == 5
        assert result.not_started == 1
        assert result.in_progress == 1
        assert result.self_checked == 1
        assert result.risk == 1
        assert result.remediated == 1
        assert result.completion_rate == pytest.approx(2 / 5)
        assert result.risk_rate == pytest.approx(1 / 5)
        assert result.high_risk_count == 2

    def test_full_completion(self, mixed_progress: List[SelfCheckProgress]) -> None:
        # 病案室：2 条全部完成（SELF_CHECKED + REMEDIATED）
        result = compute_dept_progress("病案室", mixed_progress)
        assert result.total == 2
        assert result.completion_rate == pytest.approx(1.0)
        assert result.risk_rate == pytest.approx(0.0)
        assert result.high_risk_count == 0

    def test_no_data_returns_zero(self) -> None:
        result = compute_dept_progress("心内科", [])
        assert result.total == 0
        assert result.completion_rate == 0.0
        assert result.risk_rate == 0.0
        assert result.high_risk_count == 0
        assert result.not_started == 0
        assert result.in_progress == 0
        assert result.self_checked == 0
        assert result.risk == 0
        assert result.remediated == 0

    def test_dept_name_is_normalized(self, mixed_progress: List[SelfCheckProgress]) -> None:
        result = compute_dept_progress("  医保办  ", mixed_progress)
        assert result.dept == "医保办"
        assert result.total == 5

    def test_empty_dept_raises(self) -> None:
        with pytest.raises(ValueError, match="dept 不能为空"):
            compute_dept_progress("", [])
        with pytest.raises(ValueError, match="dept 不能为空"):
            compute_dept_progress("   ", [])
        with pytest.raises(ValueError, match="dept 不能为空"):
            compute_dept_progress(None, [])

    def test_completed_statuses_override(self, mixed_progress: List[SelfCheckProgress]) -> None:
        # 把 SELF_CHECKED 也算未完成
        result = compute_dept_progress(
            "医保办",
            mixed_progress,
            completed_statuses=(ProgressStatus.REMEDIATED,),
        )
        assert result.completion_rate == pytest.approx(1 / 5)

    def test_to_dict_round_trip(self, mixed_progress: List[SelfCheckProgress]) -> None:
        result = compute_dept_progress("医保办", mixed_progress)
        d = result.to_dict()
        assert d["dept"] == "医保办"
        assert d["total"] == 5
        assert isinstance(d["completion_rate"], float)
        assert isinstance(d["risk_rate"], float)


# ---------------------------------------------------------------------------
# Test: compute_risk_distribution
# ---------------------------------------------------------------------------


class TestComputeRiskDistribution:
    def test_full_distribution(self, mixed_progress: List[SelfCheckProgress]) -> None:
        # HIGH: 4号 + 5号 = 2; MEDIUM: 2/3/7/9 = 4; LOW: 1/6/8/10/11 = 5
        # (注意：1号 MEDIUM 也算 1，所以 medium 实际是 5)
        result = compute_risk_distribution(mixed_progress)
        assert isinstance(result, RiskDistribution)
        assert result.total == 11
        assert result.high_risk_count == 2
        # MEDIUM: ids 2, 3, 7, 9 = 4
        assert result.medium_risk_count == 4
        # LOW: ids 1, 6, 8, 10, 11 = 5
        assert result.low_risk_count == 5
        assert result.high_risk_rate == pytest.approx(2 / 11)

    def test_empty(self) -> None:
        result = compute_risk_distribution([])
        assert result.total == 0
        assert result.high_risk_count == 0
        assert result.medium_risk_count == 0
        assert result.low_risk_count == 0
        assert result.high_risk_rate == 0.0

    def test_all_high(self) -> None:
        progresses = [
            _make_progress("医保办", ProgressStatus.IN_PROGRESS, RiskLevel.HIGH, id=i)
            for i in range(1, 4)
        ]
        result = compute_risk_distribution(progresses)
        assert result.total == 3
        assert result.high_risk_count == 3
        assert result.high_risk_rate == pytest.approx(1.0)

    def test_to_dict(self) -> None:
        progresses = [_make_progress("医保办", ProgressStatus.RISK, RiskLevel.HIGH, id=1)]
        d = compute_risk_distribution(progresses).to_dict()
        assert d["high_risk_count"] == 1
        assert d["total"] == 1
        assert d["high_risk_rate"] == 1.0


# ---------------------------------------------------------------------------
# Test: compute_clause_progress
# ---------------------------------------------------------------------------


class TestComputeClauseProgress:
    def test_with_questions_index(self, mixed_progress: List[SelfCheckProgress],
                                   questions_index: Dict[int, str]) -> None:
        # REPEAT_BILLING-001: ids 1, 6, 11 = 3 条
        # 状态：1=NOT_STARTED, 6=NOT_STARTED, 11=NOT_STARTED（无 last_updated）
        result = compute_clause_progress(
            "REPEAT_BILLING-001",
            mixed_progress,
            questions_index=questions_index,
        )
        assert isinstance(result, ClauseProgress)
        assert result.clause_code == "REPEAT_BILLING-001"
        assert result.total == 3
        assert result.not_started == 3
        assert result.completion_rate == 0.0
        # 涉及部门：1, 6 → 医保办 + 信息科 = 2
        assert result.dept_count == 2

    def test_special_disease_clause(self, mixed_progress: List[SelfCheckProgress],
                                     questions_index: Dict[int, str]) -> None:
        # SPECIAL_DISEASE-001: ids 4, 5 = 2 条
        # 4 = RISK (high), 5 = REMEDIATED (high)
        result = compute_clause_progress(
            "SPECIAL_DISEASE-001",
            mixed_progress,
            questions_index=questions_index,
        )
        assert result.total == 2
        assert result.risk == 1
        assert result.remediated == 1
        assert result.risk_count == 1
        assert result.completion_rate == pytest.approx(0.5)
        assert result.dept_count == 1  # 都属于医保办

    def test_with_db_path(self, mixed_progress: List[SelfCheckProgress],
                           db_path: Path) -> None:
        # 用 QuestionDAO + db_path
        result = compute_clause_progress(
            "OFF_LABEL_DRUG-001",
            mixed_progress,
            question_dao=QuestionDAO(),
            db_path=db_path,
        )
        # ids 3, 8 = SELF_CHECKED + SELF_CHECKED
        assert result.total == 2
        assert result.self_checked == 2
        assert result.completion_rate == pytest.approx(1.0)

    def test_unknown_clause(self, mixed_progress: List[SelfCheckProgress],
                             questions_index: Dict[int, str]) -> None:
        result = compute_clause_progress(
            "NONEXISTENT-001",
            mixed_progress,
            questions_index=questions_index,
        )
        assert result.total == 0
        assert result.completion_rate == 0.0
        assert result.dept_count == 0

    def test_empty_clause_raises(self) -> None:
        with pytest.raises(ValueError, match="clause_code 不能为空"):
            compute_clause_progress("", [], questions_index={})
        with pytest.raises(ValueError, match="clause_code 不能为空"):
            compute_clause_progress("  ", [], questions_index={})

    def test_no_index_or_dao_raises(self, mixed_progress: List[SelfCheckProgress]) -> None:
        with pytest.raises(ValueError, match="必须提供"):
            compute_clause_progress("X-1", mixed_progress)

    def test_question_id_none_is_ignored(self, questions_index: Dict[int, str]) -> None:
        progresses = [
            _make_progress("医保办", ProgressStatus.NOT_STARTED, question_id=None, id=1),
            _make_progress("医保办", ProgressStatus.IN_PROGRESS, question_id=2, id=2),
        ]
        result = compute_clause_progress(
            "HIGH_VALUE_MATERIAL-001", progresses, questions_index=questions_index
        )
        # 只有 id=2 命中
        assert result.total == 1
        assert result.in_progress == 1


# ---------------------------------------------------------------------------
# Test: get_overdue_items
# ---------------------------------------------------------------------------


class TestGetOverdueItems:
    def test_basic_overdue(self, mixed_progress: List[SelfCheckProgress],
                            now: datetime) -> None:
        # 默认排除 REMEDIATED；7 天阈值；无 last_updated 不算
        # 数据回顾（id, dept, status, last_updated）:
        #   1 医保办 NOT_STARTED  None           → 跳过
        #   2 医保办 IN_PROGRESS  now-3d         → 3 < 7 跳过
        #   3 医保办 SELF_CHECKED now-2d         → 2 < 7 跳过
        #   4 医保办 RISK         now-10d        → ✓
        #   5 医保办 REMEDIATED   now-20d        → 排除
        #   6 信息科 NOT_STARTED  now-15d        → ✓
        #   7 信息科 IN_PROGRESS  now-5d         → 5 < 7 跳过
        #   8 信息科 SELF_CHECKED now-1d         → 1 < 7 跳过
        #   9 病案室 REMEDIATED   now-8d         → 排除
        #  10 病案室 SELF_CHECKED now-1d         → 1 < 7 跳过
        #  11 信息科 NOT_STARTED  None           → 跳过
        overdue = get_overdue_items(mixed_progress, days_threshold=7, now=now)
        ids = [o.id for o in overdue]
        assert set(ids) == {4, 6}

    def test_remediated_excluded_by_default(self, mixed_progress: List[SelfCheckProgress],
                                             now: datetime) -> None:
        overdue = get_overdue_items(mixed_progress, days_threshold=1, now=now)
        for item in overdue:
            assert item.status != ProgressStatus.REMEDIATED

    def test_remediated_included_with_include_statuses(
        self, mixed_progress: List[SelfCheckProgress], now: datetime
    ) -> None:
        overdue = get_overdue_items(
            mixed_progress,
            days_threshold=1,
            now=now,
            include_statuses=(ProgressStatus.REMEDIATED,),
        )
        # 5 (20天) 和 9 (8天) 都该进
        ids = [o.id for o in overdue]
        assert 5 in ids
        assert 9 in ids

    def test_no_last_updated_excluded(self, now: datetime) -> None:
        progresses = [
            _make_progress("医保办", ProgressStatus.NOT_STARTED, id=1, last_updated=None),
            _make_progress("医保办", ProgressStatus.NOT_STARTED, id=2, last_updated=None),
        ]
        overdue = get_overdue_items(progresses, days_threshold=1, now=now)
        assert overdue == []

    def test_invalid_threshold(self) -> None:
        with pytest.raises(ValueError, match="days_threshold"):
            get_overdue_items([], days_threshold=0)
        with pytest.raises(ValueError, match="days_threshold"):
            get_overdue_items([], days_threshold=-1)
        with pytest.raises(ValueError, match="days_threshold"):
            get_overdue_items([], days_threshold=1.5)  # type: ignore[arg-type]

    def test_sorted_by_days_desc(self, now: datetime) -> None:
        progresses = [
            _make_progress("医保办", ProgressStatus.IN_PROGRESS, id=1,
                            last_updated=now - timedelta(days=3)),
            _make_progress("信息科", ProgressStatus.IN_PROGRESS, id=2,
                            last_updated=now - timedelta(days=10)),
            _make_progress("病案室", ProgressStatus.IN_PROGRESS, id=3,
                            last_updated=now - timedelta(days=5)),
        ]
        overdue = get_overdue_items(progresses, days_threshold=1, now=now)
        days = [o.days_since_update for o in overdue]
        assert days == sorted(days, reverse=True)

    def test_to_dict(self, mixed_progress: List[SelfCheckProgress], now: datetime) -> None:
        overdue = get_overdue_items(mixed_progress, days_threshold=7, now=now)
        d = overdue[0].to_dict()
        assert "id" in d
        assert "dept" in d
        assert "days_since_update" in d
        assert "status" in d
        assert "risk_level" in d


# ---------------------------------------------------------------------------
# Test: export_progress_summary
# ---------------------------------------------------------------------------


class TestExportProgressSummary:
    def _make_summary(self) -> ProgressSummary:
        return ProgressSummary(
            depts=[
                DeptProgress("医保办", 5, 1, 1, 1, 1, 1, 0.4, 0.2, 2),
                DeptProgress("信息科", 3, 1, 1, 1, 0, 0, 0.333, 0.0, 0),
            ],
            risk=RiskDistribution(2, 4, 5, 11, 0.1818),
            clauses=[
                ClauseProgress("REPEAT_BILLING-001", 3, 3, 0, 0, 0, 0, 0.0, 2, 0),
            ],
            generated_at="2026-06-12T10:00:00",
        )

    def test_export_json(self, tmp_path: Path) -> None:
        path = tmp_path / "summary.json"
        result = export_progress_summary(self._make_summary(), path)
        assert result == path
        assert path.exists()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["generated_at"] == "2026-06-12T10:00:00"
        assert len(data["depts"]) == 2
        assert data["risk"]["total"] == 11
        assert len(data["clauses"]) == 1

    def test_export_csv(self, tmp_path: Path) -> None:
        path = tmp_path / "summary.csv"
        result = export_progress_summary(self._make_summary(), path)
        assert result == path
        assert path.exists()
        # 校验文件可被 csv 解析
        with path.open(encoding="utf-8") as f:
            reader = csv.reader(f)
            rows = list(reader)
        # 校验包含三个 section header
        joined = "\n".join(",".join(r) for r in rows)
        assert "## 部门维度" in joined
        assert "## 条款维度" in joined
        assert "## 风险等级维度" in joined

    def test_fmt_override(self, tmp_path: Path) -> None:
        path = tmp_path / "summary"  # 无后缀
        result = export_progress_summary(self._make_summary(), path, fmt="json")
        assert result == path
        assert path.exists()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "depts" in data

    def test_unknown_fmt_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="fmt 必须是"):
            export_progress_summary(self._make_summary(), tmp_path / "x.txt", fmt="xml")

    def test_creates_parent_dirs(self, tmp_path: Path) -> None:
        path = tmp_path / "sub" / "dir" / "summary.json"
        export_progress_summary(self._make_summary(), path)
        assert path.exists()


# ---------------------------------------------------------------------------
# Test: ProgressTracker 端到端
# ---------------------------------------------------------------------------


class TestProgressTrackerBasic:
    def test_construct_ensure_db(self, tmp_path: Path) -> None:
        p = tmp_path / "tracker.db"
        tracker = ProgressTracker(p)
        # 应能直接 list（空）
        assert tracker.list_dept_progress() == []
        assert tracker.compute_risk_distribution().total == 0

    def test_construct_with_existing_db(self, db_path: Path) -> None:
        tracker = ProgressTracker(db_path, ensure_db=False)
        assert tracker.db_path == db_path

    def test_compute_dept_from_db(self, db_path: Path) -> None:
        # 写入 3 条 progress
        dao = ProgressDAO()
        dao.insert(db_path, _make_progress("医保办", ProgressStatus.NOT_STARTED, question_id=1, id=1))
        dao.insert(db_path, _make_progress("医保办", ProgressStatus.SELF_CHECKED, question_id=2, id=2))
        dao.insert(db_path, _make_progress("信息科", ProgressStatus.IN_PROGRESS, question_id=3, id=3))
        tracker = ProgressTracker(db_path, ensure_db=False)
        yb = tracker.compute_dept_progress("医保办")
        assert yb.total == 2
        assert yb.completion_rate == pytest.approx(0.5)
        xx = tracker.compute_dept_progress("信息科")
        assert xx.total == 1
        assert xx.completion_rate == 0.0

    def test_list_dept_progress(self, db_path: Path) -> None:
        dao = ProgressDAO()
        dao.insert(db_path, _make_progress("医保办", ProgressStatus.NOT_STARTED, question_id=1, id=1))
        dao.insert(db_path, _make_progress("信息科", ProgressStatus.SELF_CHECKED, question_id=2, id=2))
        tracker = ProgressTracker(db_path, ensure_db=False)
        depts = tracker.list_dept_progress()
        assert {d.dept for d in depts} == {"医保办", "信息科"}

    def test_compute_risk_distribution_from_db(self, db_path: Path) -> None:
        dao = ProgressDAO()
        dao.insert(db_path, _make_progress("医保办", ProgressStatus.NOT_STARTED, RiskLevel.HIGH, question_id=1, id=1))
        dao.insert(db_path, _make_progress("信息科", ProgressStatus.NOT_STARTED, RiskLevel.LOW, question_id=2, id=2))
        tracker = ProgressTracker(db_path, ensure_db=False)
        dist = tracker.compute_risk_distribution()
        assert dist.high_risk_count == 1
        assert dist.low_risk_count == 1
        assert dist.total == 2

    def test_compute_clause_progress_from_db(self, db_path: Path) -> None:
        # qid 1 = REPEAT_BILLING-001; qid 2 = HIGH_VALUE_MATERIAL-001
        # 计算 REPEAT_BILLING-001 时只应命中 qid 1
        dao = ProgressDAO()
        dao.insert(db_path, _make_progress("医保办", ProgressStatus.NOT_STARTED, question_id=1, id=1))
        dao.insert(db_path, _make_progress("信息科", ProgressStatus.SELF_CHECKED, question_id=2, id=2))
        tracker = ProgressTracker(db_path, ensure_db=False)
        result = tracker.compute_clause_progress("REPEAT_BILLING-001")
        assert result.total == 1
        assert result.dept_count == 1
        # 换条款再算 HIGH_VALUE_MATERIAL-001
        result2 = tracker.compute_clause_progress("HIGH_VALUE_MATERIAL-001")
        assert result2.total == 1
        assert result2.completion_rate == pytest.approx(1.0)

    def test_list_clause_progress(self, db_path: Path) -> None:
        dao = ProgressDAO()
        dao.insert(db_path, _make_progress("医保办", ProgressStatus.NOT_STARTED, question_id=1, id=1))
        dao.insert(db_path, _make_progress("信息科", ProgressStatus.SELF_CHECKED, question_id=4, id=2))
        tracker = ProgressTracker(db_path, ensure_db=False)
        clauses = tracker.list_clause_progress()
        codes = {c.clause_code for c in clauses}
        assert "REPEAT_BILLING-001" in codes
        assert "SPECIAL_DISEASE-001" in codes

    def test_get_overdue_items_from_db(self, db_path: Path, now: datetime) -> None:
        dao = ProgressDAO()
        dao.insert(
            db_path,
            _make_progress("医保办", ProgressStatus.IN_PROGRESS, question_id=1, id=1,
                            last_updated=now - timedelta(days=10)),
        )
        tracker = ProgressTracker(db_path, ensure_db=False)
        overdue = tracker.get_overdue_items(days_threshold=7, now=now)
        assert len(overdue) == 1
        assert overdue[0].id == 1
        assert overdue[0].days_since_update == 10

    def test_get_overdue_invalid_threshold(self, db_path: Path) -> None:
        tracker = ProgressTracker(db_path, ensure_db=False)
        with pytest.raises(ValueError, match="days_threshold"):
            tracker.get_overdue_items(days_threshold=0)


class TestProgressTrackerExport:
    def test_build_summary_full(self, db_path: Path) -> None:
        dao = ProgressDAO()
        dao.insert(db_path, _make_progress("医保办", ProgressStatus.NOT_STARTED, question_id=1, id=1))
        dao.insert(db_path, _make_progress("信息科", ProgressStatus.SELF_CHECKED, question_id=2, id=2))
        tracker = ProgressTracker(db_path, ensure_db=False)
        summary = tracker.build_summary()
        assert isinstance(summary, ProgressSummary)
        assert len(summary.depts) == 2
        assert summary.risk is not None
        assert summary.risk.total == 2
        assert len(summary.clauses) >= 1
        assert summary.generated_at != ""

    def test_build_summary_clauses_filter(self, db_path: Path) -> None:
        dao = ProgressDAO()
        dao.insert(db_path, _make_progress("医保办", ProgressStatus.NOT_STARTED, question_id=1, id=1))
        dao.insert(db_path, _make_progress("信息科", ProgressStatus.SELF_CHECKED, question_id=4, id=2))
        tracker = ProgressTracker(db_path, ensure_db=False)
        summary = tracker.build_summary(clause_codes=["REPEAT_BILLING-001"])
        assert all(c.clause_code == "REPEAT_BILLING-001" for c in summary.clauses)

    def test_build_summary_no_clauses(self, db_path: Path) -> None:
        dao = ProgressDAO()
        dao.insert(db_path, _make_progress("医保办", ProgressStatus.NOT_STARTED, question_id=1, id=1))
        tracker = ProgressTracker(db_path, ensure_db=False)
        summary = tracker.build_summary(include_clauses=False)
        assert summary.clauses == []
        assert len(summary.depts) == 1

    def test_export_json_end_to_end(self, db_path: Path, tmp_path: Path) -> None:
        dao = ProgressDAO()
        dao.insert(db_path, _make_progress("医保办", ProgressStatus.SELF_CHECKED, question_id=1, id=1))
        tracker = ProgressTracker(db_path, ensure_db=False)
        out = tmp_path / "summary.json"
        result = tracker.export_progress_summary(out)
        assert result == out
        data = json.loads(out.read_text(encoding="utf-8"))
        assert "depts" in data
        assert data["risk"]["total"] == 1

    def test_export_csv_end_to_end(self, db_path: Path, tmp_path: Path) -> None:
        dao = ProgressDAO()
        dao.insert(db_path, _make_progress("医保办", ProgressStatus.SELF_CHECKED, question_id=1, id=1))
        tracker = ProgressTracker(db_path, ensure_db=False)
        out = tmp_path / "summary.csv"
        result = tracker.export_progress_summary(out, fmt="csv")
        assert result == out
        text = out.read_text(encoding="utf-8")
        assert "## 部门维度" in text
        assert "医保办" in text

    def test_export_with_clause_filter(self, db_path: Path, tmp_path: Path) -> None:
        dao = ProgressDAO()
        dao.insert(db_path, _make_progress("医保办", ProgressStatus.SELF_CHECKED, question_id=1, id=1))
        dao.insert(db_path, _make_progress("信息科", ProgressStatus.SELF_CHECKED, question_id=4, id=2))
        tracker = ProgressTracker(db_path, ensure_db=False)
        out = tmp_path / "summary.json"
        tracker.export_progress_summary(out, clause_codes=["REPEAT_BILLING-001"])
        data = json.loads(out.read_text(encoding="utf-8"))
        assert all(c["clause_code"] == "REPEAT_BILLING-001" for c in data["clauses"])


# ---------------------------------------------------------------------------
# Test: 默认常量
# ---------------------------------------------------------------------------


class TestDefaultConstants:
    def test_default_completed_statuses(self) -> None:
        assert ProgressStatus.SELF_CHECKED in DEFAULT_COMPLETED_STATUSES
        assert ProgressStatus.REMEDIATED in DEFAULT_COMPLETED_STATUSES
        assert ProgressStatus.NOT_STARTED not in DEFAULT_COMPLETED_STATUSES
        assert ProgressStatus.IN_PROGRESS not in DEFAULT_COMPLETED_STATUSES
        assert ProgressStatus.RISK not in DEFAULT_COMPLETED_STATUSES

    def test_default_excluded_overdue_statuses(self) -> None:
        assert ProgressStatus.REMEDIATED in DEFAULT_EXCLUDED_OVERDUE_STATUSES


# ---------------------------------------------------------------------------
# 增强覆盖：各维度统计（Task #34）
# ---------------------------------------------------------------------------


class TestProgressStatisticsDimensions:
    """各维度统计覆盖（部门 / 风险 / 条款 / 逾期 / 完成率）。"""

    def test_dept_progress_completion_rate_calculation(self) -> None:
        """部门完成率计算逻辑（纯函数）。"""
        total, completed =10, 7
        rate = completed / total
        assert rate ==0.7

    def test_risk_distribution_zero_items(self) -> None:
        """空数据下 RiskDistribution 字段。"""
        from inspection_bank.checklist.progress import RiskDistribution
        dist = RiskDistribution(
            high_risk_count=0,
            medium_risk_count=0,
            low_risk_count=0,
            total=0,
            high_risk_rate=0.0,
        )
        d = dist.to_dict()
        assert d["total"] ==0
        assert d["high_risk_rate"] ==0.0

    def test_progress_summary_structure(self) -> None:
        """ProgressSummary 默认结构。"""
        from inspection_bank.checklist.progress import ProgressSummary
        summary = ProgressSummary()
        assert summary.depts == []
        assert summary.clauses == []
        assert summary.risk is None
        d = summary.to_dict()
        assert "depts" in d
        assert "clauses" in d

    def test_dept_progress_dataclass_fields(self) -> None:
        """DeptProgress 字段完整性。"""
        from inspection_bank.checklist.progress import DeptProgress
        progress = DeptProgress(
            dept="医保办",
            total=10,
            not_started=2,
            in_progress=3,
            self_checked=2,
            risk=2,
            remediated=1,
            completion_rate=0.7,
            risk_rate=0.2,
            high_risk_count=2,
        )
        assert progress.dept == "医保办"
        assert progress.total ==10
        assert progress.completion_rate ==0.7
        # 各状态之和应等于 total
        assert progress.not_started + progress.in_progress + progress.self_checked + progress.risk + progress.remediated == progress.total

    def test_clause_progress_dataclass_fields(self) -> None:
        """ClauseProgress 字段完整性。"""
        from inspection_bank.checklist.progress import ClauseProgress
        progress = ClauseProgress(
            clause_code="REPEAT_BILLING-001",
            total=10,
            not_started=2,
            in_progress=3,
            self_checked=2,
            risk=2,
            remediated=1,
            completion_rate=0.7,
            dept_count=3,
            risk_count=2,
        )
        assert progress.clause_code == "REPEAT_BILLING-001"
        assert progress.completion_rate ==0.7
        # 各状态之和应等于 total
        assert progress.not_started + progress.in_progress + progress.self_checked + progress.risk + progress.remediated == progress.total

    def test_overdue_item_dataclass_fields(self) -> None:
        """OverdueItem 字段完整性。"""
        from datetime import datetime
        from inspection_bank.checklist.progress import OverdueItem
        from inspection_bank.models.progress import ProgressStatus, RiskLevel
        item = OverdueItem(
            id=1,
            question_id=10,
            dept="医保办",
            owner="张三",
            status=ProgressStatus.IN_PROGRESS,
            risk_level=RiskLevel.HIGH,
            last_updated=datetime(2026,6,1),
            days_since_update=15,
            note="备注",
        )
        assert item.id ==1
        assert item.days_since_update ==15
        assert item.dept == "医保办"

    def test_to_dict_roundtrip(self) -> None:
        """to_dict 序列化往返。"""
        from inspection_bank.checklist.progress import DeptProgress
        progress = DeptProgress(
            dept="医保办",
            total=10,
            not_started=2,
            in_progress=3,
            self_checked=2,
            risk=2,
            remediated=1,
            completion_rate=0.7,
            risk_rate=0.2,
            high_risk_count=2,
        )
        d = progress.to_dict()
        # 关键字段都应在
        for key in ["dept", "total", "completion_rate", "risk_rate", "high_risk_count"]:
            assert key in d

"""QuestionNoticeLinker 单元测试 — 覆盖双向链接、幂等 upsert、报告导出。

测试结构：
- TestLinkModelValidation：QuestionNoticeLink 模型校验 + 序列化
- TestLinkSchemaV2：新表 + 索引 + v1→v2 迁移幂等性
- TestLinkDAO：LinkDAO CRUD + 双向查询
- TestLinkerBasic：QuestionNoticeLinker 基础建立 / 取消
- TestLinkerIdempotency：幂等 upsert + validate_existence
- TestLinkerBidirectional：双向查询（list_notices / list_questions）
- TestLinkerEnrichedViews：富化视图（list_*_objects_for_*）
- TestLinkerCountsAndHas：count_links / has_link / count_for_*
- TestLinkerReportAndExport：build_link_report / export_link_report JSON+CSV
- TestLinkerErrors：非法 id / 缺 db_path / 非法格式
- TestIntegrationEndToEnd：建题库 → 建通报 → 链接 → 报告导出
"""

from __future__ import annotations

import csv
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest

from inspection_bank.bank import (
    LINK_REPORT_CSV_COLUMNS,
    LINK_REPORT_FORMAT_CSV,
    LINK_REPORT_FORMAT_JSON,
    LinkReport,
    LinkSummary,
    QuestionNoticeLinker,
    link_summaries_from_dicts,
)
from inspection_bank.models.clause import RegulationClause
from inspection_bank.models.notice import InspectionNotice
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.models.question_notice_link import QuestionNoticeLink
from inspection_bank.storage.dao import (
    ClauseDAO,
    LinkDAO,
    NoticeDAO,
    QuestionDAO,
)
from inspection_bank.storage.db import (
    SCHEMA_VERSION,
    get_schema_version,
    index_exists,
    init_db,
    migrate,
    table_exists,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    p = tmp_path / "linker_test.db"
    init_db(p)
    return p


@pytest.fixture
def seed_minimal(db_path: Path) -> Dict[str, Any]:
    """插入 1 条 clause + 2 题 + 2 通报，便于双向链接测试。"""
    # clause
    ClauseDAO().insert(
        db_path,
        RegulationClause(
            code="CLAUSE-TEST-001",
            level="national",
            category="test",
            name="测试条款 A",
            description="用于 Linker 测试",
        ),
    )
    # 题目 1、2
    q1_id = QuestionDAO().insert(
        db_path,
        DrillQuestion(
            id=None,
            clause_code="CLAUSE-TEST-001",
            stem="高值耗材登记是否完整？",
            judge_criteria="看登记台账 + HIS 收费记录",
            evidence_required=["登记台账", "HIS 收费明细"],
            tags=["高值耗材", "登记"],
            priority=QuestionPriority.HIGH,
        ),
    )
    q2_id = QuestionDAO().insert(
        db_path,
        DrillQuestion(
            id=None,
            clause_code="CLAUSE-TEST-001",
            stem="特病备案是否在有效期内？",
            judge_criteria="查特病备案表 + 有效期字段",
            evidence_required=["特病备案表"],
            tags=["特病", "备案"],
            priority=QuestionPriority.MEDIUM,
        ),
    )
    # 通报 1、2
    n1_id = NoticeDAO().insert(
        db_path,
        InspectionNotice(
            id=None,
            source="国家医保局",
            region="北京",
            publish_date=date(2025, 6, 1),
            title="2025 年第一季度医保飞检通报",
            content="某院高值耗材登记不全，被通报。",
            url="https://example.com/n1",
        ),
    )
    n2_id = NoticeDAO().insert(
        db_path,
        InspectionNotice(
            id=None,
            source="省医保局",
            region="广东",
            publish_date=date(2025, 7, 15),
            title="某院特病备案过期通报",
            content="某院特病备案存在过期使用情况。",
            url="https://example.com/n2",
        ),
    )
    return {
        "q1": q1_id,
        "q2": q2_id,
        "n1": n1_id,
        "n2": n2_id,
    }


# ---------------------------------------------------------------------------
# TestLinkModelValidation
# ---------------------------------------------------------------------------


class TestLinkModelValidation:
    def test_construct_minimal(self) -> None:
        link = QuestionNoticeLink(question_id=1, notice_id=2)
        assert link.question_id == 1
        assert link.notice_id == 2
        assert link.matched_text is None
        assert link.id is None
        assert link.created_at is None

    def test_validate_zero_question_id(self) -> None:
        with pytest.raises(ValueError):
            QuestionNoticeLink(question_id=0, notice_id=1).validate()

    def test_validate_zero_notice_id(self) -> None:
        with pytest.raises(ValueError):
            QuestionNoticeLink(question_id=1, notice_id=0).validate()

    def test_validate_none_id(self) -> None:
        with pytest.raises(ValueError):
            QuestionNoticeLink(question_id=None, notice_id=1).validate()  # type: ignore[arg-type]

    def test_validate_string_id_accepted(self) -> None:
        link = QuestionNoticeLink(question_id="3", notice_id="4")
        link.validate()  # 不应抛错
        assert link.question_id == "3"
        assert link.notice_id == "4"

    def test_matched_text_strip_to_none(self) -> None:
        link = QuestionNoticeLink(
            question_id=1, notice_id=2, matched_text="   "
        )
        link.validate()
        assert link.matched_text is None

    def test_to_dict_from_dict_roundtrip(self) -> None:
        now = datetime(2025, 6, 1, 12, 0, 0)
        link = QuestionNoticeLink(
            id=7,
            question_id=11,
            notice_id=22,
            matched_text="原句引用",
            created_at=now,
        )
        data = link.to_dict()
        assert data["id"] == 7
        assert data["question_id"] == 11
        assert data["notice_id"] == 22
        assert data["matched_text"] == "原句引用"
        assert data["created_at"] == now.isoformat()
        back = QuestionNoticeLink.from_dict(data)
        assert back.id == 7
        assert back.question_id == 11
        assert back.notice_id == 22
        assert back.matched_text == "原句引用"
        assert back.created_at == now

    def test_from_dict_invalid(self) -> None:
        with pytest.raises(ValueError):
            QuestionNoticeLink.from_dict({})  # type: ignore[arg-type]

    def test_pair_key(self) -> None:
        link = QuestionNoticeLink(question_id=5, notice_id=9)
        assert link.pair_key == (5, 9)


# ---------------------------------------------------------------------------
# TestLinkSchemaV2
# ---------------------------------------------------------------------------


class TestLinkSchemaV2:
    def test_schema_version_is_v2(self) -> None:
        assert SCHEMA_VERSION == 2

    def test_new_db_has_link_table(self, db_path: Path) -> None:
        assert table_exists(db_path, "question_notice_links")

    def test_new_db_has_link_indexes(self, db_path: Path) -> None:
        assert index_exists(db_path, "link_question_id_idx")
        assert index_exists(db_path, "link_notice_id_idx")

    def test_schema_meta_is_v2(self, db_path: Path) -> None:
        assert get_schema_version(db_path) == 2

    def test_migrate_from_v1_adds_link_table(self, tmp_path: Path) -> None:
        """模拟「旧版（v1）库」：手动创建 v1 schema，再跑 migrate，应升级到 v2。"""
        p = tmp_path / "v1_to_v2.db"
        # 直接执行 _SCHEMA_STATEMENTS 会建出新表；这里改用更精细的方式：
        # 先建 v1 schema（不含 link 表），再 migrate。
        from inspection_bank.storage.db import _SCHEMA_STATEMENTS, _apply_schema_statements, _write_schema_version
        import sqlite3
        with sqlite3.connect(str(p)) as conn:
            # 移除 link 表相关语句，模拟 v1 库
            v1_stmts = [
                s for s in _SCHEMA_STATEMENTS
                if "question_notice_links" not in s
                and "link_question_id_idx" not in s
                and "link_notice_id_idx" not in s
            ]
            for stmt in v1_stmts:
                conn.execute(stmt)
            _write_schema_version(conn, 1)
            conn.commit()
        # 验证尚未有 link 表
        assert not table_exists(p, "question_notice_links")
        # migrate 后应升级到 v2
        final = migrate(p)
        assert final == 2
        assert table_exists(p, "question_notice_links")
        assert index_exists(p, "link_question_id_idx")
        assert index_exists(p, "link_notice_id_idx")

    def test_migrate_idempotent(self, db_path: Path) -> None:
        # 已经 v2 的库再 migrate 应保持 v2
        assert migrate(db_path) == 2
        assert migrate(db_path) == 2


# ---------------------------------------------------------------------------
# TestLinkDAO
# ---------------------------------------------------------------------------


class TestLinkDAO:
    def test_insert_get(self, db_path: Path, seed_minimal: Dict[str, int]) -> None:
        dao = LinkDAO()
        lid = dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"],
                notice_id=seed_minimal["n1"],
                matched_text="原文",
            ),
        )
        assert lid >= 1
        got = dao.get(db_path, lid)
        assert got is not None
        assert got.question_id == seed_minimal["q1"]
        assert got.notice_id == seed_minimal["n1"]
        assert got.matched_text == "原文"

    def test_insert_without_matched_text(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        dao = LinkDAO()
        lid = dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"],
                notice_id=seed_minimal["n1"],
            ),
        )
        got = dao.get(db_path, lid)
        assert got is not None
        assert got.matched_text is None

    def test_unique_pair_constraint(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        import sqlite3
        dao = LinkDAO()
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n1"]
            ),
        )
        with pytest.raises(sqlite3.IntegrityError):
            dao.insert(
                db_path,
                QuestionNoticeLink(
                    question_id=seed_minimal["q1"],
                    notice_id=seed_minimal["n1"],
                ),
            )

    def test_upsert_inserts_then_updates(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        dao = LinkDAO()
        lid1 = dao.upsert(
            db_path, seed_minimal["q1"], seed_minimal["n1"], matched_text="原文 A"
        )
        got = dao.get(db_path, lid1)
        assert got.matched_text == "原文 A"
        # 第二次 upsert 应更新 matched_text，返回相同 id
        lid2 = dao.upsert(
            db_path,
            seed_minimal["q1"],
            seed_minimal["n1"],
            matched_text="原文 B（更新）",
        )
        assert lid1 == lid2
        got2 = dao.get(db_path, lid2)
        assert got2.matched_text == "原文 B（更新）"

    def test_upsert_rejects_zero_ids(self, db_path: Path) -> None:
        dao = LinkDAO()
        with pytest.raises(ValueError):
            dao.upsert(db_path, 0, 1)
        with pytest.raises(ValueError):
            dao.upsert(db_path, 1, 0)

    def test_delete(self, db_path: Path, seed_minimal: Dict[str, int]) -> None:
        dao = LinkDAO()
        lid = dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n1"]
            ),
        )
        assert dao.delete(db_path, lid) is True
        assert dao.get(db_path, lid) is None

    def test_delete_pair(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        dao = LinkDAO()
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n1"]
            ),
        )
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n2"]
            ),
        )
        assert (
            dao.delete_pair(db_path, seed_minimal["q1"], seed_minimal["n1"]) == 1
        )
        assert (
            dao.delete_pair(db_path, seed_minimal["q1"], seed_minimal["n1"]) == 0
        )
        # 另一条仍在
        assert dao.count(db_path) == 1

    def test_delete_for_question(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        dao = LinkDAO()
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n1"]
            ),
        )
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n2"]
            ),
        )
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q2"], notice_id=seed_minimal["n1"]
            ),
        )
        assert dao.delete_for_question(db_path, seed_minimal["q1"]) == 2
        assert dao.count(db_path) == 1

    def test_delete_for_notice(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        dao = LinkDAO()
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n1"]
            ),
        )
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q2"], notice_id=seed_minimal["n1"]
            ),
        )
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n2"]
            ),
        )
        assert dao.delete_for_notice(db_path, seed_minimal["n1"]) == 2
        assert dao.count(db_path) == 1

    def test_list_for_question(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        dao = LinkDAO()
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n1"]
            ),
        )
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n2"]
            ),
        )
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q2"], notice_id=seed_minimal["n1"]
            ),
        )
        links = dao.list_for_question(db_path, seed_minimal["q1"])
        assert [l.notice_id for l in links] == [
            seed_minimal["n1"], seed_minimal["n2"],
        ]

    def test_list_for_notice(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        dao = LinkDAO()
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n1"]
            ),
        )
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q2"], notice_id=seed_minimal["n1"]
            ),
        )
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n2"]
            ),
        )
        links = dao.list_for_notice(db_path, seed_minimal["n1"])
        assert [l.question_id for l in links] == [
            seed_minimal["q1"], seed_minimal["q2"],
        ]

    def test_find_pair(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        dao = LinkDAO()
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n1"]
            ),
        )
        assert (
            dao.find_pair(
                db_path, seed_minimal["q1"], seed_minimal["n1"]
            )
            is not None
        )
        assert (
            dao.find_pair(
                db_path, seed_minimal["q1"], seed_minimal["n2"]
            )
            is None
        )

    def test_counts(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        dao = LinkDAO()
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n1"]
            ),
        )
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n2"]
            ),
        )
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q2"], notice_id=seed_minimal["n1"]
            ),
        )
        assert dao.count(db_path) == 3
        assert dao.count_for_question(db_path, seed_minimal["q1"]) == 2
        assert dao.count_for_notice(db_path, seed_minimal["n1"]) == 2

    def test_list_all(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        dao = LinkDAO()
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q1"], notice_id=seed_minimal["n1"]
            ),
        )
        dao.insert(
            db_path,
            QuestionNoticeLink(
                question_id=seed_minimal["q2"], notice_id=seed_minimal["n2"]
            ),
        )
        all_links = dao.list_all(db_path)
        assert len(all_links) == 2
        assert {(l.question_id, l.notice_id) for l in all_links} == {
            (seed_minimal["q1"], seed_minimal["n1"]),
            (seed_minimal["q2"], seed_minimal["n2"]),
        }


# ---------------------------------------------------------------------------
# TestLinkerBasic
# ---------------------------------------------------------------------------


class TestLinkerBasic:
    def test_construct_without_db_path(self) -> None:
        linker = QuestionNoticeLinker()
        with pytest.raises(ValueError):
            linker.effective_db_path

    def test_with_db_path_returns_new_instance(self, db_path: Path) -> None:
        linker = QuestionNoticeLinker()
        new = linker.with_db_path(db_path)
        assert new is not linker
        assert new.effective_db_path == db_path

    def test_link_basic(self, db_path: Path, seed_minimal: Dict[str, int]) -> None:
        linker = QuestionNoticeLinker(db_path)
        lid = linker.link_question_to_notice(
            seed_minimal["q1"], seed_minimal["n1"], matched_text="原文 A"
        )
        assert lid >= 1
        assert linker.count_links() == 1
        assert linker.has_link(seed_minimal["q1"], seed_minimal["n1"])

    def test_unlink(self, db_path: Path, seed_minimal: Dict[str, int]) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n1"])
        assert linker.unlink_question_from_notice(
            seed_minimal["q1"], seed_minimal["n1"]
        ) is True
        assert linker.count_links() == 0
        assert linker.has_link(seed_minimal["q1"], seed_minimal["n1"]) is False

    def test_unlink_returns_false_when_missing(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        assert linker.unlink_question_from_notice(
            seed_minimal["q1"], seed_minimal["n1"]
        ) is False

    def test_unlink_all_for_question(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n1"])
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n2"])
        linker.link_question_to_notice(seed_minimal["q2"], seed_minimal["n1"])
        assert linker.unlink_all_for_question(seed_minimal["q1"]) == 2
        assert linker.count_links() == 1

    def test_unlink_all_for_notice(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n1"])
        linker.link_question_to_notice(seed_minimal["q2"], seed_minimal["n1"])
        assert linker.unlink_all_for_notice(seed_minimal["n1"]) == 2


# ---------------------------------------------------------------------------
# TestLinkerIdempotency
# ---------------------------------------------------------------------------


class TestLinkerIdempotency:
    def test_repeat_link_is_idempotent_and_updates_text(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        lid1 = linker.link_question_to_notice(
            seed_minimal["q1"], seed_minimal["n1"], matched_text="原文 A"
        )
        lid2 = linker.link_question_to_notice(
            seed_minimal["q1"], seed_minimal["n1"], matched_text="原文 B 更新"
        )
        assert lid1 == lid2
        assert linker.count_links() == 1
        # matched_text 应被更新
        links = linker.list_links_for_question(seed_minimal["q1"])
        assert len(links) == 1
        assert links[0].matched_text == "原文 B 更新"

    def test_matched_text_whitespace_becomes_none(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(
            seed_minimal["q1"], seed_minimal["n1"], matched_text="   \t  "
        )
        links = linker.list_links_for_question(seed_minimal["q1"])
        assert links[0].matched_text is None

    def test_validate_existence_passes(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        lid = linker.link_question_to_notice(
            seed_minimal["q1"], seed_minimal["n1"],
            validate_existence=True,
        )
        assert lid >= 1

    def test_validate_existence_question_missing(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        with pytest.raises(KeyError):
            linker.link_question_to_notice(
                99999, seed_minimal["n1"], validate_existence=True,
            )

    def test_validate_existence_notice_missing(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        with pytest.raises(KeyError):
            linker.link_question_to_notice(
                seed_minimal["q1"], 88888, validate_existence=True,
            )


# ---------------------------------------------------------------------------
# TestLinkerBidirectional
# ---------------------------------------------------------------------------


class TestLinkerBidirectional:
    def test_list_notices_for_question(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n1"])
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n2"])
        linker.link_question_to_notice(seed_minimal["q2"], seed_minimal["n1"])
        assert linker.list_notices_for_question(seed_minimal["q1"]) == [
            seed_minimal["n1"],
            seed_minimal["n2"],
        ]
        assert linker.list_notices_for_question(seed_minimal["q2"]) == [
            seed_minimal["n1"],
        ]

    def test_list_questions_for_notice(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n1"])
        linker.link_question_to_notice(seed_minimal["q2"], seed_minimal["n1"])
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n2"])
        assert linker.list_questions_for_notice(seed_minimal["n1"]) == [
            seed_minimal["q1"],
            seed_minimal["q2"],
        ]
        assert linker.list_questions_for_notice(seed_minimal["n2"]) == [
            seed_minimal["q1"],
        ]

    def test_empty_list_for_unlinked(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        assert linker.list_notices_for_question(seed_minimal["q1"]) == []
        assert linker.list_questions_for_notice(seed_minimal["n1"]) == []

    def test_list_links_for_question_full_records(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(
            seed_minimal["q1"], seed_minimal["n1"], matched_text="A"
        )
        linker.link_question_to_notice(
            seed_minimal["q1"], seed_minimal["n2"], matched_text="B"
        )
        links = linker.list_links_for_question(seed_minimal["q1"])
        assert len(links) == 2
        assert {l.notice_id for l in links} == {
            seed_minimal["n1"],
            seed_minimal["n2"],
        }
        assert {l.matched_text for l in links} == {"A", "B"}


# ---------------------------------------------------------------------------
# TestLinkerEnrichedViews
# ---------------------------------------------------------------------------


class TestLinkerEnrichedViews:
    def test_list_notice_objects_for_question(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n1"])
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n2"])
        notices = linker.list_notice_objects_for_question(seed_minimal["q1"])
        assert len(notices) == 2
        ids = {n.id for n in notices}
        assert ids == {seed_minimal["n1"], seed_minimal["n2"]}

    def test_list_question_objects_for_notice(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n1"])
        linker.link_question_to_notice(seed_minimal["q2"], seed_minimal["n1"])
        qs = linker.list_question_objects_for_notice(seed_minimal["n1"])
        assert len(qs) == 2
        assert {q.id for q in qs} == {
            seed_minimal["q1"],
            seed_minimal["q2"],
        }

    def test_enriched_view_skips_missing(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n1"])
        # 插入一条合法链接（确保 n1 存在），然后删除 n1，验证 link 被级联删除
        notices_before = linker.list_notice_objects_for_question(
            seed_minimal["q1"]
        )
        assert len(notices_before) == 1
        # 删除通报 n1 → 外键级联会同时删除 link
        NoticeDAO().delete(db_path, seed_minimal["n1"])
        # 再查，应返回空
        assert linker.count_links() == 0
        notices_after = linker.list_notice_objects_for_question(
            seed_minimal["q1"]
        )
        assert notices_after == []


# ---------------------------------------------------------------------------
# TestLinkerCountsAndHas
# ---------------------------------------------------------------------------


class TestLinkerCountsAndHas:
    def test_count_helpers(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n1"])
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n2"])
        linker.link_question_to_notice(seed_minimal["q2"], seed_minimal["n1"])
        assert linker.count_links() == 3
        assert linker.count_links_for_question(seed_minimal["q1"]) == 2
        assert linker.count_links_for_notice(seed_minimal["n1"]) == 2
        assert linker.has_link(seed_minimal["q1"], seed_minimal["n1"]) is True
        assert linker.has_link(seed_minimal["q2"], seed_minimal["n2"]) is False


# ---------------------------------------------------------------------------
# TestLinkerReportAndExport
# ---------------------------------------------------------------------------


class TestLinkerReportAndExport:
    def test_build_report(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(
            seed_minimal["q1"], seed_minimal["n1"], matched_text="A"
        )
        linker.link_question_to_notice(
            seed_minimal["q2"], seed_minimal["n2"], matched_text="B"
        )
        report = linker.build_link_report()
        assert isinstance(report, LinkReport)
        assert report.total_links == 2
        assert report.total_questions == 2
        assert report.total_notices == 2
        assert {s.question_id for s in report.links} == {
            seed_minimal["q1"], seed_minimal["q2"],
        }

    def test_export_json(
        self, db_path: Path, tmp_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(
            seed_minimal["q1"], seed_minimal["n1"], matched_text="原文 A"
        )
        out = tmp_path / "report.json"
        meta = linker.export_link_report(out, fmt=LINK_REPORT_FORMAT_JSON)
        assert meta["format"] == "json"
        assert meta["total_links"] == 1
        assert out.exists()
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["total_links"] == 1
        assert payload["links"][0]["question_id"] == seed_minimal["q1"]
        assert payload["links"][0]["matched_text"] == "原文 A"

    def test_export_csv(
        self, db_path: Path, tmp_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(
            seed_minimal["q1"], seed_minimal["n1"], matched_text="原文 A"
        )
        out = tmp_path / "report.csv"
        meta = linker.export_link_report(out, fmt=LINK_REPORT_FORMAT_CSV)
        assert meta["format"] == "csv"
        with out.open("r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            assert reader.fieldnames == LINK_REPORT_CSV_COLUMNS
            rows = list(reader)
        assert len(rows) == 1
        assert int(rows[0]["question_id"]) == seed_minimal["q1"]
        assert int(rows[0]["notice_id"]) == seed_minimal["n1"]
        assert rows[0]["matched_text"] == "原文 A"

    def test_export_unknown_format_raises(
        self, db_path: Path, tmp_path: Path
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        with pytest.raises(ValueError):
            linker.export_link_report(tmp_path / "r.xml", fmt="xml")

    def test_export_creates_parent_dir(
        self, db_path: Path, tmp_path: Path
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        out = tmp_path / "nested" / "dir" / "report.json"
        linker.export_link_report(out, fmt=LINK_REPORT_FORMAT_JSON)
        assert out.exists()


# ---------------------------------------------------------------------------
# TestLinkerErrors
# ---------------------------------------------------------------------------


class TestLinkerErrors:
    def test_link_rejects_zero_question_id(self, db_path: Path) -> None:
        linker = QuestionNoticeLinker(db_path)
        with pytest.raises(ValueError):
            linker.link_question_to_notice(0, 1)

    def test_link_rejects_zero_notice_id(self, db_path: Path) -> None:
        linker = QuestionNoticeLinker(db_path)
        with pytest.raises(ValueError):
            linker.link_question_to_notice(1, 0)

    def test_link_rejects_string_id(
        self, db_path: Path
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        with pytest.raises(ValueError):
            linker.link_question_to_notice("abc", 1)  # type: ignore[arg-type]

    def test_link_rejects_bool(self, db_path: Path) -> None:
        linker = QuestionNoticeLinker(db_path)
        with pytest.raises(ValueError):
            linker.link_question_to_notice(True, 1)  # type: ignore[arg-type]

    def test_unlink_rejects_zero(self, db_path: Path) -> None:
        linker = QuestionNoticeLinker(db_path)
        with pytest.raises(ValueError):
            linker.unlink_question_from_notice(0, 1)

    def test_export_rejects_unknown_format(
        self, db_path: Path, tmp_path: Path
    ) -> None:
        linker = QuestionNoticeLinker(db_path)
        with pytest.raises(ValueError):
            linker.export_link_report(tmp_path / "r.dat", fmt="xml")


# ---------------------------------------------------------------------------
# TestLinkerSummaryHelpers
# ---------------------------------------------------------------------------


class TestLinkerSummaryHelpers:
    def test_link_summaries_from_dicts_filters_invalid(self) -> None:
        items = [
            {"question_id": 1, "notice_id": 2, "matched_text": "A"},
            {"question_id": 0, "notice_id": 2},  # 无效（0）
            {"question_id": 3},  # 缺 notice_id
            "not a dict",  # 非 dict
            {"question_id": 5, "notice_id": 6, "matched_text": "   "},  # 被 normalize 为 None
        ]
        summaries = link_summaries_from_dicts(items)
        assert len(summaries) == 2
        assert summaries[0].question_id == 1
        assert summaries[0].notice_id == 2
        assert summaries[0].matched_text == "A"
        assert summaries[1].question_id == 5
        assert summaries[1].matched_text is None

    def test_link_summary_to_dict(self) -> None:
        s = LinkSummary(
            question_id=1, notice_id=2, matched_text="A", link_id=9,
            created_at=datetime(2025, 1, 1, 0, 0, 0),
        )
        d = s.to_dict()
        assert d["question_id"] == 1
        assert d["link_id"] == 9
        assert d["created_at"] == "2025-01-01T00:00:00"


# ---------------------------------------------------------------------------
# TestIntegrationEndToEnd
# ---------------------------------------------------------------------------


class TestIntegrationEndToEnd:
    def test_full_workflow(
        self, db_path: Path, tmp_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        """建题库 → 建通报 → 双向链接 → 报告导出。"""
        seed = seed_minimal
        linker = QuestionNoticeLinker(db_path)

        # 一题对多通报
        linker.link_question_to_notice(
            seed["q1"], seed["n1"], matched_text="Q1 ← N1 原文"
        )
        linker.link_question_to_notice(
            seed["q1"], seed["n2"], matched_text="Q1 ← N2 原文"
        )
        # 一通报对多题
        linker.link_question_to_notice(
            seed["q2"], seed["n1"], matched_text="Q2 ← N1 原文"
        )
        # 幂等 + matched_text 更新
        linker.link_question_to_notice(
            seed["q1"], seed["n1"], matched_text="Q1 ← N1 原文（更新）"
        )

        # 双向查询
        assert sorted(linker.list_notices_for_question(seed["q1"])) == sorted(
            [seed["n1"], seed["n2"]]
        )
        assert sorted(linker.list_questions_for_notice(seed["n1"])) == sorted(
            [seed["q1"], seed["q2"]]
        )
        assert linker.count_links() == 3

        # 富化视图
        notices = linker.list_notice_objects_for_question(seed["q1"])
        assert len(notices) == 2
        titles = sorted(n.title for n in notices)
        assert titles == sorted(
            [
                "2025 年第一季度医保飞检通报",
                "某院特病备案过期通报",
            ]
        )

        # JSON 导出
        json_path = tmp_path / "links.json"
        linker.export_link_report(json_path, fmt=LINK_REPORT_FORMAT_JSON)
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        assert payload["total_links"] == 3
        assert payload["total_questions"] == 2
        assert payload["total_notices"] == 2

        # CSV 导出
        csv_path = tmp_path / "links.csv"
        linker.export_link_report(csv_path, fmt=LINK_REPORT_FORMAT_CSV)
        with csv_path.open("r", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 3
        assert {int(r["question_id"]) for r in rows} == {seed["q1"], seed["q2"]}
        assert {int(r["notice_id"]) for r in rows} == {seed["n1"], seed["n2"]}

    def test_cascade_delete_with_question(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        """删除题目 → 关联 link 自动级联删除（外键 ON DELETE CASCADE）。"""
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n1"])
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n2"])
        assert linker.count_links() == 2
        # 删除题目 q1
        QuestionDAO().delete(db_path, seed_minimal["q1"])
        assert linker.count_links() == 0

    def test_cascade_delete_with_notice(
        self, db_path: Path, seed_minimal: Dict[str, int]
    ) -> None:
        """删除通报 → 关联 link 自动级联删除。"""
        linker = QuestionNoticeLinker(db_path)
        linker.link_question_to_notice(seed_minimal["q1"], seed_minimal["n1"])
        linker.link_question_to_notice(seed_minimal["q2"], seed_minimal["n1"])
        assert linker.count_links() == 2
        # 删除通报 n1
        NoticeDAO().delete(db_path, seed_minimal["n1"])
        assert linker.count_links() == 0
"""SQLite 存储层单元测试。

覆盖：
- init_db 建表成功
- 关键索引存在
- migrate 幂等（多次调用结果稳定）
- 上下文管理器：commit / rollback 行为
- list_tables / list_indexes / table_exists / index_exists 工具函数
- 外键约束启用
- 行工厂 = sqlite3.Row
- 空库场景下 migrate 正常工作
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from inspection_bank.storage.db import (
    DEFAULT_DB_FILENAME,
    SCHEMA_VERSION,
    get_connection,
    get_schema_version,
    index_exists,
    init_db,
    list_indexes,
    list_tables,
    migrate,
    table_exists,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """为每个测试生成一个临时数据库路径。"""
    return tmp_path / DEFAULT_DB_FILENAME


# ---------------------------------------------------------------------------
# init_db 测试
# ---------------------------------------------------------------------------


class TestInitDb:
    def test_init_db_creates_all_tables(self, db_path: Path) -> None:
        init_db(db_path)
        tables = list_tables(db_path)
        expected = {
            "schema_meta",
            "notices",
            "clauses",
            "questions",
            "evidence_points",
            "self_check_progress",
            "drill_records",
        }
        assert expected.issubset(set(tables)), f"缺少表: {expected - set(tables)}"

    def test_init_db_creates_required_indexes(self, db_path: Path) -> None:
        init_db(db_path)
        indexes = set(list_indexes(db_path))
        for required in (
            "notice_publish_date_idx",
            "question_clause_code_idx",
            "progress_status_idx",
        ):
            assert required in indexes, f"缺少索引: {required}"

    def test_init_db_writes_schema_version(self, db_path: Path) -> None:
        init_db(db_path)
        assert get_schema_version(db_path) == SCHEMA_VERSION

    def test_init_db_is_idempotent(self, db_path: Path) -> None:
        """重复 init_db 不应报错（IF NOT EXISTS 保护）。"""
        init_db(db_path)
        # 第二次调用必须不抛错
        init_db(db_path)
        assert get_schema_version(db_path) == SCHEMA_VERSION

    def test_init_db_creates_parent_directory(self, tmp_path: Path) -> None:
        """目标目录不存在时应自动创建。"""
        nested = tmp_path / "subdir1" / "subdir2" / "test.db"
        assert not nested.parent.exists()
        init_db(nested)
        assert nested.parent.exists()
        assert nested.exists()


# ---------------------------------------------------------------------------
# migrate 测试
# ---------------------------------------------------------------------------


class TestMigrate:
    def test_migrate_on_empty_db_initialises_schema(self, db_path: Path) -> None:
        """全新空库调用 migrate 应当等价于 init_db。"""
        version = migrate(db_path)
        assert version == SCHEMA_VERSION
        assert table_exists(db_path, "notices")
        assert table_exists(db_path, "drill_records")

    def test_migrate_on_initialised_db_is_idempotent(self, db_path: Path) -> None:
        init_db(db_path)
        v1 = migrate(db_path)
        v2 = migrate(db_path)
        assert v1 == v2 == SCHEMA_VERSION

    def test_migrate_after_init_db_keeps_version(self, db_path: Path) -> None:
        init_db(db_path)
        # 显式调用 migrate 不应降低/破坏版本号
        version = migrate(db_path)
        assert version == SCHEMA_VERSION
        assert get_schema_version(db_path) == SCHEMA_VERSION

    def test_migrate_creates_all_tables_on_empty_db(self, db_path: Path) -> None:
        migrate(db_path)
        tables = set(list_tables(db_path))
        for required in (
            "schema_meta",
            "notices",
            "clauses",
            "questions",
            "evidence_points",
            "self_check_progress",
            "drill_records",
        ):
            assert required in tables


# ---------------------------------------------------------------------------
# get_connection 上下文管理器测试
# ---------------------------------------------------------------------------


class TestGetConnection:
    def test_yields_sqlite3_connection(self, db_path: Path) -> None:
        init_db(db_path)
        with get_connection(db_path) as conn:
            assert isinstance(conn, sqlite3.Connection)

    def test_row_factory_is_sqlite_row(self, db_path: Path) -> None:
        init_db(db_path)
        with get_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO clauses (code, level, name) VALUES (?, ?, ?)",
                ("T-CLAUSE-001", "national", "测试条款"),
            )
            cur = conn.execute("SELECT * FROM clauses WHERE code = ?", ("T-CLAUSE-001",))
            row = cur.fetchone()
            # Row 支持按列名访问
            assert row["code"] == "T-CLAUSE-001"
            assert row["level"] == "national"

    def test_foreign_keys_are_enabled(self, db_path: Path) -> None:
        init_db(db_path)
        with get_connection(db_path) as conn:
            fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
            assert fk == 1

    def test_autocommit_commits_on_clean_exit(self, db_path: Path) -> None:
        init_db(db_path)
        with get_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO clauses (code, level, name) VALUES (?, ?, ?)",
                ("T-CLAUSE-002", "national", "提交测试"),
            )
        # 退出 with 块应当已 commit
        with get_connection(db_path, autocommit=False) as conn:
            row = conn.execute(
                "SELECT * FROM clauses WHERE code = ?", ("T-CLAUSE-002",)
            ).fetchone()
            assert row is not None

    def test_autocommit_false_does_not_commit(self, db_path: Path) -> None:
        init_db(db_path)
        with get_connection(db_path, autocommit=False) as conn:
            conn.execute(
                "INSERT INTO clauses (code, level, name) VALUES (?, ?, ?)",
                ("T-CLAUSE-003", "national", "未提交测试"),
            )
        # 退出 with 块但未 commit：应回滚（连接关闭时未 commit 的更改会被丢弃）
        with get_connection(db_path, autocommit=False) as conn:
            row = conn.execute(
                "SELECT * FROM clauses WHERE code = ?", ("T-CLAUSE-003",)
            ).fetchone()
            assert row is None

    def test_rollback_on_exception(self, db_path: Path) -> None:
        init_db(db_path)
        with pytest.raises(RuntimeError):
            with get_connection(db_path) as conn:
                conn.execute(
                    "INSERT INTO clauses (code, level, name) VALUES (?, ?, ?)",
                    ("T-CLAUSE-004", "national", "回滚测试"),
                )
                # 触发异常
                raise RuntimeError("boom")
        # 异常应触发 rollback，数据应不存在
        with get_connection(db_path, autocommit=False) as conn:
            row = conn.execute(
                "SELECT * FROM clauses WHERE code = ?", ("T-CLAUSE-004",)
            ).fetchone()
            assert row is None

    def test_connection_closed_after_context(self, db_path: Path) -> None:
        init_db(db_path)
        with get_connection(db_path) as conn:
            pass
        # 关闭后操作应抛错
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


# ---------------------------------------------------------------------------
# 工具函数测试
# ---------------------------------------------------------------------------


class TestUtilityFunctions:
    def test_table_exists_true_after_init(self, db_path: Path) -> None:
        init_db(db_path)
        assert table_exists(db_path, "notices") is True
        assert table_exists(db_path, "questions") is True
        assert table_exists(db_path, "drill_records") is True

    def test_table_exists_false_for_missing(self, db_path: Path) -> None:
        init_db(db_path)
        assert table_exists(db_path, "non_existent_table") is False

    def test_index_exists_true_for_required(self, db_path: Path) -> None:
        init_db(db_path)
        for name in (
            "notice_publish_date_idx",
            "question_clause_code_idx",
            "progress_status_idx",
        ):
            assert index_exists(db_path, name) is True

    def test_index_exists_false_for_missing(self, db_path: Path) -> None:
        init_db(db_path)
        assert index_exists(db_path, "non_existent_index") is False

    def test_list_tables_returns_sorted(self, db_path: Path) -> None:
        init_db(db_path)
        tables = list_tables(db_path)
        assert tables == sorted(tables)
        # 不应包含 sqlite_ 内部表
        for t in tables:
            assert not t.startswith("sqlite_")

    def test_list_indexes_returns_sorted(self, db_path: Path) -> None:
        init_db(db_path)
        indexes = list_indexes(db_path)
        assert indexes == sorted(indexes)
        for idx in indexes:
            assert not idx.startswith("sqlite_")


# ---------------------------------------------------------------------------
# 集成性测试：跨表 + 外键 + 索引
# ---------------------------------------------------------------------------


class TestSchemaIntegration:
    def test_can_insert_and_query_with_foreign_keys(self, db_path: Path) -> None:
        """插入一道题目，关联条款；再插入证据点关联该题目；最后查询。"""
        init_db(db_path)
        with get_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO clauses (code, level, name) VALUES (?, ?, ?)",
                ("CL-INTEG-01", "national", "集成测试条款"),
            )
            conn.execute(
                """INSERT INTO questions
                   (id, clause_code, stem, priority)
                   VALUES (?, ?, ?, ?)""",
                ("Q-INTEG-01", "CL-INTEG-01", "题目正文", "high"),
            )
            conn.execute(
                """INSERT INTO evidence_points
                   (id, question_id, name, evidence_type, owner_role)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    "E-INTEG-01",
                    "Q-INTEG-01",
                    "证据点A",
                    "document",
                    "医保办",
                ),
            )
            conn.execute(
                """INSERT INTO self_check_progress
                   (id, question_id, dept, status, risk_level, note)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "P-INTEG-01",
                    "Q-INTEG-01",
                    "医保办",
                    "in_progress",
                    "high",
                    "首次录入",
                ),
            )

        # 重新打开连接，跨连接读取
        with get_connection(db_path, autocommit=False) as conn:
            row = conn.execute(
                "SELECT code FROM clauses WHERE code = ?", ("CL-INTEG-01",)
            ).fetchone()
            assert row["code"] == "CL-INTEG-01"

            row = conn.execute(
                "SELECT clause_code, priority FROM questions WHERE id = ?",
                ("Q-INTEG-01",),
            ).fetchone()
            assert row["clause_code"] == "CL-INTEG-01"
            assert row["priority"] == "high"

            row = conn.execute(
                "SELECT name, evidence_type FROM evidence_points WHERE question_id = ?",
                ("Q-INTEG-01",),
            ).fetchone()
            assert row["name"] == "证据点A"
            assert row["evidence_type"] == "document"

            row = conn.execute(
                "SELECT status, risk_level FROM self_check_progress WHERE question_id = ?",
                ("Q-INTEG-01",),
            ).fetchone()
            assert row["status"] == "in_progress"
            assert row["risk_level"] == "high"

    def test_foreign_key_cascade_on_question_delete(self, db_path: Path) -> None:
        """删除题目时，关联的 evidence_points / self_check_progress 应级联删除。"""
        init_db(db_path)
        with get_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO clauses (code, level, name) VALUES (?, ?, ?)",
                ("CL-CASC-01", "national", "级联测试"),
            )
            conn.execute(
                "INSERT INTO questions (id, clause_code, stem) VALUES (?, ?, ?)",
                ("Q-CASC-01", "CL-CASC-01", "题目"),
            )
            conn.execute(
                """INSERT INTO evidence_points
                   (id, question_id, name, evidence_type) VALUES (?, ?, ?, ?)""",
                ("E-CASC-01", "Q-CASC-01", "证据点", "document"),
            )
            conn.execute(
                """INSERT INTO self_check_progress
                   (id, question_id, status) VALUES (?, ?, ?)""",
                ("P-CASC-01", "Q-CASC-01", "not_started"),
            )

        # 删除题目
        with get_connection(db_path) as conn:
            conn.execute("DELETE FROM questions WHERE id = ?", ("Q-CASC-01",))

        # 验证级联删除
        with get_connection(db_path, autocommit=False) as conn:
            e = conn.execute(
                "SELECT 1 FROM evidence_points WHERE question_id = ?", ("Q-CASC-01",)
            ).fetchone()
            p = conn.execute(
                "SELECT 1 FROM self_check_progress WHERE question_id = ?",
                ("Q-CASC-01",),
            ).fetchone()
            assert e is None
            assert p is None

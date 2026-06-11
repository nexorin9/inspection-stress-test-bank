"""SQLite 数据库初始化、连接管理与幂等迁移。

设计要点
--------

1. **集中式 schema 定义**：
   - ``_SCHEMA_STATEMENTS`` 列出所有 ``CREATE TABLE`` / ``CREATE INDEX`` / ``CREATE TABLE schema_meta`` 语句。
   - 任何字段调整都先在 ``_SCHEMA_STATEMENTS`` 修改，并由 ``_MIGRATIONS`` 列表管理增量迁移。

2. **schema 版本管理**：
   - ``schema_meta`` 单行表（``key = 'version'``）记录当前 schema 版本。
   - ``migrate(db_path)`` 启动时把数据库从 ``0``（新建）或历史版本逐步升到 ``SCHEMA_VERSION``。
   - 每次迁移是幂等的（使用 ``IF NOT EXISTS``）。

3. **连接管理**：
   - ``get_connection(db_path)`` 是 ``@contextmanager`` 装饰的上下文管理器：
     - 自动 commit（异常时 rollback）。
     - 启用外键约束。
     - 设置 ``row_factory = sqlite3.Row``，便于按列名取值。

4. **路径处理**：
   - ``db_path`` 可以是 ``Path`` 或字符串；目录不存在时自动创建（仅限 ``.db`` 文件所在目录）。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional, Union

DEFAULT_DB_FILENAME = "inspection_bank.db"

# 当前 schema 版本号；任何 schema 变更时递增。
# v1：初始 7 张表（schema_meta / notices / clauses / questions / evidence_points /
#     self_check_progress / drill_records）。
# v2：新增 ``question_notice_links`` 表 + 2 个索引，用于题库与通报的双向溯源。
SCHEMA_VERSION = 2


# ---------------------------------------------------------------------------
# Schema 定义
# ---------------------------------------------------------------------------

_SCHEMA_STATEMENTS: list[str] = [
    # ---- 元信息表（迁移管理） ----
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    # ---- 通报表 ----
    """
    CREATE TABLE IF NOT EXISTS notices (
        id           TEXT PRIMARY KEY,
        source       TEXT NOT NULL,
        region       TEXT,
        publish_date TEXT,
        title        TEXT NOT NULL,
        content      TEXT NOT NULL,
        url          TEXT,
        clause_hits  TEXT,
        created_at   TEXT NOT NULL DEFAULT (datetime('now'))
    );
    """,
    "CREATE INDEX IF NOT EXISTS notice_publish_date_idx ON notices(publish_date);",
    "CREATE INDEX IF NOT EXISTS notice_region_idx        ON notices(region);",
    "CREATE INDEX IF NOT EXISTS notice_source_idx        ON notices(source);",
    # ---- 条款表 ----
    """
    CREATE TABLE IF NOT EXISTS clauses (
        code        TEXT PRIMARY KEY,
        level       TEXT NOT NULL,
        category    TEXT,
        name        TEXT NOT NULL,
        description TEXT,
        source_url  TEXT
    );
    """,
    "CREATE INDEX IF NOT EXISTS clause_level_idx    ON clauses(level);",
    "CREATE INDEX IF NOT EXISTS clause_category_idx ON clauses(category);",
    # ---- 题库题目表 ----
    """
    CREATE TABLE IF NOT EXISTS questions (
        id               TEXT PRIMARY KEY,
        clause_code      TEXT NOT NULL,
        stem             TEXT NOT NULL,
        judge_criteria   TEXT,
        evidence_required TEXT,
        tags             TEXT,
        priority         TEXT NOT NULL DEFAULT 'medium',
        created_at       TEXT NOT NULL DEFAULT (datetime('now')),
        FOREIGN KEY (clause_code) REFERENCES clauses(code) ON DELETE CASCADE
    );
    """,
    "CREATE INDEX IF NOT EXISTS question_clause_code_idx ON questions(clause_code);",
    "CREATE INDEX IF NOT EXISTS question_priority_idx    ON questions(priority);",
    # ---- 证据点表 ----
    """
    CREATE TABLE IF NOT EXISTS evidence_points (
        id           TEXT PRIMARY KEY,
        question_id  TEXT NOT NULL,
        name         TEXT NOT NULL,
        description  TEXT,
        evidence_type TEXT,
        owner_role   TEXT,
        FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE
    );
    """,
    "CREATE INDEX IF NOT EXISTS evidence_question_id_idx ON evidence_points(question_id);",
    # ---- 自查进度表 ----
    """
    CREATE TABLE IF NOT EXISTS self_check_progress (
        id           TEXT PRIMARY KEY,
        question_id  TEXT NOT NULL,
        dept         TEXT,
        owner        TEXT,
        status       TEXT NOT NULL DEFAULT 'not_started',
        risk_level   TEXT NOT NULL DEFAULT 'low',
        last_updated TEXT NOT NULL DEFAULT (datetime('now')),
        note         TEXT,
        FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE
    );
    """,
    "CREATE INDEX IF NOT EXISTS progress_status_idx      ON self_check_progress(status);",
    "CREATE INDEX IF NOT EXISTS progress_risk_level_idx  ON self_check_progress(risk_level);",
    "CREATE INDEX IF NOT EXISTS progress_question_id_idx ON self_check_progress(question_id);",
    "CREATE INDEX IF NOT EXISTS progress_dept_idx        ON self_check_progress(dept);",
    # ---- 演练记录表 ----
    """
    CREATE TABLE IF NOT EXISTS drill_records (
        id           TEXT PRIMARY KEY,
        question_id  TEXT NOT NULL,
        drill_date   TEXT NOT NULL DEFAULT (datetime('now')),
        answer_status TEXT,
        answer_note  TEXT,
        owner        TEXT,
        duration_sec INTEGER,
        FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE
    );
    """,
    "CREATE INDEX IF NOT EXISTS drill_question_id_idx ON drill_records(question_id);",
    "CREATE INDEX IF NOT EXISTS drill_drill_date_idx ON drill_records(drill_date);",
    # ---- 题库—通报双向链接表（v2 新增）----
    """
    CREATE TABLE IF NOT EXISTS question_notice_links (
        id           TEXT PRIMARY KEY,
        question_id  TEXT NOT NULL,
        notice_id    TEXT NOT NULL,
        matched_text TEXT,
        created_at   TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE(question_id, notice_id),
        FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE,
        FOREIGN KEY (notice_id)   REFERENCES notices(id)   ON DELETE CASCADE
    );
    """,
    "CREATE INDEX IF NOT EXISTS link_question_id_idx ON question_notice_links(question_id);",
    "CREATE INDEX IF NOT EXISTS link_notice_id_idx   ON question_notice_links(notice_id);",
]


# ---------------------------------------------------------------------------
# 迁移
# ---------------------------------------------------------------------------

# 迁移列表：每个元素是 (from_version, to_version, [sql_statements])。
# 增量为 1；新迁移 append 到末尾，to_version == SCHEMA_VERSION。
_MIGRATIONS: list[tuple[int, int, list[str]]] = [
    # v1 -> v2：新增 question_notice_links 表 + 2 个索引（题库—通报双向链接）
    (
        1,
        2,
        [
            """
            CREATE TABLE IF NOT EXISTS question_notice_links (
                id           TEXT PRIMARY KEY,
                question_id  TEXT NOT NULL,
                notice_id    TEXT NOT NULL,
                matched_text TEXT,
                created_at   TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(question_id, notice_id),
                FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE,
                FOREIGN KEY (notice_id)   REFERENCES notices(id)   ON DELETE CASCADE
            );
            """,
            "CREATE INDEX IF NOT EXISTS link_question_id_idx ON question_notice_links(question_id);",
            "CREATE INDEX IF NOT EXISTS link_notice_id_idx   ON question_notice_links(notice_id);",
        ],
    ),
]


def _read_schema_version(conn: sqlite3.Connection) -> int:
    """读取当前 schema 版本；若表不存在或未初始化返回 0。"""
    try:
        cur = conn.execute("SELECT value FROM schema_meta WHERE key = 'version'")
        row = cur.fetchone()
    except sqlite3.OperationalError:
        return 0
    if row is None:
        return 0
    try:
        return int(row["value"])
    except (KeyError, TypeError, ValueError):
        return 0


def _write_schema_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('version', ?)",
        (str(version),),
    )


def _apply_schema_statements(conn: sqlite3.Connection) -> None:
    """直接执行全部 _SCHEMA_STATEMENTS（依赖 IF NOT EXISTS，幂等）。"""
    for stmt in _SCHEMA_STATEMENTS:
        conn.execute(stmt)


def _apply_migration(
    conn: sqlite3.Connection,
    from_version: int,
    to_version: int,
    statements: list[str],
) -> None:
    """应用单条迁移并写版本号。"""
    for stmt in statements:
        conn.execute(stmt)
    _write_schema_version(conn, to_version)


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


@contextmanager
def get_connection(
    db_path: Union[str, Path],
    *,
    autocommit: bool = True,
) -> Iterator[sqlite3.Connection]:
    """获取 SQLite 连接的上下文管理器。

    参数
    ----
    db_path : str | Path
        数据库文件路径；目录不存在时自动创建。
    autocommit : bool, default True
        True  -> 退出 with 块时 commit（无异常时），有异常则 rollback。
        False -> 退出 with 块时不自动 commit，调用方需自行 conn.commit()。

    行为
    ----
    - 启用外键约束（``PRAGMA foreign_keys = ON``）。
    - 设置 ``row_factory = sqlite3.Row``。
    - 异常向上抛，由调用方捕获。
    """
    db_path = Path(db_path)
    if not db_path.parent.exists():
        db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        yield conn
        if autocommit:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Union[str, Path]) -> None:
    """初始化数据库：创建全部表 + 索引，并把版本号写入 ``schema_meta``。

    幂等：可多次调用；存在表时不会重建。
    """
    with get_connection(db_path) as conn:
        # 先确保 schema_meta 表存在
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        # 应用全部 schema 语句（IF NOT EXISTS 幂等）
        _apply_schema_statements(conn)
        # 写版本号
        _write_schema_version(conn, SCHEMA_VERSION)
        conn.commit()


def migrate(db_path: Union[str, Path]) -> int:
    """执行幂等迁移，把数据库升级到 ``SCHEMA_VERSION``。

    返回
    ----
    int
        升级后的 schema 版本。
    """
    with get_connection(db_path) as conn:
        # 第一次启动：库可能为空。先用 init_db 把所有 schema 应用好。
        # 这里通过「尝试读取 version」来探测：
        current = _read_schema_version(conn)
        if current == 0:
            # 数据库为空（或没有 schema_meta）：走 init_db 路径
            _apply_schema_statements(conn)
            _write_schema_version(conn, SCHEMA_VERSION)
            conn.commit()
            return SCHEMA_VERSION

        # 已有 version 记录：按 _MIGRATIONS 顺序升级
        for from_v, to_v, stmts in _MIGRATIONS:
            if current < to_v and current >= from_v:
                _apply_migration(conn, from_v, to_v, stmts)
                current = to_v
        # 防御：万一 _MIGRATIONS 没有覆盖到 SCHEMA_VERSION
        if current < SCHEMA_VERSION:
            _apply_schema_statements(conn)
            _write_schema_version(conn, SCHEMA_VERSION)
            current = SCHEMA_VERSION
        conn.commit()
        return current


def get_schema_version(db_path: Union[str, Path]) -> int:
    """读取数据库当前 schema 版本；若不存在返回 0。"""
    with get_connection(db_path, autocommit=False) as conn:
        return _read_schema_version(conn)


def list_tables(db_path: Union[str, Path]) -> list[str]:
    """返回当前数据库中所有用户表的名称（按字母排序）。"""
    with get_connection(db_path, autocommit=False) as conn:
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        return [row["name"] for row in cur.fetchall()]


def list_indexes(db_path: Union[str, Path]) -> list[str]:
    """返回当前数据库中所有用户索引的名称（按字母排序）。"""
    with get_connection(db_path, autocommit=False) as conn:
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        return [row["name"] for row in cur.fetchall()]


def table_exists(db_path: Union[str, Path], table_name: str) -> bool:
    """判断指定表是否存在。"""
    with get_connection(db_path, autocommit=False) as conn:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (table_name,),
        )
        return cur.fetchone() is not None


def index_exists(db_path: Union[str, Path], index_name: str) -> bool:
    """判断指定索引是否存在。"""
    with get_connection(db_path, autocommit=False) as conn:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name = ?",
            (index_name,),
        )
        return cur.fetchone() is not None

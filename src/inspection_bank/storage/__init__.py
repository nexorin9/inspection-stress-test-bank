"""SQLite 存储层。

- db.py：连接管理、schema 初始化、迁移
- dao.py：各表的 CRUD 与检索（NoticeDAO / ClauseDAO / QuestionDAO / EvidenceDAO /
        ProgressDAO / LinkDAO）
"""

from inspection_bank.storage.dao import (
    ClauseDAO,
    EvidenceDAO,
    LinkDAO,
    NoticeDAO,
    ProgressDAO,
    QuestionDAO,
)
from inspection_bank.storage.db import (
    DEFAULT_DB_FILENAME,
    SCHEMA_VERSION,
    get_connection,
    init_db,
    migrate,
)

__all__ = [
    "DEFAULT_DB_FILENAME",
    "SCHEMA_VERSION",
    "get_connection",
    "init_db",
    "migrate",
    "NoticeDAO",
    "ClauseDAO",
    "QuestionDAO",
    "EvidenceDAO",
    "ProgressDAO",
    "LinkDAO",
]

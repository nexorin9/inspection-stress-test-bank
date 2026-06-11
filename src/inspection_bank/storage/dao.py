"""DAO 层 — 各表的 CRUD 与检索。

设计要点
--------

1. **id 类型桥接**：DB schema 把 id 声明为 ``TEXT PRIMARY KEY``，但 dataclass 模型
   使用 ``id: Optional[int] = None``。DAO 内部统一以 **int 自增** 方式生成 id，
   写入 DB 时转 ``str``，读回时 ``int(row["id"])``。这样既匹配 schema 也匹配模型。

2. **上下文管理**：DAO 方法接收 ``db_path`` 并通过 ``get_connection`` 自动 commit /
   rollback，调用方不需要自己维护连接。

3. **clause_hits 序列化**：通报表的 ``clause_hits`` 是 ``List[ClauseHit]``，
   写入时 ``json.dumps``，读出时 ``json.loads`` 反序列化为 dataclass 实例。

4. **list_* 返回 dataclass 实例**：便于上层（采集 / 蒸馏 / 报告）按统一方式处理。

5. **空查询安全**：所有 ``list_*`` 在表为空时返回空列表，不抛错。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from inspection_bank.models.clause import ClauseLevel, RegulationClause
from inspection_bank.models.evidence import EvidencePoint, EvidenceType
from inspection_bank.models.notice import ClauseHit, InspectionNotice
from inspection_bank.models.progress import (
    ProgressStatus,
    RiskLevel,
    SelfCheckProgress,
)
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.models.question_notice_link import QuestionNoticeLink
from inspection_bank.storage.db import get_connection

DBPathLike = Union[str, Path]


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _next_id(conn, table: str, id_column: str) -> int:
    """计算下一条 id（基于当前最大 id + 1，库空时返回 1）。

    id 在 DB 中是 TEXT，存的是整数的字符串形式。使用 ``MAX(CAST(id AS INTEGER))``
    避免字典序比较（'9' > '10'）带来的问题。
    """
    cur = conn.execute(
        f"SELECT MAX(CAST({id_column} AS INTEGER)) AS m FROM {table}"
    )
    row = cur.fetchone()
    if row is None or row["m"] is None:
        return 1
    return int(row["m"]) + 1


def _row_to_dict(row) -> Dict[str, Any]:
    """sqlite3.Row → dict（保持字段名）。"""
    return {k: row[k] for k in row.keys()}


def _parse_datetime(value: Any) -> Optional[datetime]:
    """字符串 / datetime → datetime；空值返回 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip()
    if not s:
        return None
    # 兼容 'YYYY-MM-DD HH:MM:SS' 与 ISO 格式
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _parse_date_iso(value: Any):
    """字符串 → date（与 notice 模型 _coerce_date 行为一致）。"""
    from datetime import date as _date

    if value is None or value == "":
        return None
    if isinstance(value, _date) and not isinstance(value, datetime):
        return value
    s = str(value).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


# ===========================================================================
# NoticeDAO
# ===========================================================================


class NoticeDAO:
    """通报表 CRUD + 检索。

    字段映射：clause_hits (List[ClauseHit]) ↔ TEXT (JSON 字符串)。
    """

    def insert(self, db_path: DBPathLike, notice: InspectionNotice) -> int:
        """插入一条通报，返回新 id（int）。"""
        with get_connection(db_path) as conn:
            new_id = notice.id if notice.id is not None else _next_id(conn, "notices", "id")
            hits_json = json.dumps(
                [h.to_dict() for h in (notice.clause_hits or [])],
                ensure_ascii=False,
            )
            pub_date = notice.publish_date.isoformat() if notice.publish_date else None
            conn.execute(
                """
                INSERT INTO notices (id, source, region, publish_date, title, content, url, clause_hits)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(new_id),
                    notice.source,
                    notice.region,
                    pub_date,
                    notice.title,
                    notice.content,
                    notice.url,
                    hits_json,
                ),
            )
            notice.id = new_id
            return new_id

    def get(self, db_path: DBPathLike, notice_id: int) -> Optional[InspectionNotice]:
        """按 id 查找通报。"""
        with get_connection(db_path) as conn:
            cur = conn.execute("SELECT * FROM notices WHERE id = ?", (str(notice_id),))
            row = cur.fetchone()
            if row is None:
                return None
            return self._row_to_notice(row)

    def list(
        self,
        db_path: DBPathLike,
        *,
        source: Optional[str] = None,
        region: Optional[str] = None,
        since: Optional[str] = None,
        until: Optional[str] = None,
        limit: Optional[int] = None,
        order_desc: bool = True,
    ) -> List[InspectionNotice]:
        """列出通报，支持按 source / region / 日期范围过滤。

        since / until 接受 ``YYYY-MM-DD`` 字符串。
        """
        clauses: List[str] = []
        params: List[Any] = []
        if source:
            clauses.append("source = ?")
            params.append(source)
        if region:
            clauses.append("region = ?")
            params.append(region)
        if since:
            clauses.append("publish_date >= ?")
            params.append(since)
        if until:
            clauses.append("publish_date <= ?")
            params.append(until)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        order = " ORDER BY publish_date DESC" if order_desc else " ORDER BY publish_date ASC"
        limit_sql = f" LIMIT {int(limit)}" if limit is not None else ""
        sql = f"SELECT * FROM notices{where}{order}{limit_sql}"
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return [self._row_to_notice(row) for row in cur.fetchall()]

    def update(
        self,
        db_path: DBPathLike,
        notice_id: int,
        *,
        source: Optional[str] = None,
        region: Optional[str] = None,
        publish_date=None,
        title: Optional[str] = None,
        content: Optional[str] = None,
        url: Optional[str] = None,
        clause_hits: Optional[List[ClauseHit]] = None,
    ) -> bool:
        """按 id 更新一条通报（部分字段）。返回是否成功更新一行。"""
        sets: List[str] = []
        params: List[Any] = []
        if source is not None:
            sets.append("source = ?")
            params.append(source)
        if region is not None:
            sets.append("region = ?")
            params.append(region)
        if publish_date is not None:
            sets.append("publish_date = ?")
            params.append(
                publish_date.isoformat() if hasattr(publish_date, "isoformat") else str(publish_date)
            )
        if title is not None:
            sets.append("title = ?")
            params.append(title)
        if content is not None:
            sets.append("content = ?")
            params.append(content)
        if url is not None:
            sets.append("url = ?")
            params.append(url)
        if clause_hits is not None:
            sets.append("clause_hits = ?")
            params.append(json.dumps([h.to_dict() for h in clause_hits], ensure_ascii=False))
        if not sets:
            return False
        params.append(str(notice_id))
        sql = f"UPDATE notices SET {', '.join(sets)} WHERE id = ?"
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount > 0

    def delete(self, db_path: DBPathLike, notice_id: int) -> bool:
        """按 id 删除一条通报。返回是否删除成功。"""
        with get_connection(db_path) as conn:
            cur = conn.execute("DELETE FROM notices WHERE id = ?", (str(notice_id),))
            return cur.rowcount > 0

    def count(self, db_path: DBPathLike) -> int:
        """返回通报表总行数。"""
        with get_connection(db_path) as conn:
            cur = conn.execute("SELECT COUNT(*) AS c FROM notices")
            return int(cur.fetchone()["c"])

    @staticmethod
    def _row_to_notice(row) -> InspectionNotice:
        data = _row_to_dict(row)
        hits_raw = data.get("clause_hits") or "[]"
        try:
            hits_list = json.loads(hits_raw) if isinstance(hits_raw, str) else hits_raw
        except (TypeError, ValueError):
            hits_list = []
        hits = [ClauseHit.from_dict(h) for h in (hits_list or []) if isinstance(h, dict)]
        return InspectionNotice(
            id=int(data["id"]) if data.get("id") is not None else None,
            source=str(data.get("source", "")),
            region=str(data.get("region", "")),
            publish_date=_parse_date_iso(data.get("publish_date")),
            title=str(data.get("title", "")),
            content=str(data.get("content", "")),
            url=str(data.get("url", "")),
            clause_hits=hits,
        )


# ===========================================================================
# ClauseDAO
# ===========================================================================


class ClauseDAO:
    """条款表 CRUD + 检索。"""

    def insert(self, db_path: DBPathLike, clause: RegulationClause) -> str:
        """插入一条条款，返回 code。"""
        with get_connection(db_path) as conn:
            level = clause.level.value if isinstance(clause.level, ClauseLevel) else str(clause.level)
            conn.execute(
                """
                INSERT INTO clauses (code, level, category, name, description, source_url)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    clause.code,
                    level,
                    clause.category,
                    clause.name,
                    clause.description,
                    clause.source_url,
                ),
            )
            return clause.code

    def get(self, db_path: DBPathLike, code: str) -> Optional[RegulationClause]:
        """按 code 查找条款。"""
        with get_connection(db_path) as conn:
            cur = conn.execute("SELECT * FROM clauses WHERE code = ?", (code,))
            row = cur.fetchone()
            if row is None:
                return None
            return self._row_to_clause(row)

    def list(
        self,
        db_path: DBPathLike,
        *,
        level: Optional[Union[str, ClauseLevel]] = None,
        category: Optional[str] = None,
    ) -> List[RegulationClause]:
        """列出条款，可按 level / category 过滤。"""
        clauses: List[str] = []
        params: List[Any] = []
        if level is not None:
            lvl = level.value if isinstance(level, ClauseLevel) else str(level)
            clauses.append("level = ?")
            params.append(lvl)
        if category:
            clauses.append("category = ?")
            params.append(category)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM clauses{where} ORDER BY code"
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return [self._row_to_clause(row) for row in cur.fetchall()]

    def search(
        self,
        db_path: DBPathLike,
        keyword: str,
    ) -> List[RegulationClause]:
        """跨 code / name / category / description 字段做 LIKE 检索（不区分大小写）。"""
        kw = f"%{keyword.strip()}%" if keyword and keyword.strip() else "%"
        sql = """
        SELECT * FROM clauses
        WHERE LOWER(code)        LIKE LOWER(?)
           OR LOWER(name)        LIKE LOWER(?)
           OR LOWER(category)    LIKE LOWER(?)
           OR LOWER(description) LIKE LOWER(?)
        ORDER BY code
        """
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, (kw, kw, kw, kw))
            return [self._row_to_clause(row) for row in cur.fetchall()]

    def update(
        self,
        db_path: DBPathLike,
        code: str,
        *,
        level: Optional[Union[str, ClauseLevel]] = None,
        category: Optional[str] = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
        source_url: Optional[str] = None,
    ) -> bool:
        """按 code 更新一条条款。"""
        sets: List[str] = []
        params: List[Any] = []
        if level is not None:
            lvl = level.value if isinstance(level, ClauseLevel) else str(level)
            sets.append("level = ?")
            params.append(lvl)
        if category is not None:
            sets.append("category = ?")
            params.append(category)
        if name is not None:
            sets.append("name = ?")
            params.append(name)
        if description is not None:
            sets.append("description = ?")
            params.append(description)
        if source_url is not None:
            sets.append("source_url = ?")
            params.append(source_url)
        if not sets:
            return False
        params.append(code)
        sql = f"UPDATE clauses SET {', '.join(sets)} WHERE code = ?"
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount > 0

    def delete(self, db_path: DBPathLike, code: str) -> bool:
        """按 code 删除一条条款。"""
        with get_connection(db_path) as conn:
            cur = conn.execute("DELETE FROM clauses WHERE code = ?", (code,))
            return cur.rowcount > 0

    def count(self, db_path: DBPathLike) -> int:
        with get_connection(db_path) as conn:
            cur = conn.execute("SELECT COUNT(*) AS c FROM clauses")
            return int(cur.fetchone()["c"])

    @staticmethod
    def _row_to_clause(row) -> RegulationClause:
        data = _row_to_dict(row)
        return RegulationClause(
            code=str(data.get("code", "")),
            name=str(data.get("name", "")),
            category=str(data.get("category", "")),
            level=ClauseLevel.coerce(data.get("level", "national")),
            description=str(data.get("description", "")),
            source_url=str(data.get("source_url", "")),
        )


# ===========================================================================
# QuestionDAO
# ===========================================================================


class QuestionDAO:
    """题库题目表 CRUD + 检索。"""

    def insert(self, db_path: DBPathLike, question: DrillQuestion) -> int:
        """插入一道题，返回新 id（int）。"""
        with get_connection(db_path) as conn:
            new_id = question.id if question.id is not None else _next_id(conn, "questions", "id")
            priority = (
                question.priority.value
                if isinstance(question.priority, QuestionPriority)
                else str(question.priority or "medium")
            )
            conn.execute(
                """
                INSERT INTO questions
                  (id, clause_code, stem, judge_criteria, evidence_required, tags, priority)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(new_id),
                    question.clause_code,
                    question.stem,
                    question.judge_criteria,
                    json.dumps(question.evidence_required or [], ensure_ascii=False),
                    json.dumps(question.tags or [], ensure_ascii=False),
                    priority,
                ),
            )
            question.id = new_id
            return new_id

    def get(self, db_path: DBPathLike, question_id: int) -> Optional[DrillQuestion]:
        with get_connection(db_path) as conn:
            cur = conn.execute("SELECT * FROM questions WHERE id = ?", (str(question_id),))
            row = cur.fetchone()
            if row is None:
                return None
            return self._row_to_question(row)

    def list(
        self,
        db_path: DBPathLike,
        *,
        clause_code: Optional[str] = None,
        priority: Optional[Union[str, QuestionPriority]] = None,
        limit: Optional[int] = None,
    ) -> List[DrillQuestion]:
        """列出题目，可按 clause_code / priority 过滤。"""
        clauses: List[str] = []
        params: List[Any] = []
        if clause_code:
            clauses.append("clause_code = ?")
            params.append(clause_code)
        if priority is not None:
            p = priority.value if isinstance(priority, QuestionPriority) else str(priority)
            clauses.append("priority = ?")
            params.append(p)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        limit_sql = f" LIMIT {int(limit)}" if limit is not None else ""
        sql = f"SELECT * FROM questions{where} ORDER BY id{limit_sql}"
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return [self._row_to_question(row) for row in cur.fetchall()]

    def search(
        self,
        db_path: DBPathLike,
        *,
        keyword: Optional[str] = None,
        clause_code: Optional[str] = None,
        tag: Optional[str] = None,
        priority: Optional[Union[str, QuestionPriority]] = None,
        limit: Optional[int] = None,
    ) -> List[DrillQuestion]:
        """多条件组合检索。

        - keyword: 在 stem / judge_criteria 中模糊匹配
        - clause_code: 精确匹配
        - tag: 在 tags JSON 数组中包含匹配
        - priority: 精确匹配
        """
        clauses: List[str] = []
        params: List[Any] = []
        if keyword and keyword.strip():
            kw = f"%{keyword.strip()}%"
            clauses.append("(LOWER(stem) LIKE LOWER(?) OR LOWER(judge_criteria) LIKE LOWER(?))")
            params.extend([kw, kw])
        if clause_code:
            clauses.append("clause_code = ?")
            params.append(clause_code)
        if tag and tag.strip():
            clauses.append("LOWER(tags) LIKE LOWER(?)")
            params.append(f'%"{tag.strip()}"%')
        if priority is not None:
            p = priority.value if isinstance(priority, QuestionPriority) else str(priority)
            clauses.append("priority = ?")
            params.append(p)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        limit_sql = f" LIMIT {int(limit)}" if limit is not None else ""
        sql = f"SELECT * FROM questions{where} ORDER BY id{limit_sql}"
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return [self._row_to_question(row) for row in cur.fetchall()]

    def update(
        self,
        db_path: DBPathLike,
        question_id: int,
        *,
        stem: Optional[str] = None,
        judge_criteria: Optional[str] = None,
        evidence_required: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        priority: Optional[Union[str, QuestionPriority]] = None,
    ) -> bool:
        sets: List[str] = []
        params: List[Any] = []
        if stem is not None:
            sets.append("stem = ?")
            params.append(stem)
        if judge_criteria is not None:
            sets.append("judge_criteria = ?")
            params.append(judge_criteria)
        if evidence_required is not None:
            sets.append("evidence_required = ?")
            params.append(json.dumps(evidence_required, ensure_ascii=False))
        if tags is not None:
            sets.append("tags = ?")
            params.append(json.dumps(tags, ensure_ascii=False))
        if priority is not None:
            p = priority.value if isinstance(priority, QuestionPriority) else str(priority)
            sets.append("priority = ?")
            params.append(p)
        if not sets:
            return False
        params.append(str(question_id))
        sql = f"UPDATE questions SET {', '.join(sets)} WHERE id = ?"
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount > 0

    def delete(self, db_path: DBPathLike, question_id: int) -> bool:
        with get_connection(db_path) as conn:
            cur = conn.execute("DELETE FROM questions WHERE id = ?", (str(question_id),))
            return cur.rowcount > 0

    def count(
        self,
        db_path: DBPathLike,
        *,
        clause_code: Optional[str] = None,
    ) -> int:
        with get_connection(db_path) as conn:
            if clause_code:
                cur = conn.execute(
                    "SELECT COUNT(*) AS c FROM questions WHERE clause_code = ?",
                    (clause_code,),
                )
            else:
                cur = conn.execute("SELECT COUNT(*) AS c FROM questions")
            return int(cur.fetchone()["c"])

    @staticmethod
    def _row_to_question(row) -> DrillQuestion:
        data = _row_to_dict(row)

        def _load_list(raw: Any) -> List[str]:
            if not raw:
                return []
            if isinstance(raw, list):
                return [str(x) for x in raw]
            try:
                v = json.loads(raw)
            except (TypeError, ValueError):
                return []
            return [str(x) for x in (v or [])]

        return DrillQuestion(
            id=int(data["id"]) if data.get("id") is not None else None,
            clause_code=str(data.get("clause_code", "")),
            stem=str(data.get("stem", "")),
            judge_criteria=str(data.get("judge_criteria", "")),
            evidence_required=_load_list(data.get("evidence_required")),
            tags=_load_list(data.get("tags")),
            priority=QuestionPriority.coerce(data.get("priority", "medium")),
        )


# ===========================================================================
# EvidenceDAO
# ===========================================================================


class EvidenceDAO:
    """证据点表 CRUD + 检索。"""

    def insert(self, db_path: DBPathLike, evidence: EvidencePoint) -> int:
        """插入一条证据点，返回新 id（int）。"""
        with get_connection(db_path) as conn:
            new_id = evidence.id if evidence.id is not None else _next_id(conn, "evidence_points", "id")
            etype = (
                evidence.evidence_type.value
                if isinstance(evidence.evidence_type, EvidenceType)
                else str(evidence.evidence_type or "document")
            )
            conn.execute(
                """
                INSERT INTO evidence_points
                  (id, question_id, name, description, evidence_type, owner_role)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(new_id),
                    str(evidence.question_id) if evidence.question_id is not None else None,
                    evidence.name,
                    evidence.description,
                    etype,
                    evidence.owner_role,
                ),
            )
            evidence.id = new_id
            return new_id

    def get(self, db_path: DBPathLike, evidence_id: int) -> Optional[EvidencePoint]:
        with get_connection(db_path) as conn:
            cur = conn.execute("SELECT * FROM evidence_points WHERE id = ?", (str(evidence_id),))
            row = cur.fetchone()
            if row is None:
                return None
            return self._row_to_evidence(row)

    def list(self, db_path: DBPathLike, question_id: Optional[int] = None) -> List[EvidencePoint]:
        """列出证据点，可按 question_id 过滤。"""
        if question_id is None:
            sql = "SELECT * FROM evidence_points ORDER BY id"
            params: List[Any] = []
        else:
            sql = "SELECT * FROM evidence_points WHERE question_id = ? ORDER BY id"
            params = [str(question_id)]
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return [self._row_to_evidence(row) for row in cur.fetchall()]

    def update(
        self,
        db_path: DBPathLike,
        evidence_id: int,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        evidence_type: Optional[Union[str, EvidenceType]] = None,
        owner_role: Optional[str] = None,
    ) -> bool:
        sets: List[str] = []
        params: List[Any] = []
        if name is not None:
            sets.append("name = ?")
            params.append(name)
        if description is not None:
            sets.append("description = ?")
            params.append(description)
        if evidence_type is not None:
            et = evidence_type.value if isinstance(evidence_type, EvidenceType) else str(evidence_type)
            sets.append("evidence_type = ?")
            params.append(et)
        if owner_role is not None:
            sets.append("owner_role = ?")
            params.append(owner_role)
        if not sets:
            return False
        params.append(str(evidence_id))
        sql = f"UPDATE evidence_points SET {', '.join(sets)} WHERE id = ?"
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount > 0

    def delete(self, db_path: DBPathLike, evidence_id: int) -> bool:
        with get_connection(db_path) as conn:
            cur = conn.execute("DELETE FROM evidence_points WHERE id = ?", (str(evidence_id),))
            return cur.rowcount > 0

    @staticmethod
    def _row_to_evidence(row) -> EvidencePoint:
        data = _row_to_dict(row)
        qid_raw = data.get("question_id")
        return EvidencePoint(
            id=int(data["id"]) if data.get("id") is not None else None,
            question_id=int(qid_raw) if qid_raw is not None and qid_raw != "" else None,
            name=str(data.get("name", "")),
            description=str(data.get("description", "")),
            evidence_type=EvidenceType.coerce(data.get("evidence_type", "document")),
            owner_role=str(data.get("owner_role", "")),
        )


# ===========================================================================
# ProgressDAO
# ===========================================================================


class ProgressDAO:
    """自查进度表 CRUD + 检索。"""

    def insert(self, db_path: DBPathLike, progress: SelfCheckProgress) -> int:
        """插入一条进度，返回新 id（int）。"""
        with get_connection(db_path) as conn:
            new_id = (
                progress.id
                if progress.id is not None
                else _next_id(conn, "self_check_progress", "id")
            )
            status = (
                progress.status.value
                if isinstance(progress.status, ProgressStatus)
                else str(progress.status or "not_started")
            )
            risk = (
                progress.risk_level.value
                if isinstance(progress.risk_level, RiskLevel)
                else str(progress.risk_level or "low")
            )
            last_updated = (
                progress.last_updated.isoformat(sep=" ")
                if isinstance(progress.last_updated, datetime)
                else str(progress.last_updated or "")
            )
            conn.execute(
                """
                INSERT INTO self_check_progress
                  (id, question_id, dept, owner, status, risk_level, last_updated, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(new_id),
                    str(progress.question_id) if progress.question_id is not None else None,
                    progress.dept,
                    progress.owner,
                    status,
                    risk,
                    last_updated,
                    progress.note,
                ),
            )
            progress.id = new_id
            return new_id

    def upsert(
        self,
        db_path: DBPathLike,
        progress: SelfCheckProgress,
        *,
        match_fields: tuple = ("question_id", "dept"),
    ) -> int:
        """按 (question_id, dept) 复合键 upsert：存在则更新 status / risk_level /
        owner / note / last_updated；不存在则插入。返回最终 id。"""
        with get_connection(db_path) as conn:
            # 查现有
            where = " AND ".join([f"{f} = ?" for f in match_fields])
            params: List[Any] = []
            for f in match_fields:
                v = getattr(progress, f, None)
                params.append(str(v) if v is not None else None)
            cur = conn.execute(
                f"SELECT id FROM self_check_progress WHERE {where}", params
            )
            row = cur.fetchone()
            if row is None:
                return self.insert(db_path, progress)
            existing_id = int(row["id"])
            self.update(
                db_path,
                existing_id,
                status=progress.status,
                risk_level=progress.risk_level,
                owner=progress.owner,
                note=progress.note,
                last_updated=progress.last_updated,
            )
            return existing_id

    def get(self, db_path: DBPathLike, progress_id: int) -> Optional[SelfCheckProgress]:
        with get_connection(db_path) as conn:
            cur = conn.execute(
                "SELECT * FROM self_check_progress WHERE id = ?", (str(progress_id),)
            )
            row = cur.fetchone()
            if row is None:
                return None
            return self._row_to_progress(row)

    def list(
        self,
        db_path: DBPathLike,
        *,
        dept: Optional[str] = None,
        status: Optional[Union[str, ProgressStatus]] = None,
        risk_level: Optional[Union[str, RiskLevel]] = None,
        question_id: Optional[int] = None,
    ) -> List[SelfCheckProgress]:
        """按部门 / 状态 / 风险等级 / 题目过滤。"""
        clauses: List[str] = []
        params: List[Any] = []
        if dept:
            clauses.append("dept = ?")
            params.append(dept)
        if status is not None:
            s = status.value if isinstance(status, ProgressStatus) else str(status)
            clauses.append("status = ?")
            params.append(s)
        if risk_level is not None:
            r = risk_level.value if isinstance(risk_level, RiskLevel) else str(risk_level)
            clauses.append("risk_level = ?")
            params.append(r)
        if question_id is not None:
            clauses.append("question_id = ?")
            params.append(str(question_id))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM self_check_progress{where} ORDER BY id"
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return [self._row_to_progress(row) for row in cur.fetchall()]

    def list_by_dept(self, db_path: DBPathLike, dept: str) -> List[SelfCheckProgress]:
        return self.list(db_path, dept=dept)

    def list_by_status(
        self,
        db_path: DBPathLike,
        status: Union[str, ProgressStatus],
    ) -> List[SelfCheckProgress]:
        return self.list(db_path, status=status)

    def update(
        self,
        db_path: DBPathLike,
        progress_id: int,
        *,
        dept: Optional[str] = None,
        owner: Optional[str] = None,
        status: Optional[Union[str, ProgressStatus]] = None,
        risk_level: Optional[Union[str, RiskLevel]] = None,
        note: Optional[str] = None,
        last_updated: Optional[datetime] = None,
    ) -> bool:
        sets: List[str] = []
        params: List[Any] = []
        if dept is not None:
            sets.append("dept = ?")
            params.append(dept)
        if owner is not None:
            sets.append("owner = ?")
            params.append(owner)
        if status is not None:
            s = status.value if isinstance(status, ProgressStatus) else str(status)
            sets.append("status = ?")
            params.append(s)
        if risk_level is not None:
            r = risk_level.value if isinstance(risk_level, RiskLevel) else str(risk_level)
            sets.append("risk_level = ?")
            params.append(r)
        if note is not None:
            sets.append("note = ?")
            params.append(note)
        if last_updated is not None:
            sets.append("last_updated = ?")
            params.append(last_updated.isoformat(sep=" ") if isinstance(last_updated, datetime) else str(last_updated))
        if not sets:
            return False
        params.append(str(progress_id))
        sql = f"UPDATE self_check_progress SET {', '.join(sets)} WHERE id = ?"
        with get_connection(db_path) as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount > 0

    def delete(self, db_path: DBPathLike, progress_id: int) -> bool:
        with get_connection(db_path) as conn:
            cur = conn.execute(
                "DELETE FROM self_check_progress WHERE id = ?", (str(progress_id),)
            )
            return cur.rowcount > 0

    def list_depts(self, db_path: DBPathLike) -> List[str]:
        """返回不重复的部门列表（按字典序）。"""
        with get_connection(db_path) as conn:
            cur = conn.execute(
                "SELECT DISTINCT dept FROM self_check_progress WHERE dept IS NOT NULL AND dept != '' ORDER BY dept"
            )
            return [str(row["dept"]) for row in cur.fetchall()]

    @staticmethod
    def _row_to_progress(row) -> SelfCheckProgress:
        data = _row_to_dict(row)
        qid_raw = data.get("question_id")
        return SelfCheckProgress(
            id=int(data["id"]) if data.get("id") is not None else None,
            question_id=int(qid_raw) if qid_raw is not None and qid_raw != "" else None,
            dept=str(data.get("dept", "")),
            owner=str(data.get("owner", "")),
            status=ProgressStatus.coerce(data.get("status", "not_started")),
            risk_level=RiskLevel.coerce(data.get("risk_level", "low")),
            last_updated=_parse_datetime(data.get("last_updated")),
            note=str(data.get("note", "")),
        )


# ===========================================================================
# LinkDAO（题库—通报双向链接）
# ===========================================================================


class LinkDAO:
    """题库—通报双向链接表 CRUD + 检索。

    - ``insert`` 写入新链接；``(question_id, notice_id)`` 上有 UNIQUE 约束，
      重复插入抛 ``sqlite3.IntegrityError``，调用方可用 ``link_question_to_notice``
      （Linker 层）做幂等处理。
    - ``delete_pair(question_id, notice_id)`` 删除指定二元组的链接。
    - ``list_for_question / list_for_notice`` 是双向查询的核心入口。
    """

    # ---- 写入 ----

    def insert(self, db_path: DBPathLike, link: QuestionNoticeLink) -> int:
        """插入一条链接，返回新 id（int）。

        ``QuestionNoticeLink.validate()`` 会被调用，不合法直接抛 ``ValueError``。
        """
        link.validate()
        with get_connection(db_path) as conn:
            new_id = link.id if link.id is not None else _next_id(
                conn, "question_notice_links", "id"
            )
            created = (
                link.created_at.isoformat(sep=" ")
                if isinstance(link.created_at, datetime)
                else (
                    str(link.created_at)
                    if link.created_at is not None
                    else None
                )
            )
            # ``created_at`` 列在 schema 中有 DEFAULT(datetime('now'))；
            # 调用方未指定时省略该列，让 DB 端用默认值
            if created is not None:
                conn.execute(
                    """
                    INSERT INTO question_notice_links
                      (id, question_id, notice_id, matched_text, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        str(new_id),
                        str(int(link.question_id)),
                        str(int(link.notice_id)),
                        link.matched_text,
                        created,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO question_notice_links
                      (id, question_id, notice_id, matched_text)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        str(new_id),
                        str(int(link.question_id)),
                        str(int(link.notice_id)),
                        link.matched_text,
                    ),
                )
            link.id = new_id
            return new_id

    def upsert(
        self,
        db_path: DBPathLike,
        question_id: int,
        notice_id: int,
        matched_text: Optional[str] = None,
    ) -> int:
        """插入或更新（仅 ``matched_text``）指定二元组，返回行 id。

        - 不存在 → INSERT，返回新 id
        - 已存在 → UPDATE matched_text，返回已存在 id
        """
        qid = int(question_id)
        nid = int(notice_id)
        if qid <= 0 or nid <= 0:
            raise ValueError(
                f"LinkDAO.upsert 要求 question_id/notice_id > 0，实际: {qid}, {nid}"
            )
        mt = matched_text.strip() if matched_text and matched_text.strip() else None
        with get_connection(db_path) as conn:
            cur = conn.execute(
                "SELECT id FROM question_notice_links WHERE question_id = ? AND notice_id = ?",
                (str(qid), str(nid)),
            )
            row = cur.fetchone()
            if row is not None:
                existing_id = int(row["id"])
                conn.execute(
                    "UPDATE question_notice_links SET matched_text = ? WHERE id = ?",
                    (mt, str(existing_id)),
                )
                return existing_id
            new_id = _next_id(conn, "question_notice_links", "id")
            conn.execute(
                """
                INSERT INTO question_notice_links
                  (id, question_id, notice_id, matched_text)
                VALUES (?, ?, ?, ?)
                """,
                (str(new_id), str(qid), str(nid), mt),
            )
            return new_id

    # ---- 单条读取 ----

    def get(self, db_path: DBPathLike, link_id: int) -> Optional[QuestionNoticeLink]:
        with get_connection(db_path) as conn:
            cur = conn.execute(
                "SELECT * FROM question_notice_links WHERE id = ?", (str(link_id),)
            )
            row = cur.fetchone()
            if row is None:
                return None
            return self._row_to_link(row)

    # ---- 删除 ----

    def delete(self, db_path: DBPathLike, link_id: int) -> bool:
        with get_connection(db_path) as conn:
            cur = conn.execute(
                "DELETE FROM question_notice_links WHERE id = ?", (str(link_id),)
            )
            return cur.rowcount > 0

    def delete_pair(
        self, db_path: DBPathLike, question_id: int, notice_id: int
    ) -> int:
        """删除指定 ``(question_id, notice_id)`` 的链接，返回受影响行数（0 或 1）。"""
        with get_connection(db_path) as conn:
            cur = conn.execute(
                """
                DELETE FROM question_notice_links
                 WHERE question_id = ? AND notice_id = ?
                """,
                (str(int(question_id)), str(int(notice_id))),
            )
            return cur.rowcount

    def delete_for_question(self, db_path: DBPathLike, question_id: int) -> int:
        """删除与 ``question_id`` 关联的全部链接，返回删除条数。"""
        with get_connection(db_path) as conn:
            cur = conn.execute(
                "DELETE FROM question_notice_links WHERE question_id = ?",
                (str(int(question_id)),),
            )
            return cur.rowcount

    def delete_for_notice(self, db_path: DBPathLike, notice_id: int) -> int:
        """删除与 ``notice_id`` 关联的全部链接，返回删除条数。"""
        with get_connection(db_path) as conn:
            cur = conn.execute(
                "DELETE FROM question_notice_links WHERE notice_id = ?",
                (str(int(notice_id)),),
            )
            return cur.rowcount

    # ---- 检索 ----

    def list_for_question(
        self, db_path: DBPathLike, question_id: int
    ) -> List[QuestionNoticeLink]:
        """列出与 ``question_id`` 关联的全部链接（按 created_at asc, id asc）。"""
        with get_connection(db_path) as conn:
            cur = conn.execute(
                """
                SELECT * FROM question_notice_links
                 WHERE question_id = ?
                 ORDER BY datetime(created_at) ASC, id ASC
                """,
                (str(int(question_id)),),
            )
            return [self._row_to_link(r) for r in cur.fetchall()]

    def list_for_notice(
        self, db_path: DBPathLike, notice_id: int
    ) -> List[QuestionNoticeLink]:
        """列出与 ``notice_id`` 关联的全部链接（按 created_at asc, id asc）。"""
        with get_connection(db_path) as conn:
            cur = conn.execute(
                """
                SELECT * FROM question_notice_links
                 WHERE notice_id = ?
                 ORDER BY datetime(created_at) ASC, id ASC
                """,
                (str(int(notice_id)),),
            )
            return [self._row_to_link(r) for r in cur.fetchall()]

    def find_pair(
        self, db_path: DBPathLike, question_id: int, notice_id: int
    ) -> Optional[QuestionNoticeLink]:
        """按二元组查找一条链接；不存在返回 None。"""
        with get_connection(db_path) as conn:
            cur = conn.execute(
                """
                SELECT * FROM question_notice_links
                 WHERE question_id = ? AND notice_id = ?
                """,
                (str(int(question_id)), str(int(notice_id))),
            )
            row = cur.fetchone()
            return self._row_to_link(row) if row else None

    # ---- 聚合 ----

    def count(self, db_path: DBPathLike) -> int:
        with get_connection(db_path, autocommit=False) as conn:
            cur = conn.execute("SELECT COUNT(*) AS c FROM question_notice_links")
            row = cur.fetchone()
            return int(row["c"]) if row else 0

    def count_for_question(self, db_path: DBPathLike, question_id: int) -> int:
        with get_connection(db_path, autocommit=False) as conn:
            cur = conn.execute(
                "SELECT COUNT(*) AS c FROM question_notice_links WHERE question_id = ?",
                (str(int(question_id)),),
            )
            row = cur.fetchone()
            return int(row["c"]) if row else 0

    def count_for_notice(self, db_path: DBPathLike, notice_id: int) -> int:
        with get_connection(db_path, autocommit=False) as conn:
            cur = conn.execute(
                "SELECT COUNT(*) AS c FROM question_notice_links WHERE notice_id = ?",
                (str(int(notice_id)),),
            )
            row = cur.fetchone()
            return int(row["c"]) if row else 0

    def list_all(self, db_path: DBPathLike) -> List[QuestionNoticeLink]:
        """按 created_at asc, id asc 返回全部链接（适合导出）。"""
        with get_connection(db_path) as conn:
            cur = conn.execute(
                """
                SELECT * FROM question_notice_links
                 ORDER BY datetime(created_at) ASC, id ASC
                """
            )
            return [self._row_to_link(r) for r in cur.fetchall()]

    # ---- 内部工具 ----

    @staticmethod
    def _row_to_link(row) -> QuestionNoticeLink:
        data = _row_to_dict(row)
        qid_raw = data.get("question_id")
        nid_raw = data.get("notice_id")
        mt_raw = data.get("matched_text")
        return QuestionNoticeLink(
            id=int(data["id"]) if data.get("id") is not None else None,
            question_id=int(qid_raw) if qid_raw not in (None, "") else None,
            notice_id=int(nid_raw) if nid_raw not in (None, "") else None,
            matched_text=str(mt_raw) if mt_raw not in (None, "") else None,
            created_at=_parse_datetime(data.get("created_at")),
        )

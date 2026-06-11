"""题库管理 — CRUD、检索、JSON/CSV 导入导出。

QuestionBankManager 是「题库」的高层入口，封装以下能力：
- CRUD：add_question / get_question / list_questions / update_question / delete_question
- 检索：search_questions（keyword / clause_code / tag / priority 任意组合）
- 批量：count_questions / get_by_clause / get_by_priority
- 导入导出：import_from_json / export_to_json / export_to_csv / import_from_csv

实现策略：
- 持久化层统一走 QuestionDAO（src/inspection_bank/storage/dao.py），
  本层只做字段归一化、批量聚合、文件 I/O 与错误聚合。
- 所有 I/O 失败 / 字段非法都不会 raise，会写入 ImportSummary 的 errors 列表，
  便于大批量导入时给出累计报告。
- 纯函数 normalize_question_input / deduplicate_by_stem / compute_priority_breakdown
  暴露为模块级 API，便于测试与复用。
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import DBPathLike, QuestionDAO
from inspection_bank.storage.db import init_db


# ---- 常量 ----

EXPORT_FORMAT_JSON = "json"
EXPORT_FORMAT_CSV = "csv"
SUPPORTED_EXPORT_FORMATS = (EXPORT_FORMAT_JSON, EXPORT_FORMAT_CSV)

# CSV 列顺序 — 与 export_to_csv 输出对齐；evidence_required / tags 用 JSON 字符串承载
CSV_COLUMNS: List[str] = [
    "id",
    "clause_code",
    "stem",
    "judge_criteria",
    "evidence_required",
    "tags",
    "priority",
    "created_at",
]

# 句内多余空白折叠（保留中文标点）
_WHITESPACE_RE = re.compile(r"[\t ]+")


# ---- Import / Export 数据类 ----


@dataclass
class ImportSummary:
    """批量导入结果汇总。"""

    total: int = 0
    inserted: int = 0
    skipped: int = 0
    failed: int = 0
    inserted_ids: List[int] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total": self.total,
            "inserted": self.inserted,
            "skipped": self.skipped,
            "failed": self.failed,
            "inserted_ids": list(self.inserted_ids),
            "errors": list(self.errors),
        }

    @property
    def error_count(self) -> int:
        return len(self.errors)


# ---- 纯函数（便于测试 & 复用） ----


def normalize_question_input(raw: Any) -> Optional[DrillQuestion]:
    """把 dict / dataclass / DrillQuestion 统一归一化为 DrillQuestion。

    - None / 空 / 非 dict 非 DrillQuestion → None（不抛错，便于批量过滤）
    - 字段缺失或类型错误 → 走 DrillQuestion.from_dict 的宽容路径
    - ``id`` 字段若存在则保留，便于从 JSON 导入时幂等更新
    """
    if raw is None:
        return None
    if isinstance(raw, DrillQuestion):
        return raw
    if not isinstance(raw, dict):
        return None
    data: Dict[str, Any] = dict(raw)
    # 兼容 list-of-evidence / dict-of-evidence 两种表达
    if "evidence_required" in data and isinstance(data["evidence_required"], dict):
        data["evidence_required"] = list(data["evidence_required"].values())
    if "tags" in data and isinstance(data["tags"], dict):
        data["tags"] = list(data["tags"].values())
    return DrillQuestion.from_dict(data)


def _normalize_stem(stem: str) -> str:
    s = str(stem or "").strip()
    if not s:
        return ""
    s = _WHITESPACE_RE.sub(" ", s)
    return s


def deduplicate_by_stem(
    questions: Iterable[DrillQuestion],
) -> List[DrillQuestion]:
    """按 stem 去重（保留首见，case-insensitive 折叠空白）。"""
    seen: Dict[str, DrillQuestion] = {}
    for q in questions:
        if not isinstance(q, DrillQuestion):
            continue
        key = _normalize_stem(q.stem).lower()
        if not key:
            continue
        if key not in seen:
            seen[key] = q
    return list(seen.values())


def compute_priority_breakdown(
    questions: Iterable[DrillQuestion],
) -> Dict[str, int]:
    """按优先级统计题目数量。"""
    out: Dict[str, int] = {p.value: 0 for p in QuestionPriority}
    for q in questions:
        if not isinstance(q, DrillQuestion):
            continue
        key = q.priority.value if isinstance(q.priority, QuestionPriority) else QuestionPriority.coerce(q.priority).value
        out[key] = out.get(key, 0) + 1
    return out


# ---- Manager 主类 ----


class QuestionBankManager:
    """题库管理 — 持久化 + 文件 I/O 一体化入口。"""

    def __init__(
        self,
        db_path: DBPathLike,
        *,
        dao: Optional[QuestionDAO] = None,
        ensure_db: bool = True,
    ) -> None:
        self.db_path = Path(db_path) if not isinstance(db_path, Path) else db_path
        self.dao = dao or QuestionDAO()
        if ensure_db:
            init_db(self.db_path)

    # ---- CRUD ----

    def add_question(self, question: DrillQuestion) -> int:
        """添加一道题；返回新 id。空 stem / 缺 clause_code → ValueError。"""
        if not isinstance(question, DrillQuestion):
            raise TypeError("question 必须是 DrillQuestion 实例")
        errs = question.validate()
        if errs:
            raise ValueError("题目不合法: " + "; ".join(errs))
        return int(self.dao.insert(self.db_path, question))

    def get_question(self, question_id: int) -> Optional[DrillQuestion]:
        return self.dao.get(self.db_path, int(question_id))

    def list_questions(
        self,
        *,
        clause_code: Optional[str] = None,
        priority: Optional[Union[str, QuestionPriority]] = None,
        limit: Optional[int] = None,
    ) -> List[DrillQuestion]:
        return self.dao.list(
            self.db_path,
            clause_code=clause_code,
            priority=priority,
            limit=limit,
        )

    def search_questions(
        self,
        *,
        keyword: Optional[str] = None,
        clause_code: Optional[str] = None,
        tag: Optional[str] = None,
        priority: Optional[Union[str, QuestionPriority]] = None,
        limit: Optional[int] = None,
    ) -> List[DrillQuestion]:
        return self.dao.search(
            self.db_path,
            keyword=keyword,
            clause_code=clause_code,
            tag=tag,
            priority=priority,
            limit=limit,
        )

    def update_question(
        self,
        question_id: int,
        *,
        stem: Optional[str] = None,
        judge_criteria: Optional[str] = None,
        evidence_required: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        priority: Optional[Union[str, QuestionPriority]] = None,
    ) -> bool:
        return self.dao.update(
            self.db_path,
            int(question_id),
            stem=stem,
            judge_criteria=judge_criteria,
            evidence_required=evidence_required,
            tags=tags,
            priority=priority,
        )

    def delete_question(self, question_id: int) -> bool:
        return self.dao.delete(self.db_path, int(question_id))

    # ---- 聚合 ----

    def count_questions(self, *, clause_code: Optional[str] = None) -> int:
        return int(self.dao.count(self.db_path, clause_code=clause_code))

    def get_by_clause(self, clause_code: str) -> List[DrillQuestion]:
        return self.list_questions(clause_code=clause_code)

    def get_by_priority(self, priority: Union[str, QuestionPriority]) -> List[DrillQuestion]:
        return self.list_questions(priority=priority)

    def priority_breakdown(self) -> Dict[str, int]:
        return compute_priority_breakdown(self.list_questions(limit=None))

    # ---- JSON 导入 ----

    def import_from_json(
        self,
        file_path: Union[str, Path],
        *,
        skip_invalid: bool = True,
        dedup_stem: bool = False,
    ) -> ImportSummary:
        """从 JSON 文件导入题目。

        支持的 JSON 形态：
        - 顶层是 list：[ {...}, {...} ]
        - 顶层是 dict 含 ``questions`` 键：{ "questions": [ ... ] }

        ``skip_invalid=True``（默认）跳过非法条目并写入 errors；
        否则抛 ValueError。
        """
        p = Path(file_path)
        summary = ImportSummary()
        if not p.exists():
            summary.errors.append(f"文件不存在: {p}")
            return summary

        try:
            raw_text = p.read_text(encoding="utf-8")
        except OSError as exc:
            summary.errors.append(f"读取失败: {exc}")
            return summary

        try:
            payload = json.loads(raw_text) if raw_text.strip() else []
        except json.JSONDecodeError as exc:
            summary.errors.append(f"JSON 解析失败: {exc}")
            return summary

        items: List[Any]
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict) and isinstance(payload.get("questions"), list):
            items = payload["questions"]
        else:
            summary.errors.append("JSON 顶层必须是 list 或包含 'questions' 键的 dict")
            return summary

        # 先去重（按 stem）
        candidates: List[DrillQuestion] = []
        for idx, raw in enumerate(items, start=1):
            q = normalize_question_input(raw)
            if q is None:
                summary.total += 1
                summary.failed += 1
                summary.errors.append(f"第 {idx} 条: 无法解析为 DrillQuestion")
                if not skip_invalid:
                    raise ValueError(summary.errors[-1])
                continue
            errs = q.validate()
            if errs:
                summary.total += 1
                summary.failed += 1
                summary.errors.append(
                    f"第 {idx} 条 ({q.stem[:30]}): " + "; ".join(errs)
                )
                if not skip_invalid:
                    raise ValueError(summary.errors[-1])
                continue
            candidates.append(q)
            summary.total += 1

        if dedup_stem:
            candidates = deduplicate_by_stem(candidates)

        # 二次去重：与已存在的 stem 比对
        existing = self.list_questions(limit=None)
        existing_stems = {
            _normalize_stem(q.stem).lower() for q in existing if q.stem
        }
        for q in candidates:
            key = _normalize_stem(q.stem).lower()
            if key in existing_stems:
                summary.skipped += 1
                summary.errors.append(f"重复题干，跳过: {q.stem[:30]}")
                continue
            try:
                new_id = self.add_question(q)
                summary.inserted += 1
                summary.inserted_ids.append(new_id)
                existing_stems.add(key)
            except (ValueError, TypeError) as exc:
                summary.failed += 1
                summary.errors.append(f"写入失败 ({q.stem[:30]}): {exc}")

        return summary

    # ---- JSON 导出 ----

    def export_to_json(
        self,
        file_path: Union[str, Path],
        questions: Optional[Sequence[DrillQuestion]] = None,
        *,
        ensure_ascii: bool = False,
        indent: int = 2,
    ) -> int:
        """导出题目为 JSON 文件；返回写入条目数。"""
        items = list(questions) if questions is not None else self.list_questions(limit=None)
        payload = {
            "questions": [self._question_to_exportable(q) for q in items],
            "count": len(items),
            "exported_at": datetime.now().isoformat(timespec="seconds"),
        }
        p = Path(file_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(payload, ensure_ascii=ensure_ascii, indent=indent),
            encoding="utf-8",
        )
        return len(items)

    # ---- CSV 导出 ----

    def export_to_csv(
        self,
        file_path: Union[str, Path],
        questions: Optional[Sequence[DrillQuestion]] = None,
    ) -> int:
        """导出题目为 CSV（evidence_required / tags 用 JSON 字符串承载）。"""
        items = list(questions) if questions is not None else self.list_questions(limit=None)
        p = Path(file_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        # Windows 下加 newline='' 防止空行
        with p.open("w", encoding="utf-8-sig", newline="") as f:  # utf-8-sig 便于 Excel
            writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            for q in items:
                row = self._question_to_exportable(q)
                row["evidence_required"] = json.dumps(
                    row.get("evidence_required", []), ensure_ascii=False
                )
                row["tags"] = json.dumps(row.get("tags", []), ensure_ascii=False)
                writer.writerow({k: row.get(k, "") for k in CSV_COLUMNS})
        return len(items)

    def export_to_format(
        self,
        fmt: str,
        file_path: Union[str, Path],
        questions: Optional[Sequence[DrillQuestion]] = None,
    ) -> int:
        """按 fmt（json / csv）分发导出。"""
        fmt_lc = (fmt or "").strip().lower()
        if fmt_lc == EXPORT_FORMAT_JSON:
            return self.export_to_json(file_path, questions)
        if fmt_lc == EXPORT_FORMAT_CSV:
            return self.export_to_csv(file_path, questions)
        raise ValueError(
            f"不支持的导出格式: {fmt!r}（仅支持 {SUPPORTED_EXPORT_FORMATS}）"
        )

    # ---- CSV 导入（可选） ----

    def import_from_csv(
        self,
        file_path: Union[str, Path],
        *,
        skip_invalid: bool = True,
    ) -> ImportSummary:
        """从 CSV 文件导入题目（与 export_to_csv 输出一致）。"""
        p = Path(file_path)
        summary = ImportSummary()
        if not p.exists():
            summary.errors.append(f"文件不存在: {p}")
            return summary
        try:
            with p.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                rows = list(reader)
        except OSError as exc:
            summary.errors.append(f"读取失败: {exc}")
            return summary

        for idx, row in enumerate(rows, start=1):
            try:
                q = self._csv_row_to_question(row)
            except Exception as exc:  # noqa: BLE001
                summary.total += 1
                summary.failed += 1
                summary.errors.append(f"第 {idx} 行解析失败: {exc}")
                if not skip_invalid:
                    raise ValueError(summary.errors[-1])
                continue
            errs = q.validate()
            if errs:
                summary.total += 1
                summary.failed += 1
                summary.errors.append(f"第 {idx} 行: " + "; ".join(errs))
                if not skip_invalid:
                    raise ValueError(summary.errors[-1])
                continue
            try:
                new_id = self.add_question(q)
                summary.total += 1
                summary.inserted += 1
                summary.inserted_ids.append(new_id)
            except (ValueError, TypeError) as exc:
                summary.total += 1
                summary.failed += 1
                summary.errors.append(f"第 {idx} 行写入失败: {exc}")
                if not skip_invalid:
                    raise ValueError(summary.errors[-1])
        return summary

    # ---- 内部辅助 ----

    @staticmethod
    def _question_to_exportable(q: DrillQuestion) -> Dict[str, Any]:
        d = q.to_dict()
        # id 留 None 表示未入库；非空才转 int
        if d.get("id") is None:
            d["id"] = ""
        else:
            d["id"] = int(d["id"])
        return d

    @staticmethod
    def _csv_row_to_question(row: Dict[str, str]) -> DrillQuestion:
        def _split_json_list(raw: str) -> List[str]:
            s = (raw or "").strip()
            if not s:
                return []
            try:
                v = json.loads(s)
            except json.JSONDecodeError:
                # 容错：以 ; 或 , 分隔
                sep = ";" if ";" in s else ","
                v = [t.strip() for t in s.split(sep) if t.strip()]
            if not isinstance(v, list):
                return []
            return [str(x) for x in v]

        return DrillQuestion(
            id=None,
            clause_code=str(row.get("clause_code", "")).strip(),
            stem=str(row.get("stem", "")).strip(),
            judge_criteria=str(row.get("judge_criteria", "")).strip(),
            evidence_required=_split_json_list(row.get("evidence_required", "")),
            tags=_split_json_list(row.get("tags", "")),
            priority=QuestionPriority.coerce(row.get("priority", "medium")),
        )


# ---- 便利：从 list[dict] 直接构造 manager 并导入 ----


def questions_from_dicts(items: Iterable[Dict[str, Any]]) -> List[DrillQuestion]:
    """把 list[dict] 转 list[DrillQuestion]（归一化 + 过滤非法）。"""
    out: List[DrillQuestion] = []
    for raw in items:
        q = normalize_question_input(raw)
        if q is None:
            continue
        if q.validate():
            continue
        out.append(q)
    return out


def questions_to_csv_text(questions: Sequence[DrillQuestion]) -> str:
    """内存中把题目序列序列化为 CSV 文本（便于嵌入报告 / 单测）。"""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS)
    writer.writeheader()
    for q in questions:
        mgr = QuestionBankManager  # noqa: F841 (silence linter)
        # 复用 manager 内部序列化（避免重复实现）
        # 直接调用静态方法即可
        d = QuestionBankManager._question_to_exportable(q)
        d["evidence_required"] = json.dumps(d.get("evidence_required", []), ensure_ascii=False)
        d["tags"] = json.dumps(d.get("tags", []), ensure_ascii=False)
        writer.writerow({k: d.get(k, "") for k in CSV_COLUMNS})
    return buf.getvalue()

"""QuestionBankManager 单元测试 — 覆盖 CRUD、检索、JSON/CSV 导入导出。

测试结构：
- TestNormalizeQuestionInput：纯函数 normalize_question_input 各种入口
- TestDeduplicateByStem：纯函数 deduplicate_by_stem
- TestComputePriorityBreakdown：纯函数 compute_priority_breakdown
- TestImportSummaryDataclass：数据类 to_dict / error_count
- TestManagerCRUD：QuestionBankManager 的 add / get / list / update / delete / count
- TestManagerSearch：search / list / get_by_clause / get_by_priority / priority_breakdown
- TestExportJSON：export_to_json 各种形态
- TestExportCSV：export_to_csv + 字节头
- TestImportJSON：import_from_json list / dict 包裹 / 非法 / 重复 stem / dedup / skip_invalid
- TestImportCSV：import_from_csv 正常 / 非法 / 不存在
- TestExportToFormat：export_to_format 分发 + 非法 fmt
- TestQuestionsFromDicts：便利函数
- TestQuestionsToCsvText：内存 CSV
- TestIntegrationEndToEnd：JSON 导出 → 重新导入到新库 → 内容一致
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from inspection_bank.bank import (
    CSV_COLUMNS,
    EXPORT_FORMAT_CSV,
    EXPORT_FORMAT_JSON,
    ImportSummary,
    QuestionBankManager,
    compute_priority_breakdown,
    deduplicate_by_stem,
    normalize_question_input,
    questions_from_dicts,
    questions_to_csv_text,
)
from inspection_bank.models.clause import ClauseLevel, RegulationClause
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import ClauseDAO
from inspection_bank.storage.db import init_db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    p = tmp_path / "bank_test.db"
    init_db(p)
    # 预置两条 clause 供外键约束
    ClauseDAO().insert(
        p,
        RegulationClause(
            code="CLAUSE-A",
            level=ClauseLevel.NATIONAL,
            category="收费",
            name="A 类条款",
            description="测试用 A",
            source_url="https://example.com/a",
        ),
    )
    ClauseDAO().insert(
        p,
        RegulationClause(
            code="CLAUSE-B",
            level=ClauseLevel.PROVINCIAL,
            category="用药",
            name="B 类条款",
            description="测试用 B",
            source_url="https://example.com/b",
        ),
    )
    return p


@pytest.fixture
def manager(db_path: Path) -> QuestionBankManager:
    return QuestionBankManager(db_path, ensure_db=False)


def make_question(
    code: str = "CLAUSE-A",
    stem: str = "默认题干",
    *,
    priority: QuestionPriority = QuestionPriority.MEDIUM,
    tags: List[str] | None = None,
    evidence: List[str] | None = None,
) -> DrillQuestion:
    return DrillQuestion(
        clause_code=code,
        stem=stem,
        judge_criteria="判定标准 - 满足即通过",
        evidence_required=evidence or ["证据1", "证据2"],
        tags=tags or ["tag-默认"],
        priority=priority,
    )


# ---------------------------------------------------------------------------
# TestNormalizeQuestionInput
# ---------------------------------------------------------------------------


class TestNormalizeQuestionInput:
    def test_none(self):
        assert normalize_question_input(None) is None

    def test_non_dict_non_dataclass(self):
        assert normalize_question_input("not a question") is None
        assert normalize_question_input(123) is None
        assert normalize_question_input(["list"]) is None

    def test_drilling_question_passthrough(self):
        q = make_question(stem="passthrough")
        out = normalize_question_input(q)
        assert out is q

    def test_dict_with_evidence_list(self):
        out = normalize_question_input(
            {
                "clause_code": "CLAUSE-A",
                "stem": "测试",
                "judge_criteria": "标准",
                "evidence_required": ["e1"],
                "tags": ["t1"],
                "priority": "high",
            }
        )
        assert isinstance(out, DrillQuestion)
        assert out.stem == "测试"
        assert out.priority is QuestionPriority.HIGH

    def test_dict_with_evidence_dict_legacy(self):
        """兼容 dict 形态的 evidence / tags。"""
        out = normalize_question_input(
            {
                "clause_code": "CLAUSE-A",
                "stem": "legacy",
                "judge_criteria": "标准",
                "evidence_required": {"k": "evidence_v"},
                "tags": {"k": "tag_v"},
                "priority": "low",
            }
        )
        assert isinstance(out, DrillQuestion)
        assert out.evidence_required == ["evidence_v"]
        assert out.tags == ["tag_v"]
        assert out.priority is QuestionPriority.LOW

    def test_empty_dict_returns_invalid_question(self):
        out = normalize_question_input({})
        assert isinstance(out, DrillQuestion)
        assert not out.is_valid()


# ---------------------------------------------------------------------------
# TestDeduplicateByStem
# ---------------------------------------------------------------------------


class TestDeduplicateByStem:
    def test_empty(self):
        assert deduplicate_by_stem([]) == []

    def test_no_duplicates(self):
        qs = [make_question(stem=f"s{i}") for i in range(3)]
        out = deduplicate_by_stem(qs)
        assert len(out) == 3

    def test_duplicate_stem_keeps_first(self):
        qs = [
            make_question(stem="重复题干", priority=QuestionPriority.HIGH),
            make_question(stem="重复题干", priority=QuestionPriority.LOW),
            make_question(stem="唯一题干"),
        ]
        out = deduplicate_by_stem(qs)
        assert len(out) == 2
        assert out[0].stem == "重复题干"
        assert out[0].priority is QuestionPriority.HIGH  # 保留首见

    def test_case_insensitive_and_whitespace(self):
        qs = [
            make_question(stem="题干  同一"),
            make_question(stem="  题干 同一  "),
            make_question(stem="题 干 同 一"),  # 折叠空白后不同
        ]
        out = deduplicate_by_stem(qs)
        assert len(out) == 2  # 前两条视为同 stem

    def test_non_question_skipped(self):
        out = deduplicate_by_stem([make_question(stem="a"), "not a question", None])  # type: ignore[list-item]
        assert len(out) == 1

    def test_empty_stem_skipped(self):
        out = deduplicate_by_stem([make_question(stem=""), make_question(stem="a")])
        assert len(out) == 1


# ---------------------------------------------------------------------------
# TestComputePriorityBreakdown
# ---------------------------------------------------------------------------


class TestComputePriorityBreakdown:
    def test_empty(self):
        assert compute_priority_breakdown([]) == {"high": 0, "medium": 0, "low": 0}

    def test_mixed(self):
        qs = [
            make_question(stem="a", priority=QuestionPriority.HIGH),
            make_question(stem="b", priority=QuestionPriority.HIGH),
            make_question(stem="c", priority=QuestionPriority.MEDIUM),
            make_question(stem="d", priority=QuestionPriority.LOW),
        ]
        assert compute_priority_breakdown(qs) == {"high": 2, "medium": 1, "low": 1}

    def test_string_priority_coerced(self):
        qs = [make_question(stem="a"), DrillQuestion(clause_code="CLAUSE-A", stem="b", judge_criteria="x", evidence_required=["e"], priority="high")]  # type: ignore[arg-type]
        # make_question 默认 medium；第二个显式 high
        out = compute_priority_breakdown(qs)
        assert out["high"] == 1
        assert out["medium"] == 1

    def test_invalid_priority_ignored(self):
        out = compute_priority_breakdown([make_question(stem="a"), "garbage"])  # type: ignore[list-item]
        assert out["medium"] == 1


# ---------------------------------------------------------------------------
# TestImportSummaryDataclass
# ---------------------------------------------------------------------------


class TestImportSummaryDataclass:
    def test_defaults(self):
        s = ImportSummary()
        assert s.total == 0
        assert s.inserted == 0
        assert s.skipped == 0
        assert s.failed == 0
        assert s.inserted_ids == []
        assert s.errors == []
        assert s.error_count == 0

    def test_to_dict(self):
        s = ImportSummary(total=3, inserted=2, failed=1, inserted_ids=[1, 2], errors=["e1"])
        d = s.to_dict()
        assert d["total"] == 3
        assert d["inserted_ids"] == [1, 2]
        assert d["errors"] == ["e1"]

    def test_error_count(self):
        s = ImportSummary(errors=["a", "b"])
        assert s.error_count == 2


# ---------------------------------------------------------------------------
# TestManagerCRUD
# ---------------------------------------------------------------------------


class TestManagerCRUD:
    def test_add_and_get(self, manager: QuestionBankManager):
        qid = manager.add_question(make_question(stem="CRUD 测试"))
        assert isinstance(qid, int) and qid > 0
        got = manager.get_question(qid)
        assert got is not None
        assert got.stem == "CRUD 测试"

    def test_add_validates(self, manager: QuestionBankManager):
        bad = DrillQuestion(clause_code="", stem="", judge_criteria="", evidence_required=[])
        with pytest.raises(ValueError):
            manager.add_question(bad)

    def test_add_type_error(self, manager: QuestionBankManager):
        with pytest.raises(TypeError):
            manager.add_question("not a question")  # type: ignore[arg-type]

    def test_get_nonexistent(self, manager: QuestionBankManager):
        assert manager.get_question(999) is None

    def test_list_questions(self, manager: QuestionBankManager):
        manager.add_question(make_question(stem="q1"))
        manager.add_question(make_question(stem="q2"))
        manager.add_question(make_question(stem="q3", code="CLAUSE-B"))
        all_qs = manager.list_questions()
        assert len(all_qs) == 3
        a_qs = manager.list_questions(clause_code="CLAUSE-A")
        assert len(a_qs) == 2

    def test_list_questions_priority_filter(self, manager: QuestionBankManager):
        manager.add_question(make_question(stem="h", priority=QuestionPriority.HIGH))
        manager.add_question(make_question(stem="l", priority=QuestionPriority.LOW))
        out = manager.list_questions(priority="high")
        assert len(out) == 1
        assert out[0].priority is QuestionPriority.HIGH

    def test_list_questions_limit(self, manager: QuestionBankManager):
        for i in range(5):
            manager.add_question(make_question(stem=f"q{i}"))
        assert len(manager.list_questions(limit=2)) == 2

    def test_update_question(self, manager: QuestionBankManager):
        qid = manager.add_question(make_question(stem="orig"))
        ok = manager.update_question(qid, stem="updated", priority="high")
        assert ok is True
        got = manager.get_question(qid)
        assert got is not None and got.stem == "updated"
        assert got.priority is QuestionPriority.HIGH

    def test_update_question_no_fields(self, manager: QuestionBankManager):
        qid = manager.add_question(make_question(stem="orig"))
        ok = manager.update_question(qid)
        assert ok is False  # 无更新字段，返回 False

    def test_update_question_not_found(self, manager: QuestionBankManager):
        ok = manager.update_question(999, stem="ghost")
        assert ok is False

    def test_delete_question(self, manager: QuestionBankManager):
        qid = manager.add_question(make_question(stem="to_delete"))
        assert manager.delete_question(qid) is True
        assert manager.get_question(qid) is None

    def test_delete_question_not_found(self, manager: QuestionBankManager):
        assert manager.delete_question(999) is False


# ---------------------------------------------------------------------------
# TestManagerSearch
# ---------------------------------------------------------------------------


class TestManagerSearch:
    def test_search_keyword(self, manager: QuestionBankManager):
        manager.add_question(make_question(stem="高值耗材登记"))
        manager.add_question(make_question(stem="特病备案"))
        out = manager.search_questions(keyword="高值")
        assert len(out) == 1
        assert "高值" in out[0].stem

    def test_search_tag(self, manager: QuestionBankManager):
        manager.add_question(make_question(stem="a", tags=["收费"]))
        manager.add_question(make_question(stem="b", tags=["用药"]))
        out = manager.search_questions(tag="收费")
        assert len(out) == 1
        assert "收费" in out[0].tags

    def test_search_combined(self, manager: QuestionBankManager):
        manager.add_question(make_question(stem="a", tags=["收费"], priority=QuestionPriority.HIGH, code="CLAUSE-A"))
        manager.add_question(make_question(stem="a2", tags=["收费"], priority=QuestionPriority.LOW, code="CLAUSE-A"))
        manager.add_question(make_question(stem="b", tags=["收费"], priority=QuestionPriority.HIGH, code="CLAUSE-B"))
        out = manager.search_questions(
            keyword="a", clause_code="CLAUSE-A", tag="收费", priority="high"
        )
        assert len(out) == 1
        assert out[0].stem == "a"

    def test_count_questions(self, manager: QuestionBankManager):
        manager.add_question(make_question(stem="a"))
        manager.add_question(make_question(stem="b"))
        manager.add_question(make_question(stem="c", code="CLAUSE-B"))
        assert manager.count_questions() == 3
        assert manager.count_questions(clause_code="CLAUSE-A") == 2

    def test_get_by_clause(self, manager: QuestionBankManager):
        manager.add_question(make_question(stem="a1", code="CLAUSE-A"))
        manager.add_question(make_question(stem="a2", code="CLAUSE-A"))
        manager.add_question(make_question(stem="b1", code="CLAUSE-B"))
        out = manager.get_by_clause("CLAUSE-A")
        assert len(out) == 2
        assert all(q.clause_code == "CLAUSE-A" for q in out)

    def test_get_by_priority(self, manager: QuestionBankManager):
        manager.add_question(make_question(stem="h", priority=QuestionPriority.HIGH))
        manager.add_question(make_question(stem="l", priority=QuestionPriority.LOW))
        out = manager.get_by_priority("high")
        assert len(out) == 1
        assert out[0].priority is QuestionPriority.HIGH

    def test_priority_breakdown(self, manager: QuestionBankManager):
        manager.add_question(make_question(stem="a", priority=QuestionPriority.HIGH))
        manager.add_question(make_question(stem="b", priority=QuestionPriority.HIGH))
        manager.add_question(make_question(stem="c", priority=QuestionPriority.MEDIUM))
        out = manager.priority_breakdown()
        assert out == {"high": 2, "medium": 1, "low": 0}


# ---------------------------------------------------------------------------
# TestExportJSON
# ---------------------------------------------------------------------------


class TestExportJSON:
    def test_export_all(self, manager: QuestionBankManager, tmp_path: Path):
        manager.add_question(make_question(stem="a"))
        manager.add_question(make_question(stem="b"))
        out = tmp_path / "out.json"
        n = manager.export_to_json(out)
        assert n == 2
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["count"] == 2
        assert len(data["questions"]) == 2
        assert "exported_at" in data

    def test_export_subset(self, manager: QuestionBankManager, tmp_path: Path):
        manager.add_question(make_question(stem="a", code="CLAUSE-A"))
        manager.add_question(make_question(stem="b", code="CLAUSE-B"))
        out = tmp_path / "out.json"
        a_qs = manager.list_questions(clause_code="CLAUSE-A")
        n = manager.export_to_json(out, questions=a_qs)
        assert n == 1
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["questions"][0]["clause_code"] == "CLAUSE-A"

    def test_export_empty(self, manager: QuestionBankManager, tmp_path: Path):
        out = tmp_path / "out.json"
        n = manager.export_to_json(out)
        assert n == 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["count"] == 0
        assert data["questions"] == []

    def test_export_creates_parent_dirs(self, manager: QuestionBankManager, tmp_path: Path):
        out = tmp_path / "subdir" / "nested" / "out.json"
        manager.export_to_json(out)
        assert out.exists()
        assert out.parent.is_dir()

    def test_export_chinese_unicode(self, manager: QuestionBankManager, tmp_path: Path):
        manager.add_question(make_question(stem="中文题干"))
        out = tmp_path / "out.json"
        manager.export_to_json(out)
        text = out.read_text(encoding="utf-8")
        assert "中文题干" in text


# ---------------------------------------------------------------------------
# TestExportCSV
# ---------------------------------------------------------------------------


class TestExportCSV:
    def test_export_columns(self, manager: QuestionBankManager, tmp_path: Path):
        manager.add_question(make_question(stem="a"))
        out = tmp_path / "out.csv"
        n = manager.export_to_csv(out)
        assert n == 1
        text = out.read_text(encoding="utf-8-sig")
        reader = csv.reader(io.StringIO(text))
        rows = list(reader)
        assert rows[0] == CSV_COLUMNS
        assert len(rows) == 2

    def test_export_evidence_tags_as_json_string(
        self, manager: QuestionBankManager, tmp_path: Path
    ):
        manager.add_question(
            make_question(stem="a", evidence=["e1", "e2"], tags=["t1"])
        )
        out = tmp_path / "out.csv"
        manager.export_to_csv(out)
        text = out.read_text(encoding="utf-8-sig")
        assert '"e1"' in text and '"e2"' in text
        assert '"t1"' in text

    def test_export_empty(self, manager: QuestionBankManager, tmp_path: Path):
        out = tmp_path / "out.csv"
        n = manager.export_to_csv(out)
        assert n == 0
        text = out.read_text(encoding="utf-8-sig")
        reader = csv.reader(io.StringIO(text))
        rows = list(reader)
        assert len(rows) == 1  # header only

    def test_export_creates_parent_dirs(self, manager: QuestionBankManager, tmp_path: Path):
        out = tmp_path / "a" / "b" / "out.csv"
        manager.export_to_csv(out)
        assert out.exists()


# ---------------------------------------------------------------------------
# TestImportJSON
# ---------------------------------------------------------------------------


class TestImportJSON:
    def test_import_list_payload(self, manager: QuestionBankManager, tmp_path: Path):
        items = [
            {
                "clause_code": "CLAUSE-A",
                "stem": "imported 1",
                "judge_criteria": "judge",
                "evidence_required": ["e1"],
                "tags": ["t"],
                "priority": "high",
            },
            {
                "clause_code": "CLAUSE-A",
                "stem": "imported 2",
                "judge_criteria": "judge",
                "evidence_required": ["e1"],
                "tags": ["t"],
                "priority": "medium",
            },
        ]
        f = tmp_path / "in.json"
        f.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        summary = manager.import_from_json(f)
        assert summary.total == 2
        assert summary.inserted == 2
        assert summary.failed == 0
        assert len(manager.list_questions()) == 2

    def test_import_dict_payload_with_questions_key(
        self, manager: QuestionBankManager, tmp_path: Path
    ):
        payload = {
            "questions": [
                {
                    "clause_code": "CLAUSE-A",
                    "stem": "dict-wrapped",
                    "judge_criteria": "j",
                    "evidence_required": ["e"],
                    "tags": ["t"],
                    "priority": "low",
                }
            ]
        }
        f = tmp_path / "in.json"
        f.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        summary = manager.import_from_json(f)
        assert summary.inserted == 1

    def test_import_invalid_json(self, manager: QuestionBankManager, tmp_path: Path):
        f = tmp_path / "bad.json"
        f.write_text("{ not json", encoding="utf-8")
        summary = manager.import_from_json(f)
        assert summary.inserted == 0
        assert any("JSON 解析失败" in e for e in summary.errors)

    def test_import_wrong_top_level(self, manager: QuestionBankManager, tmp_path: Path):
        f = tmp_path / "bad.json"
        f.write_text(json.dumps("just a string"), encoding="utf-8")
        summary = manager.import_from_json(f)
        assert any("顶层必须是 list" in e for e in summary.errors)

    def test_import_missing_file(self, manager: QuestionBankManager, tmp_path: Path):
        summary = manager.import_from_json(tmp_path / "nope.json")
        assert summary.inserted == 0
        assert any("文件不存在" in e for e in summary.errors)

    def test_import_invalid_items_skipped(self, manager: QuestionBankManager, tmp_path: Path):
        items = [
            {"clause_code": "CLAUSE-A", "stem": "good", "judge_criteria": "j", "evidence_required": ["e"], "tags": [], "priority": "high"},
            {"clause_code": "CLAUSE-A", "stem": "", "judge_criteria": "j", "evidence_required": ["e"], "tags": [], "priority": "high"},  # 空 stem
            "not a dict",
            None,
        ]
        f = tmp_path / "in.json"
        f.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        summary = manager.import_from_json(f)
        assert summary.inserted == 1
        assert summary.failed == 3

    def test_import_dedup_stem(self, manager: QuestionBankManager, tmp_path: Path):
        items = [
            {"clause_code": "CLAUSE-A", "stem": "dup", "judge_criteria": "j", "evidence_required": ["e"], "tags": [], "priority": "high"},
            {"clause_code": "CLAUSE-A", "stem": "dup", "judge_criteria": "j", "evidence_required": ["e"], "tags": [], "priority": "high"},
        ]
        f = tmp_path / "in.json"
        f.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        summary = manager.import_from_json(f, dedup_stem=True)
        assert summary.inserted == 1

    def test_import_skips_existing_stem(self, manager: QuestionBankManager, tmp_path: Path):
        manager.add_question(make_question(stem="exists"))
        items = [
            {"clause_code": "CLAUSE-A", "stem": "exists", "judge_criteria": "j", "evidence_required": ["e"], "tags": [], "priority": "high"},
            {"clause_code": "CLAUSE-A", "stem": "new", "judge_criteria": "j", "evidence_required": ["e"], "tags": [], "priority": "high"},
        ]
        f = tmp_path / "in.json"
        f.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        summary = manager.import_from_json(f)
        assert summary.inserted == 1
        assert summary.skipped == 1

    def test_import_raises_when_not_skip(self, manager: QuestionBankManager, tmp_path: Path):
        items = [{"clause_code": "CLAUSE-A", "stem": "", "judge_criteria": "j", "evidence_required": ["e"], "tags": [], "priority": "high"}]
        f = tmp_path / "in.json"
        f.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        with pytest.raises(ValueError):
            manager.import_from_json(f, skip_invalid=False)


# ---------------------------------------------------------------------------
# TestImportCSV
# ---------------------------------------------------------------------------


class TestImportCSV:
    def test_import_csv_round_trip(
        self, manager: QuestionBankManager, tmp_path: Path
    ):
        manager.add_question(make_question(stem="a", tags=["t1"], evidence=["e1"]))
        manager.add_question(make_question(stem="b", tags=["t2"], evidence=["e2"]))
        f = tmp_path / "out.csv"
        manager.export_to_csv(f)
        # 新 db 必须先 init_db
        new_db = tmp_path / "new.db"
        init_db(new_db)
        ClauseDAO().insert(
            new_db,
            RegulationClause(
                code="CLAUSE-A", level=ClauseLevel.NATIONAL, category="x", name="A"
            ),
        )
        mgr2 = QuestionBankManager(new_db, ensure_db=False)
        summary = mgr2.import_from_csv(f)
        assert summary.inserted == 2

    def test_import_csv_missing_file(
        self, manager: QuestionBankManager, tmp_path: Path
    ):
        summary = manager.import_from_csv(tmp_path / "missing.csv")
        assert any("文件不存在" in e for e in summary.errors)

    def test_import_csv_raises_when_not_skip(
        self, manager: QuestionBankManager, tmp_path: Path
    ):
        f = tmp_path / "bad.csv"
        with f.open("w", encoding="utf-8-sig", newline="") as fp:
            writer = csv.DictWriter(fp, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            writer.writerow(
                {
                    "id": "",
                    "clause_code": "CLAUSE-A",
                    "stem": "",
                    "judge_criteria": "j",
                    "evidence_required": "[]",
                    "tags": "[]",
                    "priority": "high",
                }
            )
        with pytest.raises(ValueError):
            manager.import_from_csv(f, skip_invalid=False)


# ---------------------------------------------------------------------------
# TestExportToFormat
# ---------------------------------------------------------------------------


class TestExportToFormat:
    def test_json_format(self, manager: QuestionBankManager, tmp_path: Path):
        manager.add_question(make_question(stem="a"))
        out = tmp_path / "out.json"
        n = manager.export_to_format(EXPORT_FORMAT_JSON, out)
        assert n == 1
        data = json.loads(out.read_text(encoding="utf-8"))
        assert "questions" in data

    def test_csv_format(self, manager: QuestionBankManager, tmp_path: Path):
        manager.add_question(make_question(stem="a"))
        out = tmp_path / "out.csv"
        n = manager.export_to_format(EXPORT_FORMAT_CSV, out)
        assert n == 1
        text = out.read_text(encoding="utf-8-sig")
        assert "clause_code" in text

    def test_invalid_format(self, manager: QuestionBankManager, tmp_path: Path):
        with pytest.raises(ValueError):
            manager.export_to_format("xml", tmp_path / "out.xml")

    def test_format_case_insensitive(self, manager: QuestionBankManager, tmp_path: Path):
        manager.add_question(make_question(stem="a"))
        out = tmp_path / "out.json"
        n = manager.export_to_format("JSON", out)
        assert n == 1


# ---------------------------------------------------------------------------
# TestQuestionsFromDicts
# ---------------------------------------------------------------------------


class TestQuestionsFromDicts:
    def test_normal(self):
        items = [
            {
                "clause_code": "CLAUSE-A",
                "stem": "a",
                "judge_criteria": "j",
                "evidence_required": ["e"],
                "tags": [],
                "priority": "high",
            },
            {
                "clause_code": "CLAUSE-A",
                "stem": "b",
                "judge_criteria": "j",
                "evidence_required": ["e"],
                "tags": [],
                "priority": "low",
            },
        ]
        out = questions_from_dicts(items)
        assert len(out) == 2
        assert all(isinstance(q, DrillQuestion) for q in out)

    def test_invalid_dropped(self):
        items = [
            {"clause_code": "CLAUSE-A", "stem": "good", "judge_criteria": "j", "evidence_required": ["e"], "tags": [], "priority": "high"},
            {"clause_code": "CLAUSE-A", "stem": "", "judge_criteria": "j", "evidence_required": ["e"], "tags": [], "priority": "high"},  # invalid
            "garbage",
        ]
        out = questions_from_dicts(items)
        assert len(out) == 1


# ---------------------------------------------------------------------------
# TestQuestionsToCsvText
# ---------------------------------------------------------------------------


class TestQuestionsToCsvText:
    def test_basic(self):
        qs = [make_question(stem="a"), make_question(stem="b")]
        text = questions_to_csv_text(qs)
        reader = csv.reader(io.StringIO(text))
        rows = list(reader)
        assert rows[0] == CSV_COLUMNS
        assert len(rows) == 3  # header + 2

    def test_empty(self):
        text = questions_to_csv_text([])
        assert CSV_COLUMNS[0] in text


# ---------------------------------------------------------------------------
# TestIntegrationEndToEnd
# ---------------------------------------------------------------------------


class TestIntegrationEndToEnd:
    def test_json_export_import_roundtrip(
        self, db_path: Path, tmp_path: Path
    ):
        # 1) 在 db 写入 3 条题目
        mgr1 = QuestionBankManager(db_path, ensure_db=False)
        mgr1.add_question(make_question(stem="e2e-1", priority=QuestionPriority.HIGH, tags=["t1"]))
        mgr1.add_question(make_question(stem="e2e-2", priority=QuestionPriority.MEDIUM, tags=["t2"]))
        mgr1.add_question(make_question(stem="e2e-3", priority=QuestionPriority.LOW, tags=["t3"]))

        # 2) 导出
        json_out = tmp_path / "dump.json"
        n = mgr1.export_to_json(json_out)
        assert n == 3

        # 3) 新库导入
        new_db = tmp_path / "fresh.db"
        init_db(new_db)
        ClauseDAO().insert(
            new_db,
            RegulationClause(
                code="CLAUSE-A",
                level=ClauseLevel.NATIONAL,
                category="x",
                name="A",
            ),
        )
        mgr2 = QuestionBankManager(new_db, ensure_db=False)
        summary = mgr2.import_from_json(json_out)
        assert summary.inserted == 3
        assert summary.failed == 0

        # 4) 内容核对
        all_qs = mgr2.list_questions()
        stems = {q.stem for q in all_qs}
        assert stems == {"e2e-1", "e2e-2", "e2e-3"}
        priorities = {q.priority.value for q in all_qs}
        assert priorities == {"high", "medium", "low"}

    def test_csv_export_import_roundtrip(
        self, db_path: Path, tmp_path: Path
    ):
        mgr1 = QuestionBankManager(db_path, ensure_db=False)
        mgr1.add_question(make_question(stem="c1", evidence=["e1", "e2"], tags=["t1"]))
        mgr1.add_question(make_question(stem="c2", evidence=["e3"], tags=["t2", "t3"]))

        csv_out = tmp_path / "dump.csv"
        n = mgr1.export_to_csv(csv_out)
        assert n == 2

        new_db = tmp_path / "fresh2.db"
        init_db(new_db)
        ClauseDAO().insert(
            new_db,
            RegulationClause(
                code="CLAUSE-A",
                level=ClauseLevel.NATIONAL,
                category="x",
                name="A",
            ),
        )
        mgr2 = QuestionBankManager(new_db, ensure_db=False)
        summary = mgr2.import_from_csv(csv_out)
        assert summary.inserted == 2
        all_qs = mgr2.list_questions()
        assert {q.stem for q in all_qs} == {"c1", "c2"}
        c1 = next(q for q in all_qs if q.stem == "c1")
        assert c1.evidence_required == ["e1", "e2"]
        assert c1.tags == ["t1"]

    def test_idempotent_reimport(
        self, manager: QuestionBankManager, tmp_path: Path
    ):
        manager.add_question(make_question(stem="idempotent"))
        f = tmp_path / "out.json"
        manager.export_to_json(f)
        # 重新导入 → 重复 stem 应被 skipped
        summary = manager.import_from_json(f)
        assert summary.skipped == 1
        assert summary.inserted == 0
        # 库里仍然只有 1 条
        assert manager.count_questions() == 1

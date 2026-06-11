"""本地 JSON 通报导入器单元测试。

覆盖：
- ``validate_notice``：合法 / 缺字段 / 错日期 / 错 URL / 错 clause_hits 结构
- ``load_local_notices``：
  - 正常导入（多文件）
  - 自动建库（DB 不存在）
  - url 去重（重复 url 计入 skipped）
  - 文件损坏 / JSON 解析失败 / 字段缺失（计入 failed，不抛错）
  - 空目录 / 不存在目录
  - 多通报 JSON 数组
  - 子目录递归查找
  - 写入后 NoticeDAO.list 能查到
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from inspection_bank.collector import ImportSummary
from inspection_bank.collector.local_loader import (
    load_local_notices,
    validate_notice,
)
from inspection_bank.storage.dao import NoticeDAO
from inspection_bank.storage.db import DEFAULT_DB_FILENAME, init_db


# ---------------------------------------------------------------------------
# 测试夹具与工厂
# ---------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """自动初始化的临时 DB 路径。"""
    p = tmp_path / DEFAULT_DB_FILENAME
    init_db(p)
    return p


@pytest.fixture
def empty_db_path(tmp_path: Path) -> Path:
    """未初始化的 DB 路径，用于测试 ``init_db_if_missing=True`` 自动建表。"""
    return tmp_path / DEFAULT_DB_FILENAME


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """空的数据目录。"""
    d = tmp_path / "raw"
    d.mkdir()
    return d


def write_notice(
    base: Path,
    name: str,
    *,
    source: str = "国家医保局",
    region: str = "北京",
    publish_date: str = "2025-08-01",
    title: str = "某院高值耗材登记不规范被通报",
    content: str = "通报全文内容……" * 10,
    url: str | None = None,
    clause_hits: list | None = None,
) -> Path:
    """写一份合法 JSON 通报到 ``base / name``，返回文件路径。"""
    payload: dict = {
        "source": source,
        "region": region,
        "publish_date": publish_date,
        "title": title,
        "content": content,
        "url": url or f"https://example.com/notice/{name}",
    }
    if clause_hits is not None:
        payload["clause_hits"] = clause_hits
    fp = base / name
    fp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return fp


# ---------------------------------------------------------------------------
# TestValidateNotice
# ---------------------------------------------------------------------------


class TestValidateNotice:
    def test_valid_minimal(self):
        d = {
            "source": "国家医保局",
            "title": "标题",
            "content": "正文",
            "publish_date": "2025-01-01",
            "url": "https://example.com/n1",
        }
        assert validate_notice(d) == []

    def test_missing_source(self):
        d = {
            "source": "",
            "title": "t",
            "content": "c",
            "publish_date": "2025-01-01",
        }
        errs = validate_notice(d)
        assert any("source" in e for e in errs)

    def test_missing_title(self):
        d = {
            "source": "国家医保局",
            "title": "   ",
            "content": "c",
            "publish_date": "2025-01-01",
        }
        errs = validate_notice(d)
        assert any("title" in e for e in errs)

    def test_missing_content(self):
        d = {
            "source": "国家医保局",
            "title": "t",
            "content": "",
            "publish_date": "2025-01-01",
        }
        errs = validate_notice(d)
        assert any("content" in e for e in errs)

    def test_missing_publish_date(self):
        d = {
            "source": "国家医保局",
            "title": "t",
            "content": "c",
            "publish_date": "",
        }
        errs = validate_notice(d)
        assert any("publish_date" in e for e in errs)

    def test_invalid_publish_date(self):
        d = {
            "source": "国家医保局",
            "title": "t",
            "content": "c",
            "publish_date": "2025/01/01",
        }
        errs = validate_notice(d)
        assert any("publish_date" in e for e in errs)

    def test_invalid_url(self):
        d = {
            "source": "国家医保局",
            "title": "t",
            "content": "c",
            "publish_date": "2025-01-01",
            "url": "ftp://example.com/n1",
        }
        errs = validate_notice(d)
        assert any("url" in e for e in errs)

    def test_url_empty_allowed(self):
        d = {
            "source": "国家医保局",
            "title": "t",
            "content": "c",
            "publish_date": "2025-01-01",
            "url": "",
        }
        assert validate_notice(d) == []

    def test_clause_hits_must_be_list(self):
        d = {
            "source": "国家医保局",
            "title": "t",
            "content": "c",
            "publish_date": "2025-01-01",
            "clause_hits": "not a list",
        }
        errs = validate_notice(d)
        assert any("clause_hits" in e for e in errs)

    def test_clause_hits_each_dict_with_code(self):
        d = {
            "source": "国家医保局",
            "title": "t",
            "content": "c",
            "publish_date": "2025-01-01",
            "clause_hits": [{"matched_text": "x"}],
        }
        errs = validate_notice(d)
        assert any("clause_hits[0].code" in e for e in errs)

    def test_clause_hits_each_must_be_dict(self):
        d = {
            "source": "国家医保局",
            "title": "t",
            "content": "c",
            "publish_date": "2025-01-01",
            "clause_hits": ["a string"],
        }
        errs = validate_notice(d)
        assert any("clause_hits[0]" in e for e in errs)

    def test_clause_hits_valid(self):
        d = {
            "source": "国家医保局",
            "title": "t",
            "content": "c",
            "publish_date": "2025-01-01",
            "clause_hits": [
                {"code": "C01", "matched_text": "重复收费", "confidence": 0.9},
            ],
        }
        assert validate_notice(d) == []

    def test_non_dict_input(self):
        errs = validate_notice(["not", "a", "dict"])
        assert errs
        assert "JSON object" in errs[0]

    def test_iso_datetime_publish_date_accepted(self):
        d = {
            "source": "国家医保局",
            "title": "t",
            "content": "c",
            "publish_date": "2025-01-01T00:00:00",
        }
        assert validate_notice(d) == []


# ---------------------------------------------------------------------------
# TestLoadLocalNotices
# ---------------------------------------------------------------------------


class TestLoadLocalNotices:
    def test_empty_directory(self, data_dir: Path, db_path: Path):
        summary = load_local_notices(data_dir, db_path)
        assert isinstance(summary, ImportSummary)
        assert summary.imported == 0
        assert summary.skipped == 0
        assert summary.failed == 0
        # 空目录算一个 failure 提示
        assert any("未找到" in r for r in summary.failure_reasons)

    def test_nonexistent_directory(self, tmp_path: Path, db_path: Path):
        summary = load_local_notices(tmp_path / "nope", db_path)
        assert summary.imported == 0
        assert any("不存在" in r for r in summary.failure_reasons)

    def test_imports_single_file(self, data_dir: Path, db_path: Path):
        write_notice(data_dir, "n1.json")
        summary = load_local_notices(data_dir, db_path)
        assert summary.imported == 1
        assert summary.skipped == 0
        assert summary.failed == 0

        # 验证 DB 已写入
        dao = NoticeDAO()
        rows = dao.list(db_path)
        assert len(rows) == 1
        assert rows[0].title.startswith("某院")
        assert rows[0].publish_date is not None
        assert rows[0].publish_date.year == 2025

    def test_imports_multiple_files(self, data_dir: Path, db_path: Path):
        for i in range(5):
            write_notice(data_dir, f"n{i}.json", title=f"通报{i}")
        summary = load_local_notices(data_dir, db_path)
        assert summary.imported == 5
        assert summary.failed == 0

        dao = NoticeDAO()
        assert dao.count(db_path) == 5

    def test_skips_duplicate_url(self, data_dir: Path, db_path: Path):
        # 第一次导入
        write_notice(data_dir, "n1.json", url="https://example.com/notice/dup")
        s1 = load_local_notices(data_dir, db_path)
        assert s1.imported == 1

        # 移除第一次的文件，再写入同 url 的新文件 → 第二次应被跳过
        (data_dir / "n1.json").unlink()
        write_notice(
            data_dir,
            "n2.json",
            url="https://example.com/notice/dup",
            title="同名 url 不同标题",
        )
        s2 = load_local_notices(data_dir, db_path)
        assert s2.skipped == 1
        assert s2.imported == 0

        # 库内仍然只有 1 条
        assert NoticeDAO().count(db_path) == 1

    def test_failed_json_parse(self, data_dir: Path, db_path: Path):
        bad = data_dir / "broken.json"
        bad.write_text("{not valid json", encoding="utf-8")
        write_notice(data_dir, "good.json")

        summary = load_local_notices(data_dir, db_path)
        assert summary.imported == 1
        assert summary.failed == 1
        assert any("broken.json" in r and "JSON" in r for r in summary.failure_reasons)

    def test_failed_field_validation(self, data_dir: Path, db_path: Path):
        # 缺 title
        payload = {
            "source": "国家医保局",
            "title": "",
            "content": "c",
            "publish_date": "2025-01-01",
        }
        (data_dir / "bad.json").write_text(json.dumps(payload), encoding="utf-8")
        write_notice(data_dir, "good.json")

        summary = load_local_notices(data_dir, db_path)
        assert summary.imported == 1
        assert summary.failed == 1
        assert any("bad.json" in r for r in summary.failure_reasons)

    def test_failed_when_db_write_raises(self, data_dir: Path, db_path: Path,
                                          monkeypatch):
        """DB 写入抛错时不中断整体，计入 failed。"""
        write_notice(data_dir, "n1.json")
        write_notice(data_dir, "n2.json")

        def boom(*args, **kwargs):
            raise RuntimeError("simulated db error")

        monkeypatch.setattr(NoticeDAO, "insert", boom)

        summary = load_local_notices(data_dir, db_path)
        assert summary.imported == 0
        assert summary.failed == 2
        assert all("DB 写入失败" in r for r in summary.failure_reasons)

    def test_auto_init_db(self, data_dir: Path, empty_db_path: Path):
        """DB 不存在时自动建表。"""
        assert not empty_db_path.exists()
        write_notice(data_dir, "n1.json")

        summary = load_local_notices(data_dir, empty_db_path)
        assert summary.imported == 1
        assert empty_db_path.exists()
        # 库已建好，可正常读出
        assert NoticeDAO().count(empty_db_path) == 1

    def test_skip_init_db_when_disabled(self, data_dir: Path, empty_db_path: Path):
        """``init_db_if_missing=False`` 时不自动建表 → 写入失败 → 计入 failed。"""
        write_notice(data_dir, "n1.json")
        summary = load_local_notices(
            data_dir, empty_db_path, init_db_if_missing=False
        )
        # 表不存在 → 写入失败
        assert summary.imported == 0
        assert summary.failed == 1

    def test_recursive_subdirectory(self, data_dir: Path, db_path: Path):
        sub = data_dir / "2025" / "q3"
        sub.mkdir(parents=True)
        write_notice(data_dir, "root.json")
        write_notice(sub, "nested.json", title="子目录通报")
        summary = load_local_notices(data_dir, db_path)
        assert summary.imported == 2
        titles = {n.title for n in NoticeDAO().list(db_path)}
        assert "子目录通报" in titles

    def test_array_form_first_only_with_warning(self, data_dir: Path, db_path: Path, caplog):
        """JSON 数组含多条时只取第一条，记 warning 提示拆分（不计入 failed）。"""
        import logging
        caplog.set_level(logging.INFO)

        items = [
            {
                "source": "国家医保局",
                "title": f"通报{i}",
                "content": "c",
                "publish_date": "2025-01-01",
                "url": f"https://example.com/notice/arr{i}",
            }
            for i in range(3)
        ]
        (data_dir / "arr.json").write_text(
            json.dumps(items, ensure_ascii=False), encoding="utf-8"
        )

        summary = load_local_notices(data_dir, db_path)
        assert summary.imported == 1
        assert summary.failed == 0
        # warning 走 logger，不进 failure_reasons
        assert any("仅导入第一条" in r for r in caplog.messages)

        dao = NoticeDAO()
        rows = dao.list(db_path)
        assert len(rows) == 1

    def test_empty_array_file_fails(self, data_dir: Path, db_path: Path):
        (data_dir / "empty.json").write_text("[]", encoding="utf-8")
        summary = load_local_notices(data_dir, db_path)
        assert summary.failed == 1
        assert any("empty.json" in r for r in summary.failure_reasons)

    def test_clause_hits_round_trip(self, data_dir: Path, db_path: Path):
        hits = [
            {"code": "C01", "matched_text": "重复收费", "confidence": 0.9},
            {"code": "C05", "matched_text": "超量开药", "confidence": 0.7},
        ]
        write_notice(data_dir, "n1.json", clause_hits=hits)
        summary = load_local_notices(data_dir, db_path)
        assert summary.imported == 1

        rows = NoticeDAO().list(db_path)
        assert len(rows) == 1
        loaded_hits = rows[0].clause_hits
        assert len(loaded_hits) == 2
        assert loaded_hits[0].code == "C01"
        assert loaded_hits[0].matched_text == "重复收费"
        assert abs(loaded_hits[0].confidence - 0.9) < 1e-6

    def test_empty_url_not_deduped(self, data_dir: Path, db_path: Path):
        """url 为空时不应互相去重。"""
        write_notice(data_dir, "n1.json", url="")
        write_notice(data_dir, "n2.json", url="")
        summary = load_local_notices(data_dir, db_path)
        assert summary.imported == 2
        assert summary.skipped == 0

    def test_id_assigned_sequentially(self, data_dir: Path, db_path: Path):
        write_notice(data_dir, "a.json")
        write_notice(data_dir, "b.json")
        write_notice(data_dir, "c.json")
        summary = load_local_notices(data_dir, db_path)
        assert summary.imported == 3
        ids = sorted(n.id for n in NoticeDAO().list(db_path))
        assert ids == [1, 2, 3]


# ---------------------------------------------------------------------------
# TestImportSummary
# ---------------------------------------------------------------------------


class TestImportSummary:
    def test_to_dict_keys(self):
        s = ImportSummary(imported=2, skipped=1, failed=0, failure_reasons=[])
        d = s.to_dict()
        assert d["imported"] == 2
        assert d["skipped"] == 1
        assert d["failed"] == 0
        assert d["total"] == 3
        assert d["failure_reasons"] == []

    def test_total(self):
        s = ImportSummary(imported=2, skipped=3, failed=1)
        assert s.total == 6

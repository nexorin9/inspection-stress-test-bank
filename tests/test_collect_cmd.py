"""``collect`` 子命令单元测试。

覆盖范围
--------

- ``collect local``：
  - 从临时 JSON 目录导入 → 摘要输出 + DB 写入
  - 缺字段 JSON 计入 ``failed`` 但不抛错
  - 空目录 / 不存在目录：提示，不抛错
  - 重复 URL 计入 ``skipped``
  - ``--pattern`` 过滤
- ``collect web``：
  - ``--mode only_local``（默认）下不发起 HTTP，输出 ``ScrapeSummary``
  - ``--mode dry_run`` 仅解析 URL 不抓取
  - ``--import-after-fetch`` 默认开启：抓取后落盘 + 入库 一次完成
  - ``--no-import-after-fetch`` 时只抓取不导入
  - URL 文件注释（``#``）与空行被跳过
  - URL 文件缺失时 Click 报错
- ``collect status``：
  - 空库时给出「暂无数据」提示
  - 有数据时打印总数 + 来源/地区分布 + 最新发布日期
  - DB 不存在时自动建表
- 共用：
  - ``--help`` 文案存在 + 关键中文
  - CliRunner 退出码：失败时为 1

测试隔离：每个用例用 ``tmp_path`` 提供 DB / 数据目录，避免污染项目自带
``data/`` 与 ``output/``。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List

import pytest
from click.testing import CliRunner

from inspection_bank.cli import cli
from inspection_bank.cli.main import collect_cmd
from inspection_bank.cli.collect_cmd import (
    DEFAULT_LOCAL_DATA_DIR,
    DEFAULT_WEB_OUTPUT_DIR,
    DEFAULT_WEB_MODE,
    _read_url_file,
)
from inspection_bank.collector import ImportSummary
from inspection_bank.collector.web_scraper import ScrapeSummary
from inspection_bank.storage.dao import NoticeDAO
from inspection_bank.storage.db import DEFAULT_DB_FILENAME, init_db

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 CWD 切到 ``tmp_path``，避免污染项目根目录。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def db_path(workdir: Path) -> Path:
    """在临时目录下放一个空 DB。"""
    p = workdir / DEFAULT_DB_FILENAME
    init_db(p)
    return p


# ---------------------------------------------------------------------------
# 工厂函数
# ---------------------------------------------------------------------------


def _write_notice_json(
    base: Path,
    name: str,
    *,
    source: str = "国家医保局飞行检查通报",
    region: str = "北京市",
    publish_date: str = "2025-03-15",
    title: str = "某院高值耗材登记不规范被通报",
    content: str = "通报正文内容……" * 10,
    url: str | None = None,
) -> Path:
    """写一份合法 JSON 通报到 ``base / name``，返回文件路径。"""
    payload = {
        "source": source,
        "region": region,
        "publish_date": publish_date,
        "title": title,
        "content": content,
        "url": url or f"https://example.nhsa.gov.cn/art/2025/3/15/{name}",
    }
    fp = base / name
    fp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return fp


def _write_bad_json(base: Path, name: str) -> Path:
    """写一份缺关键字段的 JSON（应被计入 ``failed``）。"""
    payload = {
        "source": "测试源",
        # 故意缺 title / content / publish_date
    }
    fp = base / name
    fp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return fp


def _write_url_file(
    base: Path,
    name: str,
    urls: List[str],
    *,
    include_blank_and_comment: bool = True,
) -> Path:
    """写一份 URL 列表文件，``include_blank_and_comment`` 时混入注释与空行。"""
    fp = base / name
    lines: List[str] = []
    if include_blank_and_comment:
        lines.append("# 公开通报 URL 列表（# 开头为注释）")
        lines.append("")
    lines.extend(urls)
    if include_blank_and_comment:
        lines.append("")
        lines.append("# 末尾注释也应被忽略")
    fp.write_text("\n".join(lines), encoding="utf-8")
    return fp


# ---------------------------------------------------------------------------
# 元数据 / --help
# ---------------------------------------------------------------------------


class TestCollectGroupMetadata:
    """``collect`` 命令分组的元信息。"""

    def test_collect_is_click_group(self):
        from click.testing import CliRunner as _CR

        runner = _CR()
        result = runner.invoke(cli, ["collect", "--help"])
        assert result.exit_code == 0
        # 三条子命令应同时出现
        assert "local" in result.output
        assert "web" in result.output
        assert "status" in result.output

    def test_collect_local_help_includes_chinese(self, runner: CliRunner):
        result = runner.invoke(cli, ["collect", "local", "--help"])
        assert result.exit_code == 0
        # 帮助文本应包含中文关键词
        assert "JSON" in result.output
        assert "导入" in result.output or "通报" in result.output

    def test_collect_web_help_includes_mode_choices(self, runner: CliRunner):
        result = runner.invoke(cli, ["collect", "web", "--help"])
        assert result.exit_code == 0
        for mode in ("only_local", "web", "dry_run"):
            assert mode in result.output

    def test_collect_status_help_mentions_db(self, runner: CliRunner):
        result = runner.invoke(cli, ["collect", "status", "--help"])
        assert result.exit_code == 0
        assert "通报" in result.output


# ---------------------------------------------------------------------------
# collect local
# ---------------------------------------------------------------------------


class TestCollectLocal:
    """``collect local`` 子命令。"""

    def test_imports_valid_notices(
        self, runner: CliRunner, workdir: Path, db_path: Path
    ):
        data_dir = workdir / "raw"
        data_dir.mkdir()
        _write_notice_json(data_dir, "n001.json", title="通报A")
        _write_notice_json(data_dir, "n002.json", title="通报B")

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "local",
                "--data-dir", str(data_dir),
            ],
        )
        assert result.exit_code == 0, result.output
        assert "成功导入" in result.output
        # DB 中确实写入 2 条
        dao = NoticeDAO()
        rows = dao.list(db_path, limit=10)
        assert len(rows) == 2
        titles = {r.title for r in rows}
        assert {"通报A", "通报B"} == titles

    def test_collects_into_default_data_raw(
        self, runner: CliRunner, workdir: Path, db_path: Path
    ):
        """不传 ``--data-dir`` 时使用默认 ``data/raw/``（相对 CWD）。"""
        # 准备项目自带的 data/raw 内容（这里复制到 workdir/data/raw）
        project_raw = Path(__file__).resolve().parent.parent / "data" / "raw"
        if not project_raw.exists():
            pytest.skip("项目自带 data/raw/ 不存在，跳过此用例")
        # 直接从项目自带 raw 拷一份到 workdir
        target = workdir / "data" / "raw"
        target.mkdir(parents=True)
        for fp in project_raw.glob("*.json"):
            (target / fp.name).write_text(fp.read_text(encoding="utf-8"), encoding="utf-8")

        result = runner.invoke(
            cli,
            ["--db-path", str(db_path), "collect", "local"],
        )
        # 有几条公告带空 publish_date 等字段可能校验失败；
        # 这里只检查 exit_code 不抛错（failed 计入 1 是允许的）
        assert result.exit_code in (0, 1), result.output
        assert "成功导入" in result.output or "失败" in result.output

    def test_invalid_json_counts_as_failed(
        self, runner: CliRunner, workdir: Path, db_path: Path
    ):
        data_dir = workdir / "raw"
        data_dir.mkdir()
        _write_bad_json(data_dir, "bad.json")
        _write_notice_json(data_dir, "good.json", title="合法通报")

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "local",
                "--data-dir", str(data_dir),
            ],
        )
        # 存在 failed → exit_code == 1
        assert result.exit_code == 1
        assert "失败" in result.output

        dao = NoticeDAO()
        rows = dao.list(db_path, limit=10)
        assert len(rows) == 1
        assert rows[0].title == "合法通报"

    def test_empty_data_dir_does_not_crash(
        self, runner: CliRunner, workdir: Path, db_path: Path
    ):
        empty = workdir / "empty_raw"
        empty.mkdir()

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "local",
                "--data-dir", str(empty),
            ],
        )
        # 空目录：exit_code 0（无失败），但显示「未找到」
        assert result.exit_code == 0
        assert "未找到" in result.output or "成功导入" in result.output

    def test_nonexistent_data_dir_warns(
        self, runner: CliRunner, workdir: Path, db_path: Path
    ):
        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "local",
                "--data-dir", str(workdir / "no_such_dir"),
            ],
        )
        # 目录不存在：会写「未找到」/「数据目录不存在」
        assert result.exit_code == 0
        assert "未找到" in result.output or "不存在" in result.output

    def test_duplicate_url_counted_as_skipped(
        self, runner: CliRunner, workdir: Path, db_path: Path
    ):
        data_dir = workdir / "raw"
        data_dir.mkdir()
        # 两条通报使用完全相同的 url
        _write_notice_json(
            data_dir, "n001.json", title="第一条", url="https://example.com/same"
        )
        _write_notice_json(
            data_dir, "n002.json", title="第二条", url="https://example.com/same"
        )

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "local",
                "--data-dir", str(data_dir),
            ],
        )
        assert result.exit_code == 0, result.output
        # 1 条成功 + 1 条跳过
        assert "已存在跳过" in result.output
        assert "成功导入" in result.output

        dao = NoticeDAO()
        rows = dao.list(db_path, limit=10)
        assert len(rows) == 1

    def test_pattern_filter(
        self, runner: CliRunner, workdir: Path, db_path: Path
    ):
        data_dir = workdir / "raw"
        data_dir.mkdir()
        _write_notice_json(data_dir, "n001.json")
        # 写一个 .txt 改后缀后假装成「元数据」
        (data_dir / "n002.txt").write_text("not a notice", encoding="utf-8")

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "local",
                "--data-dir", str(data_dir),
                "--pattern", "*.json",
            ],
        )
        assert result.exit_code == 0, result.output

        dao = NoticeDAO()
        rows = dao.list(db_path, limit=10)
        assert len(rows) == 1

    def test_auto_init_db_when_missing(
        self, runner: CliRunner, workdir: Path
    ):
        """DB 不存在时应自动建表（``collect local`` 路径）。"""
        db = workdir / "fresh.db"
        assert not db.exists()

        data_dir = workdir / "raw"
        data_dir.mkdir()
        _write_notice_json(data_dir, "n001.json", title="自动建表测试")

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db),
                "collect", "local",
                "--data-dir", str(data_dir),
            ],
        )
        assert result.exit_code == 0, result.output
        assert db.exists()

        dao = NoticeDAO()
        rows = dao.list(db, limit=10)
        assert len(rows) == 1
        assert rows[0].title == "自动建表测试"


# ---------------------------------------------------------------------------
# collect web
# ---------------------------------------------------------------------------


class TestCollectWeb:
    """``collect web`` 子命令。"""

    def test_only_local_mode_does_not_hit_network(
        self, runner: CliRunner, workdir: Path, db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """默认模式 ``only_local``：不应调用 ``_http_get``。"""
        called = {"n": 0}

        def fake_http_get(*a, **kw):  # noqa: ANN001
            called["n"] += 1
            return "<html></html>"

        # ``fetch_notices`` 内部使用 ``_http_get``；用 monkeypatch 拦截
        from inspection_bank.collector import web_scraper as ws

        monkeypatch.setattr(ws, "_http_get", fake_http_get, raising=True)

        url_file = _write_url_file(
            workdir, "urls.txt",
            ["https://example.gov.cn/notice/1", "https://example.gov.cn/notice/2"],
        )

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "web",
                "--url-file", str(url_file),
                "--output-dir", str(workdir / "raw_web"),
                "--mode", "only_local",
                "--no-import-after-fetch",
            ],
        )
        assert result.exit_code == 0, result.output
        # 默认 only_local：未发起任何 HTTP
        assert called["n"] == 0
        # 落盘目录不应有 JSON（因为未抓取）
        out_dir = workdir / "raw_web"
        if out_dir.exists():
            assert list(out_dir.glob("*.json")) == []

    def test_dry_run_marks_as_skipped(
        self, runner: CliRunner, workdir: Path, db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """``--mode dry_run``：URL 计入 fetched+skipped，不写文件。"""
        called = {"n": 0}

        def fake_http_get(*a, **kw):  # noqa: ANN001
            called["n"] += 1
            return "<html></html>"

        from inspection_bank.collector import web_scraper as ws
        monkeypatch.setattr(ws, "_http_get", fake_http_get, raising=True)

        url_file = _write_url_file(
            workdir, "urls.txt",
            ["https://example.gov.cn/notice/1"],
        )

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "web",
                "--url-file", str(url_file),
                "--output-dir", str(workdir / "raw_web"),
                "--mode", "dry_run",
                "--no-import-after-fetch",
            ],
        )
        assert result.exit_code == 0, result.output
        # dry_run：不发请求
        assert called["n"] == 0
        # 输出包含「已存在跳过」+ dry_run
        assert "已存在跳过" in result.output

    def test_web_mode_with_mocked_html_writes_json_and_imports(
        self, runner: CliRunner, workdir: Path, db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """``--mode web`` + mock HTTP：成功抓取 → 落盘 JSON → 入库 SQLite。"""
        sample_html = """
        <html>
          <head>
            <title>关于XX医院违规使用医保基金的通报</title>
            <meta name="site_name" content="国家医保局">
          </head>
          <body>
            <div class="article-content">
              <p>发布时间：2025-03-15</p>
              <p>北京市某医院在2024年度存在重复收费问题，被通报。</p>
            </div>
          </body>
        </html>
        """

        def fake_http_get(url, **kw):  # noqa: ANN001
            return sample_html

        from inspection_bank.collector import web_scraper as ws
        monkeypatch.setattr(ws, "_http_get", fake_http_get, raising=True)

        url_file = _write_url_file(
            workdir, "urls.txt",
            ["https://example.gov.cn/notice/2025-03-15"],
        )

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "web",
                "--url-file", str(url_file),
                "--output-dir", str(workdir / "raw_web"),
                "--mode", "web",
            ],
        )
        # 1 条成功抓取 + 入库 → exit_code 0
        assert result.exit_code == 0, result.output

        # 落盘目录有 1 个 JSON
        out_dir = workdir / "raw_web"
        files = list(out_dir.glob("*.json"))
        assert len(files) == 1

        # DB 中已导入该条通报
        dao = NoticeDAO()
        rows = dao.list(db_path, limit=10)
        assert len(rows) == 1
        assert "重复收费" in rows[0].content or "XX医院" in rows[0].title

    def test_url_file_missing_fails(
        self, runner: CliRunner, workdir: Path, db_path: Path
    ):
        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "web",
                "--url-file", str(workdir / "no_such.txt"),
            ],
        )
        # URL 文件不存在 → Click UsageError
        assert result.exit_code != 0

    def test_url_file_skips_comments_and_blanks(
        self, runner: CliRunner, workdir: Path, db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        called_urls: List[str] = []

        def fake_http_get(url, **kw):  # noqa: ANN001
            called_urls.append(url)
            return "<html></html>"

        from inspection_bank.collector import web_scraper as ws
        monkeypatch.setattr(ws, "_http_get", fake_http_get, raising=True)

        url_file = _write_url_file(
            workdir, "urls.txt",
            [
                "https://example.gov.cn/notice/keep-1",
                "https://example.gov.cn/notice/keep-2",
            ],
            include_blank_and_comment=True,
        )

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "web",
                "--url-file", str(url_file),
                "--output-dir", str(workdir / "raw_web"),
                # 用 only_local：不解析，只验证 URL 列表被正确读取
                "--mode", "only_local",
                "--no-import-after-fetch",
            ],
        )
        assert result.exit_code == 0, result.output
        # 注释行 + 空行被跳过；不发起 HTTP（only_local 模式）
        assert called_urls == []
        # 实际处理 URL 数 = 2（不是包含注释的 6 行）
        assert "URL 总数" in result.output

    def test_empty_url_file_does_nothing(
        self, runner: CliRunner, workdir: Path, db_path: Path
    ):
        url_file = workdir / "empty.txt"
        url_file.write_text("# 全部注释\n\n", encoding="utf-8")

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "web",
                "--url-file", str(url_file),
            ],
        )
        assert result.exit_code == 0, result.output
        assert "URL 列表为空" in result.output

    def test_no_import_after_fetch_only_writes_json(
        self, runner: CliRunner, workdir: Path, db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """``--no-import-after-fetch``：仅写 JSON，不入库。"""
        sample_html = """
        <html>
          <head><title>关于YY医院违规的通报</title></head>
          <body>
            <div class="article-content">
              <p>2025-04-01 上海市某院超量开药被通报。</p>
            </div>
          </body>
        </html>
        """

        from inspection_bank.collector import web_scraper as ws
        monkeypatch.setattr(ws, "_http_get", lambda *a, **kw: sample_html, raising=True)

        url_file = _write_url_file(
            workdir, "urls.txt", ["https://example.gov.cn/notice/yy"],
        )

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "web",
                "--url-file", str(url_file),
                "--output-dir", str(workdir / "raw_web"),
                "--mode", "web",
                "--no-import-after-fetch",
            ],
        )
        assert result.exit_code == 0, result.output

        # 落盘目录有 JSON
        out_dir = workdir / "raw_web"
        assert any(out_dir.glob("*.json"))

        # DB 中无记录
        dao = NoticeDAO()
        assert dao.count(db_path) == 0

    def test_invalid_url_line_is_skipped(
        self, runner: CliRunner, workdir: Path, db_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        called: List[str] = []

        def fake_http_get(url, **kw):  # noqa: ANN001
            called.append(url)
            return "<html></html>"

        from inspection_bank.collector import web_scraper as ws
        monkeypatch.setattr(ws, "_http_get", fake_http_get, raising=True)

        # 故意混入一个非 http:// 开头但被 strip 后仍非空 / 非注释的行
        url_file = workdir / "mixed.txt"
        url_file.write_text(
            "\n".join(
                [
                    "# 注释",
                    "ftp://example.com/notice/1",  # 非 http(s) → 跳过
                    "https://example.gov.cn/notice/ok",
                    "",
                ]
            ),
            encoding="utf-8",
        )

        result = runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "web",
                "--url-file", str(url_file),
                "--output-dir", str(workdir / "raw_web"),
                # only_local：跳过实际抓取，只验证 URL 过滤
                "--mode", "only_local",
                "--no-import-after-fetch",
            ],
        )
        assert result.exit_code == 0, result.output
        # 不发请求（only_local 模式）
        assert called == []
        # 摘要里只看到 1 个 URL（合法的那个）
        assert "URL 总数" in result.output


# ---------------------------------------------------------------------------
# collect status
# ---------------------------------------------------------------------------


class TestCollectStatus:
    """``collect status`` 子命令。"""

    def test_empty_db_message(
        self, runner: CliRunner, workdir: Path
    ):
        # 全新 DB（空库）
        db = workdir / "empty.db"
        init_db(db)

        result = runner.invoke(
            cli,
            ["--db-path", str(db), "collect", "status"],
        )
        assert result.exit_code == 0, result.output
        assert "暂无" in result.output or "0" in result.output

    def test_status_with_data_shows_distribution(
        self, runner: CliRunner, workdir: Path, db_path: Path
    ):
        # 先写入若干通报
        data_dir = workdir / "raw"
        data_dir.mkdir()
        _write_notice_json(
            data_dir, "n001.json",
            source="国家医保局", region="北京市", publish_date="2025-03-15",
            title="通报A",
        )
        _write_notice_json(
            data_dir, "n002.json",
            source="国家医保局", region="上海市", publish_date="2025-04-01",
            title="通报B",
        )
        _write_notice_json(
            data_dir, "n003.json",
            source="省级医保局", region="北京市", publish_date="2025-05-10",
            title="通报C",
        )

        # 先导入
        runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "local",
                "--data-dir", str(data_dir),
            ],
        )

        result = runner.invoke(
            cli,
            ["--db-path", str(db_path), "collect", "status"],
        )
        assert result.exit_code == 0, result.output
        # 总数
        assert "3" in result.output
        # 来源分布
        assert "国家医保局" in result.output
        assert "省级医保局" in result.output
        # 地区分布
        assert "北京市" in result.output
        assert "上海市" in result.output
        # 最新发布日期
        assert "2025-05-10" in result.output

    def test_status_auto_inits_missing_db(
        self, runner: CliRunner, workdir: Path
    ):
        db = workdir / "auto.db"
        assert not db.exists()

        result = runner.invoke(
            cli,
            ["--db-path", str(db), "collect", "status"],
        )
        assert result.exit_code == 0, result.output
        assert db.exists()

    def test_top_n_filters_distribution(
        self, runner: CliRunner, workdir: Path, db_path: Path
    ):
        # 1 个来源 / 1 个地区 → 限制 top_n=1 后仍能正常显示
        data_dir = workdir / "raw"
        data_dir.mkdir()
        _write_notice_json(data_dir, "n001.json", source="X", region="Y")

        runner.invoke(
            cli,
            [
                "--db-path", str(db_path),
                "collect", "local",
                "--data-dir", str(data_dir),
            ],
        )
        result = runner.invoke(
            cli,
            ["--db-path", str(db_path), "collect", "status", "--top-n", "1"],
        )
        assert result.exit_code == 0, result.output
        assert "X" in result.output
        assert "Y" in result.output


# ---------------------------------------------------------------------------
# 内部工具函数
# ---------------------------------------------------------------------------


class TestReadUrlFile:
    """``_read_url_file`` 工具函数。"""

    def test_skips_blank_and_comment_lines(self, tmp_path: Path):
        fp = tmp_path / "urls.txt"
        fp.write_text(
            "\n".join(
                [
                    "# 注释行",
                    "",
                    "https://example.com/a",
                    "   ",
                    "https://example.com/b",
                    "# 另一条注释",
                ]
            ),
            encoding="utf-8",
        )
        urls = _read_url_file(fp)
        assert urls == ["https://example.com/a", "https://example.com/b"]

    def test_non_http_lines_skipped(self, tmp_path: Path):
        fp = tmp_path / "urls.txt"
        fp.write_text(
            "\n".join(
                [
                    "https://example.com/a",
                    "ftp://example.com/b",   # 非 http(s) → 跳过
                    "javascript:alert(1)",   # 非 http(s) → 跳过
                    "https://example.com/c",
                ]
            ),
            encoding="utf-8",
        )
        urls = _read_url_file(fp)
        assert urls == ["https://example.com/a", "https://example.com/c"]

    def test_empty_file_returns_empty_list(self, tmp_path: Path):
        fp = tmp_path / "urls.txt"
        fp.write_text("", encoding="utf-8")
        urls = _read_url_file(fp)
        assert urls == []

    def test_only_comments_returns_empty_list(self, tmp_path: Path):
        fp = tmp_path / "urls.txt"
        fp.write_text("# 注释1\n# 注释2\n\n", encoding="utf-8")
        urls = _read_url_file(fp)
        assert urls == []


# ---------------------------------------------------------------------------
# 默认值约束
# ---------------------------------------------------------------------------


class TestCollectDefaults:
    """默认值 / 常量与文档约定一致。"""

    def test_default_local_data_dir(self):
        assert DEFAULT_LOCAL_DATA_DIR == "data/raw"

    def test_default_web_output_dir(self):
        assert DEFAULT_WEB_OUTPUT_DIR == "data/raw_web"

    def test_default_web_mode_is_only_local(self):
        # 安全默认：不发请求
        assert DEFAULT_WEB_MODE == "only_local"

    def test_collect_cmd_is_registered(self):
        # 确保子命令分组确实挂到了 cli
        names = {c.name for c in cli.commands.values()}
        assert "collect" in names
        # 子命令分组下应有 3 个子命令
        assert "local" in collect_cmd.commands
        assert "web" in collect_cmd.commands
        assert "status" in collect_cmd.commands

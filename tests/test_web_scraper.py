"""公开通报网页抓取器单元测试。

覆盖：
- ``retry_with_backoff``：成功 / 重试至最大次数 / 非指定异常不重试
- ``rate_limit``：连续调用间隔 ≥ 最小间隔
- ``extract_notice_links``：BS4 路径 / 正则回退 / 链接去重 / 排除 mailto & javascript
- ``parse_notice_detail``：合法 / 缺标题 / 缺日期 / 缺正文 / 中文正文 / 长正文截断
- ``fetch_notices``：only_local 模式直接返回空 / dry_run 跳过实际抓取 / web 模式写盘 /
  重写 vs 跳过 / 非法 URL / 解析失败 / 网络异常 / JSON 落盘格式
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import List
from unittest.mock import patch

import pytest

from inspection_bank.collector.web_scraper import (
    ScrapeSummary,
    extract_notice_links,
    fetch_notices,
    parse_notice_detail,
    rate_limit,
    retry_with_backoff,
)


# ---------------------------------------------------------------------------
# 夹具：示例 HTML
# ---------------------------------------------------------------------------


SAMPLE_LIST_HTML = """
<!DOCTYPE html>
<html>
<head><title>通报列表 - 国家医保局</title></head>
<body>
<nav>
    <a href="/about">关于我们</a>
    <a href="mailto:contact@example.gov.cn">联系我们</a>
    <a href="javascript:void(0)">点我</a>
</nav>
<main>
    <ul>
        <li><a href="/notice/2024-01">关于XX医院违规使用医保基金的通报</a></li>
        <li><a href="/notice/2024-02">关于YY医院的飞检处理公示</a></li>
        <li><a href="https://other.gov.cn/announce/3">飞行检查处罚公告</a></li>
        <li><a href="/news/123">医保工作动态</a></li>
        <li><a href="/notice/2024-01">关于XX医院违规使用医保基金的通报（重复链接）</a></li>
    </ul>
</main>
</body>
</html>
"""


SAMPLE_DETAIL_HTML = """<!DOCTYPE html>
<html>
<head>
    <title>关于XX医院违规使用医保基金的通报_国家医保局</title>
    <meta name="site_name" content="国家医保局">
    <meta name="pubdate" content="2024-01-15">
    <meta name="author" content="国家医疗保障局基金监管司">
</head>
<body>
<header>导航栏</header>
<div class="article-content">
    <h1>关于XX医院违规使用医保基金的通报</h1>
    <p>经查，北京市XX医院存在以下违规行为：</p>
    <p>一、高值耗材使用登记不规范；</p>
    <p>二、特病备案超过有效期；</p>
    <p>三、存在重复收费情况。</p>
    <p>依据《医疗保障基金使用监督管理条例》第三十八条，作出如下处理：</p>
    <p>1. 责令整改；2. 追回违规费用；3. 罚款 50 万元。</p>
    <p style="text-align:right;">2024年1月15日</p>
</div>
<footer>页脚</footer>
</body>
</html>
"""


SAMPLE_DETAIL_NO_DATE_HTML = """<!DOCTYPE html>
<html>
<head><title>无日期通报</title></head>
<body>
<div class="content">
    <h1>无日期通报</h1>
    <p>通报正文内容</p>
</div>
</body>
</html>
"""


SAMPLE_DETAIL_NO_BODY_HTML = """<!DOCTYPE html>
<html>
<head><title>无正文</title></head>
<body></body>
</html>
"""


# ---------------------------------------------------------------------------
# retry_with_backoff 装饰器
# ---------------------------------------------------------------------------


class TestRetryWithBackoff:
    def test_success_no_retry(self):
        calls = {"n": 0}

        @retry_with_backoff(max_retries=3, base_delay=0.01)
        def f(x):
            calls["n"] += 1
            return x * 2

        assert f(5) == 10
        assert calls["n"] == 1

    def test_retry_until_success(self):
        calls = {"n": 0}

        @retry_with_backoff(max_retries=3, base_delay=0.01)
        def f():
            calls["n"] += 1
            if calls["n"] < 3:
                raise ConnectionError("boom")
            return "ok"

        assert f() == "ok"
        assert calls["n"] == 3

    def test_max_retries_exceeded_raises(self):
        calls = {"n": 0}

        @retry_with_backoff(max_retries=2, base_delay=0.01)
        def f():
            calls["n"] += 1
            raise ValueError("always fail")

        with pytest.raises(ValueError, match="always fail"):
            f()
        # 首次 + 2 次重试 = 3 次
        assert calls["n"] == 3

    def test_non_retry_exception_propagates_immediately(self):
        calls = {"n": 0}

        @retry_with_backoff(max_retries=5, base_delay=0.01, retry_on=(ValueError,))
        def f():
            calls["n"] += 1
            raise KeyError("not retried")

        with pytest.raises(KeyError):
            f()
        assert calls["n"] == 1

    def test_specific_exception_type(self):
        calls = {"n": 0}

        @retry_with_backoff(max_retries=2, base_delay=0.01, retry_on=(IOError,))
        def f():
            calls["n"] += 1
            if calls["n"] < 2:
                raise IOError("net")
            return 1

        assert f() == 1
        assert calls["n"] == 2


# ---------------------------------------------------------------------------
# rate_limit 装饰器
# ---------------------------------------------------------------------------


class TestRateLimit:
    def test_min_interval_enforced(self):
        @rate_limit(min_interval=0.1, max_interval=0.15)
        def f():
            return time.monotonic()

        t1 = f()
        t2 = f()
        # 第二次调用必须至少晚于第一次 min_interval
        assert (t2 - t1) >= 0.1 - 0.02  # 允许微小调度抖动

    def test_args_preserved(self):
        @rate_limit(min_interval=0.01, max_interval=0.02)
        def add(a, b):
            return a + b

        assert add(1, 2) == 3
        assert add(a=10, b=20) == 30


# ---------------------------------------------------------------------------
# extract_notice_links
# ---------------------------------------------------------------------------


class TestExtractNoticeLinks:
    def test_extracts_qualified_links(self):
        links = extract_notice_links(SAMPLE_LIST_HTML, "https://www.nhsa.gov.cn/")
        # 期望保留三条通报链接（"医保工作动态" 文本不含通报关键词，被排除）
        assert len(links) == 3
        # 相对路径被解析为绝对 URL
        assert links[0] == "https://www.nhsa.gov.cn/notice/2024-01"
        assert links[1] == "https://www.nhsa.gov.cn/notice/2024-02"
        assert links[2] == "https://other.gov.cn/announce/3"
        # 重复链接去重
        assert links.count("https://www.nhsa.gov.cn/notice/2024-01") == 1

    def test_excludes_mailto_javascript_anchor(self):
        html = """
        <a href="mailto:a@b.com">通报邮件</a>
        <a href="javascript:void(0)">通报点击</a>
        <a href="#section1">通报锚点</a>
        """
        links = extract_notice_links(html, "https://example.com")
        # 文本含"通报"但 href 是 mailto/javascript/#，应被排除
        assert links == []

    def test_empty_html(self):
        assert extract_notice_links("", "https://x.com") == []

    def test_handles_href_with_spaces(self):
        html = '<a href="  /notice/1  ">通报一</a>'
        links = extract_notice_links(html, "https://x.com")
        assert links == ["https://x.com/notice/1"]


# ---------------------------------------------------------------------------
# parse_notice_detail
# ---------------------------------------------------------------------------


class TestParseNoticeDetail:
    def test_valid_detail(self):
        rec = parse_notice_detail(SAMPLE_DETAIL_HTML, "https://x.gov.cn/notice/1")
        assert rec is not None
        assert rec["source"] == "国家医保局"  # 来自 site_name
        assert rec["region"] == "北京市"
        assert rec["publish_date"] == "2024-01-15"
        assert "XX医院" in rec["title"]
        assert "高值耗材" in rec["content"]
        assert "重复收费" in rec["content"]
        assert rec["url"] == "https://x.gov.cn/notice/1"

    def test_region_default_when_no_hint(self):
        rec = parse_notice_detail(SAMPLE_DETAIL_HTML, "https://x.com/n", source="某地医保局")
        # 内容含"北京市"应命中
        assert rec["region"] == "北京市"

    def test_no_date_returns_none(self):
        rec = parse_notice_detail(SAMPLE_DETAIL_NO_DATE_HTML, "https://x.com/n")
        assert rec is None

    def test_no_body_returns_none(self):
        rec = parse_notice_detail(SAMPLE_DETAIL_NO_BODY_HTML, "https://x.com/n")
        assert rec is None

    def test_long_content_truncated(self):
        # 构造一个 60000 字的正文
        long_html = f"""
        <html><head><title>长通报测试</title>
        <meta name="pubdate" content="2024-03-01"></head>
        <body><div class="content"><h1>长通报测试</h1>
        <p>{'医保违规内容。' * 5000}</p>
        </div></body></html>
        """
        rec = parse_notice_detail(long_html, "https://x.com/long")
        assert rec is not None
        assert len(rec["content"]) <= 50_000 + 5  # 含"..." 截断标记

    def test_chinese_date_in_body_used_as_fallback(self):
        html = """
        <html><head><title>中文日期</title></head>
        <body><div class="content">
        <h1>中文日期</h1>
        <p>2024年5月20日 发布</p>
        <p>正文内容</p>
        </div></body></html>
        """
        rec = parse_notice_detail(html, "https://x.com/n")
        assert rec is not None
        assert rec["publish_date"] == "2024-05-20"

    def test_iso_datetime_normalized_to_date(self):
        html = """
        <html><head><title>ISO日期</title>
        <meta name="pubdate" content="2024-06-15T10:30:00"></head>
        <body><div><h1>ISO日期</h1><p>正文</p></div></body></html>
        """
        rec = parse_notice_detail(html, "https://x.com/n")
        assert rec is not None
        assert rec["publish_date"] == "2024-06-15"

    def test_default_source_used_when_no_meta(self):
        html = """
        <html><head><title>无来源</title>
        <meta name="pubdate" content="2024-01-01"></head>
        <body><div><h1>无来源</h1><p>正文</p></div></body></html>
        """
        rec = parse_notice_detail(html, "https://x.com/n", source="默认来源")
        assert rec is not None
        assert rec["source"] == "默认来源"


# ---------------------------------------------------------------------------
# fetch_notices
# ---------------------------------------------------------------------------


class TestFetchNotices:
    def test_only_local_mode_returns_empty(self, tmp_path: Path):
        summary = fetch_notices(
            url_list=["https://x.com/notice/1"],
            output_dir=tmp_path,
            mode="only_local",
        )
        assert summary.fetched == 0
        assert summary.written == 0
        assert summary.failed == 0
        assert any("only_local" in r for r in summary.failure_reasons)
        # 不应有输出文件
        assert list(tmp_path.iterdir()) == []

    def test_dry_run_mode_no_http(self, tmp_path: Path):
        # 关键：dry_run 不应调用 _http_get
        with patch(
            "inspection_bank.collector.web_scraper._http_get"
        ) as mock_get:
            summary = fetch_notices(
                url_list=["https://x.com/notice/1"],
                output_dir=tmp_path,
                mode="dry_run",
            )
            mock_get.assert_not_called()
        assert summary.fetched == 1
        assert summary.skipped == 1
        assert summary.written == 0

    def test_invalid_mode_raises(self, tmp_path: Path):
        with pytest.raises(ValueError, match="未知 mode"):
            fetch_notices([], tmp_path, mode="bogus")

    def test_web_mode_writes_json(self, tmp_path: Path):
        with patch(
            "inspection_bank.collector.web_scraper._http_get",
            return_value=SAMPLE_DETAIL_HTML,
        ) as mock_get:
            summary = fetch_notices(
                url_list=["https://x.gov.cn/notice/2024-01"],
                output_dir=tmp_path,
                mode="web",
            )
            assert mock_get.call_count == 1
        assert summary.fetched == 1
        assert summary.written == 1
        assert summary.failed == 0
        # 检查 JSON 文件
        files = list(tmp_path.iterdir())
        assert len(files) == 1
        data = json.loads(files[0].read_text(encoding="utf-8"))
        assert "XX医院" in data["title"]
        assert data["url"] == "https://x.gov.cn/notice/2024-01"
        assert data["publish_date"] == "2024-01-15"

    def test_skip_existing_file(self, tmp_path: Path):
        # 先写一个空文件模拟"已存在"
        (tmp_path / "x.gov.cn_notice_1.json").write_text("{}", encoding="utf-8")
        with patch(
            "inspection_bank.collector.web_scraper._http_get"
        ) as mock_get:
            summary = fetch_notices(
                url_list=["https://x.gov.cn/notice/1"],
                output_dir=tmp_path,
                mode="web",
                overwrite=False,
            )
            mock_get.assert_not_called()
        assert summary.skipped == 1
        assert summary.written == 0

    def test_overwrite_existing_file(self, tmp_path: Path):
        (tmp_path / "x.gov.cn_notice_1.json").write_text("{}", encoding="utf-8")
        with patch(
            "inspection_bank.collector.web_scraper._http_get",
            return_value=SAMPLE_DETAIL_HTML,
        ):
            summary = fetch_notices(
                url_list=["https://x.gov.cn/notice/1"],
                output_dir=tmp_path,
                mode="web",
                overwrite=True,
            )
        assert summary.written == 1

    def test_http_error_recorded_as_failed(self, tmp_path: Path):
        with patch(
            "inspection_bank.collector.web_scraper._http_get",
            side_effect=ConnectionError("net down"),
        ):
            summary = fetch_notices(
                url_list=["https://x.gov.cn/notice/1"],
                output_dir=tmp_path,
                mode="web",
            )
        assert summary.failed == 1
        assert summary.written == 0
        assert any("ConnectionError" in r for r in summary.failure_reasons)

    def test_parse_failure_recorded_as_failed(self, tmp_path: Path):
        with patch(
            "inspection_bank.collector.web_scraper._http_get",
            return_value=SAMPLE_DETAIL_NO_DATE_HTML,
        ):
            summary = fetch_notices(
                url_list=["https://x.gov.cn/notice/1"],
                output_dir=tmp_path,
                mode="web",
            )
        assert summary.fetched == 1
        assert summary.failed == 1
        assert summary.written == 0

    def test_invalid_url_recorded_as_failed(self, tmp_path: Path):
        summary = fetch_notices(
            url_list=["", None, "   "],
            output_dir=tmp_path,
            mode="only_local",
        )
        # only_local 模式下也不会发起请求，但 invalid URL 在 web 模式才会被处理
        # 切换到 web 模式以触发验证
        with patch(
            "inspection_bank.collector.web_scraper._http_get",
            return_value=SAMPLE_DETAIL_HTML,
        ):
            summary = fetch_notices(
                url_list=["", None, "   "],
                output_dir=tmp_path,
                mode="web",
            )
        assert summary.failed == 3
        assert all("非法 URL" in r for r in summary.failure_reasons)

    def test_multiple_urls_aggregated(self, tmp_path: Path):
        with patch(
            "inspection_bank.collector.web_scraper._http_get",
            side_effect=[
                SAMPLE_DETAIL_HTML,
                SAMPLE_DETAIL_NO_DATE_HTML,  # 解析失败
                ConnectionError("net"),  # 抓取失败
            ],
        ):
            summary = fetch_notices(
                url_list=[
                    "https://x.gov.cn/n/1",
                    "https://x.gov.cn/n/2",
                    "https://x.gov.cn/n/3",
                ],
                output_dir=tmp_path,
                mode="web",
            )
        assert summary.written == 1
        assert summary.failed == 2  # 1 解析失败 + 1 网络失败
        assert summary.fetched == 2  # 1 成功 + 1 拿到 HTML 但解析失败

    def test_output_dir_created(self, tmp_path: Path):
        nested = tmp_path / "deep" / "nested" / "dir"
        assert not nested.exists()
        with patch(
            "inspection_bank.collector.web_scraper._http_get",
            return_value=SAMPLE_DETAIL_HTML,
        ):
            summary = fetch_notices(
                url_list=["https://x.gov.cn/n/1"],
                output_dir=nested,
                mode="web",
            )
        assert nested.exists()
        assert summary.written == 1


# ---------------------------------------------------------------------------
# ScrapeSummary 数据类
# ---------------------------------------------------------------------------


class TestScrapeSummary:
    def test_total_property(self):
        s = ScrapeSummary(fetched=2, written=1, skipped=1, failed=1)
        assert s.total == 4

    def test_to_dict_has_all_fields(self):
        s = ScrapeSummary(
            fetched=1,
            written=1,
            skipped=0,
            failed=0,
            failure_reasons=["r1"],
            output_files=["f1.json"],
        )
        d = s.to_dict()
        assert set(d.keys()) == {
            "fetched", "written", "skipped", "failed", "total",
            "failure_reasons", "output_files",
        }
        assert d["total"] == 1
        assert d["failure_reasons"] == ["r1"]
        assert d["output_files"] == ["f1.json"]

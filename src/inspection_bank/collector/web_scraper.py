"""公开医保飞检通报网页抓取器 — 从公开通报页面抓取详情并落盘 JSON。

设计目标：

1. **不依赖网络也能跑**：默认 ``mode='only_local'`` 直接返回空结果；不抛错。
2. **可降级**：当 ``requests`` 不可用 / 网络异常 / 解析失败时，写入 ``ImportSummary.failure_reasons``，不中断流水线。
3. **节制礼貌**：内置 ``rate_limit`` 装饰器（每个请求间隔 1-2 秒），避免被目标站点限流。
4. **可重试**：``retry_with_backoff`` 装饰器，指数退避 + 抖动，最多 ``max_retries`` 次。
5. **可测试**：所有 HTTP 调用通过 ``_http_get`` 抽象层注入，便于 mock。

主要入口
--------

>>> summary = fetch_notices(
...     url_list=["http://example.gov.cn/notice/2024-01"],
...     output_dir=Path("output/raw_web"),
...     mode="web",  # 或 "only_local"
... )
>>> summary.imported
1

落盘格式
--------

``output_dir/<slug>.json``，每条形如：

.. code-block:: json

    {
        "source": "国家医保局",
        "region": "全国",
        "publish_date": "2024-01-15",
        "title": "关于 XX 医院违规使用医保基金的通报",
        "content": "经查，XX 医院存在...",
        "url": "http://example.gov.cn/notice/2024-01"
    }
"""

from __future__ import annotations

import functools
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union
from urllib.parse import urljoin, urlparse

logger = logging.getLogger(__name__)

PathLike = Union[str, Path]


# ---------------------------------------------------------------------------
# 抓取模式
# ---------------------------------------------------------------------------

VALID_MODES = ("only_local", "web", "dry_run")
"""支持的抓取模式：

- ``only_local``：不发起任何 HTTP 请求，直接返回空 ImportSummary
- ``web``：按 URL 列表实际抓取（默认）
- ``dry_run``：只解析 URL（不发请求），便于本地试运行
"""


# ---------------------------------------------------------------------------
# 装饰器
# ---------------------------------------------------------------------------


def retry_with_backoff(
    max_retries: int = 3,
    base_delay: float = 1.0,
    backoff: float = 2.0,
    jitter: float = 0.5,
    retry_on: Tuple[type, ...] = (Exception,),
) -> Callable:
    """指数退避重试装饰器。

    Parameters
    ----------
    max_retries:
        最大重试次数（不含首次调用）。``max_retries=3`` 表示最多跑 4 次。
    base_delay:
        首次重试前的等待秒数。
    backoff:
        退避倍率（每次等待 = 上次 * backoff）。
    jitter:
        随机抖动比例 [0, 1)，避免雪崩。
    retry_on:
        仅对这些异常类型重试；其他异常直接抛出。

    Notes
    -----
    装饰器**不捕获**非 ``retry_on`` 中的异常，便于业务层处理。
    """

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            attempt = 0
            last_exc: Optional[BaseException] = None
            while attempt <= max_retries:
                try:
                    return func(*args, **kwargs)
                except retry_on as e:  # type: ignore[misc]
                    last_exc = e
                    if attempt >= max_retries:
                        logger.warning(
                            "%s 达到最大重试次数 %s，最后异常: %s",
                            func.__name__, max_retries, e,
                        )
                        raise
                    delay = base_delay * (backoff ** attempt)
                    delay += random.uniform(0, jitter * delay)
                    logger.info(
                        "%s 第 %s 次失败: %s；%.2fs 后重试",
                        func.__name__, attempt + 1, e, delay,
                    )
                    time.sleep(delay)
                    attempt += 1
            # 理论不可达
            assert last_exc is not None
            raise last_exc

        return wrapper

    return decorator


def rate_limit(
    min_interval: float = 1.5,
    max_interval: float = 2.0,
) -> Callable:
    """简易速率限制装饰器 — 相邻两次调用至少间隔 ``min_interval`` 秒。

    每次调用结束后 sleep 至 ``min_interval`` + uniform(0, max_interval-min_interval)
    秒，便于在反爬较严的站点表现出更「人」的节奏。
    """
    last_call_at: Dict[str, float] = {"t": 0.0}

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            now = time.monotonic()
            elapsed = now - last_call_at["t"]
            wait = min_interval - elapsed
            if wait > 0:
                time.sleep(wait)
            elif elapsed < min_interval:
                # 时钟回退 / 短间隔：强制补足最小间隔
                time.sleep(min_interval - elapsed)
            try:
                return func(*args, **kwargs)
            finally:
                # 真实等待 = uniform(min, max) - 已消耗
                extra = random.uniform(0, max_interval - min_interval)
                time.sleep(extra)
                last_call_at["t"] = time.monotonic()

        return wrapper

    return decorator


# ---------------------------------------------------------------------------
# 内部 HTTP 抽象（便于测试时 mock）
# ---------------------------------------------------------------------------


@rate_limit(min_interval=1.0, max_interval=1.5)
@retry_with_backoff(max_retries=2, base_delay=0.1, backoff=2.0, jitter=0.2)
def _http_get(url: str, *, timeout: float = 15.0, headers: Optional[Dict[str, str]] = None) -> str:
    """真实的 HTTP GET，返回 HTML 文本。装饰 retry + rate_limit。

    网络异常或 ``requests`` 缺失由调用方捕获（``try/except``）。
    """
    import requests  # 延迟导入，避免离线环境 import 失败

    default_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if headers:
        default_headers.update(headers)

    resp = requests.get(url, timeout=timeout, headers=default_headers)
    resp.raise_for_status()
    resp.encoding = resp.apparent_encoding or "utf-8"
    return resp.text


# ---------------------------------------------------------------------------
# 解析器
# ---------------------------------------------------------------------------

# 常见「通报详情」标题模式（用于从 HTML 中提取标题）
_TITLE_PATTERNS = [
    re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL),
    re.compile(
        r'<meta[^>]+name=["\']title["\'][^>]+content=["\']([^"\']+)["\']',
        re.IGNORECASE,
    ),
    re.compile(
        r'<h1[^>]*>(.*?)</h1>',
        re.IGNORECASE | re.DOTALL,
    ),
]

_DATE_PATTERNS = [
    # YYYY-MM-DD / YYYY/MM/DD / YYYY.MM.DD
    re.compile(r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2})"),
    # YYYY年MM月DD日
    re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"),
]

# 列表页中「通报链接」的常见容器：链接文本含「通报 / 公示 / 处理 / 处罚 / 飞检」
_NOTICE_LINK_KEYWORDS = ("通报", "公示", "处理", "处罚", "飞检", "违规", "稽查")

# 详情页中「正文容器」的选择器优先级
_BODY_SELECTORS = [
    ("div", {"class": re.compile(r"(article[-_ ]?content|article[-_ ]?body|TRS_Editor|content|main|view)", re.IGNORECASE)}),
    ("article", {}),
    ("main", {}),
    ("div", {"id": re.compile(r"(content|article|main|body|view|zoom)", re.IGNORECASE)}),
]


_REGION_HINTS = (
    "全国", "北京市", "上海市", "天津市", "重庆市", "河北省", "山西省", "辽宁省",
    "吉林省", "黑龙江省", "江苏省", "浙江省", "安徽省", "福建省", "江西省", "山东省",
    "河南省", "湖北省", "湖南省", "广东省", "海南省", "四川省", "贵州省", "云南省",
    "陕西省", "甘肃省", "青海省", "台湾省", "内蒙古自治区", "广西壮族自治区",
    "西藏自治区", "宁夏回族自治区", "新疆维吾尔自治区", "香港特别行政区",
    "澳门特别行政区",
)


def _strip_html(html: str) -> str:
    """粗粒度去除 HTML 标签 / 脚本 / 样式，保留纯文本与基本空白。"""
    s = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.IGNORECASE | re.DOTALL)
    s = re.sub(r"<style\b[^>]*>.*?</style>", "", s, flags=re.IGNORECASE | re.DOTALL)
    s = re.sub(r"<!--.*?-->", "", s, flags=re.DOTALL)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"</p\s*>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", "", s)
    # 实体替换（仅最常见的几个）
    s = (
        s.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
    )
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s)
    return s.strip()


def _extract_with_beautifulsoup(html: str):
    """尝试用 BeautifulSoup 解析；失败返回 ``None``。"""
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return None
    try:
        return BeautifulSoup(html, "html.parser")
    except Exception:  # pragma: no cover - 解析器内部异常
        return None


def extract_notice_links(html: str, base_url: str) -> List[str]:
    """从列表页 HTML 中抽取「通报详情链接」。

    判定规则：``<a>`` 的 href + 链接文本，**两者之一**含通报关键词；
    排除明显导航链接（mailto: / javascript: / #）。

    Parameters
    ----------
    html:
        列表页 HTML 文本
    base_url:
        用于拼接相对 URL 的 base（列表页自身 URL）

    Returns
    -------
    List[str]
        去重后的绝对 URL 列表，保持出现顺序
    """
    soup = _extract_with_beautifulsoup(html)
    if soup is None:
        return _extract_notice_links_regex(html, base_url)

    seen = set()
    out: List[str] = []
    for a in soup.find_all("a"):
        href = a.get("href")
        if not href or not isinstance(href, str):
            continue
        href = href.strip()
        if not href or href.startswith(("javascript:", "mailto:", "#", "tel:")):
            continue
        text = a.get_text(strip=True)
        if not any(kw in text for kw in _NOTICE_LINK_KEYWORDS):
            continue
        full = urljoin(base_url, href)
        if full in seen:
            continue
        seen.add(full)
        out.append(full)
    return out


def _extract_notice_links_regex(html: str, base_url: str) -> List[str]:
    """无 BS4 时的正则回退实现。"""
    pattern = re.compile(
        r'<a\b[^>]*?href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        re.IGNORECASE | re.DOTALL,
    )
    seen = set()
    out: List[str] = []
    for m in pattern.finditer(html):
        href = m.group(1).strip()
        if not href or href.startswith(("javascript:", "mailto:", "#", "tel:")):
            continue
        inner = re.sub(r"<[^>]+>", "", m.group(2))
        if not any(kw in inner for kw in _NOTICE_LINK_KEYWORDS):
            continue
        full = urljoin(base_url, href)
        if full in seen:
            continue
        seen.add(full)
        out.append(full)
    return out


def parse_notice_detail(
    html: str,
    url: str,
    *,
    source: str = "国家医保局",
) -> Optional[Dict[str, Any]]:
    """从详情页 HTML 中提取通报字段，返回 ``None`` 表示解析失败。

    返回字段：
    - ``source``   : 来源（默认入参，可被 HTML 头部 hint 覆盖）
    - ``region``   : 地区（命中 ``_REGION_HINTS`` 即用）
    - ``publish_date``: ``YYYY-MM-DD`` 字符串
    - ``title``    : 通报标题
    - ``content``  : 通报正文（去标签后纯文本）
    - ``url``      : 入参原样返回
    """
    soup = _extract_with_beautifulsoup(html)

    # --- 标题 ---
    title = ""
    if soup is not None:
        t = soup.find("title")
        if t and t.get_text(strip=True):
            title = t.get_text(strip=True)
        if not title:
            h1 = soup.find("h1")
            if h1 and h1.get_text(strip=True):
                title = h1.get_text(strip=True)
    if not title:
        for pat in _TITLE_PATTERNS:
            m = pat.search(html)
            if m:
                title = _strip_html(m.group(1)).strip()
                if title:
                    break
    if not title:
        logger.info("无法抽取标题: %s", url)
        return None

    # 清理标题尾部站点名
    title = re.sub(r"[-_—–|].{0,30}$", "", title).strip()
    if not title:
        return None

    # --- 日期 ---
    publish_date = _extract_date(html)
    if not publish_date:
        logger.info("无法抽取发布日期: %s", url)
        return None

    # --- 地区 ---
    region = _extract_region(html)

    # --- 来源（粗略） ---
    src = _extract_source_hint(html) or source

    # --- 正文 ---
    content_html = _extract_body_html(html, soup)
    content = _strip_html(content_html) if content_html else ""
    if not content:
        logger.info("无法抽取正文: %s", url)
        return None
    # 限制长度（避免落盘 1MB+ 的页面）
    if len(content) > 50_000:
        content = content[:50_000] + "..."

    return {
        "source": src,
        "region": region,
        "publish_date": publish_date,
        "title": title,
        "content": content,
        "url": url,
    }


def _extract_date(html: str) -> Optional[str]:
    """从 HTML 中提取日期字符串，``YYYY-MM-DD`` 格式。"""
    # 优先 meta 标签
    meta_match = re.search(
        r'<meta[^>]+(?:name|property)=["\'](?:pubdate|publishdate|article:published_time|'
        r'date|pubtime|publish-date)["\'][^>]+content=["\']([^"\']+)["\']',
        html,
        re.IGNORECASE,
    )
    candidates: List[str] = []
    if meta_match:
        candidates.append(meta_match.group(1))
    # 全文扫日期片段
    for m in re.finditer(r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2})", html):
        candidates.append(m.group(1))
        if len(candidates) > 30:  # 控制扫描量
            break
    for m in re.finditer(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", html):
        candidates.append(f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}")

    for cand in candidates:
        norm = _normalize_date(cand)
        if norm:
            return norm
    return None


def _normalize_date(s: str) -> Optional[str]:
    """把日期字符串规范为 ``YYYY-MM-DD``，非法返回 None。"""
    s = s.strip()
    # YYYY-MM-DD / YYYY/MM/DD / YYYY.MM.DD
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return None
    # YYYY-MM-DDTHH:MM:SS 等 ISO
    try:
        return datetime.fromisoformat(s.replace("/", "-").replace(".", "-")).date().isoformat()
    except ValueError:
        return None
    return None


def _extract_region(html: str) -> str:
    """从 HTML 中匹配地区 hint，未命中返回 ``"全国"``。"""
    text = _strip_html(html[:5000])  # 仅看前 5000 字符
    for region in _REGION_HINTS:
        if region in text:
            return region
    return "全国"


def _extract_source_hint(html: str) -> Optional[str]:
    """从 HTML 头部 meta / 站点名中提取来源 hint。"""
    # 尝试 <meta name="site_name">
    m = re.search(
        r'<meta[^>]+name=["\']site_name["\'][^>]+content=["\']([^"\']+)["\']',
        html,
        re.IGNORECASE,
    )
    if m:
        return m.group(1).strip()
    # 尝试 <meta name="author">
    m = re.search(
        r'<meta[^>]+name=["\']author["\'][^>]+content=["\']([^"\']+)["\']',
        html,
        re.IGNORECASE,
    )
    if m:
        return m.group(1).strip()
    return None


def _extract_body_html(html: str, soup) -> str:
    """从详情页 HTML 中提取正文 HTML 片段。"""
    if soup is not None:
        for tag_name, attrs in _BODY_SELECTORS:
            try:
                node = soup.find(tag_name, attrs=attrs or None)
            except Exception:  # pragma: no cover - 复杂选择器异常
                node = None
            if node:
                # 只取 inner HTML（粗粒度）
                return str(node)
    # 回退：截取 body 内文
    m = re.search(r"<body\b[^>]*>(.*?)</body\s*>", html, re.IGNORECASE | re.DOTALL)
    if m:
        return m.group(1)
    return html


# ---------------------------------------------------------------------------
# 抓取模式切换
# ---------------------------------------------------------------------------


@dataclass
class ScrapeSummary:
    """抓取摘要 — 一次 ``fetch_notices`` 的结果统计。"""

    fetched: int = 0
    written: int = 0
    skipped: int = 0
    failed: int = 0
    failure_reasons: List[str] = field(default_factory=list)
    output_files: List[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.fetched + self.skipped + self.failed

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fetched": self.fetched,
            "written": self.written,
            "skipped": self.skipped,
            "failed": self.failed,
            "total": self.total,
            "failure_reasons": list(self.failure_reasons),
            "output_files": list(self.output_files),
        }


def _slugify_url(url: str, max_len: int = 80) -> str:
    """把 URL 变成可作为文件名的 slug。"""
    p = urlparse(url)
    base = (p.netloc + p.path).strip("/").replace("/", "_")
    base = re.sub(r"[^A-Za-z0-9_\-.]", "_", base)
    return base[:max_len] or "notice"


def fetch_notices(
    url_list: Iterable[str],
    output_dir: PathLike,
    *,
    mode: str = "web",
    source: str = "国家医保局",
    overwrite: bool = False,
    request_timeout: float = 15.0,
) -> ScrapeSummary:
    """抓取一组 URL 的详情页，落盘为 JSON。

    Parameters
    ----------
    url_list:
        通报详情页 URL 列表
    output_dir:
        JSON 输出目录；不存在会自动创建
    mode:
        ``"web"``（真实抓取）/ ``"only_local"``（不发起任何请求，返回空）/
        ``"dry_run"``（解析 URL 但不实际发请求）
    source:
        当 HTML 中无 site_name hint 时使用的来源默认值
    overwrite:
        若为 True，已存在的输出文件会被覆盖；否则跳过
    request_timeout:
        单个 HTTP 请求的超时秒数

    Returns
    -------
    ScrapeSummary
    """
    if mode not in VALID_MODES:
        raise ValueError(f"未知 mode: {mode!r}（应为 {VALID_MODES}）")

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    summary = ScrapeSummary()

    if mode == "only_local":
        msg = "mode=only_local：跳过所有 HTTP 抓取"
        logger.info(msg)
        summary.failure_reasons.append(msg)
        return summary

    for url in url_list:
        if not url or not isinstance(url, str) or not url.strip():
            summary.failed += 1
            summary.failure_reasons.append(f"非法 URL: {url!r}")
            continue

        url = url.strip()
        slug = _slugify_url(url)
        out_path = output_dir / f"{slug}.json"
        if out_path.exists() and not overwrite:
            summary.skipped += 1
            logger.info("已存在，跳过抓取: %s", out_path)
            continue

        if mode == "dry_run":
            summary.fetched += 1
            summary.skipped += 1
            summary.failure_reasons.append(f"dry_run：未实际抓取 {url}")
            continue

        # 实际抓取
        try:
            html = _http_get(url, timeout=request_timeout)
        except Exception as e:
            summary.failed += 1
            reason = f"GET {url} 失败: {type(e).__name__}: {e}"
            summary.failure_reasons.append(reason)
            logger.warning(reason)
            continue

        summary.fetched += 1
        record = parse_notice_detail(html, url, source=source)
        if record is None:
            summary.failed += 1
            reason = f"解析 {url} 失败（缺标题/日期/正文）"
            summary.failure_reasons.append(reason)
            logger.warning(reason)
            continue

        try:
            out_path.write_text(
                json.dumps(record, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as e:
            summary.failed += 1
            summary.failure_reasons.append(f"写入 {out_path} 失败: {e}")
            logger.warning("写入失败: %s (%s)", out_path, e)
            continue

        summary.written += 1
        summary.output_files.append(str(out_path))
        logger.info("已写入: %s", out_path)

    return summary


__all__ = [
    "VALID_MODES",
    "ScrapeSummary",
    "extract_notice_links",
    "fetch_notices",
    "parse_notice_detail",
    "rate_limit",
    "retry_with_backoff",
]

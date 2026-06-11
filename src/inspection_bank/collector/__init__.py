"""通报语料采集器（Collector）。

负责把外部数据源（本地 JSON / 公开网页 / 未来可能的 PDF 等）转换为
``InspectionNotice`` 对象并写入 SQLite，供下游「蒸馏」阶段使用。

设计原则
--------

1. **不依赖网络**：默认 ``local_loader`` 只读取本地 ``data/raw/*.json``，方便离线与 CI 跑通。
2. **可降级**：``web_scraper`` 在网络不可用时输出 warning 并返回空结果，不抛错中断流水线。
3. **导入可重入**：重复导入同一份 JSON 不抛错，按 ``url`` 去重跳过。
4. **导入摘要**：每次导入输出 ``ImportSummary``（导入数 / 跳过数 / 失败原因列表），便于 CLI 报告。

子模块
------

- ``local_loader``：本地 JSON 导入器（无外部依赖）
- ``web_scraper`` ：公开通报网页抓取器（requests + BeautifulSoup）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List


@dataclass
class ImportSummary:
    """采集导入摘要 — 一次 ``load_local_notices`` 的结果统计。

    字段
    ----
    imported       : 成功写入 SQLite 的条数
    skipped        : 因 url 已存在等原因跳过的条数
    failed         : 校验失败 / 文件损坏等原因失败的条数
    failure_reasons: 失败原因列表（每条形如 ``"<file>: <reason>"``），便于人工排查
    """

    imported: int = 0
    skipped: int = 0
    failed: int = 0
    failure_reasons: List[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.imported + self.skipped + self.failed

    def to_dict(self) -> dict:
        return {
            "imported": self.imported,
            "skipped": self.skipped,
            "failed": self.failed,
            "total": self.total,
            "failure_reasons": list(self.failure_reasons),
        }


__all__ = ["ImportSummary", "ScrapeSummary", "fetch_notices", "parse_notice_detail", "extract_notice_links"]

# web_scraper 在无网络 / 无 requests 时仍应可导入；导入延迟到 fetch_notices
try:  # pragma: no cover - 导入防御
    from inspection_bank.collector.web_scraper import (  # noqa: F401
        ScrapeSummary as _ScrapeSummary,
        fetch_notices as _fetch_notices,
        parse_notice_detail as _parse_notice_detail,
        extract_notice_links as _extract_notice_links,
    )
except Exception:  # pragma: no cover - 极端环境下不阻断 __init__
    pass

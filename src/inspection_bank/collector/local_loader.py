"""本地 JSON 通报导入器 — 从 ``data/raw/*.json`` 读取并写入 SQLite。

本模块**不依赖网络 / 外部 API**，是默认的离线导入入口。设计目标：

- 健壮：单条 JSON 损坏 / 字段缺失只记入 ``ImportSummary.failure_reasons``，不影响其他文件。
- 可重入：同一 ``url`` 第二次导入视为跳过，不重复写入。
- 显式：返回 ``ImportSummary`` 而不是抛错，便于 CLI / 流水线汇报。
- 简洁：仅依赖标准库（``json`` / ``pathlib`` / ``logging``）与本项目内部模型 / DAO。

调用方式
--------

>>> from pathlib import Path
>>> from inspection_bank.collector.local_loader import load_local_notices
>>> summary = load_local_notices(
...     data_dir=Path("data/raw"),
...     db_path=Path("output/inspection.db"),
... )
>>> summary.imported, summary.skipped, summary.failed
(12, 0, 0)
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from inspection_bank.collector import ImportSummary
from inspection_bank.models.notice import InspectionNotice
from inspection_bank.storage.dao import NoticeDAO
from inspection_bank.storage.db import init_db

logger = logging.getLogger(__name__)

PathLike = Union[str, Path]


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------


def validate_notice(notice_dict: Dict[str, Any]) -> List[str]:
    """对原始 JSON 字典做轻量校验，返回错误信息列表（空列表表示通过）。

    校验内容：

    1. ``source`` / ``title`` / ``content`` 非空
    2. ``publish_date`` 可解析为 ``YYYY-MM-DD`` 或 ISO datetime
    3. ``url`` 存在时符合 ``http(s)://...`` 格式
    4. ``clause_hits`` 若存在须为 list，且每项是 dict（含 ``code`` 字段）

    这一层校验故意比 ``InspectionNotice.validate()`` 更宽松（允许字段缺失时返回
    错误列表，由调用方决定是否中断），便于在导入阶段积累多条错误再汇报。
    """
    errors: List[str] = []

    if not isinstance(notice_dict, dict):
        return [f"通报记录不是 JSON object（得到 {type(notice_dict).__name__}）"]

    # 必填字段
    for field_name in ("source", "title", "content"):
        val = notice_dict.get(field_name)
        if val is None or (isinstance(val, str) and not val.strip()):
            errors.append(f"{field_name} 缺失或为空")

    # 日期
    pub = notice_dict.get("publish_date")
    if pub is None or (isinstance(pub, str) and not pub.strip()):
        errors.append("publish_date 缺失")
    else:
        from inspection_bank.models.notice import _coerce_date
        if _coerce_date(pub) is None:
            errors.append(f"publish_date 无法解析为日期: {pub!r}")

    # URL（允许为空，但非空时须合法）
    url = notice_dict.get("url", "")
    if url and isinstance(url, str):
        import re
        if not re.match(r"^https?://\S+$", url):
            errors.append(f"url 格式不合法: {url!r}")

    # clause_hits 结构
    hits = notice_dict.get("clause_hits")
    if hits is not None and not isinstance(hits, list):
        errors.append("clause_hits 应为 list")
    elif isinstance(hits, list):
        for i, h in enumerate(hits):
            if not isinstance(h, dict):
                errors.append(f"clause_hits[{i}] 不是 dict")
            elif not h.get("code"):
                errors.append(f"clause_hits[{i}].code 缺失")

    return errors


def _parse_notice_file(file_path: Path) -> tuple[Optional[InspectionNotice], List[str], List[str]]:
    """解析单个 JSON 文件，返回 ``(notice_or_None, errors, warnings)``。

    - ``errors``：阻断导入的硬错误（计入 ``summary.failed``）
    - ``warnings``：非阻断性提示（如「数组含多条，仅导入第一条」，不计入 failed）
    - 文件不存在 / 不是 JSON / 字段校验失败：``notice=None`` + 非空 errors
    - 解析成功：``notice=InspectionNotice`` + 空 errors，可能有 warnings
    """
    try:
        raw = file_path.read_text(encoding="utf-8")
    except OSError as e:
        return None, [f"无法读取文件: {e}"], []

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        return None, [f"JSON 解析失败: {e.msg}（line {e.lineno} col {e.colno}）"], []

    if isinstance(data, list):
        # 支持单文件多通报的格式
        if not data:
            return None, ["JSON 数组为空"], []
        notices: List[InspectionNotice] = []
        all_errors: List[str] = []
        for idx, item in enumerate(data):
            errs = validate_notice(item)
            if errs:
                all_errors.append(f"[{idx}] " + "; ".join(errs))
                continue
            notices.append(InspectionNotice.from_dict(item))
        if not notices:
            return None, all_errors or ["数组中无合法通报"], []
        # 多条时只取第一条 + 把剩余条数作为 warning 提示（不阻断）
        if len(notices) > 1:
            return notices[0], [], [
                f"文件含 {len(notices)} 条通报，仅导入第一条；其余请拆分为单条 JSON"
            ]
        return notices[0], [], []

    errs = validate_notice(data)
    if errs:
        return None, errs, []

    return InspectionNotice.from_dict(data), [], []


def _existing_urls(db_path: PathLike) -> set:
    """读取 DB 中已有的 url 集合，用于去重。空 url 不参与去重。"""
    dao = NoticeDAO()
    rows = dao.list(db_path, limit=10_000)
    return {n.url for n in rows if n.url}


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def load_local_notices(
    data_dir: PathLike,
    db_path: PathLike,
    *,
    pattern: str = "*.json",
    init_db_if_missing: bool = True,
) -> ImportSummary:
    """从 ``data_dir`` 读取匹配 ``pattern`` 的 JSON 文件，导入 SQLite。

    Parameters
    ----------
    data_dir:
        通报 JSON 所在目录（递归一层子目录也会被覆盖）
    db_path:
        目标 SQLite 数据库路径；不存在会自动 ``init_db`` 建表
    pattern:
        glob 模式，默认 ``*.json``
    init_db_if_missing:
        是否在 DB 不存在时自动建表（默认 True）

    Returns
    -------
    ImportSummary
        包含 ``imported`` / ``skipped`` / ``failed`` / ``failure_reasons``
    """
    data_dir = Path(data_dir)
    db_path = Path(db_path)
    summary = ImportSummary()

    if not data_dir.exists():
        msg = f"数据目录不存在: {data_dir}"
        logger.warning(msg)
        summary.failure_reasons.append(msg)
        return summary

    if init_db_if_missing and not db_path.exists():
        init_db(db_path)

    files = sorted(p for p in data_dir.rglob(pattern) if p.is_file())
    if not files:
        msg = f"目录 {data_dir} 下未找到匹配 {pattern!r} 的文件"
        logger.info(msg)
        summary.failure_reasons.append(msg)
        return summary

    existing_urls = _existing_urls(db_path) if db_path.exists() else set()
    dao = NoticeDAO()

    for fp in files:
        notice, errs, warnings = _parse_notice_file(fp)
        if errs:
            summary.failed += 1
            reason = f"{fp.name}: " + "; ".join(errs)
            summary.failure_reasons.append(reason)
            logger.warning("导入失败: %s", reason)
            continue

        for w in warnings:
            logger.info("%s: %s", fp.name, w)

        assert notice is not None
        if notice.url and notice.url in existing_urls:
            summary.skipped += 1
            logger.info("跳过已存在通报: %s (url=%s)", fp.name, notice.url)
            continue

        try:
            new_id = dao.insert(db_path, notice)
        except Exception as e:  # pragma: no cover - 极端异常兜底
            summary.failed += 1
            reason = f"{fp.name}: DB 写入失败: {e}"
            summary.failure_reasons.append(reason)
            logger.exception("DB 写入失败: %s", fp.name)
            continue

        summary.imported += 1
        if notice.url:
            existing_urls.add(notice.url)
        logger.info("已导入通报 #%s: %s", new_id, notice.title)

    return summary


__all__ = [
    "ImportSummary",
    "load_local_notices",
    "validate_notice",
]

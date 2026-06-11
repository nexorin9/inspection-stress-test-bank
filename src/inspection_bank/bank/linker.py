"""题库与通报的双向链接管理。

设计动机
--------

- 一道压力测试题可能由「多条历史通报」共同衍生（同一被通报条款出现在不同地区）。
- 一条通报又可能衍生出「多道题」（条款 → 多个证据点 → 多道题）。
- 因此题目与通报之间是 **多对多** 关系，本模块把这种关系封装为 ``LinkDAO`` 之上的
  高层 ``QuestionNoticeLinker``。

主要能力
--------

- ``link_question_to_notice(question_id, notice_id, matched_text=None)``
  幂等地建立或更新一条链接（重复时仅更新 ``matched_text``，不抛错）。
- ``list_notices_for_question(question_id)`` 按题目查询其全部来源通报 id。
- ``list_questions_for_notice(notice_id)`` 按通报查询其衍生的全部题目 id。
- ``export_link_report(file_path)`` 输出双向链接报告（JSON / CSV），
  便于交医保办 / 信息科做溯源。

中式实务语境的考量
------------------

- 业务方关心的不是「图遍历」，而是「按上次通报的条款做备战」，
  因此 list_* 接口直接返回 id 列表 + 摘要，便于对照题库 / 通报详情。
- ``matched_text`` 字段保留 LLM 抽取的「原句引用」，医保办 / 病案室同事
  可一键跳转原文核对，避免「AI 生成什么就信什么」的过度依赖。
- 不引入复杂图结构：底层关系用一张关系表 + 索引 + 外键级联维护。
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

from inspection_bank.models.notice import InspectionNotice
from inspection_bank.models.question import DrillQuestion
from inspection_bank.models.question_notice_link import QuestionNoticeLink
from inspection_bank.storage.dao import (
    DBPathLike,
    LinkDAO,
    NoticeDAO,
    QuestionDAO,
)

# ---- 常量 ----

LINK_REPORT_FORMAT_JSON = "json"
LINK_REPORT_FORMAT_CSV = "csv"
SUPPORTED_LINK_FORMATS = (LINK_REPORT_FORMAT_JSON, LINK_REPORT_FORMAT_CSV)

LINK_REPORT_CSV_COLUMNS: List[str] = [
    "id",
    "question_id",
    "notice_id",
    "matched_text",
    "created_at",
]


# ---- 摘要数据类 ----


@dataclass
class LinkSummary:
    """一对 ``(question_id, notice_id)`` 的最简摘要，便于报告与列表展示。"""

    question_id: int
    notice_id: int
    matched_text: Optional[str] = None
    link_id: Optional[int] = None
    created_at: Optional[datetime] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "question_id": int(self.question_id),
            "notice_id": int(self.notice_id),
            "matched_text": self.matched_text,
            "link_id": self.link_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


@dataclass
class LinkReport:
    """双向链接报告的整体结构（便于 export_* 返回）。"""

    generated_at: datetime
    total_links: int
    total_questions: int
    total_notices: int
    links: List[LinkSummary] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "total_links": int(self.total_links),
            "total_questions": int(self.total_questions),
            "total_notices": int(self.total_notices),
            "links": [link.to_dict() for link in self.links],
        }


# ---- 主类 ----


class QuestionNoticeLinker:
    """题库—通报双向链接管理。

    构造参数
    --------
    db_path : str | Path | None
        SQLite 数据库路径；为 None 时延迟到每次方法调用时由 ``dao`` 层解析。
    notice_dao : NoticeDAO | None
        复用注入（便于测试 mock）；默认新建。
    question_dao : QuestionDAO | None
        复用注入；默认新建。
    link_dao : LinkDAO | None
        复用注入；默认新建。
    """

    def __init__(
        self,
        db_path: Optional[DBPathLike] = None,
        *,
        notice_dao: Optional[NoticeDAO] = None,
        question_dao: Optional[QuestionDAO] = None,
        link_dao: Optional[LinkDAO] = None,
    ) -> None:
        self.db_path = db_path
        self._notice_dao = notice_dao or NoticeDAO()
        self._question_dao = question_dao or QuestionDAO()
        self._link_dao = link_dao or LinkDAO()

    # ---- 解析 db_path ----

    @property
    def effective_db_path(self) -> DBPathLike:
        """返回有效的 db_path，未设置则抛 ``ValueError``。"""
        if self.db_path is None:
            raise ValueError("QuestionNoticeLinker 未配置 db_path，请先设置或注入")
        return self.db_path

    def with_db_path(self, db_path: DBPathLike) -> "QuestionNoticeLinker":
        """返回一个新 linker，复用当前 DAO 实例但切换数据库路径（链式）。"""
        return QuestionNoticeLinker(
            db_path=db_path,
            notice_dao=self._notice_dao,
            question_dao=self._question_dao,
            link_dao=self._link_dao,
        )

    # ---- 写入 ----

    def link_question_to_notice(
        self,
        question_id: int,
        notice_id: int,
        matched_text: Optional[str] = None,
        *,
        validate_existence: bool = False,
    ) -> int:
        """幂等地建立或更新一条题库—通报链接，返回行 id。

        - 当 ``(question_id, notice_id)`` 已存在：仅更新 ``matched_text``，返回原 id。
        - 当不存在：插入新行，返回新 id。
        - ``matched_text`` 若传入空白字符串或仅空白，会被归一化为 ``None``。
        - ``validate_existence=True`` 时，会先校验题目与通报在各自表里真实存在；
          默认 ``False`` 以避免在 LLM 批量蒸馏时频繁多查一次。

        参数
        ----
        question_id : int
            题库题目 id（必须 > 0）。
        notice_id : int
            通报表 id（必须 > 0）。
        matched_text : str | None
            LLM 抽取的「原句引用」；可为空。
        validate_existence : bool
            是否校验 question_id / notice_id 在各自表里真实存在。

        抛出
        ----
        ValueError
            id 非法（<=0）或非整数。
        KeyError
            ``validate_existence=True`` 且题目 / 通报在 DB 中不存在。
        """
        qid = _coerce_positive_int(question_id, "question_id")
        nid = _coerce_positive_int(notice_id, "notice_id")
        db_path = self.effective_db_path
        if validate_existence:
            if self._question_dao.get(db_path, qid) is None:
                raise KeyError(
                    f"题目 id={qid} 在 questions 表中不存在，无法建立链接"
                )
            if self._notice_dao.get(db_path, nid) is None:
                raise KeyError(
                    f"通报 id={nid} 在 notices 表中不存在，无法建立链接"
                )
        mt = _normalize_matched_text(matched_text)
        return self._link_dao.upsert(db_path, qid, nid, mt)

    # ---- 删除 ----

    def unlink_question_from_notice(
        self, question_id: int, notice_id: int
    ) -> bool:
        """删除指定 ``(question_id, notice_id)`` 的链接，返回是否真的删除了一行。"""
        qid = _coerce_positive_int(question_id, "question_id")
        nid = _coerce_positive_int(notice_id, "notice_id")
        return self._link_dao.delete_pair(self.effective_db_path, qid, nid) > 0

    def unlink_all_for_question(self, question_id: int) -> int:
        """删除与 ``question_id`` 关联的全部链接，返回删除条数。"""
        qid = _coerce_positive_int(question_id, "question_id")
        return self._link_dao.delete_for_question(self.effective_db_path, qid)

    def unlink_all_for_notice(self, notice_id: int) -> int:
        """删除与 ``notice_id`` 关联的全部链接，返回删除条数。"""
        nid = _coerce_positive_int(notice_id, "notice_id")
        return self._link_dao.delete_for_notice(self.effective_db_path, nid)

    # ---- 双向查询 ----

    def list_notices_for_question(self, question_id: int) -> List[int]:
        """返回与 ``question_id`` 关联的「通报 id 列表」（按链接创建顺序）。"""
        qid = _coerce_positive_int(question_id, "question_id")
        links = self._link_dao.list_for_question(self.effective_db_path, qid)
        return [int(link.notice_id) for link in links if link.notice_id is not None]

    def list_questions_for_notice(self, notice_id: int) -> List[int]:
        """返回与 ``notice_id`` 关联的「题目 id 列表」（按链接创建顺序）。"""
        nid = _coerce_positive_int(notice_id, "notice_id")
        links = self._link_dao.list_for_notice(self.effective_db_path, nid)
        return [int(link.question_id) for link in links if link.question_id is not None]

    def list_links_for_question(
        self, question_id: int
    ) -> List[QuestionNoticeLink]:
        """返回与 ``question_id`` 关联的完整链接记录列表。"""
        qid = _coerce_positive_int(question_id, "question_id")
        return self._link_dao.list_for_question(self.effective_db_path, qid)

    def list_links_for_notice(self, notice_id: int) -> List[QuestionNoticeLink]:
        """返回与 ``notice_id`` 关联的完整链接记录列表。"""
        nid = _coerce_positive_int(notice_id, "notice_id")
        return self._link_dao.list_for_notice(self.effective_db_path, nid)

    # ---- 富化视图（带对象） ----

    def list_notice_objects_for_question(
        self, question_id: int
    ) -> List[InspectionNotice]:
        """按题目查询全部关联通报，返回 ``InspectionNotice`` 列表（已存在过滤）。"""
        qid = _coerce_positive_int(question_id, "question_id")
        out: List[InspectionNotice] = []
        seen: set = set()
        for nid in self.list_notices_for_question(qid):
            if nid in seen:
                continue
            seen.add(nid)
            notice = self._notice_dao.get(self.effective_db_path, nid)
            if notice is not None:
                out.append(notice)
        return out

    def list_question_objects_for_notice(
        self, notice_id: int
    ) -> List[DrillQuestion]:
        """按通报查询全部关联题目，返回 ``DrillQuestion`` 列表（已存在过滤）。"""
        nid = _coerce_positive_int(notice_id, "notice_id")
        out: List[DrillQuestion] = []
        seen: set = set()
        for qid in self.list_questions_for_notice(nid):
            if qid in seen:
                continue
            seen.add(qid)
            q = self._question_dao.get(self.effective_db_path, qid)
            if q is not None:
                out.append(q)
        return out

    # ---- 计数 / 校验 ----

    def count_links(self) -> int:
        return self._link_dao.count(self.effective_db_path)

    def count_links_for_question(self, question_id: int) -> int:
        qid = _coerce_positive_int(question_id, "question_id")
        return self._link_dao.count_for_question(self.effective_db_path, qid)

    def count_links_for_notice(self, notice_id: int) -> int:
        nid = _coerce_positive_int(notice_id, "notice_id")
        return self._link_dao.count_for_notice(self.effective_db_path, nid)

    def has_link(self, question_id: int, notice_id: int) -> bool:
        qid = _coerce_positive_int(question_id, "question_id")
        nid = _coerce_positive_int(notice_id, "notice_id")
        return (
            self._link_dao.find_pair(self.effective_db_path, qid, nid) is not None
        )

    # ---- 报告导出 ----

    def build_link_report(
        self, links: Optional[Sequence[QuestionNoticeLink]] = None
    ) -> LinkReport:
        """构造一份 ``LinkReport``，默认包含全部链接（按时间顺序）。

        参数
        ----
        links : Sequence[QuestionNoticeLink] | None
            可显式传入子集（如「最近一周的链接」）；None 时取全部。
        """
        if links is None:
            raw = self._link_dao.list_all(self.effective_db_path)
        else:
            raw = list(links)

        summaries = [
            LinkSummary(
                question_id=int(l.question_id) if l.question_id is not None else 0,
                notice_id=int(l.notice_id) if l.notice_id is not None else 0,
                matched_text=l.matched_text,
                link_id=l.id,
                created_at=l.created_at,
            )
            for l in raw
        ]
        uniq_q = {s.question_id for s in summaries if s.question_id}
        uniq_n = {s.notice_id for s in summaries if s.notice_id}
        return LinkReport(
            generated_at=datetime.now(),
            total_links=len(summaries),
            total_questions=len(uniq_q),
            total_notices=len(uniq_n),
            links=summaries,
        )

    def export_link_report(
        self,
        output_path: Union[str, Path],
        fmt: str = LINK_REPORT_FORMAT_JSON,
        *,
        links: Optional[Sequence[QuestionNoticeLink]] = None,
        ensure_parent: bool = True,
    ) -> Dict[str, Any]:
        """导出双向链接报告到 ``output_path``，返回写入的元信息。

        参数
        ----
        output_path : str | Path
            输出文件路径。
        fmt : str
            ``"json"`` 或 ``"csv"``。
        links : Sequence[QuestionNoticeLink] | None
            显式子集；None 时取全部。
        ensure_parent : bool
            是否自动创建父目录（默认 True）。
        """
        fmt_norm = (fmt or "").lower().strip()
        if fmt_norm not in SUPPORTED_LINK_FORMATS:
            raise ValueError(
                f"不支持的导出格式: {fmt!r}；支持: {list(SUPPORTED_LINK_FORMATS)}"
            )
        report = self.build_link_report(links=links)
        out_path = Path(output_path)
        if ensure_parent and out_path.parent and not out_path.parent.exists():
            out_path.parent.mkdir(parents=True, exist_ok=True)

        if fmt_norm == LINK_REPORT_FORMAT_JSON:
            payload = report.to_dict()
            out_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        else:
            with out_path.open("w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=LINK_REPORT_CSV_COLUMNS)
                writer.writeheader()
                for s in report.links:
                    writer.writerow(
                        {
                            "id": "" if s.link_id is None else int(s.link_id),
                            "question_id": int(s.question_id),
                            "notice_id": int(s.notice_id),
                            "matched_text": s.matched_text or "",
                            "created_at": (
                                s.created_at.isoformat() if s.created_at else ""
                            ),
                        }
                    )

        return {
            "output_path": str(out_path),
            "format": fmt_norm,
            "total_links": report.total_links,
            "total_questions": report.total_questions,
            "total_notices": report.total_notices,
        }


# ---- 纯函数（便于测试 & 复用） ----


def _coerce_positive_int(value: Any, name: str) -> int:
    """把 ``value`` 强制转为正整数，非法时抛 ``ValueError``。"""
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须为正整数，实际为 bool: {value!r}")
    if value is None:
        raise ValueError(f"{name} 不能为空")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须为整数，实际: {value!r}")
    if n <= 0:
        raise ValueError(f"{name} 必须 > 0，实际: {n}")
    return n


def _normalize_matched_text(value: Optional[str]) -> Optional[str]:
    """strip 后为空 → None；否则返回原字符串（保留内部空白）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    s = value.strip()
    return s if s else None


def link_summaries_from_dicts(items: Iterable[Dict[str, Any]]) -> List[LinkSummary]:
    """从 dict 列表构造 ``LinkSummary``（便利函数）。"""
    out: List[LinkSummary] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        try:
            qid = _coerce_positive_int(raw.get("question_id"), "question_id")
            nid = _coerce_positive_int(raw.get("notice_id"), "notice_id")
        except ValueError:
            continue
        ca = None
        ca_raw = raw.get("created_at")
        if ca_raw:
            try:
                ca = datetime.fromisoformat(str(ca_raw))
            except (ValueError, TypeError):
                ca = None
        lid_raw = raw.get("link_id")
        try:
            lid = int(lid_raw) if lid_raw not in (None, "") else None
        except (TypeError, ValueError):
            lid = None
        out.append(
            LinkSummary(
                question_id=qid,
                notice_id=nid,
                matched_text=_normalize_matched_text(raw.get("matched_text")),
                link_id=lid,
                created_at=ca,
            )
        )
    return out


__all__ = [
    "QuestionNoticeLinker",
    "LinkSummary",
    "LinkReport",
    "LINK_REPORT_FORMAT_JSON",
    "LINK_REPORT_FORMAT_CSV",
    "SUPPORTED_LINK_FORMATS",
    "LINK_REPORT_CSV_COLUMNS",
    "link_summaries_from_dicts",
]
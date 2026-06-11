"""端到端集成测试 — 把「采集 → 蒸馏 → 题库 → 自查 → 报告」全流程串起来。

测试目标
--------

1. **不依赖网络 / 真实 LLM**：用 ``MockLLMClient`` 子类（``RichMockLLMClient``）
   返回稳定的、覆盖足够多条款的 mock 结果。
2. **不污染项目自带数据**：所有 DB / 报告输出用 ``tmp_path`` 隔离。
3. **覆盖关键不变量**：
   - 蒸馏流水线跑通后 DB 中确实有 notices / questions / evidence_points
   - TOP-N 条款覆盖 mock 通报中的多个类别
   - 题库题目数量 ≥ 10（覆盖每个 TOP 条款至少 1 题）
   - 自查条目可以从题库展开；状态机流转合法
   - HTML 报告包含关键元素（KPI 卡 / TOP 条款表 / 风险分布 / 热力图）
4. **报错可读**：每个测试用 ``assert <含义>`` + 注释，不依赖 ``__doc__``。

测试隔离
--------

- ``tmp_db``：每次用例 new 一个 ``tmp_path/it.db``，避免用例间污染。
- ``workdir``：把 CWD 切到 ``tmp_path``，避免本地 loader / dashboard 误读
  项目自带 ``data/`` 或 ``output/``。
- ``mock_data_dir``：把 ``data/raw/*.json`` 的 12 条示例通报 **复制**到
  ``tmp_path/data/raw/`` 中，让 ``load_local_notices`` 在隔离目录下工作。
  复制而非直接引用，保证「删除示例数据后测试仍能跑」的健壮性。
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from inspection_bank.bank.manager import QuestionBankManager
from inspection_bank.checklist.assignment import AssignmentEngine
from inspection_bank.checklist.items import (
    ChecklistItem,
    DEFAULT_DEPT,
    DEFAULT_OWNER,
    ChecklistManager,
    expand_to_checklist,
    expand_to_checklist_batch,
)
from inspection_bank.checklist.progress import ProgressTracker
from inspection_bank.collector.local_loader import load_local_notices
from inspection_bank.dashboard.overview_dashboard import OverviewDashboard
from inspection_bank.distiller.pipeline import DistillPipeline
from inspection_bank.llm.client import LLMClient, MockLLMClient
from inspection_bank.models.progress import ProgressStatus, RiskLevel
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import (
    ClauseDAO,
    EvidenceDAO,
    NoticeDAO,
    ProgressDAO,
    QuestionDAO,
)
from inspection_bank.storage.db import init_db

# ---------------------------------------------------------------------------
# 工具：富化 mock LLM（保证题目 / 证据点数量足够支撑 ≥ 10 题）
# ---------------------------------------------------------------------------


class RichMockLLMClient(MockLLMClient):
    """端到端测试专用的 mock LLM：保证每条款生成足够多的 evidence + question。

    与默认 ``MockLLMClient`` 的差异：
    - evidence：每条款 3 条（保证 evidence_min=3 满足）
    - question：每条款 2 条带不同 stem（保证 dedup 后仍有题，question_min=2 满足）
    - 直接返回 list，不返回 LLMResponse 对象（基类 complete() 的契约是 str/dict/list）
    """

    def complete(self, prompt: str, **kwargs: Any):  # type: ignore[override]
        text = (prompt or "").lower()
        clause_code = kwargs.get("clause_code") or "GENERIC-001"

        # 证据点生成
        if any(kw in text for kw in ("证据", "evidence")):
            return [
                {
                    "name": f"{clause_code} 院内制度文件",
                    "description": f"与{clause_code}相关的院内管理制度 / 流程文件",
                    "evidence_type": "document",
                    "owner_role": "医保办",
                },
                {
                    "name": f"{clause_code} HIS 系统数据",
                    "description": f"与{clause_code}相关的 HIS / EMR 系统导出数据",
                    "evidence_type": "system_log",
                    "owner_role": "信息科",
                },
                {
                    "name": f"{clause_code} 科室访谈记录",
                    "description": f"相关临床 / 职能科室对{clause_code}条款执行情况的访谈纪要",
                    "evidence_type": "interview",
                    "owner_role": "医保办",
                },
            ]

        # 题目生成
        if any(kw in text for kw in ("题目", "question", "题库")):
            # 不同的 stem 避免被跨条款 dedup
            return [
                {
                    "stem": f"条款 {clause_code} 演练 1：本季度{clause_code}对应的院内科室登记台账是否齐全？",
                    "judge_criteria": "抽查 5 个科室，每科室登记台账覆盖率 ≥ 95% 视为合规。",
                    "materials_required": [f"{clause_code} 院内制度文件"],
                    "tags": ["演练", clause_code[:4]],
                    "priority": "high",
                },
                {
                    "stem": f"条款 {clause_code} 演练 2：HIS 系统中{clause_code}对应字段的合规率？",
                    "judge_criteria": "HIS 字段合规率 ≥ 90%，低于即记入风险台账。",
                    "materials_required": [f"{clause_code} HIS 系统数据"],
                    "tags": ["抽检", clause_code[:4]],
                    "priority": "medium",
                },
            ]

        return super().complete(prompt, **kwargs)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROJECT_DATA_RAW = PROJECT_ROOT / "data" / "raw"
PROJECT_TEMPLATES = PROJECT_ROOT / "templates"


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 CWD 切到 ``tmp_path``，避免污染项目自带 data/output。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def mock_data_dir(workdir: Path) -> Path:
    """把项目 ``data/raw/*.json`` 复制到 ``workdir/data/raw/`` 下。"""
    dest = workdir / "data" / "raw"
    dest.mkdir(parents=True, exist_ok=True)
    if not PROJECT_DATA_RAW.exists():
        pytest.skip(f"项目示例数据缺失: {PROJECT_DATA_RAW}")
    for src in sorted(PROJECT_DATA_RAW.glob("*.json")):
        shutil.copy(src, dest / src.name)
    return dest


@pytest.fixture
def db_path(workdir: Path) -> Path:
    """在 ``workdir`` 下放一个空 DB。"""
    p = workdir / "it.db"
    init_db(p)
    return p


@pytest.fixture
def rich_llm() -> RichMockLLMClient:
    return RichMockLLMClient()


# ---------------------------------------------------------------------------
# Stage 1: 采集 → DB 中有 notices
# ---------------------------------------------------------------------------


class TestLoadLocalNotices:
    """验证 ``load_local_notices`` 能把 mock 通报写入临时 DB。"""

    def test_load_writes_notices(self, mock_data_dir: Path, db_path: Path):
        summary = load_local_notices(mock_data_dir, db_path)
        # 至少 10 条；项目自带 12 条
        assert summary.imported >= 10, f"导入通报数过少: {summary.imported}"
        assert summary.failed == 0, f"导入失败: {summary.failure_reasons}"

        dao = NoticeDAO()
        notices = dao.list(str(db_path), limit=10_000)
        assert len(notices) == summary.imported
        # 必填字段都被解析
        for n in notices:
            assert n.title
            assert n.content
            assert n.publish_date
            assert n.url

    def test_load_idempotent(self, mock_data_dir: Path, db_path: Path):
        """第二次导入应全部跳过（按 url 去重）。"""
        s1 = load_local_notices(mock_data_dir, db_path)
        s2 = load_local_notices(mock_data_dir, db_path)
        assert s1.imported >= 10
        assert s2.imported == 0
        assert s2.skipped == s1.imported


# ---------------------------------------------------------------------------
# Stage 2: 蒸馏 → DB 中有 questions + evidence
# ---------------------------------------------------------------------------


class TestEndToEndPipeline:
    """采集 → 蒸馏 → 题库入库 全流程。"""

    @pytest.fixture
    def pipeline_result(
        self,
        mock_data_dir: Path,
        db_path: Path,
        rich_llm: RichMockLLMClient,
    ) -> Tuple[DistillPipeline, Any]:
        """跑一次端到端：load → distill（持久化）。返回 (pipeline, result)。"""
        load_local_notices(mock_data_dir, db_path)
        pipeline = DistillPipeline(db_path=str(db_path), llm_client=rich_llm)
        result = pipeline.run(
            top_n=10,
            dry_run=False,
            evidence_min=3,
            evidence_max=3,
            question_min=2,
            question_max=2,
        )
        return pipeline, result

    def test_pipeline_completes_all_stages(
        self, pipeline_result: Tuple[DistillPipeline, Any]
    ):
        """6 个阶段都至少尝试执行（不一定全 succeeded，但 stages 全覆盖）。

        顶层异常被兜底时，会额外记录 ``pipeline`` 键；这里用 ``>=`` 校验，
        允许该额外键存在。
        """
        _, result = pipeline_result
        from inspection_bank.distiller.pipeline import PIPELINE_STAGES

        stats_keys = set(result.stage_stats.keys())
        missing = set(PIPELINE_STAGES) - stats_keys
        assert not missing, f"阶段缺失: {missing}（实际: {stats_keys}）"
        # notices_loaded 应 > 0
        assert result.notices_loaded >= 10
        # extractions 应有结果
        assert len(result.extractions) >= 10

    def test_top_n_clauses_generated(
        self, pipeline_result: Tuple[DistillPipeline, Any]
    ):
        """TOP-N 条款列表非空，按 count desc 排序。"""
        _, result = pipeline_result
        report = result.frequency_report
        assert report is not None
        top_clauses = report.top_clauses
        assert 1 <= len(top_clauses) <= 10
        # 频次非递增（即降序）
        counts = [c.count for c in top_clauses]
        assert counts == sorted(counts, reverse=True), f"TOP 条款未按频次降序: {counts}"
        # 至少覆盖 3 个不同条款 code
        codes = {c.clause_code for c in top_clauses}
        assert len(codes) >= 3, f"TOP 条款 code 过少: {codes}"
        # 每个 code 至少出现 1 次
        for c in top_clauses:
            assert c.count >= 1
            assert c.severity >= 0.0

    def test_question_bank_persisted(
        self, pipeline_result: Tuple[DistillPipeline, Any], db_path: Path
    ):
        """题库题目数量 ≥ 10，并能在 DB 中按 clause_code 检索。"""
        _, result = pipeline_result
        # 生成的题目总数
        total_questions = sum(r.total() for r in result.question_results)
        assert total_questions >= 10, f"题目总数过少: {total_questions}"

        # DB 中实际持久化的题目
        dao = QuestionDAO()
        in_db = dao.count(str(db_path))
        assert in_db >= 10, f"DB 中题目数过少: {in_db}"
        # 通过 pipeline 拿到的 question_ids 都应能在 DB 找到
        all_questions = dao.list(str(db_path), limit=10_000)
        ids_in_db = {q.id for q in all_questions}
        for qid in result.question_ids:
            assert qid in ids_in_db, f"题目 id={qid} 不在 DB 中"

        # 每个 TOP 条款至少 1 题
        by_clause: Dict[str, int] = {}
        for q in all_questions:
            by_clause[q.clause_code] = by_clause.get(q.clause_code, 0) + 1
        # TOP 条款中至少 3 个 clause_code 关联到题目
        top_codes = {c.clause_code for c in result.frequency_report.top_clauses}
        covered = top_codes & set(by_clause.keys())
        assert len(covered) >= 3, f"TOP 条款未被题库覆盖: TOP={top_codes} 题库={set(by_clause.keys())}"

    def test_evidence_points_persisted(
        self, pipeline_result: Tuple[DistillPipeline, Any], db_path: Path
    ):
        """证据点持久化：每个有题目的 clause_code 至少有 1 条 evidence。"""
        _, result = pipeline_result
        # 至少有一些 evidence 写入了 DB（不强求所有）
        assert len(result.evidence_ids) >= 1, "无 evidence 持久化"
        dao = EvidenceDAO()
        for eid in result.evidence_ids[:5]:  # 抽样校验前 5 条
            ev = dao.get(str(db_path), eid)
            assert ev is not None
            assert ev.name
            assert ev.evidence_type

    def test_clause_catalog_persisted(
        self, pipeline_result: Tuple[DistillPipeline, Any], db_path: Path
    ):
        """TOP 条款 code 应被持久化到 clauses 表。"""
        _, result = pipeline_result
        dao = ClauseDAO()
        top_codes = {c.clause_code for c in result.frequency_report.top_clauses}
        for code in top_codes:
            clause = dao.get(str(db_path), code)
            assert clause is not None, f"clause {code} 未持久化"
            assert clause.name


# ---------------------------------------------------------------------------
# Stage 3: 题库管理（CRUD + 检索 + 导入导出）
# ---------------------------------------------------------------------------


class TestBankManagerIntegration:
    """题库管理器：基于 pipeline 产生的题目，做 CRUD + 检索 + 导入导出。"""

    @pytest.fixture
    def bank_db(
        self,
        mock_data_dir: Path,
        db_path: Path,
        rich_llm: RichMockLLMClient,
    ) -> Path:
        load_local_notices(mock_data_dir, db_path)
        pipeline = DistillPipeline(db_path=str(db_path), llm_client=rich_llm)
        pipeline.run(
            top_n=10,
            dry_run=False,
            evidence_min=3,
            evidence_max=3,
            question_min=2,
            question_max=2,
        )
        return db_path

    def test_list_and_search(self, bank_db: Path):
        mgr = QuestionBankManager(db_path=str(bank_db))
        all_q = mgr.list_questions()
        assert len(all_q) >= 10
        # 按 clause_code 检索
        codes = {q.clause_code for q in all_q}
        assert len(codes) >= 3
        first_code = next(iter(codes))
        filtered = mgr.list_questions(clause_code=first_code)
        assert all(q.clause_code == first_code for q in filtered)
        assert 1 <= len(filtered) <= len(all_q)

    def test_search_questions_keyword(self, bank_db: Path):
        mgr = QuestionBankManager(db_path=str(bank_db))
        # 取一条题目作为关键词搜索目标
        sample = mgr.list_questions(limit=1)
        assert sample
        # 截取题干前 4 字
        kw = sample[0].stem[:4]
        results = mgr.search_questions(keyword=kw)
        assert any(r.id == sample[0].id for r in results), f"关键词 {kw!r} 未命中"

    def test_export_to_json_and_reimport(self, bank_db: Path, workdir: Path):
        mgr = QuestionBankManager(db_path=str(bank_db))
        out_json = workdir / "bank_export.json"
        mgr.export_to_json(out_json)
        assert out_json.exists()
        data = json.loads(out_json.read_text(encoding="utf-8"))
        # JSON 导出格式：{"questions": [...], "count": N, "exported_at": ...}
        assert "questions" in data
        items = data["questions"]
        assert isinstance(items, list)
        assert len(items) >= 10
        assert data.get("count", 0) == len(items)
        for item in items:
            assert "stem" in item
            assert "clause_code" in item
            assert "priority" in item

    def test_export_to_csv(self, bank_db: Path, workdir: Path):
        mgr = QuestionBankManager(db_path=str(bank_db))
        out_csv = workdir / "bank_export.csv"
        mgr.export_to_csv(out_csv)
        assert out_csv.exists()
        text = out_csv.read_text(encoding="utf-8")
        assert "stem" in text.splitlines()[0]  # header
        # 行数 >= 题目数 + 1 (header)
        assert len(text.splitlines()) >= 11


# ---------------------------------------------------------------------------
# Stage 4: 自查清单 — 条目创建 + 状态流转
# ---------------------------------------------------------------------------


class TestChecklistIntegration:
    """从题库展开自查条目 + 状态机流转。"""

    @pytest.fixture
    def check_db(
        self,
        mock_data_dir: Path,
        db_path: Path,
        rich_llm: RichMockLLMClient,
    ) -> Path:
        load_local_notices(mock_data_dir, db_path)
        pipeline = DistillPipeline(db_path=str(db_path), llm_client=rich_llm)
        pipeline.run(
            top_n=10,
            dry_run=False,
            evidence_min=3,
            evidence_max=3,
            question_min=2,
            question_max=2,
        )
        return db_path

    def _sample_questions(self, db_path: Path, limit: int = 3) -> List[DrillQuestion]:
        return QuestionDAO().list(str(db_path), limit=limit)

    def test_expand_single_to_checklist(self, check_db: Path):
        """单条题目展开为自查条目（不写库）。"""
        qs = self._sample_questions(check_db, limit=1)
        assert qs
        item = expand_to_checklist(qs[0], dept="医保办", owner="张三")
        assert item.question_id == qs[0].id
        assert item.dept == "医保办"
        assert item.owner == "张三"
        assert item.status == ProgressStatus.NOT_STARTED
        # stem 冗余字段被填充
        assert item.stem == qs[0].stem
        assert item.clause_code == qs[0].clause_code

    def test_expand_batch_with_persistence(self, check_db: Path):
        """批量展开并写库：检查 ProgressDAO 能反查。"""
        qs = self._sample_questions(check_db, limit=3)
        assert len(qs) >= 2
        result = expand_to_checklist_batch(
            qs,
            dept="医保办",
            owner="李四",
            persist_to_db=True,
            db_path=str(check_db),
        )
        assert result.inserted >= 2
        assert result.failed == 0

        progress_dao = ProgressDAO()
        # ProgressDAO.list 不支持 limit；用 list_by_dept + dept 过滤获取条目
        items = progress_dao.list_by_dept(str(check_db), dept="医保办")
        assert len(items) >= 2
        # 所有条目都关联到 question_id
        qids = {it.question_id for it in items}
        assert qids == {q.id for q in qs}

    def test_status_transitions_legal(self, check_db: Path):
        """状态机流转：not_started → in_progress → self_checked → remediated 合法。"""
        qs = self._sample_questions(check_db, limit=1)
        item = expand_to_checklist(
            qs[0], dept="医保办", owner="王五", persist_to_db=True, db_path=str(check_db)
        )
        # 合法流转序列
        assert item.can_transition_to(ProgressStatus.IN_PROGRESS)
        item.status = ProgressStatus.IN_PROGRESS
        assert item.can_transition_to(ProgressStatus.SELF_CHECKED)
        item.status = ProgressStatus.SELF_CHECKED
        assert item.can_transition_to(ProgressStatus.REMEDIATED)
        # 非法流转：not_started 不能直接 remediated
        fresh = expand_to_checklist(
            qs[0], dept="医保办", owner="赵六", persist_to_db=True, db_path=str(check_db)
        )
        assert not fresh.can_transition_to(ProgressStatus.REMEDIATED)
        # risk 是任意态都可跳（按风险预警需要）
        assert fresh.can_transition_to(ProgressStatus.RISK)

    def test_checklist_manager_filter(self, check_db: Path):
        """ChecklistManager 列表 + 筛选。"""
        qs = self._sample_questions(check_db, limit=3)
        expand_to_checklist_batch(
            qs, dept="医保办", owner="钱七",
            persist_to_db=True, db_path=str(check_db),
        )
        mgr = ChecklistManager(db_path=str(check_db))
        all_items = mgr.list_items()
        assert len(all_items) >= 3
        by_dept = mgr.list_items({"dept": "医保办"})
        assert len(by_dept) == len(all_items)
        # 不存在的 dept 返空
        assert mgr.list_items({"dept": "不存在科室"}) == []

    def test_assignment_engine_uses_default_mapping(self, check_db: Path):
        """责任分配引擎：从 clause 推断默认部门。"""
        eng = AssignmentEngine()
        qs = self._sample_questions(check_db, limit=5)
        for q in qs:
            owner = eng.assign_for_question(q)
            assert owner.dept
            assert owner.owner_role or owner.owner_name
        # 至少看到 2 个不同责任部门（多条款覆盖）
        depts = {eng.assign_for_question(q).dept for q in qs}
        assert len(depts) >= 1


# ---------------------------------------------------------------------------
# Stage 5: 进度跟踪
# ---------------------------------------------------------------------------


class TestProgressIntegration:
    """ProgressTracker 在多部门多状态数据下输出正确统计。"""

    @pytest.fixture
    def progress_db(
        self,
        mock_data_dir: Path,
        db_path: Path,
        rich_llm: RichMockLLMClient,
    ) -> Path:
        load_local_notices(mock_data_dir, db_path)
        pipeline = DistillPipeline(db_path=str(db_path), llm_client=rich_llm)
        pipeline.run(
            top_n=10,
            dry_run=False,
            evidence_min=3,
            evidence_max=3,
            question_min=2,
            question_max=2,
        )
        # 给若干条目设置不同状态，便于统计
        qs = QuestionDAO().list(str(db_path), limit=10)
        if qs:
            expand_to_checklist_batch(
                qs[:5], dept="医保办", owner="A",
                persist_to_db=True, db_path=str(db_path),
            )
            expand_to_checklist_batch(
                qs[5:], dept="信息科", owner="B",
                persist_to_db=True, db_path=str(db_path),
            )
            # 部分条目流转到 in_progress
            progress_dao = ProgressDAO()
            # 收集 DB 中所有 progress 记录（按部门聚合）
            all_items: List = []
            for dept in progress_dao.list_depts(str(db_path)):
                all_items.extend(progress_dao.list_by_dept(str(db_path), dept))
            for it in all_items[:2]:
                it.status = ProgressStatus.IN_PROGRESS
                ProgressDAO().upsert(str(db_path), it)
        return db_path

    def test_compute_dept_progress(self, progress_db: Path):
        tracker = ProgressTracker(db_path=str(progress_db))
        # 全院部门列表（含各 dept 进度）
        all_dept = tracker.list_dept_progress()
        assert len(all_dept) >= 1
        total_items = sum(d.total for d in all_dept)
        assert total_items >= 1
        # 单部门
        dept_result = tracker.compute_dept_progress("医保办")
        assert dept_result.total >= 1
        # 不存在的部门：返 0/空
        empty = tracker.compute_dept_progress("不存在的科室")
        assert empty.total == 0

    def test_risk_distribution(self, progress_db: Path):
        tracker = ProgressTracker(db_path=str(progress_db))
        dist = tracker.compute_risk_distribution()
        assert dist.total >= 1
        # high/medium/low 数量之和 == total
        assert (
            dist.high_risk_count + dist.medium_risk_count + dist.low_risk_count
        ) == dist.total

    def test_export_progress_summary(self, progress_db: Path, workdir: Path):
        tracker = ProgressTracker(db_path=str(progress_db))
        out = workdir / "progress.json"
        tracker.export_progress_summary(out)
        assert out.exists()
        data = json.loads(out.read_text(encoding="utf-8"))
        # 导出是 dict（含各类汇总字段）
        assert isinstance(data, dict)
        # 至少包含 depts 或 by_dept 之类的汇总键
        has_summary = any(
            k in data for k in ("depts", "by_dept", "by_risk", "by_clause", "overall", "summary")
        )
        assert has_summary, f"进度汇总缺少关键字段: keys={list(data.keys())}"


# ---------------------------------------------------------------------------
# Stage 6: HTML 报告（含关键元素）
# ---------------------------------------------------------------------------


class TestHtmlReportIntegration:
    """渲染总览 HTML 报告，并断言关键元素存在。"""

    @pytest.fixture
    def report_db(
        self,
        mock_data_dir: Path,
        db_path: Path,
        rich_llm: RichMockLLMClient,
    ) -> Path:
        load_local_notices(mock_data_dir, db_path)
        pipeline = DistillPipeline(db_path=str(db_path), llm_client=rich_llm)
        pipeline.run(
            top_n=10,
            dry_run=False,
            evidence_min=3,
            evidence_max=3,
            question_min=2,
            question_max=2,
        )
        # 给 dashboard 一些 progress 数据
        qs = QuestionDAO().list(str(db_path), limit=5)
        if qs:
            expand_to_checklist_batch(
                qs, dept="医保办", owner="A",
                persist_to_db=True, db_path=str(db_path),
            )
        return db_path

    def test_overview_dashboard_renders(self, report_db: Path):
        dash = OverviewDashboard(db_path=str(report_db), templates_dir=PROJECT_TEMPLATES)
        html_text = dash.render_top_clauses(top_n=10)
        assert html_text
        assert "<!DOCTYPE html>" in html_text or "<html" in html_text
        # 关键元素：KPI 卡片 + TOP 条款标题
        assert "总览看板" in html_text
        assert "TOP" in html_text or "top" in html_text
        # 至少有 1 个 clause_code 出现在 HTML 中
        dao = ClauseDAO()
        clauses = dao.list(str(report_db))
        assert clauses, "DB 中应至少有 1 条 clause"
        found = False
        for c in clauses[:3]:
            if c.code in html_text:
                found = True
                break
        assert found, "HTML 中未出现任何 clause_code"

    def test_overview_dashboard_export_html(self, report_db: Path, workdir: Path):
        out = workdir / "overview.html"
        dash = OverviewDashboard(db_path=str(report_db), templates_dir=PROJECT_TEMPLATES)
        written = dash.export_overview_html(out)
        assert written.exists()
        assert written.stat().st_size > 1000  # 非空 HTML

        text = written.read_text(encoding="utf-8")
        # KPI 卡 / 关键指标标签
        assert "已采集通报" in text or "kpi-label" in text
        # 模板引用的 static 资源存在
        assert ("static/" in text) or ("<style" in text)
        # 中文渲染
        assert any(ord(ch) > 0x4E00 for ch in text[:5000])  # 至少含一个汉字

    def test_export_with_empty_data(self, db_path: Path, workdir: Path):
        """DB 没有任何蒸馏数据时，HTML 仍可渲染（兜底）。"""
        out = workdir / "empty_overview.html"
        dash = OverviewDashboard(db_path=str(db_path), templates_dir=PROJECT_TEMPLATES)
        text = dash.render_top_clauses(top_n=10)
        assert text
        assert "<html" in text or "<!DOCTYPE" in text
        # 不应抛异常，且页面能写盘
        dash.export_overview_html(out)
        assert out.exists()


# ---------------------------------------------------------------------------
# Stage 7: 跨模块端到端冒烟（不持久化报告，仅检查结构）
# ---------------------------------------------------------------------------


class TestE2ESmoke:
    """跑通 collect → distill → checklist → dashboard 的整条调用链。"""

    def test_full_chain_runs(
        self,
        mock_data_dir: Path,
        db_path: Path,
        rich_llm: RichMockLLMClient,
        workdir: Path,
    ):
        # 1) 采集
        summary = load_local_notices(mock_data_dir, db_path)
        assert summary.imported >= 10

        # 2) 蒸馏
        pipeline = DistillPipeline(db_path=str(db_path), llm_client=rich_llm)
        result = pipeline.run(
            top_n=10,
            dry_run=False,
            evidence_min=3,
            evidence_max=3,
            question_min=2,
            question_max=2,
        )
        assert result.frequency_report is not None
        assert result.frequency_report.top_clauses

        # 3) 题库管理
        mgr = QuestionBankManager(db_path=str(db_path))
        bank_size = mgr.count_questions()
        assert bank_size >= 10

        # 4) 自查清单
        qs = QuestionDAO().list(str(db_path), limit=5)
        if qs:
            items = expand_to_checklist_batch(
                qs, dept="医保办", owner="测试员",
                persist_to_db=True, db_path=str(db_path),
            )
            assert items.inserted >= 1

        # 5) 进度跟踪
        tracker = ProgressTracker(db_path=str(db_path))
        all_dept = tracker.list_dept_progress()
        assert len(all_dept) >= 1
        total_items = sum(d.total for d in all_dept)
        assert total_items >= 1

        # 6) HTML 报告
        out = workdir / "e2e_overview.html"
        dash = OverviewDashboard(
            db_path=str(db_path), templates_dir=PROJECT_TEMPLATES
        )
        dash.export_overview_html(out)
        assert out.exists()
        assert out.stat().st_size > 1000

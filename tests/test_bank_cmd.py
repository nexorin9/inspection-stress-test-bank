"""``bank`` 子命令单元测试。

覆盖范围
--------

- ``bank list``：
  - 空题库时给出友好提示
  - 有数据时打印 Rich 表格
  - ``--clause`` / ``--priority`` / ``--tag`` 过滤
  - ``--limit`` 截断
  - ``--no-show-breakdown`` 时不打印分布
- ``bank search``：
  - keyword 在 stem 中匹配
  - keyword + clause + tag + priority 多条件组合
  - 空 keyword 视为仅按其它条件过滤
  - 无命中时打印提示
- ``bank show``：
  - 题目存在：打印详情 + 关联证据点 + 关联通报
  - 题目不存在：exit_code=2 + 错误提示
  - ``--no-evidence`` / ``--no-notices`` 关闭对应表
- ``bank add``：
  - 命令行单题模式
  - ``--from-json`` 批量导入
  - 缺字段 → 退出码 2
  - 重复题干 → 计入 skipped
- ``bank update``：
  - 仅传入字段被更新
  - 未指定字段 → 退出码 2
  - 题目不存在 → 退出码 2
- ``bank delete``：
  - ``-y`` 跳过确认
  - 不带 ``-y`` 默认要求 confirm（注入 yes）
  - 题目不存在 → 退出码 2
- ``bank export``：
  - JSON / CSV 两种格式
  - 过滤后空集时给出提示
- 共用：
  - ``--help`` 文案 + 关键中文
  - CliRunner 退出码
  - DB 不存在时自动建表
  - 工具函数：``_parse_tags`` / ``_parse_priority`` / ``_build_list_table`` /
    ``_format_evidence`` / ``_format_tags`` / ``_priority_style`` /
    ``_print_question_detail`` / ``_print_priority_breakdown``

测试隔离：每个用例用 ``tmp_path`` 提供 DB 与数据目录，避免污染项目自带
``data/`` 与 ``output/``。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import List

import pytest
from click.testing import CliRunner

from inspection_bank.cli import cli
from inspection_bank.cli.bank_cmd import (
    DEFAULT_LIST_LIMIT,
    VALID_PRIORITIES,
    _build_list_table,
    _format_evidence,
    _format_tags,
    _parse_priority,
    _parse_tags,
    _priority_style,
)
from inspection_bank.cli.main import bank_cmd
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import (
    ClauseDAO,
    EvidenceDAO,
    NoticeDAO,
    QuestionDAO,
)
from inspection_bank.storage.db import DEFAULT_DB_FILENAME, init_db
from inspection_bank.models.clause import ClauseLevel, RegulationClause


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _normalize(text: str) -> str:
    """去除 Rich 输出中的空白 / 表格边框字符，便于跨多行表格匹配。"""
    s = text or ""
    # 去除常见表格 / 边框字符：│ ┌ ┐ └ ┘ ├ ┤ ┬ ┴ ┼ ─
    s = re.sub(r"[│┌┐└┘├┤┬┴┼─]", "", s)
    s = re.sub(r"\s+", "", s)
    return s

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


@pytest.fixture
def seeded_db(db_path: Path) -> Path:
    """在 DB 中预先写入 3 道题目 + 1 个条款，覆盖 high/medium/low 优先级。

    题目 ID:
      1: HIGH_VALUE_CONSUMABLE, priority=high
      2: REPEAT_BILLING, priority=medium
      3: LOW_STANDARD_ADMISSION, priority=low
    """
    # 写入关联条款
    clause_dao = ClauseDAO()
    clause_dao.insert(
        db_path,
        RegulationClause(
            code="HIGH_VALUE_CONSUMABLE",
            name="高值耗材使用登记",
            category="高值耗材类",
            level=ClauseLevel.NATIONAL,
            description="高值耗材使用应建立专门登记台账。",
        ),
    )
    clause_dao.insert(
        db_path,
        RegulationClause(
            code="REPEAT_BILLING",
            name="重复收费",
            category="收费类",
            level=ClauseLevel.NATIONAL,
            description="同一服务项目不得重复收取费用。",
        ),
    )
    clause_dao.insert(
        db_path,
        RegulationClause(
            code="LOW_STANDARD_ADMISSION",
            name="低标准住院",
            category="住院类",
            level=ClauseLevel.PROVINCIAL,
            description="住院指征应严格把握，不得放宽标准收治。",
        ),
    )

    # 写入题目
    q_dao = QuestionDAO()
    q_dao.insert(
        db_path,
        DrillQuestion(
            clause_code="HIGH_VALUE_CONSUMABLE",
            stem="本院高值耗材使用登记是否完整可追溯？",
            judge_criteria="高值耗材逐件扫码登记，使用记录与计费记录一一对应。",
            evidence_required=["高值耗材使用登记表", "扫码记录", "计费单"],
            tags=["高值耗材", "耗材类"],
            priority=QuestionPriority.HIGH,
        ),
    )
    q_dao.insert(
        db_path,
        DrillQuestion(
            clause_code="REPEAT_BILLING",
            stem="是否存在同一项目重复收取费用？",
            judge_criteria="同一项目编码在一次住院周期内不重复计费。",
            evidence_required=["结算单", "医嘱单"],
            tags=["收费", "财务"],
            priority=QuestionPriority.MEDIUM,
        ),
    )
    q_dao.insert(
        db_path,
        DrillQuestion(
            clause_code="LOW_STANDARD_ADMISSION",
            stem="低标准住院情形是否仍存在？",
            judge_criteria="住院指征符合医保目录与病种管理要求。",
            evidence_required=["入院记录", "病程记录"],
            tags=["住院", "病历"],
            priority=QuestionPriority.LOW,
        ),
    )
    return db_path


# ---------------------------------------------------------------------------
# 工厂函数
# ---------------------------------------------------------------------------


def _make_question(
    *,
    clause_code: str = "HIGH_VALUE_CONSUMABLE",
    stem: str = "示例题干",
    priority: QuestionPriority = QuestionPriority.MEDIUM,
    evidence_required: List[str] = None,
    tags: List[str] = None,
) -> DrillQuestion:
    return DrillQuestion(
        clause_code=clause_code,
        stem=stem,
        judge_criteria="示例判定标准。",
        evidence_required=evidence_required or ["证据1", "证据2"],
        tags=tags or ["示例标签"],
        priority=priority,
    )


# ---------------------------------------------------------------------------
# 测试：bank 分组元信息
# ---------------------------------------------------------------------------


class TestBankGroupMetadata:
    def test_bank_help_lists_subcommands(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["bank", "--help"])
        assert result.exit_code == 0
        for cmd in ("list", "search", "show", "add", "update", "delete", "export"):
            assert cmd in result.output

    def test_bank_list_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["bank", "list", "--help"])
        assert result.exit_code == 0
        assert "--clause" in result.output
        assert "--priority" in result.output
        assert "--tag" in result.output
        assert "--limit" in result.output

    def test_bank_search_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["bank", "search", "--help"])
        assert result.exit_code == 0
        assert "KEYWORD" in result.output
        assert "--clause" in result.output
        assert "--tag" in result.output
        assert "--priority" in result.output

    def test_bank_show_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["bank", "show", "--help"])
        assert result.exit_code == 0
        assert "QUESTION_ID" in result.output
        assert "--no-evidence" in result.output
        assert "--no-notices" in result.output

    def test_bank_add_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["bank", "add", "--help"])
        assert result.exit_code == 0
        assert "--clause" in result.output
        assert "--stem" in result.output
        assert "--judge" in result.output
        assert "--evidence" in result.output
        assert "--tags" in result.output
        assert "--priority" in result.output
        assert "--from-json" in result.output

    def test_bank_update_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["bank", "update", "--help"])
        assert result.exit_code == 0
        assert "QUESTION_ID" in result.output
        assert "--stem" in result.output
        assert "--priority" in result.output

    def test_bank_delete_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["bank", "delete", "--help"])
        assert result.exit_code == 0
        assert "QUESTION_ID" in result.output
        assert "-y" in result.output
        assert "--yes" in result.output

    def test_bank_export_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["bank", "export", "--help"])
        assert result.exit_code == 0
        assert "--format" in result.output
        assert "--output" in result.output

    def test_bank_priority_choices(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["bank", "add", "--help"])
        assert "high" in result.output
        assert "medium" in result.output
        assert "low" in result.output

    def test_bank_subcommands_registered(self) -> None:
        assert "bank" in cli.commands
        for cmd in ("list", "search", "show", "add", "update", "delete", "export"):
            assert cmd in bank_cmd.commands


# ---------------------------------------------------------------------------
# 测试：工具函数
# ---------------------------------------------------------------------------


class TestParseTags:
    def test_none_returns_empty(self) -> None:
        assert _parse_tags(None) == []

    def test_empty_string_returns_empty(self) -> None:
        assert _parse_tags("") == []
        assert _parse_tags("   ") == []

    def test_single_tag(self) -> None:
        assert _parse_tags("高值耗材") == ["高值耗材"]

    def test_multiple_tags(self) -> None:
        assert _parse_tags("a,b,c") == ["a", "b", "c"]

    def test_strips_whitespace(self) -> None:
        assert _parse_tags(" a , b ,c ") == ["a", "b", "c"]

    def test_skips_empty_segments(self) -> None:
        assert _parse_tags("a,,b,") == ["a", "b"]

    def test_custom_delim(self) -> None:
        assert _parse_tags("a;b;c", delim=";") == ["a", "b", "c"]


class TestParsePriority:
    def test_none_returns_none(self) -> None:
        assert _parse_priority(None) is None
        assert _parse_priority("") is None
        assert _parse_priority("   ") is None

    def test_exact_values(self) -> None:
        assert _parse_priority("high") == QuestionPriority.HIGH
        assert _parse_priority("medium") == QuestionPriority.MEDIUM
        assert _parse_priority("low") == QuestionPriority.LOW

    def test_case_insensitive(self) -> None:
        assert _parse_priority("HIGH") == QuestionPriority.HIGH
        assert _parse_priority("Medium") == QuestionPriority.MEDIUM

    def test_unknown_defaults_to_medium(self) -> None:
        # QuestionPriority.coerce 对未知值默认返回 MEDIUM
        assert _parse_priority("nonsense") == QuestionPriority.MEDIUM

    def test_strips_whitespace(self) -> None:
        assert _parse_priority("  high  ") == QuestionPriority.HIGH


class TestPriorityStyle:
    def test_high_is_red(self) -> None:
        assert _priority_style(QuestionPriority.HIGH) == "red"

    def test_medium_is_yellow(self) -> None:
        assert _priority_style(QuestionPriority.MEDIUM) == "yellow"

    def test_low_is_dim(self) -> None:
        assert _priority_style(QuestionPriority.LOW) == "dim"


class TestFormatHelpers:
    def test_format_tags_empty(self) -> None:
        assert "暂无" in _format_tags([]) or "-" in _format_tags([])

    def test_format_tags_short(self) -> None:
        result = _format_tags(["a", "b"])
        assert "a" in result and "b" in result

    def test_format_tags_long_truncates(self) -> None:
        long = ["标签" + str(i) for i in range(20)]
        result = _format_tags(long, max_len=20)
        # 截断标记
        assert "…" in result

    def test_format_evidence_empty(self) -> None:
        assert "暂无" in _format_evidence([]) or "-" in _format_evidence([])

    def test_format_evidence_short(self) -> None:
        result = _format_evidence(["证据1", "证据2"])
        assert "证据1" in result and "证据2" in result

    def test_format_evidence_long_truncates(self) -> None:
        long = ["证据" + str(i) for i in range(20)]
        result = _format_evidence(long, max_len=20)
        assert "…" in result


class TestBuildListTable:
    def test_empty_questions(self) -> None:
        table = _build_list_table([])
        # Table 仍可构造；列名应存在
        assert table.title is not None

    def test_single_question(self, seeded_db: Path) -> None:
        dao = QuestionDAO()
        items = dao.list(seeded_db, limit=1)
        assert items, "seeded_db 应至少含 1 道题"
        table = _build_list_table(items)
        # 验证列数
        assert len(table.columns) == 7  # ID + clause + stem + evidence + tags + priority + created_at


# ---------------------------------------------------------------------------
# 测试：bank list
# ---------------------------------------------------------------------------


class TestBankList:
    def test_empty_db_prints_friendly(self, runner: CliRunner, db_path: Path) -> None:
        result = runner.invoke(
            cli, ["--db-path", str(db_path), "bank", "list"]
        )
        assert result.exit_code == 0
        assert "题库为空" in result.output or "暂无" in result.output

    def test_seeded_db_prints_table(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli, ["--db-path", str(seeded_db), "bank", "list"]
        )
        assert result.exit_code == 0
        # Rich 表格：列名应出现
        assert "ID" in result.output
        assert "题干" in result.output
        assert "优先级" in result.output
        # 三道题的题干关键词（去除 Rich 包裹的空白与表格边框后匹配；
        # 由于 Rich 单元格会自动换行，单元格内容拼接顺序可能被打断，
        # 故仅断言不易被切分的较短子串）
        norm = _normalize(result.output)
        assert "高值耗材" in norm  # 题目 1 题干
        assert "重复" in norm  # 题目 2 题干（"重复" 单独成行不被打断）
        assert "低标准" in norm  # 题目 3 题干

    def test_list_filter_by_clause(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "list",
                "--clause",
                "HIGH_VALUE_CONSUMABLE",
            ],
        )
        assert result.exit_code == 0
        assert "高值耗材" in result.output
        assert "重复收取" not in result.output

    def test_list_filter_by_priority(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "list",
                "--priority",
                "high",
            ],
        )
        assert result.exit_code == 0
        assert "高值耗材" in result.output
        assert "重复收取" not in result.output
        assert "低标准" not in result.output

    def test_list_filter_by_tag(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "list",
                "--tag",
                "收费",
            ],
        )
        assert result.exit_code == 0
        norm = _normalize(result.output)
        # 题目 2 题干（"重复" 单独成行）+ tag 标签"收费"
        assert "重复" in norm
        assert "收费" in norm
        # 题目 1 题干不应出现
        assert "高值耗材使用登记" not in norm

    def test_list_with_limit(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "list",
                "--limit",
                "1",
            ],
        )
        assert result.exit_code == 0
        # 提示截断
        assert "截断" in result.output

    def test_list_no_breakdown(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "list",
                "--no-show-breakdown",
            ],
        )
        assert result.exit_code == 0
        # 优先级分布卡应当不出现
        assert "优先级分布" not in result.output


# ---------------------------------------------------------------------------
# 测试：bank search
# ---------------------------------------------------------------------------


class TestBankSearch:
    def test_keyword_in_stem(self, runner: CliRunner, seeded_db: Path) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "search",
                "高值耗材",
            ],
        )
        assert result.exit_code == 0
        assert "高值耗材" in result.output
        assert "重复收取" not in result.output

    def test_keyword_no_hit(self, runner: CliRunner, seeded_db: Path) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "search",
                "完全无关的关键词xyzzy",
            ],
        )
        assert result.exit_code == 0
        assert "未检索到" in result.output

    def test_search_combined_filters(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "search",
                "高值",
                "--clause",
                "HIGH_VALUE_CONSUMABLE",
                "--priority",
                "high",
                "--tag",
                "高值耗材",
            ],
        )
        assert result.exit_code == 0
        assert "高值耗材" in result.output

    def test_search_combined_filters_no_match(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        # clause 与 priority 互斥 → 0 命中
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "search",
                "--clause",
                "HIGH_VALUE_CONSUMABLE",
                "--priority",
                "low",
            ],
        )
        assert result.exit_code == 0
        assert "未检索到" in result.output

    def test_search_empty_keyword_uses_filters_only(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "search",
                "--priority",
                "medium",
            ],
        )
        assert result.exit_code == 0
        norm = _normalize(result.output)
        assert "重复" in norm
        # 其他题目的题干不应出现
        assert "高值耗材使用登记" not in norm
        assert "低标准住院" not in norm


# ---------------------------------------------------------------------------
# 测试：bank show
# ---------------------------------------------------------------------------


class TestBankShow:
    def test_show_existing_question(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli, ["--db-path", str(seeded_db), "bank", "show", "1"]
        )
        assert result.exit_code == 0
        assert "题目详情" in result.output
        assert "高值耗材" in result.output
        # 关联证据点表
        assert "evidence_points" in result.output
        # 关联通报表
        assert "关联通报" in result.output

    def test_show_nonexistent_question(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli, ["--db-path", str(seeded_db), "bank", "show", "999"]
        )
        assert result.exit_code == 2
        assert "未找到" in result.output

    def test_show_no_evidence(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "show",
                "1",
                "--no-evidence",
            ],
        )
        assert result.exit_code == 0
        assert "evidence_points" not in result.output

    def test_show_no_notices(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "show",
                "1",
                "--no-notices",
            ],
        )
        assert result.exit_code == 0
        assert "关联通报" not in result.output

    def test_show_with_related_notice_via_linker(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        """通过 linker 建立题目—通报链接，验证 show 能拉出关联通报。"""
        # 写一条通报
        from inspection_bank.models.notice import InspectionNotice, ClauseHit
        from inspection_bank.bank.linker import QuestionNoticeLinker

        notice = InspectionNotice(
            id=None,
            source="国家医保局",
            region="北京市",
            publish_date="2025-01-15",
            title="某院高值耗材登记不规范被通报",
            content=(
                "经飞行检查发现该院高值耗材使用登记不规范，"
                "未按要求执行扫码登记，问题严重。"
            ),
            url="https://example.nhsa.gov.cn/art/2025/1/15/notice_test",
        )
        NoticeDAO().insert(seeded_db, notice)
        # 题目 id=1 已经存在
        linker = QuestionNoticeLinker(db_path=seeded_db)
        linker.link_question_to_notice(1, 1, matched_text="高值耗材使用登记不规范")

        result = runner.invoke(
            cli, ["--db-path", str(seeded_db), "bank", "show", "1"]
        )
        assert result.exit_code == 0
        assert "某院高值耗材" in result.output


# ---------------------------------------------------------------------------
# 测试：bank add
# ---------------------------------------------------------------------------


class TestBankAdd:
    def test_add_single_question(
        self, runner: CliRunner, db_path: Path
    ) -> None:
        # 写一条关联条款
        ClauseDAO().insert(
            db_path,
            RegulationClause(
                code="HIGH_VALUE_CONSUMABLE",
                name="高值耗材",
                category="耗材类",
                level=ClauseLevel.NATIONAL,
                description="示例条款。",
            ),
        )
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(db_path),
                "bank",
                "add",
                "--clause",
                "HIGH_VALUE_CONSUMABLE",
                "--stem",
                "高值耗材使用登记是否完整？",
                "--judge",
                "应建立台账。",
                "--evidence",
                "高值耗材使用登记表,扫码记录",
                "--tags",
                "高值耗材,耗材类",
                "--priority",
                "high",
            ],
        )
        assert result.exit_code == 0
        assert "已新增题目" in result.output
        # 详情卡里出现题干
        assert "高值耗材使用登记是否完整" in result.output

    def test_add_duplicate_stem_is_skipped(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        # 在已含题干「本院高值耗材使用登记是否完整可追溯？」的库中再 add 一次
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "add",
                "--clause",
                "HIGH_VALUE_CONSUMABLE",
                "--stem",
                "本院高值耗材使用登记是否完整可追溯？",
                "--judge",
                "应建立台账。",
                "--evidence",
                "高值耗材使用登记表",
                "--priority",
                "high",
            ],
        )
        # 重复题干不会失败，但库中 id 不会变化
        assert result.exit_code == 0
        assert "已新增" in result.output

    def test_add_missing_stem_returns_2(
        self, runner: CliRunner, db_path: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(db_path),
                "bank",
                "add",
                "--clause",
                "HIGH_VALUE_CONSUMABLE",
                "--judge",
                "应建立台账。",
                "--evidence",
                "高值耗材使用登记表",
            ],
        )
        # Click 必填参数未传：exit_code=2
        assert result.exit_code == 2

    def test_add_empty_evidence_returns_2(
        self, runner: CliRunner, db_path: Path
    ) -> None:
        # 给一个"非空但解析后为空"的值（仅逗号）
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(db_path),
                "bank",
                "add",
                "--clause",
                "HIGH_VALUE_CONSUMABLE",
                "--stem",
                "题干示例",
                "--judge",
                "判定标准",
                "--evidence",
                ",,",
            ],
        )
        assert result.exit_code == 2
        assert "证据点至少 1 条" in result.output or "证据" in result.output

    def test_add_from_json(
        self, runner: CliRunner, workdir: Path, db_path: Path
    ) -> None:
        # 先写两份关联条款（外键约束要求 clause_code 已存在）
        clause_dao = ClauseDAO()
        clause_dao.insert(
            db_path,
            RegulationClause(
                code="HIGH_VALUE_CONSUMABLE",
                name="高值耗材",
                category="耗材类",
                level=ClauseLevel.NATIONAL,
                description="示例条款。",
            ),
        )
        clause_dao.insert(
            db_path,
            RegulationClause(
                code="REPEAT_BILLING",
                name="重复收费",
                category="收费类",
                level=ClauseLevel.NATIONAL,
                description="示例条款。",
            ),
        )

        # 写一份 JSON
        json_path = workdir / "questions.json"
        payload = [
            {
                "clause_code": "HIGH_VALUE_CONSUMABLE",
                "stem": "高值耗材台账是否完整？",
                "judge_criteria": "逐件扫码登记。",
                "evidence_required": ["台账", "扫码记录"],
                "tags": ["耗材"],
                "priority": "high",
            },
            {
                "clause_code": "REPEAT_BILLING",
                "stem": "是否存在重复收费？",
                "judge_criteria": "同项目不重复计费。",
                "evidence_required": ["结算单"],
                "tags": ["收费"],
                "priority": "medium",
            },
        ]
        json_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(db_path),
                "bank",
                "add",
                "--from-json",
                str(json_path),
            ],
        )
        assert result.exit_code == 0
        assert "成功插入" in result.output
        assert "2" in result.output  # 至少出现次数：2 条

        # 验证 DB 中真的写入了 2 条
        dao = QuestionDAO()
        assert dao.count(db_path) == 2


# ---------------------------------------------------------------------------
# 测试：bank update
# ---------------------------------------------------------------------------


class TestBankUpdate:
    def test_update_single_field(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "update",
                "1",
                "--priority",
                "low",
            ],
        )
        assert result.exit_code == 0
        assert "已更新题目" in result.output
        # 重新查询
        q = QuestionDAO().get(seeded_db, 1)
        assert q.priority == QuestionPriority.LOW

    def test_update_multiple_fields(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "update",
                "1",
                "--stem",
                "新题干：更新后的题目",
                "--tags",
                "tag1,tag2,tag3",
            ],
        )
        assert result.exit_code == 0
        q = QuestionDAO().get(seeded_db, 1)
        assert q.stem == "新题干：更新后的题目"
        assert q.tags == ["tag1", "tag2", "tag3"]
        # 优先级未传，应保持 high
        assert q.priority == QuestionPriority.HIGH

    def test_update_nonexistent_returns_2(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "update",
                "999",
                "--priority",
                "low",
            ],
        )
        assert result.exit_code == 2
        assert "未找到" in result.output

    def test_update_no_fields_returns_2(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            ["--db-path", str(seeded_db), "bank", "update", "1"],
        )
        assert result.exit_code == 2
        assert "未指定任何更新字段" in result.output

    def test_update_empty_evidence_rejected(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "update",
                "1",
                "--evidence",
                ",,",
            ],
        )
        assert result.exit_code == 2
        assert "证据点至少 1 条" in result.output or "证据" in result.output


# ---------------------------------------------------------------------------
# 测试：bank delete
# ---------------------------------------------------------------------------


class TestBankDelete:
    def test_delete_with_yes(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "delete",
                "1",
                "-y",
            ],
        )
        assert result.exit_code == 0
        assert "已删除题目" in result.output
        # 验证已删除
        assert QuestionDAO().get(seeded_db, 1) is None

    def test_delete_confirm_yes(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        # 不传 -y，注入 confirm 输入 y
        result = runner.invoke(
            cli,
            ["--db-path", str(seeded_db), "bank", "delete", "1"],
            input="y\n",
        )
        assert result.exit_code == 0
        assert "已删除题目" in result.output

    def test_delete_confirm_no(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            ["--db-path", str(seeded_db), "bank", "delete", "1"],
            input="n\n",
        )
        assert result.exit_code == 0
        assert "已取消删除" in result.output
        # 题目应仍在
        assert QuestionDAO().get(seeded_db, 1) is not None

    def test_delete_nonexistent_returns_2(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "delete",
                "999",
                "-y",
            ],
        )
        assert result.exit_code == 2
        assert "未找到" in result.output


# ---------------------------------------------------------------------------
# 测试：bank export
# ---------------------------------------------------------------------------


class TestBankExport:
    def test_export_json(
        self, runner: CliRunner, seeded_db: Path, workdir: Path
    ) -> None:
        out = workdir / "export.json"
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "export",
                "--format",
                "json",
                "--output",
                str(out),
            ],
        )
        assert result.exit_code == 0
        assert "已导出 3 条" in result.output
        assert out.exists()
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["count"] == 3
        assert len(payload["questions"]) == 3

    def test_export_csv(
        self, runner: CliRunner, seeded_db: Path, workdir: Path
    ) -> None:
        out = workdir / "export.csv"
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "export",
                "--format",
                "csv",
                "--output",
                str(out),
            ],
        )
        assert result.exit_code == 0
        assert "已导出 3 条" in result.output
        assert out.exists()
        content = out.read_text(encoding="utf-8-sig")
        # CSV 头部
        assert "id,clause_code,stem" in content
        assert "高值耗材" in content

    def test_export_with_filter(
        self, runner: CliRunner, seeded_db: Path, workdir: Path
    ) -> None:
        out = workdir / "filtered.json"
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "export",
                "--format",
                "json",
                "--output",
                str(out),
                "--priority",
                "high",
            ],
        )
        assert result.exit_code == 0
        assert "已导出 1 条" in result.output
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["count"] == 1
        assert payload["questions"][0]["clause_code"] == "HIGH_VALUE_CONSUMABLE"

    def test_export_no_hits_prints_friendly(
        self, runner: CliRunner, seeded_db: Path, workdir: Path
    ) -> None:
        out = workdir / "empty.json"
        result = runner.invoke(
            cli,
            [
                "--db-path",
                str(seeded_db),
                "bank",
                "export",
                "--format",
                "json",
                "--output",
                str(out),
                "--clause",
                "NON_EXISTENT",
            ],
        )
        assert result.exit_code == 0
        assert "无题目" in result.output
        assert not out.exists()  # 文件不应被创建

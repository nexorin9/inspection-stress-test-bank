"""``drill`` 子命令单元测试。

覆盖范围
--------

- ``drill start``：
  - 题库为空 → 友好提示
  - 有题目 → 抽题展示
  - ``--count`` / ``--by-clause`` / ``--priority`` / ``--tag`` / ``--seed`` 透传
  - ``--no-shuffle`` 时按 id 顺序
- ``drill answer``：
  - 题目不存在 → exit_code 2
  - 正常提交 → 写入 drill_records
  - ``-y`` 跳过二次确认
  - ``--duration-sec`` / ``--note`` / ``--owner`` 字段保存
  - 非法 status → exit_code 2
- ``drill history``：
  - 空库 → 友好提示
  - 多维过滤（--question-id / --owner / --status / --since）
  - ``--limit`` 截断
  - ``--no-show-breakdown`` 不打印分布
  - 非法 ``--since`` → exit_code 2
- 共用：
  - ``--help`` 文案 + 关键中文
  - CliRunner 退出码
  - DB 不存在时自动建表
  - 工具函数：``_parse_priority`` / ``_parse_status`` / ``_parse_since``
    / ``_format_status`` / ``_priority_style`` / ``_priority_label``

测试隔离：每个用例用 ``tmp_path`` 提供 DB 目录，避免污染项目自带
``data/`` 与 ``output/``。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import List, Optional

import pytest
from click.testing import CliRunner

from inspection_bank.cli import cli
from inspection_bank.cli.drill_cmd import (
    ANSWER_STATUS_LABELS,
    ANSWER_STATUS_STYLE,
    DEFAULT_HISTORY_LIMIT,
    DEFAULT_START_COUNT,
    MAX_START_COUNT,
    VALID_ANSWER_STATUSES,
    DrillRecordDAO,
    _format_status,
    _parse_priority,
    _parse_since,
    _parse_status,
    _priority_label,
    _priority_style,
)
from inspection_bank.cli.main import drill_cmd
from inspection_bank.models.clause import ClauseLevel, RegulationClause
from inspection_bank.models.question import DrillQuestion, QuestionPriority
from inspection_bank.storage.dao import ClauseDAO, QuestionDAO
from inspection_bank.storage.db import DEFAULT_DB_FILENAME, init_db, get_connection

# 注：storage.dao 中没有 DrillRecordDAO（task 25 新增于 drill_cmd.py），但
# 本测试用 cli.drill_cmd.DrillRecordDAO 即可，避免与 storage 名字冲突。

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


def _invoke(runner: CliRunner, db: Optional[Path], args: List[str], **kwargs):
    """统一封装 CliRunner.invoke，自动在 args 前面加 ``--db-path``。

    避免每个测试都重复 ``["--db-path", str(seeded_db), ...]`` 模板。
    """
    if db is not None:
        args = ["--db-path", str(db)] + list(args)
    return runner.invoke(cli, args, **kwargs)


@pytest.fixture
def seeded_db(db_path: Path) -> Path:
    """在 DB 中预先写入 3 道题目 + 3 个条款，覆盖 high/medium/low 优先级。

    题目 ID:
      1: HIGH_VALUE_CONSUMABLE, priority=high, tags=[高值耗材, 耗材类]
      2: REPEAT_BILLING, priority=medium, tags=[收费, 财务]
      3: LOW_STANDARD_ADMISSION, priority=low, tags=[住院]
    """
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
            stem="住院指征是否符合医保要求？",
            judge_criteria="住院指征严格把握，不得放宽标准。",
            evidence_required=["入院记录", "诊断证明"],
            tags=["住院"],
            priority=QuestionPriority.LOW,
        ),
    )
    return db_path


def _insert_drill_record(
    db_path: Path,
    *,
    question_id: int,
    answer_status: str,
    owner: Optional[str] = None,
    answer_note: Optional[str] = None,
    duration_sec: Optional[int] = None,
    drill_date: Optional[datetime] = None,
) -> int:
    """直接调用 DAO 写入一条演练记录（用于 history 测试 fixture）。"""
    with get_connection(db_path) as conn:
        cur = conn.execute(
            "SELECT MAX(CAST(id AS INTEGER)) AS m FROM drill_records"
        )
        row = cur.fetchone()
        new_id = (int(row["m"]) + 1) if (row and row["m"] is not None) else 1
        dt = (drill_date or datetime.now()).isoformat(timespec="seconds")
        conn.execute(
            """
            INSERT INTO drill_records
              (id, question_id, drill_date, answer_status, answer_note, owner, duration_sec)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(new_id),
                str(int(question_id)),
                dt,
                answer_status,
                answer_note,
                owner,
                int(duration_sec) if duration_sec is not None else None,
            ),
        )
        return new_id


# ---------------------------------------------------------------------------
# drill 分组元信息
# ---------------------------------------------------------------------------


class TestDrillGroupMetadata:
    """drill 分组注册与 help 文案。"""

    def test_drill_help_lists_subcommands(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["drill", "--help"])
        assert result.exit_code == 0
        assert "start" in result.output
        assert "answer" in result.output
        assert "history" in result.output

    def test_drill_start_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["drill", "start", "--help"])
        assert result.exit_code == 0
        assert "演练" in result.output
        assert "--count" in result.output
        assert "--by-clause" in result.output
        assert "--priority" in result.output
        assert "--seed" in result.output

    def test_drill_answer_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["drill", "answer", "--help"])
        assert result.exit_code == 0
        assert "pass" in result.output
        assert "risk" in result.output
        assert "need_review" in result.output
        assert "skip" in result.output
        assert "--note" in result.output
        assert "--owner" in result.output
        assert "--duration-sec" in result.output

    def test_drill_history_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["drill", "history", "--help"])
        assert result.exit_code == 0
        assert "历史" in result.output
        assert "--question-id" in result.output
        assert "--owner" in result.output
        assert "--status" in result.output
        assert "--since" in result.output
        assert "--limit" in result.output

    def test_drill_subcommands_registered(self) -> None:
        assert set(drill_cmd.commands.keys()) == {"start", "answer", "history"}


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


class TestParsePriority:
    def test_none(self):
        assert _parse_priority(None) is None

    def test_valid_high(self):
        assert _parse_priority("high") == QuestionPriority.HIGH

    def test_valid_medium(self):
        assert _parse_priority("medium") == QuestionPriority.MEDIUM

    def test_valid_low(self):
        assert _parse_priority("low") == QuestionPriority.LOW

    def test_case_insensitive(self):
        assert _parse_priority("HIGH") == QuestionPriority.HIGH

    def test_strip_whitespace(self):
        assert _parse_priority("  medium  ") == QuestionPriority.MEDIUM

    def test_empty_string(self):
        assert _parse_priority("") is None

    def test_unknown_value(self):
        # 未知值通过 QuestionPriority.coerce 兜底为 MEDIUM
        result = _parse_priority("bogus")
        assert result == QuestionPriority.MEDIUM


class TestParseStatus:
    def test_none(self):
        assert _parse_status(None) is None

    def test_empty_string(self):
        assert _parse_status("") is None

    def test_valid_pass(self):
        assert _parse_status("pass") == "pass"

    def test_valid_risk(self):
        assert _parse_status("risk") == "risk"

    def test_valid_need_review(self):
        assert _parse_status("need_review") == "need_review"

    def test_valid_skip(self):
        assert _parse_status("skip") == "skip"

    def test_unknown_value(self):
        assert _parse_status("bogus") is None


class TestParseSince:
    def test_none(self):
        assert _parse_since(None) is None

    def test_empty_string(self):
        assert _parse_since("") is None

    def test_iso_date(self):
        result = _parse_since("2025-01-15")
        assert result == datetime(2025, 1, 15, 0, 0, 0)

    def test_iso_datetime(self):
        result = _parse_since("2025-01-15T10:30:00")
        assert result == datetime(2025, 1, 15, 10, 30, 0)

    def test_space_separator(self):
        result = _parse_since("2025-01-15 10:30:00")
        assert result == datetime(2025, 1, 15, 10, 30, 0)

    def test_invalid_returns_none(self):
        assert _parse_since("not-a-date") is None

    def test_isoformat_with_microseconds(self):
        result = _parse_since("2025-01-15T10:30:00.123456")
        assert result is not None
        assert result.year == 2025


class TestFormatStatus:
    def test_pass_green(self):
        s = _format_status("pass")
        assert "pass" in s
        assert "自查通过" in s
        assert "green" in s

    def test_risk_red(self):
        s = _format_status("risk")
        assert "risk" in s
        assert "发现风险" in s
        assert "red" in s

    def test_need_review_yellow(self):
        s = _format_status("need_review")
        assert "need_review" in s
        assert "待复核" in s
        assert "yellow" in s

    def test_skip_dim(self):
        s = _format_status("skip")
        assert "skip" in s
        assert "跳过" in s

    def test_none_dim(self):
        s = _format_status(None)
        assert "dim" in s

    def test_unknown_status_uses_label_or_value(self):
        # 未知 status 走 "dim" 兜底，没有 label
        s = _format_status("unknown")
        assert "unknown" in s


class TestPriorityStyleAndLabel:
    def test_high_red(self):
        assert _priority_style(QuestionPriority.HIGH) == "red"
        assert _priority_label(QuestionPriority.HIGH) == "高"

    def test_medium_yellow(self):
        assert _priority_style(QuestionPriority.MEDIUM) == "yellow"
        assert _priority_label(QuestionPriority.MEDIUM) == "中"

    def test_low_dim(self):
        assert _priority_style(QuestionPriority.LOW) == "dim"
        assert _priority_label(QuestionPriority.LOW) == "低"


# ---------------------------------------------------------------------------
# DrillRecordDAO 单元测试
# ---------------------------------------------------------------------------


class TestDrillRecordDAO:
    """DrillRecordDAO.insert / get / list / count / status_breakdown。"""

    def test_insert_returns_id(self, seeded_db: Path) -> None:
        dao = DrillRecordDAO()
        new_id = dao.insert(seeded_db, question_id=1, answer_status="pass")
        assert new_id >= 1

    def test_get_returns_record(self, seeded_db: Path) -> None:
        dao = DrillRecordDAO()
        new_id = dao.insert(
            seeded_db,
            question_id=1,
            answer_status="risk",
            answer_note="缺扫码记录",
            owner="张三",
            duration_sec=120,
        )
        rec = dao.get(seeded_db, new_id)
        assert rec is not None
        assert rec["id"] == new_id
        assert rec["question_id"] == 1
        assert rec["answer_status"] == "risk"
        assert rec["answer_note"] == "缺扫码记录"
        assert rec["owner"] == "张三"
        assert rec["duration_sec"] == 120
        assert isinstance(rec["drill_date"], datetime)

    def test_get_nonexistent(self, seeded_db: Path) -> None:
        dao = DrillRecordDAO()
        assert dao.get(seeded_db, 9999) is None

    def test_list_all(self, seeded_db: Path) -> None:
        dao = DrillRecordDAO()
        dao.insert(seeded_db, question_id=1, answer_status="pass")
        dao.insert(seeded_db, question_id=2, answer_status="risk")
        records = dao.list(seeded_db)
        assert len(records) == 2

    def test_list_filter_by_question_id(self, seeded_db: Path) -> None:
        dao = DrillRecordDAO()
        dao.insert(seeded_db, question_id=1, answer_status="pass")
        dao.insert(seeded_db, question_id=2, answer_status="pass")
        records = dao.list(seeded_db, question_id=1)
        assert len(records) == 1
        assert records[0]["question_id"] == 1

    def test_list_filter_by_owner_fuzzy(self, seeded_db: Path) -> None:
        dao = DrillRecordDAO()
        dao.insert(seeded_db, question_id=1, answer_status="pass", owner="张三")
        dao.insert(seeded_db, question_id=2, answer_status="pass", owner="李四")
        records = dao.list(seeded_db, owner="张")
        assert len(records) == 1
        assert records[0]["owner"] == "张三"

    def test_list_filter_by_status(self, seeded_db: Path) -> None:
        dao = DrillRecordDAO()
        dao.insert(seeded_db, question_id=1, answer_status="pass")
        dao.insert(seeded_db, question_id=2, answer_status="risk")
        records = dao.list(seeded_db, status="risk")
        assert len(records) == 1
        assert records[0]["answer_status"] == "risk"

    def test_list_filter_by_since(self, seeded_db: Path) -> None:
        dao = DrillRecordDAO()
        # 写入一条 2024 年的历史记录
        dao.insert(
            seeded_db,
            question_id=1,
            answer_status="pass",
            drill_date=datetime(2024, 1, 1, 10, 0, 0),
        )
        # 写入一条 2026 年的记录
        dao.insert(
            seeded_db,
            question_id=2,
            answer_status="pass",
            drill_date=datetime(2026, 6, 1, 10, 0, 0),
        )
        records = dao.list(seeded_db, since=datetime(2025, 1, 1))
        assert len(records) == 1
        assert records[0]["question_id"] == 2

    def test_list_limit(self, seeded_db: Path) -> None:
        dao = DrillRecordDAO()
        for i in range(5):
            dao.insert(seeded_db, question_id=1, answer_status="pass")
        records = dao.list(seeded_db, limit=3)
        assert len(records) == 3

    def test_list_order_desc(self, seeded_db: Path) -> None:
        dao = DrillRecordDAO()
        dao.insert(
            seeded_db,
            question_id=1,
            answer_status="pass",
            drill_date=datetime(2025, 1, 1, 10, 0, 0),
        )
        dao.insert(
            seeded_db,
            question_id=2,
            answer_status="pass",
            drill_date=datetime(2026, 1, 1, 10, 0, 0),
        )
        records = dao.list(seeded_db)
        # 较新的 2026 记录应在最前
        assert records[0]["drill_date"].year == 2026
        assert records[1]["drill_date"].year == 2025

    def test_count(self, seeded_db: Path) -> None:
        dao = DrillRecordDAO()
        dao.insert(seeded_db, question_id=1, answer_status="pass")
        dao.insert(seeded_db, question_id=2, answer_status="pass")
        dao.insert(seeded_db, question_id=3, answer_status="risk")
        assert dao.count(seeded_db) == 3
        assert dao.count(seeded_db, status="pass") == 2

    def test_status_breakdown(self, seeded_db: Path) -> None:
        dao = DrillRecordDAO()
        dao.insert(seeded_db, question_id=1, answer_status="pass")
        dao.insert(seeded_db, question_id=2, answer_status="pass")
        dao.insert(seeded_db, question_id=3, answer_status="risk")
        records = dao.list(seeded_db)
        breakdown = dao.status_breakdown(seeded_db, records)
        assert breakdown["pass"] == 2
        assert breakdown["risk"] == 1


# ---------------------------------------------------------------------------
# drill start
# ---------------------------------------------------------------------------


class TestDrillStart:
    """``drill start`` 抽题展示。"""

    def test_empty_bank_friendly_message(self, runner: CliRunner, db_path: Path) -> None:
        result = _invoke(runner, db_path, ["drill", "start"])
        assert result.exit_code == 0
        assert "题库为空" in result.output or "无法启动演练" in result.output

    def test_picks_questions(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(runner, seeded_db, ["drill", "start", "--count", "2", "--seed", "42"])
        assert result.exit_code == 0, result.output
        assert "演练题目" in result.output
        assert "本院高值耗材" in result.output or "是否存在同一项目" in result.output \
            or "住院指征" in result.output

    def test_default_count(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(runner, seeded_db, ["drill", "start", "--no-shuffle"])
        # 默认 count=10，但题库只有 3 题
        assert result.exit_code == 0
        assert "本次演练抽取 3 题" in result.output or "本次演练抽取 [bold]3[/bold] 题" in result.output

    def test_no_shuffle_preserves_order(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(runner, seeded_db, ["drill", "start", "--no-shuffle", "--count", "2"])
        assert result.exit_code == 0
        # 第 1 个出现的 ID 应是 1，第 2 个是 2
        first_id = result.output.find("#1")
        second_id = result.output.find("#2")
        # 题目 #1 出现在 #2 之前
        assert 0 <= first_id < second_id

    def test_by_clause_filter(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(
            runner,
            seeded_db,
            ["drill", "start", "--by-clause", "REPEAT_BILLING", "--no-shuffle"],
        )
        assert result.exit_code == 0
        # 只有 id=2 是 REPEAT_BILLING
        assert "#1" not in result.output
        assert "#2" in result.output
        assert "#3" not in result.output

    def test_by_clause_no_match(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(
            runner, seeded_db, ["drill", "start", "--by-clause", "DOES_NOT_EXIST"]
        )
        assert result.exit_code == 0
        assert "无可用题目" in result.output or "无匹配" in result.output

    def test_priority_filter(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(
            runner,
            seeded_db,
            ["drill", "start", "--priority", "high", "--no-shuffle"],
        )
        assert result.exit_code == 0
        # 只有 id=1 是 high
        assert "#1" in result.output
        assert "#2" not in result.output
        assert "#3" not in result.output

    def test_tag_filter(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(
            runner,
            seeded_db,
            ["drill", "start", "--tag", "住院", "--no-shuffle"],
        )
        assert result.exit_code == 0
        # id=3 含「住院」tag
        assert "#3" in result.output
        assert "#1" not in result.output
        assert "#2" not in result.output

    def test_count_too_large(self, runner: CliRunner, seeded_db: Path) -> None:
        # 超过 MAX_START_COUNT 应被 Click 拒绝
        result = _invoke(runner, seeded_db, ["drill", "start", "--count", "9999"])
        assert result.exit_code != 0

    def test_count_zero_rejected(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(runner, seeded_db, ["drill", "start", "--count", "0"])
        assert result.exit_code != 0


# ---------------------------------------------------------------------------
# drill answer
# ---------------------------------------------------------------------------


class TestDrillAnswer:
    """``drill answer`` 提交答案。"""

    def test_question_not_found(self, runner: CliRunner, db_path: Path) -> None:
        result = _invoke(
            runner,
            db_path,
            ["drill", "answer", "9999", "--status", "pass", "-y"],
        )
        assert result.exit_code == 2
        assert "未找到题目" in result.output

    def test_write_record_yes(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(
            runner,
            seeded_db,
            [
                "drill",
                "answer",
                "1",
                "--status",
                "pass",
                "--note",
                "已自查",
                "--owner",
                "张三",
                "--duration-sec",
                "60",
                "-y",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "已记录" in result.output
        # 验证 DB 写入
        with get_connection(seeded_db) as conn:
            cur = conn.execute("SELECT * FROM drill_records WHERE question_id = 1")
            rows = cur.fetchall()
        assert len(rows) == 1
        assert rows[0]["answer_status"] == "pass"
        assert rows[0]["answer_note"] == "已自查"
        assert rows[0]["owner"] == "张三"
        assert rows[0]["duration_sec"] == 60

    def test_no_confirm_cancel(self, runner: CliRunner, seeded_db: Path) -> None:
        # 二次确认不传 -y，user 输入 'n' 取消
        result = _invoke(
            runner,
            seeded_db,
            ["drill", "answer", "1", "--status", "pass"],
            input="n\n",
        )
        assert result.exit_code == 0
        assert "已取消" in result.output
        # DB 应无记录
        with get_connection(seeded_db) as conn:
            cur = conn.execute("SELECT COUNT(*) AS c FROM drill_records")
            assert cur.fetchone()["c"] == 0

    def test_invalid_status(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(
            runner,
            seeded_db,
            ["drill", "answer", "1", "--status", "bogus", "-y"],
        )
        assert result.exit_code != 0

    def test_minimal_record(self, runner: CliRunner, seeded_db: Path) -> None:
        # 只传 status + -y
        result = _invoke(
            runner,
            seeded_db,
            ["drill", "answer", "1", "--status", "risk", "-y"],
        )
        assert result.exit_code == 0
        with get_connection(seeded_db) as conn:
            cur = conn.execute("SELECT * FROM drill_records")
            row = cur.fetchone()
        assert row is not None
        assert row["answer_status"] == "risk"
        assert row["answer_note"] is None
        assert row["owner"] is None
        assert row["duration_sec"] is None

    def test_all_statuses_accepted(self, runner: CliRunner, seeded_db: Path) -> None:
        for status in VALID_ANSWER_STATUSES:
            result = _invoke(
                runner,
                seeded_db,
                ["drill", "answer", "1", "--status", status, "-y"],
            )
            assert result.exit_code == 0, f"status={status}: {result.output}"

    def test_note_stripped(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(
            runner,
            seeded_db,
            [
                "drill",
                "answer",
                "1",
                "--status",
                "pass",
                "--note",
                "  前后空白  ",
                "-y",
            ],
        )
        assert result.exit_code == 0
        with get_connection(seeded_db) as conn:
            cur = conn.execute("SELECT answer_note FROM drill_records")
            row = cur.fetchone()
        assert row["answer_note"] == "前后空白"

    def test_duration_sec_negative_rejected(
        self, runner: CliRunner, seeded_db: Path
    ) -> None:
        result = _invoke(
            runner,
            seeded_db,
            [
                "drill",
                "answer",
                "1",
                "--status",
                "pass",
                "--duration-sec",
                "-1",
                "-y",
            ],
        )
        assert result.exit_code != 0


# ---------------------------------------------------------------------------
# drill history
# ---------------------------------------------------------------------------


class TestDrillHistory:
    """``drill history`` 历史记录查询。"""

    def test_empty_history(self, runner: CliRunner, db_path: Path) -> None:
        result = _invoke(runner, db_path, ["drill", "history"])
        assert result.exit_code == 0
        assert "无演练历史记录" in result.output

    def test_basic_history(self, runner: CliRunner, seeded_db: Path) -> None:
        _insert_drill_record(
            seeded_db, question_id=1, answer_status="pass", owner="张三"
        )
        result = _invoke(runner, seeded_db, ["drill", "history"])
        assert result.exit_code == 0
        assert "演练历史记录" in result.output
        assert "张三" in result.output

    def test_filter_by_question_id(self, runner: CliRunner, seeded_db: Path) -> None:
        _insert_drill_record(seeded_db, question_id=1, answer_status="pass")
        _insert_drill_record(seeded_db, question_id=2, answer_status="pass")
        result = _invoke(
            runner, seeded_db, ["drill", "history", "--question-id", "1"]
        )
        assert result.exit_code == 0
        assert "演练历史记录" in result.output

    def test_filter_by_owner(self, runner: CliRunner, seeded_db: Path) -> None:
        _insert_drill_record(seeded_db, question_id=1, answer_status="pass", owner="张三")
        _insert_drill_record(seeded_db, question_id=2, answer_status="pass", owner="李四")
        result = _invoke(runner, seeded_db, ["drill", "history", "--owner", "张"])
        assert result.exit_code == 0
        assert "张三" in result.output
        assert "李四" not in result.output

    def test_filter_by_status(self, runner: CliRunner, seeded_db: Path) -> None:
        _insert_drill_record(seeded_db, question_id=1, answer_status="pass")
        _insert_drill_record(seeded_db, question_id=2, answer_status="risk")
        result = _invoke(
            runner, seeded_db, ["drill", "history", "--status", "risk"]
        )
        assert result.exit_code == 0
        assert "演练历史记录" in result.output

    def test_filter_by_since(self, runner: CliRunner, seeded_db: Path) -> None:
        _insert_drill_record(
            seeded_db,
            question_id=1,
            answer_status="pass",
            drill_date=datetime(2024, 1, 1),
        )
        _insert_drill_record(
            seeded_db,
            question_id=2,
            answer_status="pass",
            drill_date=datetime(2026, 6, 1),
        )
        result = _invoke(
            runner, seeded_db, ["drill", "history", "--since", "2025-01-01"]
        )
        assert result.exit_code == 0
        assert "演练历史记录" in result.output

    def test_invalid_since(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(runner, seeded_db, ["drill", "history", "--since", "bogus"])
        assert result.exit_code == 2
        assert "--since 解析失败" in result.output

    def test_limit(self, runner: CliRunner, seeded_db: Path) -> None:
        for i in range(5):
            _insert_drill_record(seeded_db, question_id=1, answer_status="pass")
        result = _invoke(runner, seeded_db, ["drill", "history", "--limit", "2"])
        assert result.exit_code == 0
        assert "已截断" in result.output

    def test_no_show_breakdown(self, runner: CliRunner, seeded_db: Path) -> None:
        _insert_drill_record(seeded_db, question_id=1, answer_status="pass")
        result = _invoke(
            runner, seeded_db, ["drill", "history", "--no-show-breakdown"]
        )
        assert result.exit_code == 0
        assert "结果分布" not in result.output

    def test_show_breakdown_by_default(self, runner: CliRunner, seeded_db: Path) -> None:
        _insert_drill_record(seeded_db, question_id=1, answer_status="pass")
        _insert_drill_record(seeded_db, question_id=2, answer_status="risk")
        result = _invoke(runner, seeded_db, ["drill", "history"])
        assert result.exit_code == 0
        assert "结果分布" in result.output

    def test_invalid_status_choice(self, runner: CliRunner, seeded_db: Path) -> None:
        result = _invoke(
            runner, seeded_db, ["drill", "history", "--status", "bogus"]
        )
        assert result.exit_code != 0


# ---------------------------------------------------------------------------
# 默认值常量
# ---------------------------------------------------------------------------


class TestDrillConstants:
    """常量值稳定。"""

    def test_default_start_count(self):
        assert DEFAULT_START_COUNT == 10

    def test_default_history_limit(self):
        assert DEFAULT_HISTORY_LIMIT == 50

    def test_max_start_count(self):
        assert MAX_START_COUNT == 500

    def test_valid_answer_statuses(self):
        assert set(VALID_ANSWER_STATUSES) == {
            "pass",
            "risk",
            "need_review",
            "skip",
        }

    def test_answer_status_labels_keys_match(self):
        assert set(ANSWER_STATUS_LABELS.keys()) == set(VALID_ANSWER_STATUSES)

    def test_answer_status_styles_keys_match(self):
        assert set(ANSWER_STATUS_STYLE.keys()) == set(VALID_ANSWER_STATUSES)

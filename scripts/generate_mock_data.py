#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""医保飞检院内压力测试题库 — 示例数据生成器。

生成内容（覆盖 ../data/raw/ 目录）：

1. **更丰富的示例通报 JSON 文件**：默认生成 18 条 mock 通报（编号 013–030），
   覆盖条款字典（CLAUSE_CATALOG）中的全部 19 个条款。
   - 编号 001–012 已存在，本脚本只追加 013+；
   - 通过 ``--start 1`` / ``--count N`` 可重新生成任意范围；
   - 风格沿用中式医保通报叙事（被通报医院 / 整改 / 追回金额等）。

2. **示例自查进度 CSV**：写到 ``output/demo_progress.csv``，
   字段：question_id, dept, owner, status, risk_level, last_updated, note。
   便于 ``checklist progress --import-csv`` 导入或人工浏览。

3. **更新通报索引 CSV** ``data/raw/notice_index.csv``。

使用方式::

    python scripts/generate_mock_data.py
    python scripts/generate_mock_data.py --count 20
    python scripts/generate_mock_data.py --start 13 --count 12 --force
    python scripts/generate_mock_data.py --dry-run

**数据来源声明**：所有内容均为 mock 仿真数据，未引用任何真实医院、患者、
医师姓名；仅供本地开发、离线测试、教学演示使用，不得用于真实飞检对抗。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import sys
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 路径解析：脚本位于 <项目子目录>/scripts/generate_mock_data.py
# ---------------------------------------------------------------------------

SCRIPT_PATH = Path(__file__).resolve()
SCRIPTS_DIR = SCRIPT_PATH.parent
PROJECT_ROOT = SCRIPTS_DIR.parent
DEFAULT_RAW_DIR = PROJECT_ROOT / "data" / "raw"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output"
DEFAULT_INDEX_CSV = DEFAULT_RAW_DIR / "notice_index.csv"
DEFAULT_PROGRESS_CSV = DEFAULT_OUTPUT_DIR / "demo_progress.csv"

# ---------------------------------------------------------------------------
# Mock 数据池 — 不依赖外部 LLM / API，离线即可生成
# ---------------------------------------------------------------------------

REGIONS: Tuple[str, ...] = (
    "北京市", "上海市", "广州市", "深圳市", "杭州市",
    "南京市", "武汉市", "成都市", "西安市", "沈阳市",
    "济南市", "青岛市", "长沙市", "重庆市", "天津市",
    "苏州市", "郑州市", "合肥市", "昆明市", "南宁市",
)

SOURCES: Tuple[str, ...] = (
    "国家医保局飞行检查通报",
    "国家医保局专项检查通报",
    "省级医保局飞行检查通报",
    "省级医保局专项治理通报",
    "市级医保局日常稽核通报",
    "国家医保局曝光台",
)

# 通报正文中可被 LLM 抽中的"关键句"，贴近真实通报写作惯例
CLAUSE_TEMPLATES: Dict[str, Dict[str, str]] = {
    "HIGH_VALUE_MATERIAL_REG-001": {
        "title": "关于 {region}某三级医院高值医用耗材使用登记问题的通报",
        "content": (
            "经 {source}现场核查，发现该院骨科与心内科 2024 年度使用的"
            "高值医用耗材（脊柱融合器、人工关节、冠脉支架等）未按规定"
            "逐例完成使用登记。检查共抽查病历 86 份，其中 {n1} 份高值耗材"
            "使用记录缺失患者姓名、住院号、术者、植入部位等关键字段；"
            "另 {n2} 份病历的高值耗材使用登记时间晚于实际手术时间超过"
            "72 小时，存在补登嫌疑。该行为违反了《医疗机构医用耗材管理"
            "办法（试行）》及医保协议关于高值耗材全程可追溯的相关要求。"
            "依据《医疗保障基金使用监督管理条例》第三十八条，追回违规"
            "使用的医保基金共计人民币 {amount} 万元，并处违约金 {penalty} "
            "万元；责令该院在 60 日内完成高值耗材使用登记流程整改，"
            "建立条码扫码核销闭环管理。"
        ),
    },
    "HIGH_VALUE_MATERIAL_REG-002": {
        "title": "关于 {region}某三甲医院高值耗材条码扫码核销不规范的通报",
        "content": (
            "经 {source}现场检查，发现该院高值医用耗材未通过唯一条码"
            "完成入库、计费、核销的全流程闭环管理。抽查高值耗材 124 例，"
            "其中 {n1} 例未扫码入库、{n2} 例扫码核销时间早于实际手术时间，"
            "存在耗材实物管理与 HIS 计费脱节的问题。该行为违反了医保"
            "关于高值耗材全程可追溯的相关要求，依据《医疗保障基金使用"
            "监督管理条例》，追回违规金额 {amount} 万元，并处违约金"
            "{penalty} 万元，责令整改。"
        ),
    },
    "HIGH_VALUE_MATERIAL_REG-003": {
        "title": "关于 {region}某医院高值耗材超医保支付限价的通报",
        "content": (
            "经 {source}核查，发现该院在脊柱手术中使用的高值耗材（椎间"
            "融合器）实际收费超过省级医保目录规定的支付限价。涉及 {n1} "
            "个病例，{n2} 个耗材条目，超限金额合计 {amount} 万元。该行为"
            "违反省级医保耗材支付限价管理规定，依据相关规定追回违规"
            "金额并处违约金 {penalty} 万元。"
        ),
    },
    "SPECIAL_DISEASE_REG-001": {
        "title": "关于 {region}某医院门诊特病备案超有效期的通报",
        "content": (
            "经 {source}稽核，发现该院门诊特殊病种（高血压、糖尿病、"
            "恶性肿瘤门诊治疗等）备案超出医保规定的有效期限仍继续按"
            "特病结算。涉及参保人 {n1} 人次，{n2} 个特病病种，超期"
            "结算金额合计 {amount} 万元。该行为违反了门诊特殊病种"
            "备案管理的相关规定，依据《医疗保障基金使用监督管理条例》"
            "第三十八条，追回违规金额并处违约金 {penalty} 万元，责令"
            "该院在 30 日内完成全院特病备案清查与系统控制改造。"
        ),
    },
    "SPECIAL_DISEASE_REG-002": {
        "title": "关于 {region}某医院特病诊断与治疗不符的通报",
        "content": (
            "经 {source}稽核，发现该院 {n1} 例门诊特病备案患者的实际"
            "诊疗项目与备案特病病种诊断不匹配，存在串换诊疗项目、"
            "套用特病限额嫌疑。涉及金额合计 {amount} 万元，依据相关"
            "规定追回违规金额并处违约金 {penalty} 万元。"
        ),
    },
    "PRIOR_AUTH_REG-001": {
        "title": "关于 {region}某医院事前审批手续缺失的通报",
        "content": (
            "经 {source}稽核，发现该院对需要事前审批的诊疗项目（如部分"
            "高值材料、特殊检查）未取得医保审批同意即予结算。涉及"
            "{n1} 个病例，{n2} 个项目，金额合计 {amount} 万元。依据相关"
            "规定追回违规金额并处违约金 {penalty} 万元。"
        ),
    },
    "REPEAT_BILLING-001": {
        "title": "关于 {region}某医院重复收费问题的通报",
        "content": (
            "经 {source}稽核，发现该院在 {n1} 份出院病历中，对同一服务"
            "项目或耗材在同一次诊疗中重复计费，重复收费金额合计"
            "{amount} 万元。该行为违反《医疗机构医疗服务价格项目规范》"
            "及医保协议，依据相关规定追回违规金额并处违约金 {penalty} "
            "万元。"
        ),
    },
    "ITEM_SWAP-001": {
        "title": "关于 {region}某医院串换项目的通报",
        "content": (
            "经 {source}稽核，发现该院将医保目录外或低支付标准的项目"
            "串换为目录内或高支付标准项目结算，涉及 {n1} 例患者，"
            "{n2} 条收费记录，串换金额合计 {amount} 万元。依据相关规定"
            "追回违规金额并处违约金 {penalty} 万元。"
        ),
    },
    "OUT_OF_CATALOG-001": {
        "title": "关于 {region}某医院目录外收费的通报",
        "content": (
            "经 {source}稽核，发现该院将医保目录明确不予支付的项目"
            "向参保人收取或纳入医保结算，涉及 {n1} 个项目、{n2} 例患者，"
            "金额合计 {amount} 万元。依据相关规定追回违规金额并处"
            "违约金 {penalty} 万元。"
        ),
    },
    "OFF_LABEL_DRUG-001": {
        "title": "关于 {region}某医院超适应症用药的通报",
        "content": (
            "经 {source}稽核，发现该院在 {n1} 份病历中存在药品使用超出"
            "药品说明书规定的适应症、用法用量或疗程的情况，涉及药品"
            "{n2} 个品规，金额合计 {amount} 万元。依据相关规定追回违规"
            "金额并处违约金 {penalty} 万元。"
        ),
    },
    "OVERDOSE_DRUG-001": {
        "title": "关于 {region}某医院超量开药的通报",
        "content": (
            "经 {source}稽核，发现该院门诊处方存在单次或累计处方量"
            "超出医保规定的单次/单日/单月开药上限的情况，涉及处方"
            "{n1} 张，药品 {n2} 个品规，超量金额合计 {amount} 万元。"
            "依据相关规定追回违规金额并处违约金 {penalty} 万元。"
        ),
    },
    "ANTIBIOTIC_USE-001": {
        "title": "关于 {region}某医院抗菌药物使用不规范的通报",
        "content": (
            "经 {source}稽核，发现该院抗菌药物未按分级管理、越级使用"
            "或无指征使用，涉及病历 {n1} 份，越级使用 {n2} 例，金额"
            "合计 {amount} 万元。依据《抗菌药物临床应用管理办法》"
            "及医保相关规定追回违规金额并处违约金 {penalty} 万元。"
        ),
    },
    "LOW_STD_HOSP-001": {
        "title": "关于 {region}某医院低标准住院的通报",
        "content": (
            "经 {source}稽核，发现该院 {n1} 例住院患者病情达不到住院"
            "指征或可通过门诊治疗而收治住院，涉及金额合计 {amount} "
            "万元。依据相关规定追回违规金额并处违约金 {penalty} 万元。"
        ),
    },
    "DECOMP_HOSP-001": {
        "title": "关于 {region}某医院分解住院的通报",
        "content": (
            "经 {source}稽核，发现该院将本应一次完成的住院诊疗拆分为"
            "多次住院结算，规避起付线或限额，涉及 {n1} 例患者、{n2} "
            "次住院，金额合计 {amount} 万元。依据相关规定追回违规金额"
            "并处违约金 {penalty} 万元。"
        ),
    },
    "EXTENDED_STAY-001": {
        "title": "关于 {region}某医院挂床住院的通报",
        "content": (
            "经 {source}稽核，发现该院 {n1} 例参保人住院期间无实际"
            "诊疗行为或不在床，构成挂床违规，涉及金额合计 {amount} "
            "万元。依据相关规定追回违规金额并处违约金 {penalty} 万元。"
        ),
    },
    "FALSE_RECORD-001": {
        "title": "关于 {region}某医院虚假病历的通报",
        "content": (
            "经 {source}稽核，发现该院 {n1} 份病历记录与实际诊疗行为"
            "不符，存在虚构、伪造诊疗信息的情况，涉及金额合计 {amount} "
            "万元。依据《医疗保障基金使用监督管理条例》相关规定，追回"
            "违规金额并处违约金 {penalty} 万元，责令严肃处理相关责任人。"
        ),
    },
    "INCOMPLETE_RECORD-001": {
        "title": "关于 {region}某医院病历记录不完整的通报",
        "content": (
            "经 {source}稽核，发现该院首次病程、手术记录、知情同意、"
            "医嘱单等关键文书缺失或未及时完成，涉及病历 {n1} 份。"
            "依据《病历书写基本规范》及医保相关规定，责令限期整改，"
            "并处违约金 {penalty} 万元。"
        ),
    },
    "INSUFFICIENT_REVIEW-001": {
        "title": "关于 {region}某医院院内审核不到位的通报",
        "content": (
            "经 {source}稽核，发现该院内部医保审核、处方点评、病历"
            "质控等环节未有效拦截异常 {n1} 例，涉及金额合计 {amount} "
            "万元。依据《医疗保障基金使用监督管理条例》相关规定，"
            "责令建立院内多部门联审机制，并处违约金 {penalty} 万元。"
        ),
    },
    "INFO_SYSTEM_GAP-001": {
        "title": "关于 {region}某医院信息系统数据不一致的通报",
        "content": (
            "经 {source}稽核，发现该院 HIS / 电子病历 / 医保结算系统"
            "间关键字段不一致，源头数据质量不达标。涉及字段 {n1} 个、"
            "病历 {n2} 份，导致医保结算数据失真。责令该院限期完成"
            "接口对账与数据治理，并处违约金 {penalty} 万元。"
        ),
    },
}

# 责任科室映射（与 checklist/assignment.py 中 DEFAULT_ASSIGNMENT 对齐）
DEFAULT_DEPT_BY_CATEGORY: Dict[str, str] = {
    "高值耗材类": "耗材管理委员会",
    "备案类": "医保办",
    "收费类": "医保办",
    "用药类": "药剂科",
    "住院类": "医务科",
    "病历类": "病案室",
    "综合管理类": "信息科",
}

# 全部合法条款 code（与 clause_catalog.py 一致；离线时不再 import 项目代码）
ALL_CLAUSE_CODES: Tuple[str, ...] = tuple(CLAUSE_TEMPLATES.keys())


# ---------------------------------------------------------------------------
# 数据类
# ---------------------------------------------------------------------------

@dataclass
class NoticeTemplate:
    """单条通报的生成模板。"""

    clause_code: str
    region: str
    source: str
    publish_date: date
    sequence_id: int  # 1-based
    title: str
    content: str
    url: str

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["publish_date"] = self.publish_date.isoformat()
        d["clause_hints"] = [self.clause_code]
        return d


# ---------------------------------------------------------------------------
# 生成器
# ---------------------------------------------------------------------------

def _format_with_numbers(template: str, *, region: str, source: str) -> str:
    """用随机数字填充模板（金额 / 病例数 / 项目数等）。"""
    return template.format(
        region=region,
        source=source,
        n1=random.randint(8, 120),
        n2=random.randint(4, 80),
        amount=round(random.uniform(8.0, 480.0), 1),
        penalty=round(random.uniform(2.0, 120.0), 1),
    )


def _generate_single_notice(clause_code: str, sequence_id: int, base_date: date) -> NoticeTemplate:
    """按 clause_code 生成一条通报。"""
    template = CLAUSE_TEMPLATES[clause_code]
    region = random.choice(REGIONS)
    source = random.choice(SOURCES)
    title = template["title"].format(region=region, source=source)
    content = _format_with_numbers(template["content"], region=region, source=source)
    # 让 publish_date 在 base_date 前后 ±180 天
    offset = random.randint(-180, 180)
    pub_date = base_date + timedelta(days=offset)
    url = (
        f"https://example.nhsa.gov.cn/art/"
        f"{pub_date.year}/{pub_date.month}/{pub_date.day}/"
        f"notice-{sequence_id:03d}.html"
    )
    return NoticeTemplate(
        clause_code=clause_code,
        region=region,
        source=source,
        publish_date=pub_date,
        sequence_id=sequence_id,
        title=title,
        content=content,
        url=url,
    )


def generate_notices(
    start: int,
    count: int,
    base_date: Optional[date] = None,
) -> List[NoticeTemplate]:
    """生成 ``count`` 条通报，从 ``start`` 序号开始循环覆盖全部条款。"""
    if count <= 0:
        return []
    if base_date is None:
        base_date = date.today()
    notices: List[NoticeTemplate] = []
    for i in range(count):
        seq = start + i
        clause_code = ALL_CLAUSE_CODES[(seq - 1) % len(ALL_CLAUSE_CODES)]
        notices.append(_generate_single_notice(clause_code, seq, base_date))
    return notices


# ---------------------------------------------------------------------------
# 写盘辅助
# ---------------------------------------------------------------------------

def write_notice_json(notice: NoticeTemplate, raw_dir: Path, *, force: bool) -> Path:
    """写一条 notice JSON 到 raw_dir/notice_XXX.json。"""
    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / f"notice_{notice.sequence_id:03d}.json"
    if target.exists() and not force:
        return target  # 跳过已存在
    with target.open("w", encoding="utf-8") as f:
        json.dump(notice.to_dict(), f, ensure_ascii=False, indent=2)
    return target


def update_notice_index(notices: Iterable[NoticeTemplate], index_csv: Path) -> None:
    """追加/更新通报索引 CSV。"""
    index_csv.parent.mkdir(parents=True, exist_ok=True)
    existed: List[Dict[str, str]] = []
    if index_csv.exists():
        with index_csv.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            existed = list(reader)
    seen_ids = {row.get("id") for row in existed}
    for n in notices:
        if str(n.sequence_id) in seen_ids:
            continue
        existed.append(
            {
                "id": f"notice_{n.sequence_id:03d}",
                "region": n.region,
                "date": n.publish_date.isoformat(),
                "title": n.title,
                "primary_clause_hint": n.clause_code,
            }
        )
    fieldnames = ["id", "region", "date", "title", "primary_clause_hint"]
    with index_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in existed:
            writer.writerow(row)


def generate_progress_rows(
    count: int,
    departments: Tuple[str, ...],
    statuses: Tuple[str, ...],
    risk_levels: Tuple[str, ...],
    seed: int,
) -> List[Dict[str, str]]:
    """生成示例自查进度行。"""
    rng = random.Random(seed)
    notes_pool: Tuple[str, ...] = (
        "已通知责任人，准备证据材料",
        "初审发现台账缺失，已要求补全",
        "系统数据不一致，待信息科排查",
        "已整改，等待复核",
        "未发现明显违规",
        "高风险条目，已上报医保办",
        "已立行立改",
        "需科室负责人签字确认",
    )
    rows: List[Dict[str, str]] = []
    now = datetime.now()
    for i in range(1, count + 1):
        offset_days = rng.randint(0, 30)
        last_updated = (now - timedelta(days=offset_days)).replace(microsecond=0).isoformat()
        rows.append(
            {
                "question_id": str(rng.randint(1, max(20, count))),
                "dept": rng.choice(departments),
                "owner": f"张{i:02d}",
                "status": rng.choice(statuses),
                "risk_level": rng.choice(risk_levels),
                "last_updated": last_updated,
                "note": rng.choice(notes_pool),
            }
        )
    return rows


def write_progress_csv(rows: List[Dict[str, str]], target: Path) -> None:
    """写出示例进度 CSV。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["question_id", "dept", "owner", "status", "risk_level", "last_updated", "note"]
    with target.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="generate_mock_data.py",
        description="医保飞检院内压力测试题库 — 示例数据生成器（离线 / 无外部依赖）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="数据来源声明：所有内容均为 mock 仿真数据，不得用于真实场景。",
    )
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=DEFAULT_RAW_DIR,
        help=f"通报 JSON 输出目录（默认 {DEFAULT_RAW_DIR}）",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"自查进度 CSV 输出目录（默认 {DEFAULT_OUTPUT_DIR}）",
    )
    parser.add_argument(
        "--start",
        type=int,
        default=13,
        help="起始序号（默认 13；已有 001-012）",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=18,
        help="生成通报条数（默认 18，循环覆盖全部条款）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="覆盖已存在的 notice_XXX.json 文件",
    )
    parser.add_argument(
        "--progress-rows",
        type=int,
        default=24,
        help="生成示例自查进度条数（默认 24）",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=20260101,
        help="随机种子（默认 20260101，保证可复现）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将要做的事，不实际写盘",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    if args.start < 1 or args.count < 1:
        print("[FAIL] start 与 count 必须为正整数", file=sys.stderr)
        return 2

    random.seed(args.seed)

    print(f"[INFO] 通报输出目录: {args.raw_dir}")
    print(f"[INFO] 进度输出目录: {args.output_dir}")
    print(f"[INFO] 起始序号 / 数量: {args.start} / {args.count}")
    print(f"[INFO] 随机种子: {args.seed}")
    if args.dry_run:
        print("[INFO] dry-run 模式：不会写盘")

    notices = generate_notices(start=args.start, count=args.count)
    print(f"[INFO] 将生成 {len(notices)} 条通报")

    written: List[Path] = []
    skipped: List[Path] = []
    if not args.dry_run:
        for n in notices:
            target = args.raw_dir / f"notice_{n.sequence_id:03d}.json"
            if target.exists() and not args.force:
                skipped.append(target)
                continue
            written.append(write_notice_json(n, args.raw_dir, force=args.force))
        # 同步索引
        update_notice_index(notices, args.raw_dir / "notice_index.csv")
    else:
        for n in notices:
            print(f"  - notice_{n.sequence_id:03d}.json → clause={n.clause_code}, region={n.region}")

    print(f"[OK ] 通报 JSON: 新写 {len(written)} 条, 跳过 {len(skipped)} 条")
    if not args.dry_run:
        # 进度 CSV
        progress_csv = args.output_dir / "demo_progress.csv"
        departments = (
            "医保办", "信息科", "医务科", "病案室", "药剂科",
            "耗材管理委员会", "护理部", "心内科", "骨科",
        )
        statuses = ("not_started", "in_progress", "self_checked", "risk", "remediated")
        risk_levels = ("high", "medium", "low")
        rows = generate_progress_rows(
            count=args.progress_rows,
            departments=departments,
            statuses=statuses,
            risk_levels=risk_levels,
            seed=args.seed,
        )
        write_progress_csv(rows, progress_csv)
        print(f"[OK ] 进度 CSV: {progress_csv} ({len(rows)} 行)")
    print("[DONE] 示例数据生成完毕（mock / 仅供本地演示）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
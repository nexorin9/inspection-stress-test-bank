# 医保飞检院内压力测试题库（Inspection Stress Test Bank）

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![Code style: standard](https://img.shields.io/badge/code%20style-standard-brightgreen.svg)](https://peps.python.org/pep-0008/)

> 把公开医保飞检通报反向蒸馏成「被通报条款 TOP10 + 院内证据点 + 自查题库 + 进度看板」，让医保办按「上次飞检被通报的条款」主动备战，从「等被查」变为「按通报主动练兵」。

## 项目简介

医院医保办、医务科、信息科在面对医保飞行检查、等级评审、专项治理时，往往处于「等被查」的被动状态。本项目通过反向工程公开通报内容，生成一套**贴近本院工作语境**的：

- **TOP-N 被通报条款**（条款级频次、占比、严重度）
- **院内证据点清单**（每个条款需要自证的内容）
- **压力测试题库**（题干、判定标准、证据要求、优先级）
- **自查清单 + 进度看板**（按部门、按风险等级、按条款多维跟踪）
- **风险预警卡**（高风险条目 + 责任科室）

> 语境与隐喻：**中式实务优先** — 通报/题库/看板用语贴合医保办、医务科、信息科日常工作语境，避免「法庭/指控/红队」等隐喻。

## 适用场景

| 角色 | 痛点 | 本项目的对应能力 |
|------|------|------------------|
| **医保办** | 飞检前临时抱佛脚、被通报后反复整改 | 按 TOP-N 条款主动练兵，把题库当成「定期演练脚本」 |
| **医务科** | 病历/处方/医嘱质量难量化、质控反馈链路长 | 拿到条款 → 拿到证据点 → 给到科室自查 → 进度卡上墙 |
| **信息科** | 监管口径变化需要持续跟踪、需把通报落成可执行规则 | 把公开通报直接喂进本地题库，作为新规则的训练样本 |
| **院领导 / 职能部门** | 跨科室进度不透明、风险点散落各处 | 一块总览看板 = TOP 条款 + 各部门完成率 + 风险预警 |
| **临床科室** | 不清楚自己最容易踩的「条款坑」 | 按部门 / 按条款维度看到自家条目，主动配合整改 |

典型用户路径：

1. **医保办 / 医务科** 用 `distill run` 把近一两年的公开通报蒸馏成 TOP-N 条款
2. **信息科 / 医保办** 把 TOP-N 条款展开成「责任科室 + 证据点 + 题目」清单
3. **各临床科室** 拿着清单做自查 + 答题演练，进度同步回看板
4. **院领导** 在 `report html` / 大屏上看到全院风险分布

## 架构图

```text
┌──────────────────────────────────────────────────────────────────────┐
│                          CLI / Web 入口                              │
│  ┌─────────┐ ┌─────────┐ ┌─────────┐ ┌─────────┐ ┌─────────┐ ┌─────┐│
│  │ collect │ │ distill │ │  bank   │ │  drill  │ │checklist│ │report│
│  └────┬────┘ └────┬────┘ └────┬────┘ └────┬────┘ └────┬────┘ └──┬──┘│
└───────┼──────────┼──────────┼──────────┼──────────┼─────────┼─────┘
        │          │          │          │          │         │
        ▼          ▼          ▼          ▼          ▼         ▼
┌────────────┐ ┌──────────────┐ ┌──────────────┐ ┌───────────────────┐
│  Collector │ │  Distiller   │ │  Bank Mgr    │ │ Checklist /       │
│            │ │              │ │              │ │ Progress /        │
│ local JSON │ │ clause_      │ │ CRUD +       │ │ Assignment        │
│ web scraper│ │ extractor    │ │ search +     │ │                   │
│            │ │ frequency_   │ │ import/export│ │ expand + status   │
│ retry+rate │ │ aggregator   │ │ + linker     │ │ + dept progress   │
│ limit      │ │ evidence_    │ │              │ │                   │
│            │ │ generator    │ │              │ │                   │
│            │ │ question_    │ │              │ │                   │
│            │ │ generator    │ │              │ │                   │
│            │ │ pipeline     │ │              │ │                   │
└─────┬──────┘ └──────┬───────┘ └──────┬───────┘ └─────────┬─────────┘
      │               │                │                   │
      │               ▼                │                   │
      │       ┌──────────────┐         │                   │
      │       │ LLM Client   │         │                   │
      │       │  (mock/api)  │         │                   │
      │       │  + Prompts   │         │                   │
      │       └──────┬───────┘         │                   │
      │              │                 │                   │
      ▼              ▼                 ▼                   ▼
┌──────────────────────────────────────────────────────────────────────┐
│                        Storage / Models                              │
│  ┌────────────────────┐  ┌────────────────────┐  ┌────────────────┐  │
│  │ SQLite + DAO       │  │ Models (dataclass) │  │ Clause Catalog │  │
│  │ notices / clauses  │  │ Notice/Question/   │  │  (TOP-N 字典)  │  │
│  │ / questions /      │  │ Evidence/Progress  │  │                │  │
│  │ evidence /         │  │                    │  │                │  │
│  │ progress / drill   │  │                    │  │                │  │
│  └────────┬───────────┘  └────────────────────┘  └────────────────┘  │
└───────────┼─────────────────────────────────────────────────────────┘
            ▼
┌──────────────────────────────────────────────────────────────────────┐
│                         Dashboard 层                                 │
│  ┌────────────┐  ┌────────────┐  ┌────────────┐  ┌────────────┐      │
│  │ Overview   │  │ Progress   │  │  Templates │  │  Export    │      │
│  │ TOP-N +    │  │ 部门/风险/ │  │ Jinja2 +   │  │ PDF / XLSX │      │
│  │ 热力图 +   │  │ 条款 3 维  │  │ CSS/JS     │  │ (可选依赖) │      │
│  │ 风险预警   │  │ 进度卡     │  │            │  │            │      │
│  └────────────┘  └────────────┘  └────────────┘  └────────────┘      │
└──────────────────────────────────────────────────────────────────────┘
```

模块依赖速记：

- **Collector → Storage**：把通报 JSON / 抓取结果写入 `notices` 表
- **Distiller → Storage + LLM + Models**：从 `notices` 抽条款 → 写 `questions` / `evidence_points` / `clauses`
- **Bank / Checklist → Storage**：读写题库 + 自查条目 + 进度
- **Dashboard → Storage + Templates**：从 DB 拉数据 → Jinja2 模板渲染 HTML
- **CLI / run-all**：把上述各层串成一条命令

## 核心模块

```
inspection-stress-test-bank/
├── src/inspection_bank/
│   ├── collector/        # 通报采集（本地 JSON / 公开网页）
│   ├── distiller/        # 条款抽取 / 频率统计 / 证据点 / 题库生成
│   ├── bank/             # 题库管理（CRUD、检索、导入导出、链接）
│   ├── checklist/        # 自查清单 + 进度跟踪 + 责任分配
│   ├── dashboard/        # 看板（HTML 渲染、SVG 热力图、PDF/Excel 导出）
│   ├── cli/              # Click CLI（collect / distill / bank / drill / checklist / report / run-all）
│   ├── storage/          # SQLite + DAO
│   ├── llm/              # LLM 客户端（mock + 可选 API）+ Prompt 模板
│   ├── models/           # dataclass 数据模型 + 条款字典
│   └── utils/            # 配置 / 日志 / 工具函数
├── data/                 # 示例通报（mock + 公开摘录脱敏）
├── templates/            # HTML 看板 Jinja2 模板 + 静态资源
├── tests/                # 单元测试 + 集成测试
├── scripts/              # 演示脚本
├── config/               # default.yaml（出厂配置）+ 可选 user.yaml 覆盖
└── docs/                 # 设计与使用文档
```

## Quick Start

零依赖、零 API key、3 步跑完全流程。默认全部使用 **mock LLM 模式**（关键词字典 + 预定义模板），离线可跑。

```bash
# 1) 进入项目子目录并安装依赖
cd inspection-stress-test-bank
pip install -r requirements.txt

# 2) 一键演示脚本（Unix / macOS / WSL）
bash scripts/demo_run.sh

# Windows 原生：
scripts\demo_run.bat
```

演示脚本会依次执行：

1. 前置检查（Python 版本、依赖、示例通报数量）
2. `collect local` —— 从 `data/raw/` 导入示例通报
3. `distill run --top-n 10` —— 跑通抽取 / 频率 / 证据 / 题库整条流水线
4. `distill show-top` —— 列出 TOP-N 条款
5. `bank list` / `checklist list` / `checklist progress` —— 题库 + 自查浏览
6. `report html` —— 生成 `output/demo_report.html`（浏览器直接打开）

> 想看更丰富的示例？再生成 18 条 mock 通报 + 一份示例进度 CSV：
>
> ```bash
> python scripts/generate_mock_data.py            # 默认：notice_013..030 + demo_progress.csv
> python scripts/generate_mock_data.py --count 20 # 自定义数量
> python scripts/generate_mock_data.py --dry-run  # 只看不写
> ```

环境变量覆盖（可选）：

| 变量名 | 含义 | 默认值 |
|--------|------|--------|
| `INSPECTION_BANK_DB` | SQLite 数据库路径 | `./data/inspection_bank.db` |
| `INSPECTION_BANK_DATA_DIR` | 通报 JSON 目录 | `./data/raw` |
| `INSPECTION_BANK_OUTPUT` | 报告输出目录 | `./output` |
| `INSPECTION_BANK_TOP_N` | TOP-N 条款 | `10` |
| `INSPECTION_BANK_MODE` | LLM 模式（`mock` / `api`） | `mock` |

## 技术栈

- **语言**：Python 3.9+
- **CLI**：Click
- **终端美化**：Rich
- **数据库**：SQLite（标准库自带，零外部依赖）
- **HTML 模板**：Jinja2
- **数据采集**：requests + BeautifulSoup4
- **测试**：pytest + pytest-cov
- **LLM**：默认 mock（基于关键词字典），可选 OpenAI 兼容 API
- **PDF/Excel 导出**：reportlab + openpyxl（可选依赖，缺失时降级为 HTML）

## 安装

```bash
cd inspection-stress-test-bank
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## CLI 快速开始

```bash
# 查看帮助
python -m inspection_bank --help

# 一键端到端演示（mock 模式）
python -m inspection_bank run-all --mode mock

# 采集本地通报
python -m inspection_bank collect local --data-dir data/raw

# 跑蒸馏流水线
python -m inspection_bank distill run --top-n 10 --mode mock

# 查看 TOP-N 条款
python -m inspection_bank distill show-top

# 题库管理
python -m inspection_bank bank list
python -m inspection_bank bank search --keyword "高值耗材"

# 自查清单
python -m inspection_bank checklist list --dept 医保办
python -m inspection_bank checklist progress --dept 医保办

# 汇总报告
python -m inspection_bank report summary
python -m inspection_bank report html --output output/report.html
```

## Mock 数据说明

项目内置 12 条 mock 通报样本（`data/raw/notice_001.json` ~ `notice_012.json`），覆盖医保飞检 TOP10 条款类别：

- 高值耗材使用登记
- 特病备案有效期
- 重复收费
- 超适应症用药
- 低标准住院
- 分解住院
- 虚假病历
- 串换项目
- 超量开药
- 目录外收费

> **数据来源**：mock 合成 + 公开通报摘录脱敏。**不得**用于真实飞检对抗或规避监管；仅供院内压力测试与合规培训使用。

需要更多 mock 样本？跑：

```bash
python scripts/generate_mock_data.py --count 20
```

会按 `clause_catalog` 全 19 个条款重新生成 20 条 mock 通报（`notice_013.json` 起），并写一份示例自查进度 CSV。

## 接入真实通报

1. 把公开通报 HTML / JSON 放入 `data/raw/`（保留 `notice_*.json` 命名约定）
2. 实现自定义 `collector.web_scraper` 适配目标网站
3. 运行 `python -m inspection_bank collect web --url-file urls.txt`

> 真实抓取前请确认抓取行为符合目标网站的使用条款与 `robots.txt`；本项目**默认** `only_local=True`，需显式覆盖才会走 `web` 模式。

## CLI 子命令一览

| 子命令 | 用途 | 常用参数 |
|--------|------|----------|
| `collect` | 采集通报 | `local --data-dir` / `web --url-file` / `status` |
| `distill` | 蒸馏条款 / 生成题库 | `run --top-n --mode --dry-run --since` / `show-top` / `export` |
| `bank` | 题库管理 | `list` / `search --keyword` / `show <id>` / `add` / `update` / `delete` |
| `drill` | 压力测试演练 | `start --count --by-clause` / `answer <id>` / `history` |
| `checklist` | 自查清单 | `list --dept --status` / `update <id>` / `assign <id>` / `progress --dept` |
| `report` | 汇总报告 | `summary` / `risk --level` / `dept <name>` / `clause <code>` / `html --output` |
| `run-all` | 一条龙端到端 | `--mode mock` / `--skip-collect` / `--skip-distill` / `--skip-report` |

### `drill` 子命令详解

```bash
# 启动一次 10 题演练（按条款均匀分布）
python -m inspection_bank drill start --count 10 --by-clause

# 答题：标记当前题目为「已自查 + 备注：本周已核对」
python -m inspection_bank drill answer <question_id> --status self_checked --note "本周已核对"

# 查看历史演练记录
python -m inspection_bank drill history
```

### `checklist` 子命令详解

```bash
# 列出医保办名下所有「未开始 / 进行中」的自查条目
python -m inspection_bank checklist list --dept 医保办 --status not_started
python -m inspection_bank checklist list --dept 医保办 --status in_progress

# 把某条更新为「发现风险 + 留一条整改意见」
python -m inspection_bank checklist update <item_id> --status risk --note "需要信息科配合导出明细"

# 给某条分配责任人
python -m inspection_bank checklist assign <item_id> --owner 张主任

# 看医保办的自查进度（完成率、风险分布）
python -m inspection_bank checklist progress --dept 医保办
```

### `report` 子命令详解

```bash
# 终端彩色汇总：TOP10 条款 + 全院完成率 + 风险条目数
python -m inspection_bank report summary

# 只看高风险条目
python -m inspection_bank report risk --level high

# 看单个部门的进度详情
python -m inspection_bank report dept 医保办

# 看单个条款下的所有题目 + 证据 + 进度
python -m inspection_bank report clause HIGH_VALUE_MATERIAL_REG-001

# 导出完整 HTML 报告（浏览器直接打开）
python -m inspection_bank report html --output output/report.html
```

## 是否必须使用 LLM？

**否**。默认 mock 模式基于关键词字典 + 预定义模板返回结构化结果，**完全离线可跑**。
若想用真实 LLM（OpenAI 兼容协议），在 `.env` 中设置 `LLM_MODE=api` + `LLM_API_KEY` + `LLM_BASE_URL` 即可。LLM 输出后保留原句引用 + 条款归类，便于人工核对。

## 数据安全

- 所有 SQLite 数据存储在本地，不上传
- LLM API 模式下，仅发送通报正文用于条款抽取，不发送患者敏感信息
- `.env` 已被 `.gitignore` 排除
- 默认不联网（`only_local=True`），可放心在内网环境跑

## FAQ

### Q1：LLM 不是必需的，那它到底承担什么角色？

LLM 主要用于**条款抽取、证据点生成、题目生成**三件事。**默认**全部走 mock 模式（关键词字典 + 预定义模板），**完全离线**。只有当你想让模型从更长、更口语化的真实通报文本里抽出更多细节时，才建议切到 `api` 模式。即便用真实 LLM，本项目也**始终保留原句引用** + **条款归类**，所有结果都可供人工核对，不做「黑盒判决」。

### Q2：能完全离线运行吗？

**可以**。三步实现纯离线：

1. 跑 `pip install -r requirements.txt` 安装依赖（一次性联网即可）
2. 在 `.env` 保留 `LLM_MODE=mock`（默认就是）
3. 运行 `python scripts/demo_run.sh`，不发送任何外部请求

`collect web` 子命令会真正发请求抓公开网页，但**默认关闭**；你也可以直接走 `collect local`，把预先准备好的 JSON 放进 `data/raw/`。

### Q3：数据安全 / 合规风险？

- **数据不出院**：默认配置下所有数据都落在本地 SQLite，LLM 模式不开启就不会有外发请求
- **不涉及患者信息**：本项目处理的是**已公开**的医保飞检通报，不接触 HIS / EMR 中的患者敏感数据
- **不教唆违规**：所有条款 / 题目 / 证据点仅用于「按通报主动练兵」式的自查自纠；**不**提供规避监管、伪造病历、串换项目等任何对抗性指导
- **mock 数据脱敏**：`data/raw/` 下的通报均为虚构机构 / 虚构患者 / 虚构金额，**不**可作为真实飞检对抗材料

### Q4：和「真」飞检 / 评审有什么差距？

- 本项目**不**直接对接医保局 / 卫健委系统，所有通报都是「喂进来」的
- 证据点与题目均由 LLM（或 mock 模板）生成，**最终需科室 / 医保办 / 医务科人工核对**
- 进度跟踪只反映「本院自查自报」的状态，**不**等于飞检结论

### Q5：能接入医院内部 HIS / EMR 吗？

当前版本**不**直接对接 HIS / EMR；它消费的是**已公开的通报文本**。若需要把院内的真实数据接入，建议：

1. 院内数据先**脱敏 → 抽象成「事件流」**（如：某日某科室某项目收费 N 元）
2. 写到 `data/raw/` 之外的中间目录，自行实现一个 `collector/adapter.py` 桥接
3. 用本项目的 distiller / bank / dashboard 部分作为「下游」消费

### Q6：题库会越攒越多吗？怎么维护？

- 每次 `distill run` 会按 `--since` 增量处理新通报；同一条 url **不会**重复入库
- `bank` 子命令支持 `export --format json|csv` 把题库导出来离线审阅
- `bank delete` / `bank update` 用于人工删改
- 推荐每季度跑一次 `distill run --since YYYY-MM-DD` + 一次 `bank search --keyword 过期` 整理

### Q7：怎么贡献 / 反馈？

- 条款字典（`src/inspection_bank/models/clause_catalog.py`）可直接 PR 新增条目
- 责任映射（`config/assignment.yaml`）可按本院实际科室名调整
- HTML 模板（`templates/`）可按本院 VI 改配色 / 加 logo
- 任何 Issue / 改进建议都欢迎在仓库提

## License

MIT

## 支持作者

如果您觉得这个项目对您有帮助，欢迎打赏支持！
Wechat:gdgdmp
![Buy Me a Coffee](buymeacoffee.png)

**Buy me a coffee (crypto)**

| 币种 | 地址 |
|------|------|
| BTC | `bc1qc0f5tv577z7yt59tw8sqaq3tey98xehy32frzd` |
| ETH / USDT | `0x3b7b6c47491e4778157f0756102f134d05070704` |
| SOL | `6Xuk373zc6x6XWcAAuqvbWW92zabJdCmN3CSwpsVM6sd` |

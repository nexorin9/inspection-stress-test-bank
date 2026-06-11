# Medical Insurance Flight Inspection In-House Stress Test Bank

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![Code style: standard](https://img.shields.io/badge/code%20style-standard-brightgreen.svg)](https://peps.python.org/pep-0008/)

> Reverse-distilling public medical insurance flight inspection bulletins into "TOP10 flagged clauses + in-house evidence points + self-check question bank + progress dashboard," so that the medical insurance office can proactively prepare based on "the clauses flagged in the last flight inspection," shifting from "waiting to be inspected" to "actively drilling based on the bulletins."

## Project Overview

Hospital medical insurance offices, medical affairs departments, and information technology departments often find themselves in a passive "waiting to be inspected" state when facing medical insurance flight inspections, hospital accreditation reviews, and special governance campaigns. This project reverse-engineers public bulletin content to produce a set tailored to **the hospital's own working context**:

- **TOP-N Flagged Clauses** (clause-level frequency, proportion, severity)
- **In-House Evidence Point Checklist** (what each clause requires to self-verify)
- **Stress Test Question Bank** (questions, judgment criteria, evidence requirements, priority)
- **Self-Check Checklist + Progress Dashboard** (multi-dimensional tracking by department, risk level, and clause)
- **Risk Warning Cards** (high-risk items + responsible departments)

> Context and metaphor: **Chinese practical work first** — bulletin/question bank/dashboard language matches the daily working context of medical insurance offices, medical affairs departments, and information departments; avoids metaphors like "court/accusation/red team."

## Use Cases

| Role | Pain Point | Corresponding Capability |
|------|------|------------------|
| **Medical Insurance Office** | Last-minute cramming before flight inspection, repeated remediation after being flagged | Proactively drill based on TOP-N clauses, treating the question bank as a "periodic drill script" |
| **Medical Affairs Department** | Difficult to quantify medical record/prescription/order quality, long quality control feedback chain | Get clauses → evidence points → hand to departments for self-check → display progress on the wall |
| **Information Department** | Regulatory scope changes require continuous tracking, need to convert bulletins into executable rules | Feed public bulletins directly into the local question bank as training samples for new rules |
| **Hospital Leadership / Functional Departments** | Cross-department progress is opaque, risk points scattered everywhere | One overview dashboard = TOP clauses + completion rate per department + risk warnings |
| **Clinical Departments** | Unclear which "clause pitfalls" they are most likely to step into | View their own items by department/clause dimension and proactively cooperate with remediation |

Typical user path:

1. **Medical Insurance Office / Medical Affairs** uses `distill run` to reverse-distill public bulletins from the past year or two into TOP-N clauses
2. **Information Department / Medical Insurance Office** expands TOP-N clauses into a "responsible department + evidence point + question" checklist
3. **Each clinical department** takes the checklist for self-check + question drills, syncing progress back to the dashboard
4. **Hospital leadership** sees the hospital-wide risk distribution on `report html` / the big screen

## Architecture Diagram

```text
┌──────────────────────────────────────────────────────────────────────┐
│                          CLI / Web Entry                             │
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
│  │ notices / clauses  │  │ Notice/Question/   │  │  (TOP-N Dict)  │  │
│  │ / questions /      │  │ Evidence/Progress  │  │                │  │
│  │ evidence /         │  │                    │  │                │  │
│  │ progress / drill   │  │                    │  │                │  │
│  └────────┬───────────┘  └────────────────────┘  └────────────────┘  │
└───────────┼─────────────────────────────────────────────────────────┘
            ▼
┌──────────────────────────────────────────────────────────────────────┐
│                         Dashboard Layer                              │
│  ┌────────────┐  ┌────────────┐  ┌────────────┐  ┌────────────┐      │
│  │ Overview   │  │ Progress   │  │  Templates │  │  Export    │      │
│  │ TOP-N +    │  │ Dept/Risk/ │  │ Jinja2 +   │  │ PDF / XLSX │      │
│  │ Heatmap +  │  │ Clause 3-D │  │ CSS/JS     │  │ (optional) │      │
│  │ Risk Warn  │  │ Progress   │  │            │  │            │      │
│  └────────────┘  └────────────┘  └────────────┘  └────────────┘      │
└──────────────────────────────────────────────────────────────────────┘
```

Module dependency quick reference:

- **Collector → Storage**: Write bulletin JSON / scraping results into the `notices` table
- **Distiller → Storage + LLM + Models**: Extract clauses from `notices` → write to `questions` / `evidence_points` / `clauses`
- **Bank / Checklist → Storage**: Read/write question bank + self-check items + progress
- **Dashboard → Storage + Templates**: Pull data from DB → render HTML via Jinja2 templates
- **CLI / run-all**: String the above layers together with a single command

## Core Modules

```
inspection-stress-test-bank/
├── src/inspection_bank/
│   ├── collector/        # Bulletin collection (local JSON / public web pages)
│   ├── distiller/        # Clause extraction / frequency statistics / evidence points / question generation
│   ├── bank/             # Question bank management (CRUD, search, import/export, linking)
│   ├── checklist/        # Self-check checklist + progress tracking + responsibility assignment
│   ├── dashboard/        # Dashboard (HTML rendering, SVG heatmap, PDF/Excel export)
│   ├── cli/              # Click CLI (collect / distill / bank / drill / checklist / report / run-all)
│   ├── storage/          # SQLite + DAO
│   ├── llm/              # LLM client (mock + optional API) + Prompt templates
│   ├── models/           # dataclass data models + clause dictionary
│   └── utils/            # Configuration / logging / utility functions
├── data/                 # Sample bulletins (mock + public excerpt desensitization)
├── templates/            # HTML dashboard Jinja2 templates + static assets
├── tests/                # Unit tests + integration tests
├── scripts/              # Demo scripts
├── config/               # default.yaml (factory config) + optional user.yaml override
└── docs/                 # Design and usage documentation
```

## Quick Start

Zero dependencies, zero API keys, run the entire flow in 3 steps. By default, all use **mock LLM mode** (keyword dictionary + predefined templates), runnable offline.

```bash
# 1) Enter the project subdirectory and install dependencies
cd inspection-stress-test-bank
pip install -r requirements.txt

# 2) One-click demo script (Unix / macOS / WSL)
bash scripts/demo_run.sh

# Windows native:
scripts\demo_run.bat
```

The demo script executes in sequence:

1. Pre-checks (Python version, dependencies, sample bulletin count)
2. `collect local` — import sample bulletins from `data/raw/`
3. `distill run --top-n 10` — run the full pipeline of extraction / frequency / evidence / question bank
4. `distill show-top` — list TOP-N clauses
5. `bank list` / `checklist list` / `checklist progress` — question bank + self-check browsing
6. `report html` — generate `output/demo_report.html` (open directly in browser)

> Want richer examples? Generate 18 more mock bulletins + a sample progress CSV:
>
> ```bash
> python scripts/generate_mock_data.py            # Default: notice_013..030 + demo_progress.csv
> python scripts/generate_mock_data.py --count 20 # Custom count
> python scripts/generate_mock_data.py --dry-run  # Show only, don't write
> ```

Environment variable overrides (optional):

| Variable | Description | Default |
|--------|------|--------|
| `INSPECTION_BANK_DB` | SQLite database path | `./data/inspection_bank.db` |
| `INSPECTION_BANK_DATA_DIR` | Bulletin JSON directory | `./data/raw` |
| `INSPECTION_BANK_OUTPUT` | Report output directory | `./output` |
| `INSPECTION_BANK_TOP_N` | TOP-N clauses | `10` |
| `INSPECTION_BANK_MODE` | LLM mode (`mock` / `api`) | `mock` |

## Tech Stack

- **Language**: Python 3.9+
- **CLI**: Click
- **Terminal beautification**: Rich
- **Database**: SQLite (standard library, zero external dependencies)
- **HTML templates**: Jinja2
- **Data collection**: requests + BeautifulSoup4
- **Testing**: pytest + pytest-cov
- **LLM**: Default mock (based on keyword dictionary), optional OpenAI-compatible API
- **PDF/Excel export**: reportlab + openpyxl (optional dependencies, falls back to HTML when missing)

## Installation

```bash
cd inspection-stress-test-bank
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## CLI Quick Start

```bash
# View help
python -m inspection_bank --help

# One-click end-to-end demo (mock mode)
python -m inspection_bank run-all --mode mock

# Collect local bulletins
python -m inspection_bank collect local --data-dir data/raw

# Run distillation pipeline
python -m inspection_bank distill run --top-n 10 --mode mock

# View TOP-N clauses
python -m inspection_bank distill show-top

# Question bank management
python -m inspection_bank bank list
python -m inspection_bank bank search --keyword "high-value consumables"

# Self-check checklist
python -m inspection_bank checklist list --dept medical-insurance-office
python -m inspection_bank checklist progress --dept medical-insurance-office

# Summary report
python -m inspection_bank report summary
python -m inspection_bank report html --output output/report.html
```

## Mock Data Description

The project includes 12 mock bulletin samples (`data/raw/notice_001.json` ~ `notice_012.json`), covering the TOP10 medical insurance flight inspection clause categories:

- High-value consumable usage registration
- Special disease filing validity period
- Duplicate charging
- Off-indication medication
- Low-standard hospitalization
- Decomposed hospitalization
- Falsified medical records
- Item substitution
- Excessive prescribing
- Off-catalog charging

> **Data source**: mock synthesis + public bulletin excerpt desensitization. **Must not** be used for real flight inspection confrontation or regulatory evasion; only for in-house stress testing and compliance training.

Need more mock samples? Run:

```bash
python scripts/generate_mock_data.py --count 20
```

This regenerates 20 mock bulletins (from `notice_013.json`) covering all 19 clauses in `clause_catalog`, and writes a sample self-check progress CSV.

## Integrating Real Bulletins

1. Put public bulletin HTML / JSON into `data/raw/` (keep the `notice_*.json` naming convention)
2. Implement a custom `collector.web_scraper` to adapt to the target site
3. Run `python -m inspection_bank collect web --url-file urls.txt`

> Before real scraping, confirm that the scraping behavior complies with the target site's terms of use and `robots.txt`; this project **defaults** to `only_local=True`, which must be explicitly overridden to enter `web` mode.

## CLI Subcommand Overview

| Subcommand | Purpose | Common Parameters |
|--------|------|----------|
| `collect` | Collect bulletins | `local --data-dir` / `web --url-file` / `status` |
| `distill` | Distill clauses / generate question bank | `run --top-n --mode --dry-run --since` / `show-top` / `export` |
| `bank` | Question bank management | `list` / `search --keyword` / `show <id>` / `add` / `update` / `delete` |
| `drill` | Stress test drill | `start --count --by-clause` / `answer <id>` / `history` |
| `checklist` | Self-check checklist | `list --dept --status` / `update <id>` / `assign <id>` / `progress --dept` |
| `report` | Summary report | `summary` / `risk --level` / `dept <name>` / `clause <code>` / `html --output` |
| `run-all` | One-stop end-to-end | `--mode mock` / `--skip-collect` / `--skip-distill` / `--skip-report` |

### `drill` Subcommand Details

```bash
# Start a 10-question drill (evenly distributed by clause)
python -m inspection_bank drill start --count 10 --by-clause

# Answer: mark the current question as "self-checked + note: verified this week"
python -m inspection_bank drill answer <question_id> --status self_checked --note "verified this week"

# View drill history
python -m inspection_bank drill history
```

### `checklist` Subcommand Details

```bash
# List all "not started / in progress" self-check items under the medical insurance office
python -m inspection_bank checklist list --dept medical-insurance-office --status not_started
python -m inspection_bank checklist list --dept medical-insurance-office --status in_progress

# Update one item to "risk found + leave a remediation note"
python -m inspection_bank checklist update <item_id> --status risk --note "need IT support to export details"

# Assign a responsible person to an item
python -m inspection_bank checklist assign <item_id> --owner Director-Zhang

# View self-check progress for the medical insurance office (completion rate, risk distribution)
python -m inspection_bank checklist progress --dept medical-insurance-office
```

### `report` Subcommand Details

```bash
# Terminal color summary: TOP10 clauses + hospital-wide completion rate + risk item count
python -m inspection_bank report summary

# View only high-risk items
python -m inspection_bank report risk --level high

# View progress details for a single department
python -m inspection_bank report dept medical-insurance-office

# View all questions + evidence + progress under a single clause
python -m inspection_bank report clause HIGH_VALUE_MATERIAL_REG-001

# Export a complete HTML report (open directly in browser)
python -m inspection_bank report html --output output/report.html
```

## Is LLM Required?

**No**. The default mock mode returns structured results based on a keyword dictionary + predefined templates, and is **fully runnable offline**.
If you want to use a real LLM (OpenAI-compatible protocol), set `LLM_MODE=api` + `LLM_API_KEY` + `LLM_BASE_URL` in `.env`. After LLM output, original sentence citations + clause classifications are retained for manual review.

## Data Security

- All SQLite data is stored locally, not uploaded
- In LLM API mode, only bulletin body text is sent for clause extraction; no patient sensitive information is sent
- `.env` is excluded by `.gitignore`
- No network by default (`only_local=True`), safe to run in intranet environments

## FAQ

### Q1: LLM isn't required, so what role does it actually play?

LLM is mainly used for three tasks: **clause extraction, evidence point generation, and question generation**. By default, all goes through mock mode (keyword dictionary + predefined templates), **completely offline**. Switching to `api` mode is only recommended when you want the model to extract more details from longer, more colloquial real bulletin text. Even with a real LLM, this project **always retains original sentence citations** + **clause classifications**, all results are available for manual review, and no "black-box verdict" is made.

### Q2: Can it run completely offline?

**Yes**. Three steps to fully offline:

1. Run `pip install -r requirements.txt` to install dependencies (one-time network access)
2. Keep `LLM_MODE=mock` in `.env` (which is the default)
3. Run `python scripts/demo_run.sh`, no external requests will be sent

The `collect web` subcommand will actually send requests to scrape public web pages, but it is **disabled by default**; you can also go directly with `collect local` and put pre-prepared JSON into `data/raw/`.

### Q3: Data security / compliance risks?

- **Data stays in-house**: Under default configuration, all data lands in local SQLite; no outbound requests if LLM mode is not enabled
- **No patient information involved**: This project processes **publicly disclosed** medical insurance flight inspection bulletins, and does not touch patient sensitive data in HIS / EMR
- **No encouragement of violations**: All clauses / questions / evidence points are only used for "proactive drilling based on bulletins" style self-check and self-correction; it does **not** provide any adversarial guidance such as evading regulation, falsifying medical records, or substituting items
- **Mock data desensitization**: Bulletins under `data/raw/` are all fictional institutions / fictional patients / fictional amounts, and **cannot** be used as real flight inspection confrontation materials

### Q4: What's the gap compared to "real" flight inspection / review?

- This project **does not** directly interface with medical insurance bureau / health commission systems; all bulletins are "fed in"
- Evidence points and questions are generated by LLM (or mock templates), and **ultimately need to be manually reviewed by departments / medical insurance office / medical affairs**
- Progress tracking only reflects the status of "the hospital's self-check and self-report," and **does not** equal flight inspection conclusions

### Q5: Can it integrate with the hospital's internal HIS / EMR?

The current version **does not** directly interface with HIS / EMR; it consumes **publicly disclosed bulletin text**. If you need to integrate real in-house data, it is recommended to:

1. First **desensitize in-house data → abstract it into "event streams"** (e.g., a certain department charged N yuan for a certain item on a certain day)
2. Write to an intermediate directory outside `data/raw/` and implement your own `collector/adapter.py` bridge
3. Use this project's distiller / bank / dashboard parts as "downstream" consumers

### Q6: Will the question bank keep growing? How to maintain it?

- Each `distill run` incrementally processes new bulletins according to `--since`; the same url **will not** be re-imported
- The `bank` subcommand supports `export --format json|csv` to export the question bank for offline review
- `bank delete` / `bank update` are used for manual deletion and editing
- It is recommended to run `distill run --since YYYY-MM-DD` + `bank search --keyword expired` for cleanup once a quarter

### Q7: How to contribute / give feedback?

- The clause dictionary (`src/inspection_bank/models/clause_catalog.py`) can be directly PR'd with new entries
- The responsibility mapping (`config/assignment.yaml`) can be adjusted to the actual department names of your hospital
- HTML templates (`templates/`) can be color/logo-modified according to your hospital's VI
- Any Issue / improvement suggestions are welcome in the repository

## License

MIT

---

## Support the Author

If you find this project helpful, feel free to buy me a coffee! ☕

![Buy Me a Coffee](buymeacoffee.png)

**Buy me a coffee (crypto)**

| Chain | Address |
|-------|---------|
| BTC | `bc1qc0f5tv577z7yt59tw8sqaq3tey98xehy32frzd` |
| ETH / USDT | `0x3b7b6c47491e4778157f0756102f134d05070704` |
| SOL | `6Xuk373zc6x6XWcAAuqvbWW92zabJdCmN3CSwpsVM6sd` |

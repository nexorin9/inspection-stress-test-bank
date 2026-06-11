#!/usr/bin/env bash
# =====================================================================
# 医保飞检院内压力测试题库 — 演示脚本（Unix / macOS / WSL）
#
# 用法：
#   1. cd 到项目子目录：cd inspection-stress-test-bank
#   2. (可选) 创建虚拟环境：python -m venv .venv && source .venv/bin/activate
#   3. 安装依赖：pip install -r requirements.txt
#   4. 执行本脚本：bash scripts/demo_run.sh
#
# 行为：
#   - 默认完全离线（LLM_MODE=mock），无需任何 API key
#   - 依次执行：采集本地通报 → 蒸馏 → 题库浏览 → 自查清单 → 汇总报告
#   - 最终生成 output/demo_report.html，可在浏览器中打开
#   - 退出码：0=全部成功；非 0=任意阶段失败
#
# 环境变量覆盖（可选）：
#   INSPECTION_BANK_DB        SQLite 路径（默认 ./data/inspection_bank.db）
#   INSPECTION_BANK_DATA_DIR  通报 JSON 目录（默认 ./data/raw）
#   INSPECTION_BANK_OUTPUT    报告输出目录（默认 ./output）
#   INSPECTION_BANK_TOP_N     TOP-N 条款（默认 10）
#   INSPECTION_BANK_MODE      LLM_MODE（默认 mock）
# =====================================================================

set -euo pipefail

# ---------- 颜色（无 tty 时自动关闭） ----------
if [[ -t 1 ]]; then
    C_RESET=$'\033[0m'
    C_BLUE=$'\033[1;34m'
    C_GREEN=$'\033[1;32m'
    C_YELLOW=$'\033[1;33m'
    C_RED=$'\033[1;31m'
    C_DIM=$'\033[2m'
else
    C_RESET=""; C_BLUE=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_DIM=""
fi

info()  { echo "${C_BLUE}[DEMO]${C_RESET} $*"; }
ok()    { echo "${C_GREEN}[ OK ]${C_RESET} $*"; }
warn()  { echo "${C_YELLOW}[WARN]${C_RESET} $*"; }
err()   { echo "${C_RED}[FAIL]${C_RESET} $*" >&2; }
step()  { echo; echo "${C_BLUE}========== $* ==========${C_RESET}"; }

# ---------- 路径定位：项目子目录根目录 ----------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

# ---------- 配置（可经环境变量覆盖） ----------
DB_PATH="${INSPECTION_BANK_DB:-${PROJECT_ROOT}/data/inspection_bank.db}"
DATA_DIR="${INSPECTION_BANK_DATA_DIR:-${PROJECT_ROOT}/data/raw}"
OUTPUT_DIR="${INSPECTION_BANK_OUTPUT:-${PROJECT_ROOT}/output}"
TOP_N="${INSPECTION_BANK_TOP_N:-10}"
LLM_MODE="${INSPECTION_BANK_MODE:-mock}"
REPORT_PATH="${OUTPUT_DIR}/demo_report.html"
PROGRESS_DEMO="${OUTPUT_DIR}/demo_progress.json"

mkdir -p "${OUTPUT_DIR}"

# ---------- 1. 前置检查 ----------
step "1/6 前置检查"
if ! command -v python >/dev/null 2>&1; then
    err "未检测到 python，请先安装 Python 3.9+ 并加入 PATH"
    exit 1
fi
PY_VERSION="$(python -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
info "Python 版本: ${PY_VERSION}"

if [[ ! -d "${DATA_DIR}" ]]; then
    err "通报目录不存在：${DATA_DIR}"
    err "请确认 data/raw/ 下存在示例通报 JSON"
    exit 1
fi
NOTICE_COUNT=$(find "${DATA_DIR}" -maxdepth 1 -type f -name 'notice_*.json' | wc -l | tr -d ' ')
if [[ "${NOTICE_COUNT}" -lt 1 ]]; then
    err "通报目录中未发现 notice_*.json：${DATA_DIR}"
    exit 1
fi
info "通报文件数: ${NOTICE_COUNT}"
info "LLM 模式:   ${LLM_MODE}"

# ---------- 2. 依赖检查（不强制安装，给出提示） ----------
step "2/6 依赖检查"
if ! python -c "import click, rich, jinja2" >/dev/null 2>&1; then
    warn "检测到关键依赖缺失：click / rich / jinja2"
    warn "请执行：pip install -r requirements.txt"
    if [[ -t 0 ]]; then
        read -rp "是否尝试自动安装？(y/N) " ans
        if [[ "${ans}" == "y" || "${ans}" == "Y" ]]; then
            pip install -r requirements.txt
        else
            err "依赖缺失，退出"
            exit 1
        fi
    else
        err "非交互模式下未自动安装，退出"
        exit 1
    fi
else
    ok "click / rich / jinja2 已就绪"
fi

# ---------- 3. 采集本地通报 ----------
step "3/6 采集本地通报"
info "源目录: ${DATA_DIR}"
info "数据库: ${DB_PATH}"
python -m inspection_bank \
    --db-path "${DB_PATH}" \
    --mode "${LLM_MODE}" \
    collect local --data-dir "${DATA_DIR}" \
    || { err "collect local 失败"; exit 1; }
ok "通报采集完成"

# ---------- 4. 跑蒸馏流水线 ----------
step "4/6 跑蒸馏流水线（TOP-N=${TOP_N}）"
# 注意：mock 模式下部分条款证据/题目可能不足；distill 会以退出码 1 报告
# 错误但通常仍有部分题目入库。demo 脚本继续执行，便于用户看后续看板/报告。
if ! python -m inspection_bank \
    --db-path "${DB_PATH}" \
    --mode "${LLM_MODE}" \
    distill run --top-n "${TOP_N}"; then
    warn "distill run 报告部分错误（mock 模式常见，已尽力保留成功题目）"
    warn "仍会继续展示 TOP-N 条款 / 题库 / 报告"
fi
ok "蒸馏阶段结束"

info "查看 TOP-N 条款："
python -m inspection_bank \
    --db-path "${DB_PATH}" \
    distill show-top --top-n "${TOP_N}" \
    || warn "show-top 失败（不影响后续步骤）"

# ---------- 5. 题库浏览 + 自查清单 ----------
step "5/6 题库浏览 + 自查清单展开"
python -m inspection_bank \
    --db-path "${DB_PATH}" \
    bank list --limit "${TOP_N}" \
    || warn "bank list 失败（不影响后续步骤）"

info "展开自查清单："
python -m inspection_bank \
    --db-path "${DB_PATH}" \
    checklist list --limit "${TOP_N}" \
    || warn "checklist list 失败（不影响后续步骤）"

info "全院进度："
python -m inspection_bank \
    --db-path "${DB_PATH}" \
    checklist progress --export "${PROGRESS_DEMO}" \
    || warn "checklist progress 失败（不影响后续步骤）"

# ---------- 6. 汇总报告 ----------
step "6/6 汇总报告"
python -m inspection_bank \
    --db-path "${DB_PATH}" \
    report html \
    --output "${REPORT_PATH}" \
    --top-n "${TOP_N}" \
    || { err "report html 失败"; exit 1; }

ok "演示完成"
echo
echo "${C_GREEN}=========================================${C_RESET}"
echo "${C_GREEN}  演示已成功完成${C_RESET}"
echo "${C_GREEN}=========================================${C_RESET}"
echo "  报告路径: ${REPORT_PATH}"
echo "  数据库:   ${DB_PATH}"
echo "  进度导出: ${PROGRESS_DEMO}"
echo
info "可在浏览器中打开报告："
info "  file://${REPORT_PATH}"
echo
info "（可选）浏览其他命令："
info "  python -m inspection_bank --help"
info "  python -m inspection_bank drill start --count 5 --by-clause"
info "  python -m inspection_bank report summary"
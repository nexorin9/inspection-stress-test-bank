@echo off
REM =====================================================================
REM 医保飞检院内压力测试题库 — 演示脚本（Windows 原生批处理）
REM
REM 用法：
REM   1. cd 到项目子目录：cd inspection-stress-test-bank
REM   2. (可选) 创建虚拟环境：python -m venv .venv && .venv\Scripts\activate
REM   3. 安装依赖：pip install -r requirements.txt
REM   4. 执行本脚本：scripts\demo_run.bat
REM
REM 行为：与 demo_run.sh 完全等价（采集 → 蒸馏 → 题库 → 自查 → 报告）。
REM 默认 LLM_MODE=mock，无需任何 API key。
REM
REM 环境变量覆盖（可选）：
REM   INSPECTION_BANK_DB        SQLite 路径
REM   INSPECTION_BANK_DATA_DIR  通报 JSON 目录
REM   INSPECTION_BANK_OUTPUT    报告输出目录
REM   INSPECTION_BANK_TOP_N     TOP-N 条款
REM   INSPECTION_BANK_MODE      LLM_MODE
REM =====================================================================

setlocal EnableDelayedExpansion

REM ---------- 颜色辅助（Windows 10+ 支持 ANSI） ----------
for /F "tokens=*" %%i in ('echo prompt $E ^| cmd') do set "ESC=%%i"
set "C_BLUE=%ESC%[1;34m"
set "C_GREEN=%ESC%[1;32m"
set "C_YELLOW=%ESC%[1;33m"
set "C_RED=%ESC%[1;31m"
set "C_RESET=%ESC%[0m"

echo %C_BLUE%========== 医保飞检院内压力测试题库 — 演示 ==========%C_RESET%
echo.

REM ---------- 路径定位 ----------
set "SCRIPT_DIR=%~dp0"
pushd "%SCRIPT_DIR%.." >nul
set "PROJECT_ROOT=%CD%"
popd >nul
cd /d "%PROJECT_ROOT%"

REM ---------- 配置 ----------
if "%INSPECTION_BANK_DB%"=="" set "INSPECTION_BANK_DB=%PROJECT_ROOT%\data\inspection_bank.db"
if "%INSPECTION_BANK_DATA_DIR%"=="" set "INSPECTION_BANK_DATA_DIR=%PROJECT_ROOT%\data\raw"
if "%INSPECTION_BANK_OUTPUT%"=="" set "INSPECTION_BANK_OUTPUT=%PROJECT_ROOT%\output"
if "%INSPECTION_BANK_TOP_N%"=="" set "INSPECTION_BANK_TOP_N=10"
if "%INSPECTION_BANK_MODE%"=="" set "INSPECTION_BANK_MODE=mock"

set "DB_PATH=%INSPECTION_BANK_DB%"
set "DATA_DIR=%INSPECTION_BANK_DATA_DIR%"
set "OUTPUT_DIR=%INSPECTION_BANK_OUTPUT%"
set "TOP_N=%INSPECTION_BANK_TOP_N%"
set "LLM_MODE=%INSPECTION_BANK_MODE%"
set "REPORT_PATH=%OUTPUT_DIR%\demo_report.html"
set "PROGRESS_DEMO=%OUTPUT_DIR%\demo_progress.json"

if not exist "%OUTPUT_DIR%" mkdir "%OUTPUT_DIR%"

REM ---------- 1. 前置检查 ----------
echo %C_BLUE%[1/6] 前置检查%C_RESET%
where python >nul 2>&1
if errorlevel 1 (
    echo %C_RED%[FAIL] 未检测到 python，请先安装 Python 3.9+ 并加入 PATH%C_RESET%
    exit /b 1
)
for /F "tokens=*" %%v in ('python -c "import sys; print(%%s%%d.%%d %% (sys.version_info[:2]))"') do set "PY_VERSION=%%v"
echo %C_BLUE%[DEMO]%C_RESET% Python 版本: %PY_VERSION%

if not exist "%DATA_DIR%" (
    echo %C_RED%[FAIL] 通报目录不存在：%DATA_DIR%%C_RESET%
    exit /b 1
)
set "NOTICE_COUNT=0"
for %%f in ("%DATA_DIR%\notice_*.json") do set /a NOTICE_COUNT+=1 >nul
if %NOTICE_COUNT% LSS 1 (
    echo %C_RED%[FAIL] 通报目录中未发现 notice_*.json：%DATA_DIR%%C_RESET%
    exit /b 1
)
echo %C_BLUE%[DEMO]%C_RESET% 通报文件数: %NOTICE_COUNT%
echo %C_BLUE%[DEMO]%C_RESET% LLM 模式:   %LLM_MODE%

REM ---------- 2. 依赖检查 ----------
echo.
echo %C_BLUE%[2/6] 依赖检查%C_RESET%
python -c "import click, rich, jinja2" >nul 2>&1
if errorlevel 1 (
    echo %C_YELLOW%[WARN] 检测到关键依赖缺失：click / rich / jinja2%C_RESET%
    echo %C_YELLOW%[WARN] 请执行：pip install -r requirements.txt%C_RESET%
    set /p "ANS=是否尝试自动安装？(y/N) "
    if /I "!ANS!"=="y" (
        pip install -r requirements.txt
    ) else (
        echo %C_RED%[FAIL] 依赖缺失，退出%C_RESET%
        exit /b 1
    )
) else (
    echo %C_GREEN%[ OK ]%C_RESET% click / rich / jinja2 已就绪
)

REM ---------- 3. 采集本地通报 ----------
echo.
echo %C_BLUE%[3/6] 采集本地通报%C_RESET%
echo %C_BLUE%[DEMO]%C_RESET% 源目录: %DATA_DIR%
echo %C_BLUE%[DEMO]%C_RESET% 数据库: %DB_PATH%
python -m inspection_bank --db-path "%DB_PATH%" --mode "%LLM_MODE%" collect local --data-dir "%DATA_DIR%"
if errorlevel 1 (
    echo %C_RED%[FAIL] collect local 失败%C_RESET%
    exit /b 1
)
echo %C_GREEN%[ OK ]%C_RESET% 通报采集完成

REM ---------- 4. 蒸馏 ----------
echo.
echo %C_BLUE%[4/6] 跑蒸馏流水线（TOP-N=%TOP_N%）%C_RESET%
REM 注意：mock 模式下部分条款证据/题目可能不足；distill 会以退出码 1 报告
REM 错误但通常仍有部分题目入库。demo 脚本继续执行，便于用户看后续看板/报告。
python -m inspection_bank --db-path "%DB_PATH%" --mode "%LLM_MODE%" distill run --top-n %TOP_N%
if errorlevel 1 (
    echo %C_YELLOW%[WARN] distill run 报告部分错误（mock 模式常见，已尽力保留成功题目）%C_RESET%
    echo %C_YELLOW%[WARN] 仍会继续展示 TOP-N 条款 / 题库 / 报告%C_RESET%
)
echo %C_GREEN%[ OK ]%C_RESET% 蒸馏阶段结束

echo %C_BLUE%[DEMO]%C_RESET% 查看 TOP-N 条款：
python -m inspection_bank --db-path "%DB_PATH%" distill show-top --top-n %TOP_N%
if errorlevel 1 echo %C_YELLOW%[WARN] show-top 失败（不影响后续步骤）%C_RESET%

REM ---------- 5. 题库 + 自查清单 ----------
echo.
echo %C_BLUE%[5/6] 题库浏览 + 自查清单展开%C_RESET%
python -m inspection_bank --db-path "%DB_PATH%" bank list --limit %TOP_N%
if errorlevel 1 echo %C_YELLOW%[WARN] bank list 失败（不影响后续步骤）%C_RESET%

echo %C_BLUE%[DEMO]%C_RESET% 展开自查清单：
python -m inspection_bank --db-path "%DB_PATH%" checklist list --limit %TOP_N%
if errorlevel 1 echo %C_YELLOW%[WARN] checklist list 失败（不影响后续步骤）%C_RESET%

echo %C_BLUE%[DEMO]%C_RESET% 全院进度：
python -m inspection_bank --db-path "%DB_PATH%" checklist progress --export "%PROGRESS_DEMO%"
if errorlevel 1 echo %C_YELLOW%[WARN] checklist progress 失败（不影响后续步骤）%C_RESET%

REM ---------- 6. 汇总报告 ----------
echo.
echo %C_BLUE%[6/6] 汇总报告%C_RESET%
python -m inspection_bank --db-path "%DB_PATH%" report html --output "%REPORT_PATH%" --top-n %TOP_N%
if errorlevel 1 (
    echo %C_RED%[FAIL] report html 失败%C_RESET%
    exit /b 1
)

echo.
echo %C_GREEN%===========================================%C_RESET%
echo %C_GREEN%  演示已成功完成%C_RESET%
echo %C_GREEN%===========================================%C_RESET%
echo   报告路径: %REPORT_PATH%
echo   数据库:   %DB_PATH%
echo   进度导出: %PROGRESS_DEMO%
echo.
echo %C_BLUE%[DEMO]%C_RESET% 可在浏览器中打开报告：
echo %C_BLUE%[DEMO]%C_RESET%   %REPORT_PATH%
echo.
echo %C_BLUE%[DEMO]%C_RESET% （可选）浏览其他命令：
echo %C_BLUE%[DEMO]%C_RESET%   python -m inspection_bank --help
echo %C_BLUE%[DEMO]%C_RESET%   python -m inspection_bank drill start --count 5 --by-clause
echo %C_BLUE%[DEMO]%C_RESET%   python -m inspection_bank report summary

endlocal
exit /b 0
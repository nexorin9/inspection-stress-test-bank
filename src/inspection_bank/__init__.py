"""医保飞检院内压力测试题库

把公开医保飞检通报反向蒸馏成「被通报条款 TOP10 + 院内证据点 + 自查题库 + 进度看板」，
让医保办按「上次飞检被通报的条款」主动备战，从「等被查」变为「按通报主动练兵」。

设计原则：
- 中式实务优先：通报/题库/看板用语贴合医保办、医务科、信息科日常工作语境
- 避免西式法庭/指控隐喻
- LLM 强辅助（条款蒸馏 + 证据点生成），但 LLM 输出后保留原句引用 + 条款归类便于人工核对
- Mock 模式优先：默认离线运行，可选真实 LLM API
"""

__version__ = "0.1.0"
__author__ = "ChaosForge"
__license__ = "MIT"

# 子模块公开 API（按需导入，避免循环依赖）
# from inspection_bank import collector, distiller, bank, checklist, dashboard, cli, storage, llm, models, utils

__all__ = [
    "__version__",
    "__author__",
    "__license__",
]
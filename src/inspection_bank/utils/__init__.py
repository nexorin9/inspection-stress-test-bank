"""工具模块：配置加载、日志、文本处理等通用工具。

本目录集中放置与具体业务（采集、蒸馏、题库、看板、CLI）解耦的辅助能力，
便于在多个模块之间共享并独立测试。
"""
from __future__ import annotations

from .config import (
    DEFAULT_CONFIG,
    deep_merge,
    get_config_path,
    load_config,
    resolve_config,
    save_config,
)

__all__ = [
    "DEFAULT_CONFIG",
    "deep_merge",
    "get_config_path",
    "load_config",
    "resolve_config",
    "save_config",
]

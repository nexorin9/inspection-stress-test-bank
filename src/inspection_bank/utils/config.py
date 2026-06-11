"""YAML 配置文件加载与合并。

设计要点（中式实务优先、医保飞检项目）：

- **默认配置嵌入代码**：避免「环境无默认配置就跑不起来」；
  DEFAULT_CONFIG 是项目的「出厂值」，不依赖外部文件。
- **YAML 文件覆盖**：用户可以把自定义配置放在 ``config/default.yaml`` 之外的
  YAML 文件里，加载后通过 ``deep_merge`` 与默认配置合并。
- **命令行覆盖**：``resolve_config`` 接受 ``overrides`` 字典，模拟
  ``--db-path`` 等 CLI 参数对最终配置的覆盖。
- **可序列化**：所有加载/合并结果都是普通 ``dict``，便于打印、写入 JSON、
  通过环境变量替换等。
- **失败可读**：YAML 解析失败时抛 ``ConfigError``，CLI 层可以捕获并打印
  「请检查 xxx.yaml 第 N 行」级别的友好提示。

不依赖任何业务模块（不引用 ``models`` / ``storage``），保持工具层纯净。
"""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional, Union

try:
    import yaml  # PyYAML
except ImportError as _exc:  # pragma: no cover - 环境缺失
    yaml = None  # type: ignore[assignment]
    _YAML_IMPORT_ERROR = _exc
else:  # pragma: no cover
    _YAML_IMPORT_ERROR = None


# ---------------------------------------------------------------------------
# 异常与常量
# ---------------------------------------------------------------------------


class ConfigError(ValueError):
    """配置文件加载/合并过程中出现不可恢复的问题。"""


# 项目根目录 = utils/config.py 上溯四级
# utils/config.py → utils/ → inspection_bank/ → src/ → <project root>
_HERE = Path(__file__).resolve()
PROJECT_ROOT = _HERE.parents[3]
DEFAULT_CONFIG_DIR = PROJECT_ROOT / "config"
DEFAULT_CONFIG_FILE = DEFAULT_CONFIG_DIR / "default.yaml"

PathLike = Union[str, os.PathLike]


# ---------------------------------------------------------------------------
# 内置默认配置
# ---------------------------------------------------------------------------


DEFAULT_CONFIG: Dict[str, Any] = {
    # 数据库：默认放在项目根的 data/ 下，不污染源码目录
    "database": {
        "path": "data/inspection_bank.db",
        "schema_version": 1,
    },
    # LLM 客户端：默认 mock，不强制要求 API key
    "llm": {
        "mode": "mock",
        "provider": "openai",
        "model": "gpt-4o-mini",
        "temperature": 0.2,
        "max_tokens": 2048,
        "base_url": "https://api.openai.com/v1",
        "api_key": "",
        "timeout_sec": 30,
    },
    # 蒸馏：默认 TOP10 + 0.6 置信度阈值
    "distill": {
        "top_n": 10,
        "confidence_threshold": 0.6,
        "dry_run": False,
        "since": "",
        "batch_size": 32,
    },
    # 采集：默认仅本地模式，速率限制 1.5 秒/请求
    "collector": {
        "data_dir": "data/raw",
        "only_local": True,
        "rate_limit_sec": 1.5,
        "max_retries": 3,
        "url_file": "",
    },
    # 路径：所有相对路径都基于 PROJECT_ROOT 解析
    "paths": {
        "clause_catalog": "src/inspection_bank/models/clause_catalog.py",
        "assignment_yaml": "config/assignment.yaml",
        "templates_dir": "templates",
        "output_dir": "output",
        "report_dir": "output/reports",
        "log_dir": "logs",
        "demo_data_dir": "data/raw",
    },
    # 看板 / 报告
    "dashboard": {
        "top_n": 10,
        "overdue_days_threshold": 14,
        "heatmap_max_score": 100,
    },
    # 演练（drill）
    "drill": {
        "default_count": 10,
        "default_by_clause": True,
        "history_limit": 50,
    },
    # 日志
    "logging": {
        "level": "INFO",
        "file": "logs/inspection_bank.log",
        "max_bytes": 1048576,
        "backup_count": 3,
    },
}


# ---------------------------------------------------------------------------
# 路径工具
# ---------------------------------------------------------------------------


def get_config_path(custom_path: Optional[PathLike] = None) -> Path:
    """返回要加载的配置文件路径。优先使用 ``custom_path``，否则回退到
    ``config/default.yaml``。

    仅返回路径，**不**校验文件是否存在——交给 ``load_config`` 统一报错。
    """
    if custom_path is not None:
        return Path(custom_path).expanduser().resolve()
    return DEFAULT_CONFIG_FILE


# ---------------------------------------------------------------------------
# 合并
# ---------------------------------------------------------------------------


def deep_merge(base: Mapping[str, Any], overrides: Mapping[str, Any]) -> Dict[str, Any]:
    """递归合并两个 dict；``overrides`` 中的值覆盖 ``base`` 中同名键。

    - 双方都视为 dict → 递归合并
    - 否则 → ``overrides`` 直接覆盖 ``base``
    - 不会修改入参（深拷贝 ``base`` 后再合并）
    """
    if not isinstance(base, Mapping):
        raise ConfigError(f"deep_merge base 必须是 mapping，实际类型 {type(base).__name__}")
    if not isinstance(overrides, Mapping):
        raise ConfigError(f"deep_merge overrides 必须是 mapping，实际类型 {type(overrides).__name__}")

    result: Dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in overrides.items():
        if (
            key in result
            and isinstance(result[key], Mapping)
            and isinstance(value, Mapping)
        ):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def merge_many(*configs: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """按顺序合并多个 config dict（后面的覆盖前面的），跳过 None。"""
    result: Dict[str, Any] = {}
    for cfg in configs:
        if cfg is None:
            continue
        if not isinstance(cfg, Mapping):
            raise ConfigError(f"merge_many 收到非 mapping 参数: {type(cfg).__name__}")
        result = deep_merge(result, cfg)
    return result


# ---------------------------------------------------------------------------
# 加载 / 解析
# ---------------------------------------------------------------------------


def _ensure_yaml_available() -> None:
    if yaml is None:  # pragma: no cover
        raise ConfigError(
            "PyYAML 未安装，无法加载 YAML 配置。请执行 "
            "`pip install pyyaml` 或安装项目 requirements.txt。"
        )


def _parse_yaml_text(text: str, source: str) -> Dict[str, Any]:
    """解析 YAML 文本为 dict。空文件返回空 dict。"""
    _ensure_yaml_available()
    if not text.strip():
        return {}
    try:
        loaded = yaml.safe_load(text)  # type: ignore[union-attr]
    except yaml.YAMLError as exc:  # type: ignore[union-attr]
        raise ConfigError(f"YAML 解析失败 ({source}): {exc}") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, Mapping):
        raise ConfigError(
            f"YAML 顶层必须是 mapping ({source})，实际类型 {type(loaded).__name__}"
        )
    return dict(loaded)


def load_config(
    path: Optional[PathLike] = None,
    *,
    required: bool = False,
) -> Dict[str, Any]:
    """从 YAML 文件加载配置。

    Args:
        path: 自定义配置文件路径；为 None 时使用 ``config/default.yaml``。
        required: 为 True 时若文件不存在抛 ``ConfigError``；默认 False（缺失则
            返回空 dict，等同于「用户没有自定义」）。

    Returns:
        解析后的 dict（不与 DEFAULT_CONFIG 合并）。
    """
    cfg_path = get_config_path(path)
    if not cfg_path.exists():
        if required:
            raise ConfigError(f"配置文件不存在: {cfg_path}")
        return {}
    try:
        text = cfg_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"读取配置文件失败 {cfg_path}: {exc}") from exc
    return _parse_yaml_text(text, source=str(cfg_path))


def resolve_config(
    user_path: Optional[PathLike] = None,
    overrides: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """解析最终配置：DEFAULT_CONFIG → 用户 YAML → 命令行 overrides。

    Args:
        user_path: 用户自定义 YAML 路径（可选）。
        overrides: 命令行 / 调用方覆盖的键值（嵌套 dict 走 deep_merge）。

    Returns:
        深拷贝后的最终配置 dict。
    """
    user_cfg = load_config(user_path, required=False)
    merged = merge_many(DEFAULT_CONFIG, user_cfg)
    if overrides:
        if not isinstance(overrides, Mapping):
            raise ConfigError("overrides 必须是 mapping")
        merged = deep_merge(merged, overrides)
    return merged


def save_config(
    cfg: Mapping[str, Any],
    path: PathLike,
    *,
    overwrite: bool = True,
) -> Path:
    """把 dict 写成 YAML 文件，便于 `inspection-bank config init` 之类的
    初始化命令。返回写入的绝对路径。

    - 父目录不存在会自动创建
    - ``overwrite=False`` 时若文件已存在抛 ``ConfigError``
    """
    _ensure_yaml_available()
    out = Path(path).expanduser().resolve()
    if out.exists() and not overwrite:
        raise ConfigError(f"配置文件已存在，拒绝覆盖: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        text = yaml.safe_dump(  # type: ignore[union-attr]
            dict(cfg),
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )
    except yaml.YAMLError as exc:  # type: ignore[union-attr]
        raise ConfigError(f"YAML 序列化失败: {exc}") from exc
    out.write_text(text, encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# 路径解析
# ---------------------------------------------------------------------------


def resolve_path(value: str, *, base: Optional[Path] = None) -> Path:
    """把配置中的相对路径解析为绝对路径；绝对路径原样返回。

    便于在 ``distill`` / ``report`` 等子命令里用 ``config['paths']['x']`` 拿
    到可直接 ``open()`` / ``Path.mkdir()`` 的路径。
    """
    if not value:
        raise ConfigError("resolve_path 收到空路径")
    p = Path(value).expanduser()
    if p.is_absolute():
        return p
    root = base if base is not None else PROJECT_ROOT
    return (root / p).resolve()


# ---------------------------------------------------------------------------
# 便利函数
# ---------------------------------------------------------------------------


def config_diff(
    base: Mapping[str, Any],
    other: Mapping[str, Any],
    *,
    prefix: str = "",
) -> Dict[str, Any]:
    """返回 ``other`` 相对 ``base`` 的差异（只包含键值不同的叶子）。

    主要用于测试和调试，确认「用户 YAML 实际覆盖了哪些字段」。
    """
    diff: Dict[str, Any] = {}
    keys: Iterable[str] = set(base.keys()) | set(other.keys())
    for k in keys:
        full_key = f"{prefix}.{k}" if prefix else k
        if k not in base:
            diff[full_key] = other[k]
            continue
        if k not in other:
            diff[full_key] = "<removed>"
            continue
        b_val = base[k]
        o_val = other[k]
        if isinstance(b_val, Mapping) and isinstance(o_val, Mapping):
            sub = config_diff(b_val, o_val, prefix=full_key)
            if sub:
                diff.update(sub)
        elif b_val != o_val:
            diff[full_key] = o_val
    return diff

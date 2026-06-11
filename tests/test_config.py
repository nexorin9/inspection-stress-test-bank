"""utils/config.py 的单元测试。

覆盖：
- DEFAULT_CONFIG 内部一致性（关键字段存在、类型正确）
- deep_merge / merge_many：嵌套合并、覆盖、None 跳过
- load_config：缺失文件返回空 dict；存在文件解析为 dict；非法 YAML 抛错
- resolve_config：默认 + 用户 YAML + overrides 三层合并
- save_config：写盘 + 父目录创建 + 不覆盖保护
- resolve_path：相对路径基于 PROJECT_ROOT 解析；绝对路径原样返回
- config_diff：差异比较
- get_config_path：custom_path 与默认值切换
"""
from __future__ import annotations

import os
import sys
import textwrap
from pathlib import Path
from typing import Any, Dict

import pytest

# 让 src/ 在 import 路径里
HERE = Path(__file__).resolve()
PROJECT_ROOT = HERE.parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from inspection_bank.utils import config as cfg_mod  # noqa: E402
from inspection_bank.utils.config import (  # noqa: E402
    DEFAULT_CONFIG,
    ConfigError,
    PROJECT_ROOT,
    config_diff,
    deep_merge,
    get_config_path,
    load_config,
    merge_many,
    resolve_config,
    resolve_path,
    save_config,
)


# ---------------------------------------------------------------------------
# DEFAULT_CONFIG
# ---------------------------------------------------------------------------


class TestDefaultConfig:
    """检查出厂默认配置的内部一致性。"""

    def test_top_level_keys_present(self):
        for k in (
            "database",
            "llm",
            "distill",
            "collector",
            "paths",
            "dashboard",
            "drill",
            "logging",
        ):
            assert k in DEFAULT_CONFIG, f"DEFAULT_CONFIG 缺少 {k} 段"

    def test_database_section(self):
        db = DEFAULT_CONFIG["database"]
        assert isinstance(db, dict)
        assert db["path"].endswith(".db")
        assert isinstance(db["schema_version"], int)
        assert db["schema_version"] >= 1

    def test_llm_section(self):
        llm = DEFAULT_CONFIG["llm"]
        assert llm["mode"] in {"mock", "api"}
        assert isinstance(llm["temperature"], (int, float))
        assert 0 <= llm["temperature"] <= 2
        assert isinstance(llm["max_tokens"], int) and llm["max_tokens"] > 0
        assert llm["base_url"].startswith("http")

    def test_distill_section(self):
        d = DEFAULT_CONFIG["distill"]
        assert isinstance(d["top_n"], int) and d["top_n"] >= 1
        assert 0 <= d["confidence_threshold"] <= 1

    def test_collector_section(self):
        c = DEFAULT_CONFIG["collector"]
        assert c["only_local"] is True
        assert c["rate_limit_sec"] >= 0
        assert c["max_retries"] >= 0

    def test_paths_use_relative(self):
        for k, v in DEFAULT_CONFIG["paths"].items():
            assert isinstance(v, str) and v, f"paths.{k} 必须是非空字符串"
            assert not v.startswith("/"), f"paths.{k} 默认值不应为绝对路径"

    def test_default_config_is_isolated(self):
        """修改返回的 dict 不应影响 DEFAULT_CONFIG 本身（不应共享引用）。"""
        snapshot = {
            k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_CONFIG.items()
        }
        resolved = resolve_config()
        resolved["llm"]["mode"] = "api"
        assert DEFAULT_CONFIG["llm"]["mode"] == "mock"
        # 复原（防止测试副作用影响后续断言）
        DEFAULT_CONFIG.clear()
        DEFAULT_CONFIG.update(snapshot)


# ---------------------------------------------------------------------------
# deep_merge / merge_many
# ---------------------------------------------------------------------------


class TestDeepMerge:
    def test_simple_override(self):
        merged = deep_merge({"a": 1, "b": 2}, {"b": 99, "c": 3})
        assert merged == {"a": 1, "b": 99, "c": 3}

    def test_nested_merge(self):
        base = {"db": {"path": "a.db", "schema_version": 1}, "x": 1}
        over = {"db": {"path": "b.db"}, "y": 2}
        merged = deep_merge(base, over)
        assert merged == {"db": {"path": "b.db", "schema_version": 1}, "x": 1, "y": 2}

    def test_does_not_mutate_inputs(self):
        base = {"db": {"path": "a.db"}}
        over = {"db": {"path": "b.db"}}
        deep_merge(base, over)
        assert base == {"db": {"path": "a.db"}}, "base 不应被修改"
        assert over == {"db": {"path": "b.db"}}, "over 不应被修改"

    def test_value_type_change(self):
        # 标量覆盖标量
        merged = deep_merge({"a": 1}, {"a": "x"})
        assert merged["a"] == "x"
        # dict 覆盖 dict → 仍然深合并
        merged2 = deep_merge({"a": {"x": 1}}, {"a": {"y": 2}})
        assert merged2["a"] == {"x": 1, "y": 2}
        # list 覆盖 → 直接替换（不元素级合并）
        merged3 = deep_merge({"a": [1, 2]}, {"a": [3]})
        assert merged3["a"] == [3]

    def test_empty_overrides(self):
        base = {"a": 1, "b": {"x": 1}}
        assert deep_merge(base, {}) == base

    def test_empty_base(self):
        assert deep_merge({}, {"a": 1, "b": {"x": 1}}) == {"a": 1, "b": {"x": 1}}

    def test_invalid_input_raises(self):
        with pytest.raises(ConfigError):
            deep_merge("not a mapping", {})  # type: ignore[arg-type]
        with pytest.raises(ConfigError):
            deep_merge({}, [1, 2, 3])  # type: ignore[arg-type]

    def test_merge_many_skip_none(self):
        result = merge_many(None, {"a": 1}, None, {"a": 2, "b": 3})
        assert result == {"a": 2, "b": 3}

    def test_merge_many_invalid(self):
        with pytest.raises(ConfigError):
            merge_many({"a": 1}, "not mapping")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# get_config_path
# ---------------------------------------------------------------------------


class TestGetConfigPath:
    def test_default_path(self):
        p = get_config_path()
        assert p.name == "default.yaml"
        assert p.parent.name == "config"

    def test_custom_path_resolved(self, tmp_path):
        custom = tmp_path / "user.yaml"
        custom.write_text("a: 1", encoding="utf-8")
        p = get_config_path(custom)
        assert p == custom.resolve()


# ---------------------------------------------------------------------------
# load_config
# ---------------------------------------------------------------------------


class TestLoadConfig:
    def test_missing_default_returns_empty(self, monkeypatch):
        # 临时让默认路径不存在
        monkeypatch.setattr(cfg_mod, "DEFAULT_CONFIG_FILE", PROJECT_ROOT / "no_such.yaml")
        assert load_config() == {}

    def test_missing_required_raises(self, monkeypatch):
        monkeypatch.setattr(cfg_mod, "DEFAULT_CONFIG_FILE", PROJECT_ROOT / "no_such.yaml")
        with pytest.raises(ConfigError):
            load_config(required=True)

    def test_load_valid_yaml(self, tmp_path):
        f = tmp_path / "c.yaml"
        f.write_text(
            textwrap.dedent(
                """\
                llm:
                  mode: api
                  model: gpt-4o
                distill:
                  top_n: 5
                """
            ),
            encoding="utf-8",
        )
        loaded = load_config(f)
        assert loaded == {"llm": {"mode": "api", "model": "gpt-4o"}, "distill": {"top_n": 5}}

    def test_empty_file(self, tmp_path):
        f = tmp_path / "empty.yaml"
        f.write_text("", encoding="utf-8")
        assert load_config(f) == {}

    def test_invalid_yaml_raises(self, tmp_path):
        f = tmp_path / "bad.yaml"
        f.write_text("key: [unclosed", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(f)

    def test_top_level_not_mapping(self, tmp_path):
        f = tmp_path / "list.yaml"
        f.write_text("- a\n- b\n", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(f)


# ---------------------------------------------------------------------------
# resolve_config
# ---------------------------------------------------------------------------


class TestResolveConfig:
    def test_no_args_returns_default(self, monkeypatch):
        monkeypatch.setattr(cfg_mod, "DEFAULT_CONFIG_FILE", PROJECT_ROOT / "no_such.yaml")
        resolved = resolve_config()
        assert resolved["llm"]["mode"] == "mock"
        assert resolved["database"]["path"].endswith(".db")
        # 与 DEFAULT_CONFIG 内容一致
        assert resolved == deep_merge(DEFAULT_CONFIG, {})

    def test_user_yaml_overrides(self, tmp_path):
        f = tmp_path / "user.yaml"
        f.write_text(
            textwrap.dedent(
                """\
                llm:
                  mode: api
                  model: deepseek-chat
                """
            ),
            encoding="utf-8",
        )
        resolved = resolve_config(user_path=f)
        # 覆盖的字段变了
        assert resolved["llm"]["mode"] == "api"
        assert resolved["llm"]["model"] == "deepseek-chat"
        # 未覆盖的字段保持默认
        assert resolved["llm"]["temperature"] == DEFAULT_CONFIG["llm"]["temperature"]
        assert resolved["database"] == DEFAULT_CONFIG["database"]

    def test_cli_overrides_win(self, tmp_path):
        f = tmp_path / "user.yaml"
        f.write_text("llm:\n  mode: api\n  model: gpt-4o\n", encoding="utf-8")
        overrides = {"llm": {"mode": "mock", "max_tokens": 4096}}
        resolved = resolve_config(user_path=f, overrides=overrides)
        # CLI 覆盖优先级最高
        assert resolved["llm"]["mode"] == "mock"
        assert resolved["llm"]["max_tokens"] == 4096
        # 用户 YAML 仍然生效（没被 CLI 覆盖的）
        assert resolved["llm"]["model"] == "gpt-4o"

    def test_overrides_invalid_type(self):
        with pytest.raises(ConfigError):
            resolve_config(overrides="not mapping")  # type: ignore[arg-type]

    def test_does_not_mutate_default(self, tmp_path):
        f = tmp_path / "user.yaml"
        f.write_text("llm:\n  mode: api\n", encoding="utf-8")
        before = deep_merge(DEFAULT_CONFIG, {})
        resolve_config(user_path=f)
        assert DEFAULT_CONFIG == before


# ---------------------------------------------------------------------------
# save_config
# ---------------------------------------------------------------------------


class TestSaveConfig:
    def test_write_and_readback(self, tmp_path):
        out = tmp_path / "sub" / "out.yaml"
        cfg = {"a": 1, "b": {"x": [1, 2, 3]}}
        save_config(cfg, out)
        assert out.exists()
        loaded = load_config(out)
        assert loaded == cfg

    def test_creates_parent_dirs(self, tmp_path):
        out = tmp_path / "a" / "b" / "c" / "out.yaml"
        save_config({"k": "v"}, out)
        assert out.exists()

    def test_refuse_overwrite(self, tmp_path):
        out = tmp_path / "out.yaml"
        out.write_text("k: 1\n", encoding="utf-8")
        with pytest.raises(ConfigError):
            save_config({"k": 2}, out, overwrite=False)

    def test_overwrite_explicit(self, tmp_path):
        out = tmp_path / "out.yaml"
        out.write_text("k: 1\n", encoding="utf-8")
        save_config({"k": 2}, out, overwrite=True)
        assert load_config(out) == {"k": 2}


# ---------------------------------------------------------------------------
# resolve_path
# ---------------------------------------------------------------------------


class TestResolvePath:
    def test_relative_resolves_against_project_root(self):
        p = resolve_path("data/inspection_bank.db")
        assert p.is_absolute()
        assert p == (PROJECT_ROOT / "data" / "inspection_bank.db").resolve()

    def test_absolute_passthrough(self):
        # Windows 上 /tmp/ 不存在也无所谓，应当原样返回
        abs_path = "/abs/path/x.yaml" if os.name != "nt" else "C:/abs/path/x.yaml"
        p = resolve_path(abs_path)
        assert p.is_absolute()
        # 在 Windows 上 Path("/abs/path/x.yaml") 会被当成 "C:\abs\path\x.yaml"，
        # 因此只校验尾部名字
        assert p.name == "x.yaml"

    def test_empty_raises(self):
        with pytest.raises(ConfigError):
            resolve_path("")

    def test_custom_base(self, tmp_path):
        p = resolve_path("foo/bar.txt", base=tmp_path)
        assert p == (tmp_path / "foo" / "bar.txt").resolve()


# ---------------------------------------------------------------------------
# config_diff
# ---------------------------------------------------------------------------


class TestConfigDiff:
    def test_diff_scalar(self):
        diff = config_diff({"a": 1, "b": 2}, {"a": 1, "b": 3})
        assert diff == {"b": 3}

    def test_diff_nested(self):
        diff = config_diff(
            {"llm": {"mode": "mock", "model": "gpt-4o-mini"}},
            {"llm": {"mode": "api", "model": "gpt-4o-mini"}},
        )
        assert diff == {"llm.mode": "api"}

    def test_diff_added_key(self):
        diff = config_diff({"a": 1}, {"a": 1, "b": 2})
        assert diff == {"b": 2}

    def test_diff_removed_key(self):
        diff = config_diff({"a": 1, "b": 2}, {"a": 1})
        assert diff == {"b": "<removed>"}

    def test_diff_empty_when_equal(self):
        diff = config_diff({"a": 1, "b": {"x": 1}}, {"a": 1, "b": {"x": 1}})
        assert diff == {}


# ---------------------------------------------------------------------------
# 包导出
# ---------------------------------------------------------------------------


class TestPackageExports:
    def test_utils_package_reexports(self):
        from inspection_bank.utils import (  # noqa: F401
            DEFAULT_CONFIG,
            deep_merge,
            get_config_path,
            load_config,
            resolve_config,
            save_config,
        )
        assert DEFAULT_CONFIG is cfg_mod.DEFAULT_CONFIG
        assert load_config is cfg_mod.load_config

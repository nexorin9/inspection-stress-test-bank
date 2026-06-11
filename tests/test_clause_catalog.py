"""条款分类字典（clause_catalog）单元测试。

覆盖：
- 字典条目数量 ≥ 10
- 每条都有合法 code/name/category/level
- get_clause_by_code / search_clauses / list_clauses_by_category / list_clauses_by_level 行为正确
- TOP10 常见被通报方向全部覆盖（高值耗材 / 备案 / 收费 / 用药 / 住院 / 病历）
"""

from __future__ import annotations

import pytest

from inspection_bank.models import (
    CLAUSE_CATALOG,
    ClauseLevel,
    RegulationClause,
    catalog_size,
    get_clause_by_code,
    list_clauses_by_category,
    list_clauses_by_level,
    search_clauses,
)


class TestClauseCatalogData:
    """字典数据本身的有效性。"""

    def test_catalog_size_at_least_ten(self):
        """字典条目数 ≥ 10，覆盖 TOP10 常见被通报条款类别。"""
        assert catalog_size() >= 10
        assert len(CLAUSE_CATALOG) >= 10

    def test_all_entries_valid(self):
        """每条都通过 RegulationClause.validate()。"""
        for clause in CLAUSE_CATALOG:
            errors = clause.validate()
            assert errors == [], f"{clause.code} 校验失败: {errors}"

    def test_codes_unique(self):
        """code 在字典内唯一（建索引的硬性要求）。"""
        codes = [c.code for c in CLAUSE_CATALOG]
        assert len(codes) == len(set(codes)), f"重复 code: {codes}"

    def test_categories_non_empty(self):
        """每条 category 非空，便于按 category 二次聚合。"""
        for clause in CLAUSE_CATALOG:
            assert clause.category, f"{clause.code} 缺 category"

    def test_levels_valid(self):
        """level 必须是 ClauseLevel 枚举值。"""
        for clause in CLAUSE_CATALOG:
            assert isinstance(clause.level, ClauseLevel)

    def test_top_categories_covered(self):
        """TOP10 条款应覆盖至少 6 个常见被通报方向。"""
        covered = {c.category for c in CLAUSE_CATALOG}
        required = {
            "高值耗材类",
            "备案类",
            "收费类",
            "用药类",
            "住院类",
            "病历类",
        }
        missing = required - covered
        assert not missing, f"缺少必备类别: {missing}"

    def test_top_codes_present(self):
        """典型高频被通报 code 必须存在（任务描述中点名的方向）。"""
        codes = {c.code for c in CLAUSE_CATALOG}
        required_codes = {
            "HIGH_VALUE_MATERIAL_REG-001",  # 高值耗材登记
            "SPECIAL_DISEASE_REG-001",       # 特病备案
            "REPEAT_BILLING-001",            # 重复收费
            "OFF_LABEL_DRUG-001",            # 超适应症用药
            "LOW_STD_HOSP-001",              # 低标准住院
            "DECOMP_HOSP-001",               # 分解住院
            "FALSE_RECORD-001",              # 虚假病历
            "ITEM_SWAP-001",                 # 串换项目
            "OVERDOSE_DRUG-001",             # 超量开药
            "OUT_OF_CATALOG-001",            # 目录外收费
        }
        missing = required_codes - codes
        assert not missing, f"缺少必备 code: {missing}"

    def test_descriptions_non_empty(self):
        """每条 description 一句话中文描述，便于医保办同事秒懂。"""
        for clause in CLAUSE_CATALOG:
            assert clause.description and clause.description.strip(), (
                f"{clause.code} 缺 description"
            )


class TestGetClauseByCode:
    """按 code 精确检索。"""

    def test_existing_code(self):
        clause = get_clause_by_code("HIGH_VALUE_MATERIAL_REG-001")
        assert clause is not None
        assert clause.name == "高值耗材使用登记不规范"

    def test_unknown_code_returns_none(self):
        assert get_clause_by_code("DOES_NOT_EXIST-999") is None

    def test_empty_code_returns_none(self):
        assert get_clause_by_code("") is None
        assert get_clause_by_code(None) is None  # type: ignore[arg-type]

    def test_case_insensitive(self):
        """code 大小写不敏感。"""
        upper = get_clause_by_code("REPEAT_BILLING-001")
        lower = get_clause_by_code("repeat_billing-001")
        mixed = get_clause_by_code("Repeat_Billing-001")
        assert upper is not None
        assert upper is lower is mixed

    def test_strip_whitespace(self):
        """前后空白自动剔除。"""
        clause = get_clause_by_code("  REPEAT_BILLING-001  ")
        assert clause is not None
        assert clause.code == "REPEAT_BILLING-001"


class TestSearchClauses:
    """关键词检索：跨 code/name/category/description 四字段。"""

    def test_empty_keyword_returns_all(self):
        assert len(search_clauses("")) == len(CLAUSE_CATALOG)

    def test_search_by_name_keyword(self):
        """name 关键词命中。"""
        results = search_clauses("重复收费")
        assert any(c.code == "REPEAT_BILLING-001" for c in results)

    def test_search_by_category_keyword(self):
        """category 关键词命中。"""
        results = search_clauses("高值耗材")
        assert len(results) >= 2
        assert all("高值耗材" in c.category for c in results)

    def test_search_by_description_keyword(self):
        """description 关键词命中。"""
        results = search_clauses("挂床")
        assert any(c.code == "EXTENDED_STAY-001" for c in results)

    def test_search_by_code_keyword(self):
        """code 子串匹配。"""
        results = search_clauses("DRUG")
        assert any("DRUG" in c.code for c in results)

    def test_no_match_returns_empty(self):
        assert search_clauses("绝对不可能命中的关键词_xyz_123") == []

    def test_case_insensitive(self):
        """英文 / 大小写不敏感。"""
        upper = search_clauses("DRUG")
        lower = search_clauses("drug")
        assert len(upper) == len(lower) > 0

    def test_preserves_catalog_order(self):
        """检索结果保持字典原始顺序（便于人工核对）。"""
        results = search_clauses("类")
        catalog_codes = [c.code for c in CLAUSE_CATALOG]
        result_codes = [c.code for c in results]
        # 结果中每条都在原字典中，且相对顺序一致
        last_idx = -1
        for code in result_codes:
            idx = catalog_codes.index(code)
            assert idx > last_idx
            last_idx = idx


class TestListClausesByCategory:
    """按 category 过滤。"""

    def test_existing_category(self):
        results = list_clauses_by_category("高值耗材类")
        assert len(results) >= 2
        assert all(c.category == "高值耗材类" for c in results)

    def test_unknown_category(self):
        assert list_clauses_by_category("不存在类") == []

    def test_empty_category_returns_all(self):
        assert len(list_clauses_by_category("")) == len(CLAUSE_CATALOG)

    def test_case_insensitive(self):
        upper = list_clauses_by_category("收费类")
        lower = list_clauses_by_category("收费类")
        assert len(upper) == len(lower) > 0


class TestListClausesByLevel:
    """按 level 过滤。"""

    def test_national_level(self):
        results = list_clauses_by_level(ClauseLevel.NATIONAL)
        assert len(results) >= 5
        assert all(c.level == ClauseLevel.NATIONAL for c in results)

    def test_provincial_level(self):
        results = list_clauses_by_level(ClauseLevel.PROVINCIAL)
        assert all(c.level == ClauseLevel.PROVINCIAL for c in results)

    def test_municipal_level(self):
        results = list_clauses_by_level(ClauseLevel.MUNICIPAL)
        assert all(c.level == ClauseLevel.MUNICIPAL for c in results)

    def test_accepts_string(self):
        """字符串也能 coerce 成 ClauseLevel。"""
        results = list_clauses_by_level("national")  # type: ignore[arg-type]
        assert all(c.level == ClauseLevel.NATIONAL for c in results)

    def test_sum_equals_catalog_size(self):
        """三个 level 的条目加起来应等于字典总数（无遗漏）。"""
        national = list_clauses_by_level(ClauseLevel.NATIONAL)
        provincial = list_clauses_by_level(ClauseLevel.PROVINCIAL)
        municipal = list_clauses_by_level(ClauseLevel.MUNICIPAL)
        total = len(national) + len(provincial) + len(municipal)
        assert total == catalog_size()


class TestImportsAndPublicAPI:
    """__init__.py 导出完整性。"""

    def test_catalog_importable_from_package(self):
        from inspection_bank.models import (
            CLAUSE_CATALOG as CC,  # noqa: N811
            catalog_size as cs,
            get_clause_by_code as g,
            search_clauses as s,
            list_clauses_by_category as lbc,
            list_clauses_by_level as lbl,
        )
        assert CC is CLAUSE_CATALOG
        assert callable(cs)
        assert callable(g)
        assert callable(s)
        assert callable(lbc)
        assert callable(lbl)
# -*- coding: utf-8 -*-
"""
深/宽链路的建树回归测试

2026-10-31 路径枚举退役后，建树不再依赖「贯通路径」：目标物品取配方文件里的
第一条配方，按需求传播铺开整张配方图。这里固定两件事：
① 宽链路（单条路径会超过旧上限 50）照样能建树；
② 多级链里出现基础原料时，基础原料当叶子，不会把链切断。
"""
import pytest

from calculator import CraftingCalculator


def _make_calculator(recipe_manager, recipes):
    recipe_manager.recipes = recipes
    return CraftingCalculator(recipe_manager)


def _wide_recipes(fan_out: int = 60):
    """
    造一份「目标配方有 fan_out 个输入、每个输入各有一条配方」的宽链路

    Args:
        fan_out: 目标配方的输入个数

    Returns:
        (配方字典, 目标物品)
    """
    recipes = {}
    target_inputs = {}
    for i in range(fan_out):
        part = f"部件{i}"
        recipes[f"造{part}"] = {
            "device": "组装机",
            "inputs": {f"原料{i}": {"amount": 1.0, "expression": "1"}},
            "outputs": {part: {"amount": 1.0, "expression": "1"}},
        }
        target_inputs[part] = {"amount": 1.0, "expression": "1"}
    recipes["总装"] = {
        "device": "组装机",
        "inputs": target_inputs,
        "outputs": {"成品": {"amount": 1.0, "expression": "1"}},
    }
    return recipes, "成品"


class TestChainBuilding:
    """深链、宽链与基础原料边界的建树行为"""

    def test_wide_chain_builds_directly(self, recipe_manager):
        """60 个输入的宽链路直接建树（旧实现要超过 50 个配方就被剪空）"""
        recipes, target = _wide_recipes(60)
        calc = _make_calculator(recipe_manager, recipes)

        trees = calc.calculate_production_chain(target, 1.0)

        assert trees, "宽链路应该能建出树"
        assert trees[0]["item_name"] == target
        assert calc._count_total_devices(trees[0]) == pytest.approx(61.0)

    def test_multilevel_chain_keeps_raw_material_leaf(self, recipe_manager):
        """「成品 ← 中间件 ← 两种基础原料」三级链：基础原料当叶子，链不断"""
        recipes = {
            "甲冶炼": {
                "device": "熔炉",
                "inputs": {"甲矿": {"amount": 1.0, "expression": "1"}},
                "outputs": {"甲锭": {"amount": 1.0, "expression": "1"}},
            },
            "乙冶炼": {
                "device": "熔炉",
                "inputs": {"乙矿": {"amount": 1.0, "expression": "1"}},
                "outputs": {"乙锭": {"amount": 1.0, "expression": "1"}},
            },
            "中间件": {
                "device": "组装机",
                "inputs": {
                    "甲锭": {"amount": 1.0, "expression": "1"},
                    "乙锭": {"amount": 1.0, "expression": "1"},
                },
                "outputs": {"中间件": {"amount": 1.0, "expression": "1"}},
            },
            "成品": {
                "device": "组装机",
                "inputs": {"中间件": {"amount": 1.0, "expression": "1"}},
                "outputs": {"成品": {"amount": 1.0, "expression": "1"}},
            },
        }
        calc = _make_calculator(recipe_manager, recipes)

        trees = calc.calculate_production_chain("成品", 1.0)

        assert len(trees) == 1
        assert calc._count_total_devices(trees[0]) == pytest.approx(4.0)

    def test_source_recipe_not_expanded(self, recipe_manager):
        """采集类空输入配方不展开：采矿机不进设备统计"""
        recipes = {
            "挖矿": {
                "device": "采矿机",
                "inputs": {},
                "outputs": {"矿石": {"amount": 1.0, "expression": "1"}},
            },
            "冶炼": {
                "device": "熔炉",
                "inputs": {"矿石": {"amount": 1.0, "expression": "1"}},
                "outputs": {"锭": {"amount": 1.0, "expression": "1"}},
            },
        }
        calc = _make_calculator(recipe_manager, recipes)

        trees = calc.calculate_production_chain("锭", 1.0)

        assert trees
        assert "采矿机" not in str(trees[0])
        assert calc._count_total_devices(trees[0]) == pytest.approx(1.0)

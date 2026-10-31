# -*- coding: utf-8 -*-
"""
深/宽链路的兜底路径回归测试

`_combine_paths` 的 max_path_length 是给替代路径用的，但它同时会剪掉「链路本身
就比上限长」的组合路径（DSP 的 universe-matrix：五条矩阵加起来 90 多个配方）。
2026-10-31 起这种情况退回「每个物品取第一条配方」的贪心链，至少能出树。
"""
import pytest

from calculator import CraftingCalculator


def _make_calculator(recipe_manager, recipes):
    recipe_manager.recipes = recipes
    return CraftingCalculator(recipe_manager)


def _wide_recipes(fan_out: int = 60):
    """
    造一份「目标配方有 fan_out 个输入、每个输入各有一条配方」的宽链路

    单条路径长度 = 1 + fan_out，超过 max_path_length（50），组合阶段会被全剪掉。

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


class TestGreedyPathFallback:
    """路径组合被剪空时的兜底行为"""

    def test_wide_chain_falls_back_to_greedy_path(self, recipe_manager):
        """宽链路算不出组合路径，但仍要建出树"""
        recipes, target = _wide_recipes(60)
        calc = _make_calculator(recipe_manager, recipes)

        assert calc.find_production_paths(target) == []

        trees = calc.calculate_production_chain(target, 1.0)

        assert trees, "宽链路应该有兜底路径"
        assert trees[0]["item_name"] == target
        assert calc._count_total_devices(trees[0]) == pytest.approx(61.0)

    def test_greedy_path_ignores_source_recipes(self, recipe_manager):
        """贪心链把采集类配方当原料边界，不会把采矿机挂进树里"""
        recipes, target = _wide_recipes(60)
        recipes["挖原料0"] = {
            "device": "采矿机",
            "inputs": {},
            "outputs": {"原料0": {"amount": 1.0, "expression": "1"}},
        }
        calc = _make_calculator(recipe_manager, recipes)

        chain = calc._greedy_path("成品")

        assert chain[0]["device"] == "组装机"
        assert all(recipe.get("inputs") for recipe in chain)

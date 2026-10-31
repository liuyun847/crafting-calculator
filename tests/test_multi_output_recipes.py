# -*- coding: utf-8 -*-
"""
多输出配方（一个配方同时产多种物品）的物料平衡回归测试

2026-10-31 起物料平衡按「配方块」记账：同一配方的多个产物节点共用一套机器，
配方里的每个产物都记产量、每个输入都记需求。这里固定三件事：
次要产物要进剩余副产物、两个产物都要用时机器只算一套、共用中间件的需求要累加。
"""
import pytest

from calculator import CraftingCalculator


MAKE_AB = {
    "make_ab": {
        "device": "组装机",
        "inputs": {"矿": {"amount": 1.0, "expression": "1"}},
        "outputs": {
            "物品a": {"amount": 1.0, "expression": "1"},
            "物品b": {"amount": 2.0, "expression": "2"},
        },
    }
}


def _build(recipe_manager, recipes, target, rate=1.0):
    """
    用给定配方跑一遍主路径并建树

    Args:
        recipe_manager: 配方管理器 fixture
        recipes: 配方字典
        target: 目标物品
        rate: 目标速度（个/秒）

    Returns:
        (计算器, 合成树根节点)
    """
    recipe_manager.recipes = recipes
    calc = CraftingCalculator(recipe_manager)
    recipe = calc.first_recipe(target)
    assert recipe is not None, f"{target} 没有可用配方"
    root = calc.build_aggregated_tree(target, rate, recipe)
    assert root is not None
    return calc, root


class TestMultiOutputAccounting:
    """多输出配方在三张表（副产物、设备、原料）上的口径"""

    def test_secondary_output_reported_as_byproduct(self, recipe_manager):
        """只用到 a 时，b 必须出现在剩余副产物里"""
        recipes = dict(MAKE_AB)
        recipes["use_a"] = {
            "device": "组装机",
            "inputs": {"物品a": {"amount": 1.0, "expression": "1"}},
            "outputs": {"成品": {"amount": 1.0, "expression": "1"}},
        }

        calc, root = _build(recipe_manager, recipes, "成品")

        assert calc.get_byproducts(root) == pytest.approx({"物品b": 2.0})
        assert calc.get_device_stats(root) == pytest.approx({"组装机": 2.0})
        assert calc.get_raw_materials(root) == pytest.approx({"矿": 1.0})

    def test_both_outputs_share_one_machine_set(self, recipe_manager):
        """a、b 都要用时，make_ab 只有一套机器：设备 2 台、矿 1/s"""
        recipes = dict(MAKE_AB)
        recipes["both"] = {
            "device": "组装机",
            "inputs": {
                "物品a": {"amount": 1.0, "expression": "1"},
                "物品b": {"amount": 2.0, "expression": "2"},
            },
            "outputs": {"成品": {"amount": 1.0, "expression": "1"}},
        }

        calc, root = _build(recipe_manager, recipes, "成品")

        assert calc.get_device_stats(root) == pytest.approx({"组装机": 2.0})
        assert calc.get_raw_materials(root) == pytest.approx({"矿": 1.0})
        assert calc.get_byproducts(root) == {}

    def test_shared_intermediate_demand_accumulates(self, recipe_manager):
        """同一中间件被两个上游共用时，需求要累加，不能被算成副产物"""
        recipes = {
            "中间件": {
                "device": "熔炉",
                "inputs": {"矿": {"amount": 1.0, "expression": "1"}},
                "outputs": {"中间件": {"amount": 1.0, "expression": "1"}},
            },
            "左件": {
                "device": "组装机",
                "inputs": {"中间件": {"amount": 1.0, "expression": "1"}},
                "outputs": {"左件": {"amount": 1.0, "expression": "1"}},
            },
            "右件": {
                "device": "组装机",
                "inputs": {"中间件": {"amount": 2.0, "expression": "2"}},
                "outputs": {"右件": {"amount": 1.0, "expression": "1"}},
            },
            "成品": {
                "device": "组装机",
                "inputs": {
                    "左件": {"amount": 1.0, "expression": "1"},
                    "右件": {"amount": 1.0, "expression": "1"},
                },
                "outputs": {"成品": {"amount": 1.0, "expression": "1"}},
            },
        }

        calc, root = _build(recipe_manager, recipes, "成品")

        # 中间件需求 1 + 2 = 3/秒 → 3 台熔炉，矿 3/秒，没有富余
        assert calc.get_device_stats(root)["熔炉"] == pytest.approx(3.0)
        assert calc.get_raw_materials(root) == pytest.approx({"矿": 3.0})
        assert calc.get_byproducts(root) == {}

    def test_total_devices_not_double_counted(self, recipe_manager):
        """树的总设备数与设备统计一致：多输出配方只算一套"""
        recipes = dict(MAKE_AB)
        recipes["both"] = {
            "device": "组装机",
            "inputs": {
                "物品a": {"amount": 1.0, "expression": "1"},
                "物品b": {"amount": 2.0, "expression": "2"},
            },
            "outputs": {"成品": {"amount": 1.0, "expression": "1"}},
        }

        calc, root = _build(recipe_manager, recipes, "成品")
        tree_dict = root.to_dict()

        assert calc._count_total_devices(tree_dict) == pytest.approx(2.0)

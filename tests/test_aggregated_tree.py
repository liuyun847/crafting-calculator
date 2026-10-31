# -*- coding: utf-8 -*-
"""
需求传播建树（build_aggregated_tree）的回归测试

2026-10-26 起合成树不再按「路径序列」逐层展开，而是每个物品一个节点、
设备数按累积需求算。这里固定三件事：共享中间件不重复计设备、成环不会爆栈、
替代路径按物品名挂在树上且不受路径截断影响。
"""
import pytest

from calculator import CraftingCalculator
from crafting_node import CraftingNode


def _make_calculator(recipe_manager, recipes):
    recipe_manager.recipes = recipes
    return CraftingCalculator(recipe_manager)


def _dump(node, indent=0, lines=None):
    """把树拍平成 [(缩进, 物品, 需求)]，方便断言结构"""
    if lines is None:
        lines = []
    lines.append((indent, node.item_name, round(node.amount, 6)))
    for child in node.children:
        _dump(child, indent + 1, lines)
    return lines


DIAMOND_RECIPES = {
    "铜冶炼": {
        "device": "熔炉",
        "inputs": {"铜矿": {"amount": 1.0, "expression": "1"}},
        "outputs": {"铜锭": {"amount": 1.0, "expression": "1"}},
    },
    "部件甲": {
        "device": "组装机",
        "inputs": {"铜锭": {"amount": 2.0, "expression": "2"}},
        "outputs": {"部件甲": {"amount": 1.0, "expression": "1"}},
    },
    "部件乙": {
        "device": "组装机",
        "inputs": {"铜锭": {"amount": 1.0, "expression": "1"}},
        "outputs": {"部件乙": {"amount": 1.0, "expression": "1"}},
    },
    "成品": {
        "device": "组装机",
        "inputs": {
            "部件甲": {"amount": 1.0, "expression": "1"},
            "部件乙": {"amount": 1.0, "expression": "1"},
        },
        "outputs": {"成品": {"amount": 1.0, "expression": "1"}},
    },
}


class TestSharedIntermediate:
    """菱形依赖：两个上游都要铜锭"""

    def test_shared_item_has_single_node_with_summed_demand(self, recipe_manager):
        calc = _make_calculator(recipe_manager, DIAMOND_RECIPES)
        tree = calc.calculate_production_chain("成品", 1.0)[0]

        copper = []

        def collect(node):
            if node["item_name"] == "铜锭":
                copper.append(node)
            for child in node.get("children", []):
                collect(child)

        collect(tree)
        # 部件甲要 2/s、部件乙要 1/s，合计 3/s；树里只有一个铜锭节点
        assert len(copper) == 1
        assert copper[0]["amount"] == pytest.approx(3.0)
        assert copper[0]["device_count"] == pytest.approx(3.0)

    def test_shared_input_recorded_on_both_parents(self, recipe_manager):
        """两个上游的 inputs 里都要有铜锭，否则物料统计会漏算"""
        calc = _make_calculator(recipe_manager, DIAMOND_RECIPES)
        root = calc.build_aggregated_tree(
            "成品", 1.0, calc.recipe_manager.get_recipe("成品")
        )

        part_a = _find(root, "部件甲")
        part_b = _find(root, "部件乙")
        assert part_a.inputs["铜锭"] == pytest.approx(2.0)
        assert part_b.inputs["铜锭"] == pytest.approx(1.0)
        copper = _find(root, "铜锭")
        assert copper.amount == pytest.approx(3.0)
        # 节点只挂在其中一个上游下（另一个只记用量），不会重复计设备
        owners = [p.item_name for p in (part_a, part_b) if copper in p.children]
        assert len(owners) == 1

    def test_total_devices_not_double_counted(self, recipe_manager):
        calc = _make_calculator(recipe_manager, DIAMOND_RECIPES)
        tree = calc.calculate_production_chain("成品", 1.0)[0]
        # 成品 1 + 部件甲 1 + 部件乙 1 + 铜锭 3 + 铜矿 0 = 6（旧实现会按路径重复算）
        assert calc._count_total_devices(tree) == pytest.approx(6.0)

    def test_raw_material_aggregated(self, recipe_manager):
        calc = _make_calculator(recipe_manager, DIAMOND_RECIPES)
        tree = calc.calculate_production_chain("成品", 1.0)[0]
        node = _to_node(tree)
        raw = calc.get_raw_materials(node)
        assert raw["铜矿"] == pytest.approx(3.0)
        assert calc.get_unbalanced_items(node) == {}


class TestCycles:
    """成环不会把父子互指、也不会无限递归"""

    def test_mutual_recursion_does_not_recurse_forever(self, recipe_manager):
        recipes = {
            "甲制乙": {
                "device": "反应釜",
                "inputs": {"甲": {"amount": 1.0, "expression": "1"}},
                "outputs": {"乙": {"amount": 1.0, "expression": "1"}},
            },
            "乙制甲": {
                "device": "反应釜",
                "inputs": {"乙": {"amount": 1.0, "expression": "1"}},
                "outputs": {"甲": {"amount": 1.0, "expression": "1"}},
            },
            "消耗甲": {
                "device": "组装机",
                "inputs": {"甲": {"amount": 1.0, "expression": "1"}},
                "outputs": {"成品": {"amount": 1.0, "expression": "1"}},
            },
        }
        calc = _make_calculator(recipe_manager, recipes)
        tree = calc.calculate_production_chain("成品", 1.0)

        assert tree
        # 序列化本身就会触发递归，能返回就说明没有父子互指
        assert tree[0]["item_name"] == "成品"

    def test_self_recipe_terminates(self, recipe_manager):
        recipes = {
            "自增": {
                "device": "反应釜",
                "inputs": {"甲": {"amount": 1.0, "expression": "1"}},
                "outputs": {"甲": {"amount": 2.0, "expression": "2"}},
            },
        }
        calc = _make_calculator(recipe_manager, recipes)
        calc.calculate_production_chain("甲", 1.0)


class TestPathLimit:
    """多配方物品不再把路径组合乘到几十万"""

    def test_candidate_paths_capped(self, recipe_manager):
        recipes = {}
        # 5 个中间件，每个 4 条配方：全组合是 4^5 = 1024，上限设成 100 时应截断
        for i in range(5):
            for variant in range(4):
                recipes[f"中间{i}-{variant}"] = {
                    "device": "设备",
                    "inputs": {f"矿{i}": {"amount": 1.0, "expression": "1"}},
                    "outputs": {f"中间{i}": {"amount": 1.0, "expression": "1"}},
                }
        recipes["成品"] = {
            "device": "设备",
            "inputs": {
                f"中间{i}": {"amount": 1.0, "expression": "1"} for i in range(5)
            },
            "outputs": {"成品": {"amount": 1.0, "expression": "1"}},
        }
        calc = _make_calculator(recipe_manager, recipes)
        calc.max_route_candidates = 100

        paths = calc.find_production_paths("成品")

        assert 0 < len(paths) <= 100

    def test_default_limit_keeps_normal_recipes_intact(self, calculator):
        paths = calculator.find_production_paths("铁锭")

        assert len(paths) >= 1
        assert len(paths) <= calculator.max_route_candidates


class TestAlternatives:
    """替代路径按物品名挂在树上"""

    def test_alternative_marked_on_recipe_node(self, recipe_manager):
        # 给铜锭再加一条配方，值不值得用另说，能选出来即可
        recipes = dict(DIAMOND_RECIPES)
        recipes["铜冶炼(矿渣)"] = {
            "device": "熔炉",
            "inputs": {"矿渣": {"amount": 1.0, "expression": "1"}},
            "outputs": {"铜锭": {"amount": 1.0, "expression": "1"}},
        }
        calc = _make_calculator(recipe_manager, recipes)

        tree = calc.calculate_production_chain("成品", 1.0)[0]

        def find(node, name):
            if node["item_name"] == name:
                return node
            for child in node.get("children", []):
                hit = find(child, name)
                if hit:
                    return hit
            return None

        copper = find(tree, "铜锭")
        assert copper["path_info"]["alternative_count"] == 1
        assert copper["alternative_paths"][0][0]["item_name"] == "铜锭"

    def test_single_recipe_item_has_no_alternative(self, recipe_manager):
        calc = _make_calculator(recipe_manager, DIAMOND_RECIPES)
        tree = calc.calculate_production_chain("成品", 1.0)[0]

        def collect(node, out):
            out.append((node["item_name"], node["path_info"]["alternative_count"]))
            for child in node.get("children", []):
                collect(child, out)

        marks = []
        collect(tree, marks)
        assert all(count == 0 for _, count in marks)


def _find(node, name):
    if node.item_name == name:
        return node
    for child in node.children:
        hit = _find(child, name)
        if hit is not None:
            return hit
    return None


def _to_node(tree_dict):
    node = CraftingNode(tree_dict["item_name"], tree_dict["amount"])
    node.device_count = tree_dict["device_count"]
    node.recipe = tree_dict.get("recipe") or None
    for child in tree_dict.get("children", []):
        node.children.append(_to_node(child))
    return node

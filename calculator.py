"""
计算引擎主模块（CraftingCalculator）

负责合成树构建、设备数量计算和基础原料/设备统计。
相关类已拆分为独立模块：
- CraftingNode      → crafting_node.py（合成树节点）
- RecipeAnalyzer    → recipe_analyzer.py（配方分析）
- ByproductPool     → byproduct_pool.py（副产品池）
"""

from typing import Dict, List, Any, Optional, Set, Tuple
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from data_manager import RecipeManager
from crafting_node import CraftingNode
from recipe_analyzer import RecipeAnalyzer
from shared.utils import (
    flatten_tree,
    format_device_count,
)


class CraftingCalculator:
    """
    合成计算器，负责构建合成树和计算设备数量

    支持路径对比功能，可以识别和标记多条生产路径。
    """

    def __init__(self, recipe_manager: RecipeManager):
        """
        初始化合成计算器

        Args:
            recipe_manager: 配方管理器实例
        """
        self.recipe_manager = recipe_manager
        self.recipes = recipe_manager.get_all_recipes()
        self.recipe_analyzer = RecipeAnalyzer()  # 净产出/催化剂判定

    def clear_cache(self) -> None:
        """
        清除所有缓存的计算结果

        在配方数据发生变化后调用此方法，以确保获取最新的计算结果。
        同时更新内部的 recipes 引用，确保后续计算使用最新的配方数据。
        """
        self._item_exists.cache_clear()
        # 更新 recipes 引用，确保使用最新的配方数据
        self.recipes = self.recipe_manager.get_all_recipes()

    # 单次计算允许的最长墙钟时间（秒），超时按「算不完」处理并返回空结果
    calculate_timeout_seconds: float = 30.0
    # 是否把「采矿/抽水」这类空输入配方展开成生产节点（默认否，见 _pick_recipe_for_item）
    auto_expand_source_recipes: bool = False

    def calculate_production_chain(
        self, target_item: str, target_rate: float
    ) -> List[Dict[str, Any]]:
        """
        计算生产链

        目标物品取配方文件里的第一条配方当主线，按「需求传播」建一棵聚合树。
        单次计算受 calculate_timeout_seconds 限制，超时或爆内存返回空列表。

        Args:
            target_item: 目标产物名称
            target_rate: 目标生产速度（个/秒）

        Returns:
            单元素列表 [主路径的合成树字典]；算不出来时返回空列表
        """
        if not self._item_exists(target_item):
            return []
        try:
            return self._calculate_with_timeout(target_item, target_rate)
        except FutureTimeout:
            return []
        except MemoryError:
            self.clear_cache()
            return []

    def _calculate_with_timeout(
        self, target_item: str, target_rate: float
    ) -> List[Dict[str, Any]]:
        """
        在限定时间内算一遍生产链

        Args:
            target_item: 目标产物名称
            target_rate: 目标生产速度（个/秒）

        Returns:
            合成树列表（可能为空）

        Raises:
            FutureTimeout: 超过 calculate_timeout_seconds 仍未算完
        """
        # 单独线程执行，保证超时后主线程能继续；线程本身是守护线程
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                self._calculate_production_chain_core, target_item, target_rate
            )
            return future.result(timeout=self.calculate_timeout_seconds)

    def _calculate_production_chain_core(
        self, target_item: str, target_rate: float
    ) -> List[Dict[str, Any]]:
        """
        建主路径的合成树并挂上替代路径（不含超时控制）

        Args:
            target_item: 目标产物名称
            target_rate: 目标生产速度（个/秒）

        Returns:
            合成树列表（算不出来时为空）
        """
        root_recipe = self._pick_recipe_for_item(target_item)
        if root_recipe is None:
            return []
        root = self.build_aggregated_tree(target_item, target_rate, root_recipe)
        if root is None:
            return []

        # 替代路径按物品名挂回树上：聚合树里一个物品只有一个节点，恰好适合按名字对齐
        candidates = self._alternatives_by_item(target_rate, root)

        def attach(node: CraftingNode) -> None:
            node.alternative_paths = candidates.get(node.item_name, [])
            for child in node.children:
                attach(child)

        attach(root)
        self._mark_path_info(root)
        return [root.to_dict()]

    def first_recipe(self, item_name: str) -> Optional[Dict[str, Any]]:
        """
        取该物品在配方文件里的第一条配方（不管是不是采集类配方）

        Args:
            item_name: 物品名称

        Returns:
            配方字典；该物品没有任何配方时返回 None
        """
        candidates = self.recipe_manager.search_recipes_by_item(
            item_name, search_inputs=False, search_outputs=True
        )
        return candidates[0] if candidates else None

    def _alternatives_by_item(
        self,
        target_rate: float,
        root: CraftingNode,
    ) -> Dict[str, List[List[CraftingNode]]]:
        """
        为树里每个物品找出「同一物品的另一种配方」候选子树

        做法：遍历带配方的节点，对该物品的其它配方各建一棵小树（配方图再往下的
        中间件仍按配方文件里的第一条配方），按配方去重。不依赖路径枚举，所以
        不受路径长度/条数上限的影响（2026-10-31 路径枚举退役后改成这样）。

        Args:
            target_rate: 目标生产速度（个/秒）
            root: 主路径的合成树根节点

        Returns:
            {物品名称: [候选子树列表]}，没有替代写法的物品不在字典里
        """
        result: Dict[str, List[List[CraftingNode]]] = {}

        def visit(node: CraftingNode) -> None:
            if node.recipe:
                for candidate in self.recipe_manager.search_recipes_by_item(
                    node.item_name, search_inputs=False, search_outputs=True
                ):
                    if candidate is node.recipe:
                        continue
                    sub_root = self.build_aggregated_tree(
                        node.item_name, target_rate, candidate
                    )
                    if sub_root is None:
                        continue
                    result.setdefault(node.item_name, []).append(
                        self._flatten_tree_to_path(sub_root)
                    )
            for child in node.children:
                visit(child)

        visit(root)
        return result

    @lru_cache(maxsize=256)
    def _item_exists(self, item_name: str) -> bool:
        """
        检查物品是否存在于任何配方的输入或输出中（已缓存）

        Args:
            item_name: 物品名称

        Returns:
            如果物品存在于任何配方中返回True
        """
        # 每次调用都获取最新配方，确保缓存时数据是最新的
        recipes = self.recipe_manager.get_all_recipes()
        for recipe in recipes.values():
            # 检查输入物品
            for input_item in recipe.get("inputs", {}).keys():
                if input_item.strip() == item_name:
                    return True
            # 检查输出物品
            for output_item in recipe.get("outputs", {}).keys():
                if output_item.strip() == item_name:
                    return True
        return False

    def build_aggregated_tree(
        self, target_item: str, target_rate: float, root_recipe: Optional[Dict[str, Any]]
    ) -> Optional[CraftingNode]:
        """
        按「需求传播」构建合成树（每个物品只出现一次，设备数即该物品所需总产能）

        做法照 AE2-VM 的 applyAggregation：先从目标物品出发把配方图铺开，
        边表示「父配方每次合成要消耗多少子物品」；再沿图把需求传播下去、
        累加到每个物品上；最后每个物品只建一个节点，设备数 = 总需求 / 单台产出。

        每个物品只有一个节点，共享中间件不会重复计设备；多输出配方的多个产物
        共用同一套机器（见 _collect_recipe_blocks）。

        Args:
            target_item: 目标产物名称
            target_rate: 目标生产速度（个/秒）
            root_recipe: 目标物品选定的配方（决定它用哪条产线）

        Returns:
            合成树的根节点（设备数为 None 标记的展开中节点会被收尾成加法）
        """
        if root_recipe is None:
            # 目标物品没有配方：整棵树只有一个原料节点
            return CraftingNode(target_item, target_rate)

        # 物品 -> 该物品选定的配方（最先被铺开时确定，之后不再改）
        chosen: Dict[str, Dict[str, Any]] = {target_item: root_recipe}
        # 父配方身份 -> {子物品: 每次合成消耗量}
        edges: Dict[int, Dict[str, float]] = {
            id(root_recipe): self._per_craft_inputs(root_recipe)
        }

        # 第一趟：广度优先铺开配方图，同时判断哪些物品是可规划的中间件
        queue: List[Tuple[str, Dict[str, Any]]] = [(target_item, root_recipe)]
        visiting: Set[str] = {target_item}
        while queue:
            item, recipe = queue.pop(0)
            for child_item in recipe.get("inputs") or {}:
                if child_item in chosen or child_item in visiting:
                    # 已选定配方，或正在展开（成环）：不再换配方
                    continue
                child_recipe = self._pick_recipe_for_item(child_item)
                if child_recipe is None:
                    continue
                chosen[child_item] = child_recipe
                edges[id(child_recipe)] = self._per_craft_inputs(child_recipe)
                visiting.add(child_item)
                queue.append((child_item, child_recipe))

        # 第二趟：从根往下传需求。多输出配方在树里会对应多个物品节点，
        # 但机器只有一套：先按「配方块」给台数（各物品的需求/产出率取最大值），
        # 再按台数回传需求，迭代到台数稳定，避免同一配方被重复计设备（2026-10-31）
        def propagate(
            machines_by_recipe: Optional[Dict[Tuple, float]]
        ) -> Tuple[Dict[str, float], List[str]]:
            """
            按给定台数把需求从根传到叶子

            Args:
                machines_by_recipe: 每个配方块的台数；None 表示按各物品自己的需求折算

            Returns:
                (每种物品的需求, 需求传播顺序)
            """
            demand: Dict[str, float] = {target_item: target_rate}
            local_order: List[str] = [target_item]
            expanded: Set[str] = set()
            queue_items: List[str] = [target_item]
            while queue_items:
                item = queue_items.pop(0)
                if item in expanded:
                    continue
                expanded.add(item)
                recipe = chosen.get(item)
                if recipe is None:
                    continue
                node_demand = demand.get(item, 0.0)
                output_rate = self._recipe_output_rate(recipe, item)
                if output_rate <= 0:
                    continue
                if machines_by_recipe is None:
                    machines = node_demand / output_rate
                else:
                    machines = machines_by_recipe.get(
                        self._recipe_key(recipe), node_demand / output_rate
                    )
                for child_item, per_craft in (edges.get(id(recipe)) or {}).items():
                    if child_item not in demand:
                        local_order.append(child_item)
                    demand[child_item] = (
                        demand.get(child_item, 0.0) + per_craft * machines
                    )
                    if child_item in chosen and child_item not in expanded:
                        queue_items.append(child_item)
            return demand, local_order

        demand, order = propagate(None)
        machines_by_recipe: Dict[Tuple, float] = {}
        for _ in range(5):
            machines_by_recipe = {}
            for item in order:
                recipe = chosen.get(item)
                if recipe is None:
                    continue
                output_rate = self._recipe_output_rate(recipe, item)
                if output_rate <= 0:
                    continue
                key = self._recipe_key(recipe)
                needed = demand.get(item, 0.0) / output_rate
                machines_by_recipe[key] = max(machines_by_recipe.get(key, 0.0), needed)
            new_demand, new_order = propagate(machines_by_recipe)
            stable = all(
                abs(new_demand.get(k, 0.0) - demand.get(k, 0.0))
                <= 1e-9 * max(1.0, abs(demand.get(k, 0.0)))
                for k in set(demand) | set(new_demand)
            )
            demand, order = new_demand, new_order
            if stable:
                break

        # 第三趟：先给每个物品配上配方和设备数（同一配方块的节点台数相同）
        nodes: Dict[str, CraftingNode] = {}
        for item in order:
            node = CraftingNode(item, demand.get(item, 0.0))
            recipe = chosen.get(item)
            if recipe is not None:
                node.recipe = recipe
                output_rate = self._recipe_output_rate(recipe, item)
                if output_rate > 0:
                    node.device_count = machines_by_recipe.get(
                        self._recipe_key(recipe), node.amount / output_rate
                    )
                else:
                    node.device_count = 0.0
            nodes[item] = node

        # 再按配方图挂父子关系。一个物品只挂在一个父节点下（最先到达的那个），
        # 其它上游只记 inputs 里的用量——照旧实现的画法，这样树既不会重复计设备，
        # 也不会出现「一个节点两个爹」导致的遍历重复计数。需求本身在 demand 里已经累加过，
        # 所以共享中间件的设备数与物料平衡仍然准确。
        # 成环（A→B→A）时环上那个物品保留为叶子，不挂（避免父子互相牵住无限递归）。
        ancestors: Dict[str, str] = {}
        for item in order:
            recipe = chosen.get(item)
            if recipe is None:
                continue
            for child_item in edges.get(id(recipe)) or {}:
                ancestors.setdefault(child_item, item)

        placed: Set[str] = {target_item}
        linked: Set[Tuple[str, str]] = set()
        changed = True
        while changed:
            changed = False
            for item in list(placed):
                parent_node = nodes[item]
                recipe = chosen.get(item)
                if recipe is None:
                    continue
                for child_item, per_craft in (edges.get(id(recipe)) or {}).items():
                    if (item, child_item) in linked:
                        continue
                    # 成环（A 依赖 B、B 又依赖 A）：子物品的祖先是自己，保留为叶子不挂，
                    # 否则父子互相牵住，序列化时会无限递归
                    if child_item == item or ancestors.get(item) == child_item:
                        continue
                    linked.add((item, child_item))
                    child = nodes[child_item]
                    parent_node.inputs[child_item] = per_craft * parent_node.device_count
                    if child_item in placed:
                        # 共享中间件：节点只建一次，这里只记只读输入（树与物料平衡都按
                        # 「有标 recipe 的节点才算产能」，所以不会重复计设备）
                        continue
                    child.parent = parent_node
                    parent_node.children.append(child)
                    placed.add(child_item)
                    changed = True

        return nodes[target_item]

    def _per_craft_inputs(self, recipe: Dict[str, Any]) -> Dict[str, float]:
        """
        取配方「每次合成」的输入量（不含设备数缩放）

        Args:
            recipe: 配方字典

        Returns:
            {输入物品: 每次合成消耗量}
        """
        result: Dict[str, float] = {}
        for item, data in (recipe.get("inputs") or {}).items():
            if isinstance(data, dict):
                result[item] = float(data.get("amount", 0.0) or 0.0)
        return result

    def _recipe_output_rate(self, recipe: Dict[str, Any], item: str) -> float:
        """
        取配方对指定物品的单台产出速度（个/秒）

        Args:
            recipe: 配方字典
            item: 物品名称

        Returns:
            单台产出速度，取不到时返回 0.0
        """
        data = (recipe.get("outputs") or {}).get(item)
        if isinstance(data, dict):
            return float(data.get("amount", 0.0) or 0.0)
        return 0.0

    def _pick_recipe_for_item(self, item: str) -> Optional[Dict[str, Any]]:
        """
        为一个中间物品挑选配方（取配方文件里的第一条可生产配方）

        采集类空输入配方按外购原料处理，返回 None；准备「要建树的配方」时用 first_recipe。

        Args:
            item: 物品名称

        Returns:
            选中的配方，没有可规划配方时返回 None
        """
        candidates = self.recipe_manager.search_recipes_by_item(
            item, search_inputs=False, search_outputs=True
        )
        if not candidates:
            return None
        if not self.auto_expand_source_recipes and all(
            not recipe.get("inputs") for recipe in candidates
        ):
            return None
        return candidates[0]

    def _count_total_devices(self, tree_dict: Dict[str, Any]) -> float:
        """
        计算合成树中的总设备数量

        同一配方的多个产物节点共用一套机器，这里按配方去重后取最大台数。

        Args:
            tree_dict: 合成树的字典表示

        Returns:
            总设备数量
        """
        machines: Dict[Tuple, float] = {}

        def walk(node: Dict[str, Any]) -> None:
            recipe = node.get("recipe") or {}
            count = float(node.get("device_count") or 0.0)
            if recipe:
                key = self._recipe_key(recipe)
                machines[key] = max(machines.get(key, 0.0), count)
            else:
                # 没有配方的节点（原料边界，或手搭字典）按节点自身台数计
                machines[("raw", id(node))] = count
            for child in node.get("children") or []:
                walk(child)

        walk(tree_dict)
        return sum(machines.values())

    def analyze_special_recipes(self, recipe: Dict[str, Any]) -> Dict[str, Any]:
        """
        分析特殊配方，处理自循环、倍增和催化剂情况

        Args:
            recipe: 原始配方

        Returns:
            处理后的配方
        """
        inputs = recipe["inputs"]
        outputs = recipe["outputs"]

        # 识别催化剂（输入输出都有的物品）
        catalysts = set(inputs.keys()) & set(outputs.keys())

        # 识别净产出物品（仅在输出中的物品）
        net_outputs = set(outputs.keys()) - catalysts

        # 识别净消耗物品（仅在输入中的物品）
        net_inputs = set(inputs.keys()) - catalysts

        # 计算净产出率
        processed_recipe = {
            "device": recipe["device"],
            "inputs": {},
            "outputs": {},
            "catalysts": list(catalysts),
        }

        # 处理净消耗物品
        for item in net_inputs:
            processed_recipe["inputs"][item] = inputs[item]

        # 处理净产出物品
        for item in net_outputs:
            processed_recipe["outputs"][item] = outputs[item]

        # 处理催化剂（保留在输入中，但注明是催化剂）
        for item in catalysts:
            processed_recipe["inputs"][item] = inputs[item]
            processed_recipe["inputs"][item]["is_catalyst"] = True

        return processed_recipe

    @staticmethod
    def _amount_of(data: Any) -> float:
        """
        取配方条目的数量

        Args:
            data: 配方里的输入/输出条目，{amount, expression} 或直接是数字

        Returns:
            数量，取不到时 0.0
        """
        if isinstance(data, dict):
            return float(data.get("amount", 0.0) or 0.0)
        try:
            return float(data)
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    def _recipe_key(cls, recipe: Dict[str, Any]) -> Tuple:
        """
        配方身份（设备 + 输入 + 输出）

        树里同一个配方的多个物品节点要认成同一块：它们共用同一套机器。

        Args:
            recipe: 配方字典

        Returns:
            可直接当字典键的元组
        """
        def norm(side: str) -> Tuple:
            return tuple(
                sorted(
                    (item, cls._amount_of(data))
                    for item, data in (recipe.get(side) or {}).items()
                )
            )

        # 带 id()：内容相同但各自独立的配方（手搭的测试树里常见）不能并成一块；
        # 树里同一个配方的多个产物节点共用同一个字典对象，才会合并
        return (id(recipe), recipe.get("device"), norm("inputs"), norm("outputs"))

    def _collect_recipe_blocks(self, root: CraftingNode) -> Dict[Tuple, Dict[str, Any]]:
        """
        把树里同一个配方的节点合并成「配方块」

        多输出配方会挂在多个物品节点下，但机器只有一套，台数取各节点的最大值。

        Args:
            root: 合成树根节点

        Returns:
            {配方身份: {"recipe": 配方, "machines": 台数, "nodes": [节点...]}}
        """
        blocks: Dict[Tuple, Dict[str, Any]] = {}

        def visit(node: CraftingNode) -> None:
            if node.recipe:
                key = self._recipe_key(node.recipe)
                block = blocks.get(key)
                if block is None:
                    block = {"recipe": node.recipe, "machines": 0.0, "nodes": []}
                    blocks[key] = block
                block["machines"] = max(
                    block["machines"], float(node.device_count or 0.0)
                )
                block["nodes"].append(node)
            for child in node.children:
                visit(child)

        visit(root)
        return blocks

    def _collect_material_balance(
        self, root: CraftingNode
    ) -> Tuple[Dict[str, float], Dict[str, float]]:
        """
        统计合成树里每种物品的「总需求」与「自产」速度

        按「配方块」记账：同一配方的多个产物节点共用一套机器，台数只算一次；
        配方里的每个产物都记产量，每个输入都记需求。两者之差就是必须外购的数量。

        手搭的测试树常常只填了子节点、没填配方的 inputs/outputs，
        这时退回子节点记录的量，行为与旧实现一致。

        Args:
            root: 合成树根节点

        Returns:
            (总需求字典, 自产字典)，键为物品名称、值为 个/秒
        """
        demand: Dict[str, float] = {root.item_name: root.amount}
        production: Dict[str, float] = {}

        def empty_recipe(node: CraftingNode) -> bool:
            """节点没有配方（原料节点）"""
            return not node.recipe

        def add_demand(item: str, amount: float) -> None:
            demand[item] = demand.get(item, 0.0) + amount

        for block in self._collect_recipe_blocks(root).values():
            recipe = block["recipe"]
            machines = block["machines"]
            outputs = recipe.get("outputs") or {}
            inputs = recipe.get("inputs") or {}
            for item, data in outputs.items():
                production[item] = (
                    production.get(item, 0.0) + machines * self._amount_of(data)
                )
            for node in block["nodes"]:
                # 手搭的测试树可能没填 outputs：退回节点自身记录的量
                if node.item_name not in outputs:
                    production[node.item_name] = (
                        production.get(node.item_name, 0.0) + node.amount
                    )
            if inputs:
                for item, data in inputs.items():
                    add_demand(item, machines * self._amount_of(data))
            else:
                for node in block["nodes"]:
                    for child in node.children:
                        add_demand(child.item_name, child.amount)

        # 没有配方的节点（原料边界）只往上传子节点的需求
        def visit_raw(node: CraftingNode) -> None:
            if empty_recipe(node):
                for child in node.children:
                    add_demand(child.item_name, child.amount)
            for child in node.children:
                visit_raw(child)

        visit_raw(root)
        return demand, production

    def get_raw_materials(self, tree: CraftingNode) -> Dict[str, float]:
        """
        获取合成树中所有需要外购的基础原料消耗速度

        按物料平衡计算：外购量 = 总需求 - 自产（催化剂这类输入输出同物品的配方折算净产出）。
        只把没有配方可生产的物品当作基础原料；有配方但无法自给的部分不在此列，
        用 get_unbalanced_items 查看。

        Args:
            tree: 合成树的根节点

        Returns:
            基础原料消耗速度字典，{物品名称: 外购速度}
        """
        demand, production = self._collect_material_balance(tree)
        raw_materials: Dict[str, float] = {}
        for item, total in demand.items():
            gap = round(total - production.get(item, 0.0), 9)
            if gap <= 0:
                continue
            if self.recipe_manager.search_recipes_by_item(
                item, search_inputs=False, search_outputs=True
            ):
                # 有配方但树里没有产能：不是基础原料，交给 get_unbalanced_items
                continue
            raw_materials[item] = gap
        return raw_materials

    def get_unbalanced_items(self, tree: CraftingNode) -> Dict[str, float]:
        """
        找出有配方可生产、但树里产能不足（要额外外购）的物品

        Args:
            tree: 合成树根节点

        Returns:
            {物品名称: 缺口速度}，缺口为正数
        """
        demand, production = self._collect_material_balance(tree)
        unbalanced: Dict[str, float] = {}
        for item, total in demand.items():
            gap = round(total - production.get(item, 0.0), 9)
            if gap <= 0:
                continue
            if not self.recipe_manager.search_recipes_by_item(
                item, search_inputs=False, search_outputs=True
            ):
                continue
            unbalanced[item] = gap
        return unbalanced

    def get_byproducts(self, tree: CraftingNode) -> Dict[str, float]:
        """
        获取副产物（产出多于消耗的物品）的剩余速度

        Args:
            tree: 合成树根节点

        Returns:
            {物品名称: 剩余速度}，剩余为正数
        """
        demand, production = self._collect_material_balance(tree)
        byproducts: Dict[str, float] = {}
        for item, produced in production.items():
            surplus = round(produced - demand.get(item, 0.0), 9)
            if surplus > 0:
                byproducts[item] = surplus
        return byproducts

    def get_device_stats(self, tree: CraftingNode) -> Dict[str, float]:
        """
        获取合成树中设备使用统计

        同一配方的多个产物节点共用一套机器，按「配方块」去重后再累加。

        Args:
            tree: 合成树的根节点

        Returns:
            {设备名称: 设备数}
        """
        device_stats: Dict[str, float] = {}
        for block in self._collect_recipe_blocks(tree).values():
            device_name = block["recipe"].get("device")
            if not device_name:
                continue
            device_stats[device_name] = (
                device_stats.get(device_name, 0.0) + block["machines"]
            )
        return device_stats

    def _flatten_tree_to_path(self, root: CraftingNode) -> List[CraftingNode]:
        """
        将树结构扁平化为路径列表（深度优先遍历）

        Args:
            root: 树的根节点

        Returns:
            按遍历顺序排列的节点列表
        """
        return flatten_tree(
            root,
            child_accessor=lambda node: node.children,
            key_extractor=lambda node: node.item_name
        )

    def _mark_path_info(self, root: CraftingNode):
        """
        标记路径信息，设置 path_id 和 is_alternative

        使用广度优先遍历，确保所有节点都有正确的路径标记

        Args:
            root: 合成树根节点
        """
        if not root:
            return

        # 根节点总是主路径的一部分
        root.path_id = 0
        root.is_alternative = False

        # BFS遍历
        queue = [root]
        visited = {root.item_name}

        while queue:
            node = queue.pop(0)

            for child in node.children:
                if child.item_name not in visited:
                    visited.add(child.item_name)
                    # 继承父节点的路径标记
                    if child.path_id == 0 and not child.is_alternative:
                        child.path_id = node.path_id
                        child.is_alternative = node.is_alternative
                    queue.append(child)


if __name__ == "__main__":
    # 测试示例
    from data_manager import recipe_manager

    # 创建测试配方
    test_recipe = {
        "device": "熔炉",
        "inputs": {
            "矿石": {"amount": 1.0, "expression": "1"},
            "煤炭": {"amount": 0.5, "expression": "0.5"},
        },
        "outputs": {"铁锭": {"amount": 1.0, "expression": "1"}},
    }

    # 添加测试配方
    recipe_manager.create_new_recipe_file("test")
    recipe_manager.add_recipe(
        "熔炼",
        "熔炉",
        {
            "矿石": {"amount": 1.0, "expression": "1"},
            "煤炭": {"amount": 0.5, "expression": "0.5"},
        },
        {"铁锭": {"amount": 1.0, "expression": "1"}},
    )

    # 创建计算器并测试
    calculator = CraftingCalculator(recipe_manager)
    trees = calculator.calculate_production_chain("铁锭", 1.0)

    print("计算结果:")
    for i, tree_dict in enumerate(trees):
        print(f"\n路径 {i+1}:")
        print(f"总设备数: {format_device_count(calculator._count_total_devices(tree_dict))}")

        def print_tree(node_dict, indent=0):
            prefix = "  " * indent
            print(
                f"{prefix}{node_dict['item_name']}: {node_dict['amount']:.2f}/s "
                f"(设备数: {format_device_count(node_dict['device_count'])})"
            )
            for child in node_dict["children"]:
                print_tree(child, indent + 1)

        print_tree(tree_dict)
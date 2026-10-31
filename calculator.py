"""
计算引擎主模块（CraftingCalculator）

负责合成树构建、设备数量计算和基础原料/设备统计。
相关类已拆分为独立模块：
- CraftingNode      → crafting_node.py（合成树节点）
- PathComparisonEngine → path_engine.py（多路径对比）
- RecipeAnalyzer    → recipe_analyzer.py（配方分析）
- ByproductPool     → byproduct_pool.py（副产品池）
"""

import copy
import threading
from typing import Dict, List, Any, Optional, FrozenSet, Set, Tuple, Iterator
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from data_manager import RecipeManager
from crafting_node import CraftingNode
from path_engine import PathComparisonEngine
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

    # 路径搜索的最大深度（按「物品在依赖链上的层数」计），超过即把该物品当作外购原料
    max_path_depth: int = 40

    def __init__(self, recipe_manager: RecipeManager):
        """
        初始化合成计算器

        Args:
            recipe_manager: 配方管理器实例
        """
        self.recipe_manager = recipe_manager
        self.recipes = recipe_manager.get_all_recipes()
        self.path_engine = PathComparisonEngine()  # 路径对比引擎
        self.recipe_analyzer = RecipeAnalyzer()  # 净产出/催化剂判定
        # 路径缓存：{深度上限: {(物品, 已访问集合): 路径列表}}，按深度分开避免互相污染
        self._path_cache: Dict[int, Dict[Any, List[List[Dict[str, Any]]]]] = {}

    def clear_cache(self) -> None:
        """
        清除所有缓存的计算结果

        在配方数据发生变化后调用此方法，以确保获取最新的计算结果。
        同时更新内部的 recipes 引用，确保后续计算使用最新的配方数据。
        """
        self._path_cache.clear()
        self._item_exists.cache_clear()
        # 更新 recipes 引用，确保使用最新的配方数据
        self.recipes = self.recipe_manager.get_all_recipes()

    # 单次计算允许的最长墙钟时间（秒），超时按「路径过多」处理并退化为按深度截断
    calculate_timeout_seconds: float = 30.0
    # 依次尝试的路径深度上限：由小到大，第一档在时限内算完就用它。
    # 深档只是给「浅档会把正常链截断」的极端配方兜底（2026-10-26 压时间后改为从小到大）
    depth_candidates: Tuple[int, ...] = (4, 6, 8, 12, 40)
    # 是否把「采矿/抽水」这类空输入配方展开成生产节点（默认否，见 _is_source_recipe）
    auto_expand_source_recipes: bool = False
    # 单条路径的配方数上限：超过即剪枝（深链/成环时兜底）
    max_path_length: int = 50
    # 同一物品最多保留多少个候选路径组合。超量时按「配方数少优先」截断，
    # 避免「氢/玻璃板/钻石」这类多配方物品把组合数乘到几十万（2026-10-26）
    max_route_candidates: int = 5000
    # 候选路径少于这个数就不做去重（结果本来就不会爆炸，省掉构键开销）
    dedupe_threshold: int = 500
    # 单个物品的路径结果不超过这个条数才进缓存，避免缓存反而拖慢计算
    path_cache_limit: int = 2000

    def calculate_production_chain(
        self, target_item: str, target_rate: float
    ) -> List[Dict[str, Any]]:
        """
        计算生产链

        依次尝试多个路径深度上限（见 max_path_depth），只保留能算完的那一档：
        深度越小，越多上游物品按外购原料处理，树也就越小。全部超时则返回空列表。

        Args:
            target_item: 目标产物名称
            target_rate: 目标生产速度（个/秒）

        Returns:
            合成树列表，每个元素代表一种可能的生产路径（已按总设备数排序、已去重）
        """
        # 首先检查物品是否存在于任何配方中
        if not self._item_exists(target_item):
            return []

        last_error: Optional[Exception] = None
        for depth in sorted(self.depth_candidates):
            try:
                return self._calculate_with_timeout(target_item, target_rate, depth)
            except FutureTimeout:
                last_error = None
                continue
            except MemoryError as exc:
                # 路径组合爆内存：降一档深度再来，别把整个进程拖死
                last_error = exc
                self._path_cache.clear()
                continue
        if last_error is not None:
            # 所有深度都因内存失败：返回空，由调用方显示「未找到路径」
            self._path_cache.clear()
        return []

    def _calculate_with_timeout(
        self, target_item: str, target_rate: float, depth: int
    ) -> List[Dict[str, Any]]:
        """
        在限定时间内按指定深度算一遍生产链

        Args:
            target_item: 目标产物名称
            target_rate: 目标生产速度（个/秒）
            depth: 本次使用的路径深度上限

        Returns:
            合成树列表（可能为空）

        Raises:
            FutureTimeout: 超过 calculate_timeout_seconds 仍未算完
        """
        # 单独线程执行，保证超时后主线程能继续；线程本身是守护线程
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                self._calculate_production_chain_core, target_item, target_rate, depth
            )
            return future.result(timeout=self.calculate_timeout_seconds)

    def _calculate_production_chain_core(
        self, target_item: str, target_rate: float, depth: int
    ) -> List[Dict[str, Any]]:
        """
        按指定深度上限计算生产链（不含超时控制与缓存）

        同一棵树可能由多条等价的配方组合得到，这里按树结构去重。

        Args:
            target_item: 目标产物名称
            target_rate: 目标生产速度（个/秒）
            depth: 路径深度上限

        Returns:
            合成树列表（按总设备数排序）
        """
        original_depth = self.max_path_depth
        self.max_path_depth = depth
        try:
            paths = self.find_production_paths(target_item)
            # 主路径就是第一条（按构造顺序，不是按设备数），其余作为替代路径候选
            main_path = paths[0] if paths else []
            if not main_path:
                # 路径组合被 max_path_length 剪空（链路本身比上限还长，见 universe-matrix）：
                # 退回「每个物品取第一条配方」的贪心链，建树只需要这个入口配方
                main_path = self._greedy_path(target_item)
            return [
                self._build_main_tree_dict(
                    target_item, target_rate, main_path, paths
                )
            ] if main_path else []
        finally:
            self.max_path_depth = original_depth

    def _build_main_tree_dict(
        self,
        target_item: str,
        target_rate: float,
        main_path: List[Dict[str, Any]],
        all_paths: List[List[Dict[str, Any]]],
    ) -> Dict[str, Any]:
        """
        构建主路径的合成树（带替代路径标记）

        主路径固定取路径列表的第一条：树上的节点与「贯通路径」一一对应，
        替代路径才有明确位置可以挂。若改用设备数最少的那条，树里会保留若干
        不属于该路径的节点，按物品名定位替代路径就会串位。

        Args:
            target_item: 目标产物名称
            target_rate: 目标生产速度（个/秒）
            main_path: 主路径（贯通整棵树的配方序列）
            all_paths: 全部候选路径

        Returns:
            主路径的合成树字典
        """
        root_recipe = main_path[0] if main_path else None
        root = self.build_aggregated_tree(target_item, target_rate, root_recipe)
        if root is None:
            # 兜底：配方图铺不开时退回按路径序列建树
            root = self.build_crafting_tree(target_item, target_rate, main_path)
            return root.to_dict()

        # 替代路径按物品名挂回树上：聚合树里一个物品只有一个节点，恰好适合按名字对齐。
        # 列表顺序沿用原实现（先按候选路径的顺序，再按树的前序），路径 1 就是配方文件里的下一条
        candidates = self._alternatives_by_item(target_rate, main_path)
        def attach(node: CraftingNode) -> None:
            node.alternative_paths = candidates.get(node.item_name, [])
            for child in node.children:
                attach(child)
        attach(root)
        self._mark_path_info(root)
        return root.to_dict()

    def _alternatives_by_item(
        self,
        target_rate: float,
        main_path: List[Dict[str, Any]],
    ) -> Dict[str, List[List[CraftingNode]]]:
        """
        为每个物品找出「同一物品的另一种配方」候选子树

        做法：对每个物品取「能生产它的其它配方」各建一棵小树（配方图只走一层，
        再往下的中间件仍按配方文件的第一条配方），按配方去重。不依赖路径组合，
        因此不受 max_route_candidates 截断影响——选中的替代写法若还有别的配方，
        它的候选里也能看到原配方（可切回去）。

        Args:
            target_rate: 目标生产速度（个/秒）
            main_path: 主路径（第一条配方决定各物品用哪条配方）

        Returns:
            {物品名称: [候选子树列表]}，没有替代写法的物品不在字典里
        """
        chosen: Dict[str, Dict[str, Any]] = {}
        for recipe in main_path:
            for item in recipe.get("outputs") or {}:
                chosen.setdefault(item, recipe)

        result: Dict[str, List[List[CraftingNode]]] = {}
        for item, main_recipe in chosen.items():
            for candidate in self.recipe_manager.search_recipes_by_item(
                item, search_inputs=False, search_outputs=True
            ):
                if candidate is main_recipe:
                    continue
                sub_root = self.build_aggregated_tree(item, target_rate, candidate)
                if sub_root is None:
                    continue
                result.setdefault(item, []).append(self._flatten_tree_to_path(sub_root))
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

    def _greedy_path(
        self, target_item: str, visited: FrozenSet[str] = frozenset()
    ) -> List[Dict[str, Any]]:
        """
        按「每个物品取配方文件里的第一条配方」拼一条贯通路径

        路径枚举的上限 max_path_length 是给替代路径用的；链路本身比它还长时，
        所有组合都会被剪掉（universe-matrix 就是这种：五条矩阵加起来超过 90 个配方），
        而建树只需要路径里的第一条配方决定目标物品走哪条线，所以退回贪心链。

        Args:
            target_item: 目标物品
            visited: 已访问的物品集合，用来截断成环

        Returns:
            配方序列（目标在前，上游在后）；目标没有可展开的配方时返回空列表
        """
        if target_item in visited:
            return []
        producing = self.recipe_manager.search_recipes_by_item(
            target_item, search_inputs=False, search_outputs=True
        )
        if not producing:
            return []
        recipe = producing[0]
        if not recipe.get("inputs"):
            # 采集类配方：视为原料边界，不展开
            return []
        chain: List[Dict[str, Any]] = [recipe]
        new_visited = frozenset(set(visited) | {target_item})
        for input_item in recipe["inputs"]:
            chain.extend(self._greedy_path(input_item, new_visited))
        return chain

    def find_production_paths(
        self, target_item: str, visited: FrozenSet[str] = frozenset()
    ) -> List[List[Dict[str, Any]]]:
        """
        查找所有可能的生产路径（带缓存、可限制深度）

        路径里的配方按「上游优先」排列：先出现的是先要生产的东西，
        下游中间件依赖上游产物时不会被重复展开。

        深度超过 max_path_depth 时把该处的子物品当作外购原料处理，
        避免氢/精炼油这类互相引用的配方把递归撑爆（2026-10-26 修复）。

        Args:
            target_item: 目标产物名称
            visited: 已访问的物品集合，用于避免循环

        Returns:
            生产路径列表，每条路径是配方的列表
        """
        if len(visited) > self.max_path_depth:
            return [[]]
        # 只缓存不依赖「已访问集合」的那一层（顶层物品）：
        # 递归里的中间结果动辄上万条，整份拷贝反而比重新算更贵（2026-10-26）
        if not visited:
            memo = self._path_cache.setdefault(self.max_path_depth, {})
            if target_item in memo:
                return copy.deepcopy(memo[target_item])
            result = self._find_production_paths_uncached(target_item, visited)
            if len(result) <= self.path_cache_limit:
                memo[target_item] = copy.deepcopy(result)
            return result
        return self._find_production_paths_uncached(target_item, visited)

    @staticmethod
    def _is_source_recipe(recipe: Dict[str, Any]) -> bool:
        """
        判断配方是否为「采集类」空输入配方（采矿、抽水等）

        Args:
            recipe: 配方字典

        Returns:
            有产出且没有任何输入时返回 True
        """
        return not recipe.get("inputs") and bool(recipe.get("outputs"))

    def _find_production_paths_uncached(
        self, target_item: str, visited: FrozenSet[str]
    ) -> List[List[Dict[str, Any]]]:
        """find_production_paths 的未缓存实现（递归）"""
        # 避免循环
        if target_item in visited:
            return []

        # 转换为可变集合进行操作
        visited_set = set(visited)
        visited_set.add(target_item)
        new_visited = frozenset(visited_set)

        # 查找所有能生产该物品的配方
        producing_recipes = self.recipe_manager.search_recipes_by_item(
            target_item, search_inputs=False, search_outputs=True
        )

        # 没有配方 = 基础原料。
        # 自带「采集」类空输入配方（采矿区、抽水机……）的物品也按原料处理：
        # 这类配方不含任何可再分解的输入，展开它只会让路径变成独立的一节，
        # 反而把「从矿石开始」这条链切断（2026-10-26 修复）。
        # 想看采集设备数量时把 auto_expand_source_recipes 置为 True。
        if not producing_recipes:
            return [[]]
        if not self.auto_expand_source_recipes and self._is_source_recipe(
            producing_recipes[0]
        ) and all(not recipe.get("inputs") for recipe in producing_recipes):
            return [[]]

        all_paths = []

        # 遍历所有能生产该物品的配方
        for recipe in producing_recipes:
            # 查找配方输入物品的所有可能路径
            input_paths_list = []

            # 检查每个输入物品是否有生产路径
            for input_item in recipe["inputs"]:
                input_paths = self.find_production_paths(
                    input_item, new_visited)
                if not input_paths:
                    # 某个输入物品无法生产，将其视为基础原料
                    # 继续处理其他输入物品，不中断循环
                    input_paths_list.append([[]])  # 基础原料，路径为空列表
                else:
                    input_paths_list.append(input_paths)

            if not input_paths_list:
                continue

            # 生成所有可能的组合路径（添加优化参数）。顶层物品带上条数上限：
            # 几十万条路径光构键就吃掉全部时限，而主路径只取第一条、替代路径
            # 也是按物品名对齐，多留的几条几乎没有信息量（2026-10-26）
            limit = self.max_route_candidates if not visited else None
            combined_paths = self._combine_paths(
                input_paths_list,
                max_paths=limit,
                max_path_length=self.max_path_length
            )

            # 将当前配方添加到每条路径的开头
            for path in combined_paths:
                path.insert(0, recipe)
                all_paths.append(path)

        # 去重 + 截断：合成的玻璃板、钻石各有多条配方，多个输入一乘就是几万条，
        # 而其中大量只是同一物品的配方挂在不同位置上。同一物品序列（物品名序列 +
        # 各自配方）只留一条，优先保留配方数少的（2026-10-26 照 AE2-VM 的
        # applyAggregation 思路，避免笛卡尔积爆炸）
        all_paths = self._dedupe_and_limit_paths(all_paths)
        return all_paths

    def _dedupe_and_limit_paths(
        self, paths: List[List[Dict[str, Any]]]
    ) -> List[List[Dict[str, Any]]]:
        """
        对同一物品的所有候选路径去重、排序并截断

        - 去重键：路径上每个配方的「输出物品 + 配方身份」，同一物品序列只留一条
        - 排序：配方数少的优先，其次按原有顺序（稳定）
        - 截断：最多保留 max_route_candidates 条，截断时按物品层面的排序处理，
          保证被丢掉的不会是「明显更省」的组合

        Args:
            paths: 候选路径列表

        Returns:
            去重并截断后的路径列表
        """
        if not paths:
            return paths

        # 只在明显超量时才做整份构键：几百条以内逐条强调没意义（2026-10-26）
        if len(paths) <= self.dedupe_threshold:
            return paths

        unique: List[List[Dict[str, Any]]] = []
        seen: Set[Tuple[Any, ...]] = set()
        for path in paths:
            # 递归深处路径长达 40~50 个配方，构键要扫全程；集合查找本身是 O(1)，
            # 不要再套前缀分桶（桶内 list 的 in 是线性比较，反而更慢）
            key = tuple(
                recipe.get("id", id(recipe)) for recipe in path
            )
            if key in seen:
                continue
            seen.add(key)
            unique.append(path)

        if len(unique) <= self.max_route_candidates:
            return unique

        # 超量时优先保留「配方数少」的组合，其余丢弃（近似，不再全组合穷举）
        unique.sort(key=len)
        return unique[: self.max_route_candidates]

    def _combine_paths(
        self, paths_list: List[List[List[Dict[str, Any]]]],
        max_paths: Optional[int] = None, max_path_length: int = 50
    ) -> List[List[Dict[str, Any]]]:
        """
        组合多条路径列表，生成所有可能的路径组合（优化版）
        采用迭代实现替代递归，添加剪枝和去重机制，避免指数级爆炸

        Args:
            paths_list: 路径列表的列表
            max_paths: 最大返回路径数量，超过时提前终止，None 表示无限制
            max_path_length: 单条路径最大长度，超过时剪枝

        Returns:
            组合后的路径列表
        """
        if not paths_list:
            return [[]]

        # 去重键：配方自带 id 用 id（同一条配方共用一个键），否则用对象本身
        # 注意：不能用 id() 兜底——每次拼接都会生成新的列表，但配方字典对象是复用的
        def path_key(path: List[Dict[str, Any]]) -> Tuple[Any, ...]:
            return tuple(recipe.get("id", id(recipe)) for recipe in path)

        # 迭代实现，避免递归栈溢出
        result: List[List[Dict[str, Any]]] = [[]]
        # 去重范围限定为「本次迭代的产出」，不用跨迭代累计的全局集合：
        # 累计集合会把「同一配方在两条不同路径里各出现一次」误判为重复
        seen_paths: Set[Tuple[Any, ...]] = set()

        for path_group in paths_list:
            # 某个输入连一条路径都没有：这个配方无法生产，整组作废
            if not path_group:
                return []

            temp = []
            seen_paths = set()
            for existing in result:
                for path in path_group:
                    new_path = existing + path

                    # 路径长度剪枝
                    if len(new_path) > max_path_length:
                        continue

                    # 路径去重：同一配方组合只保留一次
                    # 空路径（基础原料）的键为空元组，各输入之间互不冲突
                    key = path_key(new_path)
                    if key in seen_paths:
                        continue
                    seen_paths.add(key)
                    temp.append(new_path)

                    # 提前终止：达到最大路径数量（仅当设置了 max_paths 时）
                    if max_paths is not None and len(temp) >= max_paths:
                        break
                if max_paths is not None and len(temp) >= max_paths:
                    break

            result = temp

        return result

    def build_crafting_tree(
        self, target_item: str, target_rate: float, path: List[Dict[str, Any]]
    ) -> Optional[CraftingNode]:
        """
        按「配方序列」建树（一条路径一棵树）

        注意：这是按路径展开的老做法，多个物品共用同一中间件时会重复展开子节点，
        设备数按各自出现次数累加。正式计算走 build_aggregated_tree（每个物品一个节点、
        需求累加），本方法保留给按路径评审和兜底使用。

        Args:
            target_item: 目标产物名称
            target_rate: 目标生产速度
            path: 生产路径，包含所有需要的配方

        Returns:
            合成树的根节点
        """
        # 创建根节点
        root = CraftingNode(target_item, target_rate)

        # 使用队列进行广度优先搜索构建树
        queue = [(root, target_rate)]

        # 已展开（带配方）的物品：路径里按生产顺序排列，同一中间件只会先在上游展开一次。
        # 循环或菱形依赖时它会再次出现，此时保留为叶子节点、不再往下展开——
        # 否则会被当成原料，或在共享中间件上重复计设备（2026-10-26 修复）
        processed_items = set()

        while queue:
            node, required_rate = queue.pop(0)

            # 查找用于生产该物品的配方
            recipe = None
            for r in path:
                if node.item_name in r["outputs"]:
                    recipe = r
                    break

            if not recipe or node.item_name in processed_items:
                # 基础原料，或已在别处展开过的中间件：保留为叶子，需求由原料汇总补足
                continue

            node.recipe = recipe

            # 计算设备数量
            output_rate = recipe["outputs"][node.item_name]["amount"]
            node.device_count = required_rate / output_rate

            # 处理输入物品
            for input_item, input_data in recipe["inputs"].items():
                # 计算需要的输入速度
                input_rate = input_data["amount"] * node.device_count

                # 创建子节点
                child_node = CraftingNode(input_item, input_rate)
                child_node.parent = node
                node.children.append(child_node)
                node.inputs[input_item] = input_rate

                # 将子节点加入队列
                queue.append((child_node, input_rate))

            processed_items.add(node.item_name)

        return root

    def build_aggregated_tree(
        self, target_item: str, target_rate: float, root_recipe: Optional[Dict[str, Any]]
    ) -> Optional[CraftingNode]:
        """
        按「需求传播」构建合成树（每个物品只出现一次，设备数即该物品所需总产能）

        做法照 AE2-VM 的 applyAggregation：先从目标物品出发把配方图铺开，
        边表示「父配方每次合成要消耗多少子物品」；再沿图把需求传播下去、
        累加到每个物品上；最后每个物品只建一个节点，设备数 = 总需求 / 单台产出。

        与 build_crafting_tree 的区别：那条路径按「路径里的配方序列」逐层展开，
        多个物品共用同一中间件时会按路径重复展开；这里每个物品只有一个节点，
        共享中间件不会重复计设备。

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

        采集类空输入配方按外购原料处理，返回 None（与 find_production_paths 口径一致）。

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

    def build_crafting_tree_with_alternatives(
        self,
        target_item: str,
        target_rate: float,
        main_path: List[Dict[str, Any]],
        all_available_paths: List[List[Dict[str, Any]]],
    ) -> Optional[CraftingNode]:
        """
        构建带有替代路径信息的合成树

        该方法增强基本的树构建逻辑，在构建主路径的同时：
        1. 识别每个节点处可能的替代路径
        2. 标记主路径和替代路径
        3. 将替代路径信息附加到对应的节点

        Args:
            target_item: 目标产物名称
            target_rate: 目标生产速度
            main_path: 选中的主生产路径（配方列表）
            all_available_paths: 所有可用的生产路径（用于识别替代路径）

        Returns:
            带有替代路径标记的合成树根节点
        """
        # 第一步：构建基本的合成树
        root = self.build_crafting_tree(target_item, target_rate, main_path)
        if not root:
            return None

        # 第二步：把每条候选路径建成的临时树都收进来（按物品名对齐，不看对象身份）
        all_node_paths = self._build_candidate_node_paths(
            target_item, target_rate, all_available_paths
        )

        # 第三步：在主路径的每个节点上查找替代路径
        def attach_alternatives(node: CraftingNode):
            """递归地为每个节点附加替代路径"""
            if node.recipe:  # 只对非基础原料节点
                # 查找此节点处的替代路径
                alternatives = self.path_engine.find_alternative_paths_at_node(
                    node, all_node_paths, node.path_id
                )
                # 存储到节点的 alternative_paths 字段
                node.alternative_paths = alternatives

            # 递归处理子节点
            for child in node.children:
                attach_alternatives(child)

        # 执行附加替代路径
        attach_alternatives(root)

        # 第四步：标记路径信息
        self._mark_path_info(root)

        return root

    def _build_candidate_node_paths(
        self,
        target_item: str,
        target_rate: float,
        all_available_paths: List[List[Dict[str, Any]]],
    ) -> List[List[CraftingNode]]:
        """
        把每条候选配方路径建成临时树，并展平成节点列表

        最多处理 alt_candidate_limit 条候选路径：超长的候选集会直接截断，
        避免几百条路径各建一棵树把内存和时间吃满。

        Args:
            target_item: 目标产物名称
            target_rate: 目标生产速度
            all_available_paths: 所有候选生产路径（配方列表的列表）

        Returns:
            节点列表的列表，每条对应一棵临时树的展平结果
        """
        node_paths: List[List[CraftingNode]] = []
        for path in all_available_paths[: self.alt_candidate_limit]:
            try:
                temp_root = self.build_crafting_tree(target_item, target_rate, path)
            except Exception:
                # 单条候选建树失败不该拖垮整个计算
                continue
            if temp_root:
                node_paths.append(self._flatten_tree_to_path(temp_root))
        return node_paths

    # 参与替代路径标注的候选法上限
    alt_candidate_limit: int = 400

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
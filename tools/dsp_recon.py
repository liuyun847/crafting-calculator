#!/usr/bin/env python
"""戴森球计划（DSP）配方数据与计算引擎的外部对账脚本。

做三件事：
1. 数据层：把 FactorioLab 的 DSP 数据集（data.json）与 recipes/DSP.yaml 逐条对照，
   找出设备选择与数值口径的偏差；
2. 计算层：按「每台设备每秒」的修正口径重新生成配方，用引擎算三类产物，
   再与独立线性规划（LP）求解器在同一配方集合下的解对照；
3. 缺陷复现：用一段最小配方说明多输出配方的次要产物没有进入物料平衡。

依赖：PyYAML（项目自带）+ numpy/scipy（本机全局 Python 有，项目 .venv 没有）。
用法：
    python tools/dsp_recon.py                # 用已下载的 data.json，无则自动下载
    python tools/dsp_recon.py --data X.json  # 指定数据集
    python tools/dsp_recon.py --work DIR     # 指定中间产物目录（默认系统临时目录下 dsp-recon）
    python tools/dsp_recon.py --write-fix out.yaml   # 额外输出按秒修正后的配方文件
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import urllib.request
from collections import Counter
from typing import Any, Dict, List, Optional

DATA_URL = "https://factoriolab.github.io/data/dsp/data.json"
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import yaml  # noqa: E402  项目依赖

from data_manager import RecipeManager  # noqa: E402
from calculator import CraftingCalculator  # noqa: E402


# --------------------------------------------------------------------------
# 数据集口径
# --------------------------------------------------------------------------
class Dataset:
    """FactorioLab DSP 数据集：配方 + 设备速度 + 默认选项。"""

    def __init__(self, raw: Dict[str, Any]) -> None:
        """
        Args:
            raw: data.json 解析后的字典
        """
        self.raw = raw
        self.items = {i["id"]: i for i in raw["items"]}
        self.recipes = {r["id"]: r for r in raw["recipes"]}
        defaults = raw.get("defaults") or {}
        self.rank: List[str] = defaults.get("maxMachineRank") or []
        self.excluded = set(defaults.get("excludedRecipes") or [])

    def speed(self, machine_id: str) -> float:
        """取设备速度，缺省按 1.0（采矿机、轨道采集器这类没有 speed 字段）。"""
        return float(self.items.get(machine_id, {}).get("machine", {}).get("speed") or 1.0)

    def pick_machine(self, recipe: Dict[str, Any]) -> str:
        """按 maxMachineRank 规则选设备（与 recipes/DSP.yaml 的生成规则一致）。"""
        producers = recipe.get("producers") or []
        ranked = [p for p in self.rank if p in producers]
        if ranked:
            return ranked[0]
        non_df = [p for p in producers if not p.startswith("df-")]
        return (non_df or producers)[0]

    def per_second(self, recipe: Dict[str, Any]) -> float:
        """单台设备的每秒合成次数 = 设备速度 / 周期。"""
        return self.speed(self.pick_machine(recipe)) / recipe["time"]

    def usable(self) -> List[Dict[str, Any]]:
        """可参与对账的配方：未被默认排除、有产出设备、且不是采集类（有输入）。"""
        return [
            r for r in self.recipes.values()
            if r["id"] not in self.excluded and r.get("producers") and r["in"]
        ]


def load_dataset(path: str) -> Dataset:
    """读入 data.json；本地没有就按 DATA_URL 下载。"""
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        print(f"[下载] {DATA_URL}")
        urllib.request.urlretrieve(DATA_URL, path)
    with open(path, encoding="utf-8-sig") as fh:
        return Dataset(json.load(fh))


# --------------------------------------------------------------------------
# 1. 数据层对账
# --------------------------------------------------------------------------
def reconcile_data(ds: Dataset, dsp_yaml: Dict[str, Any]) -> Dict[str, Any]:
    """把 recipes/DSP.yaml 与数据集逐条对照。

    Args:
        ds: 数据集
        dsp_yaml: 现有 DSP.yaml 解析结果

    Returns:
        dict：设备不符条数、数值不符条数、口径系数分布、以及「按每次合成量直接抄」的配方数
    """
    per_craft = 0
    device_bad, num_bad, factors = [], [], Counter()
    for rid, rec in ds.recipes.items():
        entry = dsp_yaml.get(rid)
        if entry is None:
            continue
        if entry.get("device") != ds.pick_machine(rec):
            device_bad.append((rid, entry.get("device"), ds.pick_machine(rec)))
        # yaml 的数值是否恰好等于「每次合成数量」
        same = True
        for side, src in (("inputs", rec["in"]), ("outputs", rec["out"])):
            got = {k: float(v.get("amount", 0)) for k, v in (entry.get(side) or {}).items()}
            if set(got) != set(src) or any(abs(got[k] - src[k]) > 1e-9 for k in src):
                same = False
        per_craft += int(same)
        factors[round(ds.per_second(rec), 6)] += 1
        for side, src, factorized in (("inputs", rec["in"], True), ("outputs", rec["out"], True)):
            got = {k: float(v.get("amount", 0)) for k, v in (entry.get(side) or {}).items()}
            for k, v in src.items():
                if k in got and abs(got[k] - v * ds.per_second(rec)) > 1e-6:
                    num_bad.append((rid, side, k, got[k], v * ds.per_second(rec)))
    return dict(
        device_bad=device_bad,
        num_bad=num_bad,
        affected=len({row[0] for row in num_bad}),
        per_craft=per_craft,
        total=sum(1 for rid in ds.recipes if rid in dsp_yaml),
        factors=factors,
    )


def write_fixed_yaml(ds: Dataset, path: str, order: List[str]) -> int:
    """按「每台设备每秒」口径重写配方，写成引擎能直接吃的 YAML。

    配方顺序沿用原文件：引擎的选路规则是「配方文件里的第一条」，
    重排顺序会悄悄换掉主路径。

    Args:
        ds: 数据集
        path: 输出路径
        order: 原配方文件的键顺序

    Returns:
        写入的配方条数
    """
    usable = {r["id"]: r for r in ds.usable()}
    fixed: Dict[str, Any] = {}
    for rid in order + [r for r in usable if r not in order]:
        if rid not in usable:
            continue
        rec = usable[rid]
        dev = ds.pick_machine(rec)
        f = ds.per_second(rec)
        speed = ds.speed(dev)

        def cell(qty: float) -> Dict[str, Any]:
            return {"amount": round(qty * f, 9), "expression": f"{qty:g}*{speed:g}/{rec['time']:g}"}

        fixed[rec["id"]] = {
            "device": dev,
            "inputs": {k: cell(v) for k, v in rec["in"].items()},
            "outputs": {k: cell(v) for k, v in rec["out"].items()},
        }
    with open(path, "w", encoding="utf-8") as fh:
        yaml.dump(fixed, fh, allow_unicode=True, sort_keys=False)
    return len(fixed)


# --------------------------------------------------------------------------
# 2. 计算层对账：引擎 vs 独立 LP
# --------------------------------------------------------------------------
def engine_metrics(calc: CraftingCalculator, item: str, rate: float,
                   root_recipe: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """用引擎算一条产线，返回设备数、原料、副产物。

    Args:
        calc: 已加载配方文件的引擎
        item: 目标产物
        rate: 目标速度（个/秒）
        root_recipe: 指定目标产物用哪条配方；None 表示按引擎默认（路径搜索的第一条）

    Returns:
        dict(total, devices, raw, byproducts, unbalanced)
    """
    if root_recipe is None:
        paths = calc.find_production_paths(item)
        if not paths:
            return dict(total=None, devices={}, raw={}, byproducts={}, unbalanced={})
        root_recipe = paths[0][0]
    root = calc.build_aggregated_tree(item, rate, root_recipe)
    devices = calc.get_device_stats(root)
    return dict(
        total=sum(devices.values()),
        devices=devices,
        raw=calc.get_raw_materials(root),
        byproducts=calc.get_byproducts(root),
        unbalanced=calc.get_unbalanced_items(root),
    )


class LpModel:
    """线性规划参考模型：变量是各配方的设备台数，目标是设备总台数最少。

    约束：每个「有非采集配方可生产」的物品，净产出（产出−消耗）≥ 需求。
    采集类物品（没有非采集配方）视为不限量原料，不加约束。
    """

    def __init__(self, ds: Dataset, recipe_ids: List[str]) -> None:
        """
        Args:
            ds: 数据集
            recipe_ids: 参与求解的配方 id 列表
        """
        import numpy as np  # 局部导入：只有对账需要 scipy

        self.np = np
        self.ds = ds
        self.ids = list(recipe_ids)
        self.recipes = {rid: ds.recipes[rid] for rid in self.ids}

    def flow(self, rid: str, item: str) -> float:
        """某配方单台设备对某物品的净流量（产出−消耗，个/秒）。"""
        rec = self.recipes[rid]
        return (rec["out"].get(item, 0) - rec["in"].get(item, 0)) * self.ds.per_second(rec)

    def solve(self, target: str, rate: float) -> Optional[Dict[str, Any]]:
        """求解并返回设备数、原料、剩余副产物与各配方台数。"""
        from scipy.optimize import linprog

        items = {i for rid in self.ids for i in self.recipes[rid]["out"]}
        rows, rhs = [], []
        for it in sorted(items):
            row = [self.flow(rid, it) for rid in self.ids]
            if max(row) <= 0:
                continue  # 只有消耗、没有生产 → 原料边界
            rows.append(row)
            rhs.append(rate if it == target else 0.0)
        res = linprog(self.np.ones(len(self.ids)), A_ub=-self.np.array(rows),
                      b_ub=-self.np.array(rhs), bounds=(0, None), method="highs")
        if not res.success:
            return None
        x = res.x
        devices: Dict[str, float] = {}
        for rid, v in zip(self.ids, x):
            if v > 1e-7:
                dev = self.ds.pick_machine(self.recipes[rid])
                devices[dev] = devices.get(dev, 0.0) + float(v)
        raw, surplus = {}, {}
        touched = items | {i for rid in self.ids for i in self.recipes[rid]["in"]}
        for it in sorted(touched):
            s = sum(self.flow(rid, it) * v for rid, v in zip(self.ids, x))
            if s < -1e-9:
                raw[it] = -s
            elif s > 1e-9 and it != target:
                surplus[it] = s
        return dict(total=float(x.sum()), devices=devices, raw=raw, surplus=surplus,
                    craft={rid: float(v) for rid, v in zip(self.ids, x) if v > 1e-7})


def first_recipe_of(yaml_recipes: Dict[str, Any]) -> Dict[str, str]:
    """配方文件里每个物品的第一条配方（引擎的选路规则）。"""
    first: Dict[str, str] = {}
    for name, entry in yaml_recipes.items():
        for item in (entry.get("outputs") or {}):
            first.setdefault(item, name)
    return first


# --------------------------------------------------------------------------
# 3. 副产物最小复现
# --------------------------------------------------------------------------
def byproduct_demo(workdir: str) -> Dict[str, Any]:
    """多输出配方的最小复现：make_ab 每台设备每秒产 a 1、b 2。

    场景一：最终产品只需要 a → 剩余副产物应当有 b 2/s；
    场景二：a 与 b 都要用 → 一台 make_ab 就够，设备与原料都不该翻倍。

    Returns:
        {"idle": 场景一的引擎结果, "used": 场景二的引擎结果}
    """
    demo_dir = os.path.join(workdir, "demo")
    os.makedirs(demo_dir, exist_ok=True)

    def run(name: str, recipes: Dict[str, Any], target: str) -> Dict[str, Any]:
        path = os.path.join(demo_dir, f"{name}.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            yaml.dump(recipes, fh, allow_unicode=True, sort_keys=False)
        rm = RecipeManager(recipes_dir=demo_dir)
        rm.load_recipe_file(name)
        return engine_metrics(CraftingCalculator(rm), target, 1.0)

    make_ab = {
        "device": "assembler",
        "inputs": {"ore": {"amount": 1, "expression": "1"}},
        "outputs": {"a": {"amount": 1, "expression": "1"},
                    "b": {"amount": 2, "expression": "2"}},
    }
    idle = run("demo_idle", {
        "make_ab": make_ab,
        "use_a": {"device": "assembler",
                  "inputs": {"a": {"amount": 1, "expression": "1"}},
                  "outputs": {"final": {"amount": 1, "expression": "1"}}},
    }, "final")
    used = run("demo_used", {
        "make_ab": make_ab,
        "both": {"device": "assembler",
                 "inputs": {"a": {"amount": 1, "expression": "1"},
                            "b": {"amount": 2, "expression": "2"}},
                 "outputs": {"final": {"amount": 1, "expression": "1"}}},
    }, "final")
    return {"idle": idle, "used": used}


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def fmt(d: Dict[str, float]) -> str:
    """把 {键: 数值} 排成一行，方便贴进文档。"""
    return "、".join(f"{k} {v:.4g}" for k, v in sorted(d.items())) or "（空）"


def main() -> int:
    ap = argparse.ArgumentParser(description="DSP 配方数据与引擎的外部对账")
    ap.add_argument("--data", default=os.path.join(tempfile.gettempdir(), "dsp-recon", "data.json"))
    ap.add_argument("--work", default=os.path.join(tempfile.gettempdir(), "dsp-recon", "work"))
    ap.add_argument("--write-fix", default=None, help="把按秒修正后的配方写到这个路径")
    args = ap.parse_args()

    try:
        import scipy  # noqa: F401
    except ImportError:
        print("需要 numpy/scipy：请用带 scipy 的 Python 运行（项目 .venv 没有装）")
        return 2

    ds = load_dataset(args.data)
    print(f"数据集：{len(ds.items)} 物品 / {len(ds.recipes)} 配方；可对账配方 {len(ds.usable())} 条")

    dsp_path = os.path.join(PROJECT_ROOT, "recipes", "DSP.yaml")
    with open(dsp_path, encoding="utf-8") as fh:
        dsp_yaml = yaml.safe_load(fh) or {}

    os.makedirs(args.work, exist_ok=True)
    fixed_path = os.path.join(args.work, "DSP-seconds.yaml")
    n_fixed = write_fixed_yaml(ds, fixed_path, list(dsp_yaml))
    shutil.copy(dsp_path, os.path.join(args.work, "DSP.yaml"))
    print(f"按秒修正后的配方：{n_fixed} 条 -> {fixed_path}")

    # ---- 数据层 ----
    rep = reconcile_data(ds, dsp_yaml)
    print("\n[数据层] 设备选择不符：", len(rep["device_bad"]), rep["device_bad"][:3])
    print(f"[数据层] 数值不符 {len(rep['num_bad'])} 处，涉及 {rep['affected']}/{rep['total']} 条配方；"
          f"其中 {rep['per_craft']} 条的 amount 恰好等于「每次合成数量」")
    print("[数据层] 修正系数（设备速度/周期）分布：",
          "、".join(f"{k:g}×{v}条" for k, v in sorted(rep["factors"].items())[:12]), "…")

    # ---- 计算层 ----
    rm = RecipeManager(recipes_dir=args.work)
    rm.load_recipe_file("DSP-seconds")
    calc = CraftingCalculator(rm)
    game = rm.get_all_recipes()
    firsts = first_recipe_of(game)
    first_ids = sorted(set(firsts.values()))
    all_ids = sorted(rid for rid in ds.recipes if rid in game)

    cases = [("简单链", "magnetic-coil", 1.0),
             ("带副产物", "plastic", 1.0)]
    print("\n[计算层] 三类产物 @1 个/秒")
    for label, item, rate in cases:
        rm_old = RecipeManager(recipes_dir=args.work)
        rm_old.load_recipe_file("DSP")
        old = engine_metrics(CraftingCalculator(rm_old), item, rate, None)
        eng = engine_metrics(calc, item, rate, None)
        lp_same = LpModel(ds, first_ids).solve(item, rate)
        lp_best = LpModel(ds, all_ids).solve(item, rate)
        print(f"\n  · {label}：{item} @ {rate:g}/s")
        print(f"    引擎（现 DSP.yaml）  设备 {old['total']:.4g}：{fmt(old['devices'])}")
        print(f"    引擎（按秒修正）     设备 {eng['total']:.4g}：{fmt(eng['devices'])}")
        print(f"                        原料 {fmt(eng['raw'])}；剩余副产物 {fmt(eng['byproducts'])}")
        if lp_same:
            print(f"    LP（限引擎同一套配方）设备 {lp_same['total']:.4g}：{fmt(lp_same['devices'])}")
            print(f"                        原料 {fmt(lp_same['raw'])}；剩余副产物 {fmt(lp_same['surplus'])}")
        if lp_best:
            print(f"    LP（全配方最优）      设备 {lp_best['total']:.4g}：{fmt(lp_best['devices'])}")

    # ---- 多配方案例：deuterium 两条产线 ----
    item, rate = "deuterium", 1.0
    main = engine_metrics(calc, item, rate, None)
    alt = engine_metrics(calc, item, rate, game["deuterium"])
    lp_main = LpModel(ds, ["deuterium-fractionation", "plasma-refining"]).solve(item, rate)
    lp_alt = LpModel(ds, ["deuterium", "plasma-refining"]).solve(item, rate)
    lp_best = LpModel(ds, all_ids).solve(item, rate)
    print(f"\n  · 多配方：{item} @ {rate:g}/s（两条产线都在配方文件里）")
    print(f"    引擎·主路径（分馏）    设备 {main['total']:.4g}：{fmt(main['devices'])}；"
          f"原料 {fmt(main['raw'])}；剩余副产物 {fmt(main['byproducts'])}")
    print(f"        LP 限同一套配方     设备 {lp_main['total']:.4g}：{fmt(lp_main['devices'])}；"
          f"原料 {fmt(lp_main['raw'])}；剩余副产物 {fmt(lp_main['surplus'])}")
    print(f"    引擎·use-path（对撞机） 设备 {alt['total']:.4g}：{fmt(alt['devices'])}；"
          f"原料 {fmt(alt['raw'])}；剩余副产物 {fmt(alt['byproducts'])}")
    print(f"        LP 限同一套配方     设备 {lp_alt['total']:.4g}：{fmt(lp_alt['devices'])}；"
          f"原料 {fmt(lp_alt['raw'])}；剩余副产物 {fmt(lp_alt['surplus'])}")
    if lp_best:
        print(f"    LP·全配方最优          设备 {lp_best['total']:.4g}：{fmt(lp_best['devices'])}；"
              f"原料 {fmt(lp_best['raw'])}；剩余副产物 {fmt(lp_best['surplus'])}")

    # ---- 缺陷复现 ----
    demo = byproduct_demo(args.work)
    print("\n[缺陷复现] 配方 make_ab：1 矿 -> 1×a + 2×b（a、b 都是它的产物）")
    print(f"  场景一·只用 a（final 1/s 需要 a 1/s）："
          f"设备 {demo['idle']['total']:.4g}，原料 {fmt(demo['idle']['raw'])}，"
          f"剩余副产物 {fmt(demo['idle']['byproducts'])}（应为 b 2/s）")
    print(f"  场景二·a、b 都要（final 1/s 需要 a 1/s + b 2/s）："
          f"设备 {demo['used']['total']:.4g}，原料 {fmt(demo['used']['raw'])}"
          f"（应为 1 台、矿 1/s）")

    if args.write_fix:
        shutil.copy(fixed_path, args.write_fix)
        print(f"\n修正后的配方已写到 {args.write_fix}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

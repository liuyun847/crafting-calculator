# DSP 外部对账与修复（2026-10-31）

以《戴森球计划》为基准，拿 FactorioLab 的数据集 + 一个独立线性规划（LP）求解器，对 `recipes/DSP.yaml` 和计算引擎做了第一次外部对账，并把查出来的两个缺陷修掉、复验通过。

复现：`python tools/dsp_recon.py`（需要 numpy/scipy 的 Python，项目 .venv 里没有）。

## 结论速览

| # | 发现 | 证据 | 状态 |
|---|---|---|---|
| 1 | DSP.yaml 的 amount 是「每次合成数量」，不是「每台设备每秒」 | 471 条里 470 条的数值恰好等于数据集的单次投料/产出量 | ✅ 已按秒重生成（461 条非采集配方），复验 0 处不符 |
| 2 | 多输出配方的次要产物没进物料平衡，两个产物都要用时机器还翻倍 | 最小配方「1 矿 → a 1 + b 2」：只用 a 时剩余副产物为空（应 b 2/s）；a、b 都要用时 3 台（应 2 台）、矿 2/s（应 1/s） | ✅ 已按「配方块」记账并补 4 条回归测试 |
| 3 | 主路径 = 配方文件第一条，不追求最优（已知限制） | deuterium 1/s：默认路线 104 台，换产线 8.5 台，LP 最优 2.5 台 | ⚠️ 未改：属设计取舍，用 `alts`/`use-path` 手动切 |

修复后的判据：**每条链路「物品→配方」唯一时，引擎解与 LP 解逐位相等**（0.8333 / 6.167 / 104 / 8.5 全部对上）；抽查 9 个目标，7 个完全一致，另 2 个都有解释（见文末「遗留」）。

## 方法与口径

- **数据源**：FactorioLab 的 DSP 数据集 `https://factoriolab.github.io/data/dsp/data.json`（版本 `0.10.29.21950`，489 物品 / 496 配方），与生成 `recipes/DSP.yaml` 时用的是同一份。
- **设备选择**：按数据集的 `maxMachineRank` 规则取。复现结果与 DSP.yaml **0 处不符**，说明这套规则就是当初的生成规则。
- **速率口径**：单台设备每秒产量 = 每次合成量 × 设备速度 ÷ 周期秒。
- **参考解**：独立 LP 模型（`scipy.optimize.linprog`，目标 = 设备总台数最少，变量 = 各配方的设备台数，约束 = 每种物品净产出 ≥ 需求）。采集类物品（矿、原油、水、光子）视为不限量原料，不加约束——与引擎「采集配方不展开」的口径一致。
- **对照方式**：同一份数据跑三遍——现配方文件的引擎结果、LP 限「引擎用的那套配方」、LP 全配方最优。

## 一、数据层：口径整体错位（已修）

修复前的偏差：数值不符 1658 处，涉及 **451 / 471** 条配方——DSP.yaml 的 amount 直接等于数据集的单次合成量，既没乘设备速度，也没除周期。只有系数（设备速度 ÷ 周期）为 1 的 20 条碰巧正确。

| 配方 | 周期 | 设备（速度） | 每次合成 | 正确 个/秒 | 旧值 | 现值 |
|---|---|---|---|---|---|---|
| magnetic-coil | 1s | df-recomposing-assembler（×3） | 2 | 6 | 2 | 6 |
| magnet | 1.5s | df-negentropy-smelter（×3） | 1 | 2 | 1 | 2 |
| plasma-refining | 4s | oil-refinery（×1） | 1 氢 / 2 精炼油 | 0.25 / 0.5 | 1 / 2 | 0.25 / 0.5 |
| plastic | 3s | quantum-chemical-plant（×2） | 1 | 0.6667 | 1 | 0.6667 |
| deuterium | 2.5s | miniature-particle-collider（×1） | 5 | 2 | 5 | 2 |
| artificial-star | 30s | df-recomposing-assembler（×3） | 1 | 0.1 | 2 | 0.1 |
| antimatter-fuel-rod | 24s | df-recomposing-assembler（×3） | 2 | 0.25 | 2 | 0.25 |

处理：脚本按「每次合成量 × 设备速度 ÷ 周期秒」重写配方，保留原配方顺序（引擎的选路规则是「文件里第一条」，重排会悄悄换主路径），覆盖 `recipes/DSP.yaml`。复验：数值不符 **0 处**。

### 三条「已知口径问题」的核实

1. **旧文件声称「16 条长工时配方已整批转换」——没生效**。`time ≥ 10` 的 30 条配方旧值仍等于单次合成量。重生成后已按秒。
2. **三条批量存疑的配方，批量本身抄对了**。`df-crystal-explosive-unit`（24s 出 8）、`antimatter-fuel-rod`（24s 出 2）、`deuteron-fuel-rod`（12s 出 2）的投入/产出数量与数据集一致；错的是没除周期乘速度。**批量是否符合游戏**已在 2026-11-03 用游戏数据导出 + 中英 Wiki 交叉确认（见 §五），仍未实机实测。
3. **能量兑换器蓄/放互引确认存在**：`accumulator-full` 与 `accumulator-discharge` 互为原料，各自 0.1/s。进线性规划会形成零成本循环，对账模型把这两条排除；引擎侧靠「成环取叶子」截断。

## 二、计算层：修复后三类产物对照

目标都是 1 个/秒。

| 案例 | 引擎 | LP（限同一套配方） | LP（最优） | 判定 |
|---|---|---|---|---|
| 简单链 `magnetic-coil` | 0.8333 台（电弧熔炉 0.6667 + 重组制造台 0.1667）；铁 1/s、铜 0.5/s | 0.8333 台，同上 | 0.8333 台 | ✅ 三方一致 |
| 带副产物 `plastic` | 6.167 台；煤 2/s、原油 2/s；**剩余氢 1/s** | 6.167 台；同上；剩余氢 1/s | 6.167 台 | ✅ 引擎与 LP 逐位一致（修复前剩余氢是空的） |
| 多配方 `deuterium`（主路径·分馏） | 104 台（fractionator 100 + oil-refinery 4）；原油 2/s；剩余精炼油 2/s | 104 台，同上 | 2.5 台（对撞机 + 质能存储产氢，临界光子当外购） | ⚠️ 选路差异：引擎比最优贵 41 倍 |
| 同上（`use-path` 切对撞机） | 8.5 台（collider 0.5 + oil-refinery 8）；原油 4/s；剩余精炼油 4/s | 8.5 台，同上 | — | ✅ 与 LP 逐位一致 |

## 三、缺陷复现（已修）

最小配方：`make_ab` 每台每秒产 a 1、b 2（耗矿 1）。

| 场景 | 修复前 | 修复后 (= LP) |
|---|---|---|
| 只用 a（final 1/s 要 a 1/s） | 设备 2、矿 1/s、**剩余副产物空** | 设备 2、矿 1/s、**剩余 b 2/s** |
| a、b 都要（final 1/s 要 a 1/s + b 2/s） | 设备 **3**、矿 **2/s** | 设备 **2**、矿 **1/s** |

修法（`calculator.py`）：

- `_recipe_key` / `_collect_recipe_blocks`：把树里同一个配方的多个产物节点认成「配方块」，台数取各产物「需求 ÷ 单台产出」的最大值。
- `build_aggregated_tree`：按配方块分配台数并把需求重新传播，迭代到台数稳定（最多 5 轮），上游原料不再按产物份数翻倍。
- `_collect_material_balance`：按配方块记账——每个产物都记产量、每个输入都记需求；手搭的测试树没填配方 inputs/outputs 时退回子节点记录的量，行为与旧实现一致。
- `get_device_stats` / `_count_total_devices`：按配方去重，多输出配方只算一套机器。
- 回归测试：`tests/test_multi_output_recipes.py`（4 条：次要产物进副产物、两产物共用一套机器、共用中间件需求累加、总设备数不重复计）。

## 四、复现与产物

```powershell
Set-Location crafting-calculator
python tools/dsp_recon.py                      # 数据层 → 计算层 → 缺陷复现
python tools/dsp_recon.py --write-fix out.yaml # 额外导出按秒修正后的配方文件
```

脚本在系统临时目录 `%TEMP%\dsp-recon` 下留中间件：`data.json`（数据集）、`work\DSP.yaml`（现文件副本）、`work\DSP-seconds.yaml`（按秒版）。

## 五、三条批量配方的外部复核（2026-11-03）

上一轮（§一）只证明了「`recipes/DSP.yaml` 与 FactorioLab 的 DSP 数据集一致」，没证明「数据集与游戏一致」——三条配方的批量（每次合成量）因此留了尾巴。本机没装《戴森球计划》，这一轮换成游戏数据导出 + 中英 Wiki 交叉确认，不再拿数据集自证。

| 配方 | 每次投入 | 每次产出 | 耗时 | 设备 | 与数据集是否一致 |
|---|---|---|---|---|---|
| `antimatter-fuel-rod`（反物质燃料棒） | 反物质 12、氢 12、湮灭约束球 1、钛合金 1 | 2 | 24 s | 制造台 Mk.I/II/III、重组式制造台 | 一致 |
| `deuteron-fuel-rod`（氘核燃料棒） | 重氢 20、超级磁场环 1、钛合金 1 | 2 | 12 s | 制造台 Mk.I/II/III、重组式制造台 | 一致 |
| `df-crystal-explosive-unit`（晶石爆破单元） | 爆破单元 8、卡西米尔晶体 1、晶格硅 8 | 8 | 24 s | 化工厂、量子化工厂（速度 ×2） | 一致 |

来源与可信度（由强到弱）：

1. **游戏数据导出（最强）**：`DSPCalculator/dsp-calc` 的 [`data/Vanilla.json`](https://github.com/DSPCalculator/dsp-calc/blob/main/data/Vanilla.json)——反物质燃料棒 Recipe 44、氘核燃料棒 Recipe 41、晶石爆破单元 Recipe 135。文件是 `RecipeProto` 形态：物品/建筑用数字 ID、时间用原始 tick（60 tick/s），离游戏内定义最近。另一份 [`yuki-216/dsp-calc-opt`](https://github.com/yuki-216/dsp-calc-opt) 与它**同源**（与既有调研结论一致），只能算同一谱系，不能当成「两份独立导出」。
2. **站内数据包**：`dsp-calc.pro` 的 [`game-data-DojSGthr.js`](https://dsp-calc.pro/assets/game-data-DojSGthr.js)，标 v0.10.31.24710，三条数值与导出逐项相符。
3. **英文 Wiki（中等）**：模板由数据渲染，可能滞后于版本——[Antimatter_Fuel_Rod](https://dsp-wiki.com/Antimatter_Fuel_Rod)、[Deuteron_Fuel_Rod](https://dsp-wiki.com/Deuteron_Fuel_Rod)、[Crystal_Explosive_Unit](https://dsp-wiki.com/Crystal_Explosive_Unit)。制造台三档速度 0.75 / 1 / 1.5（Mk.I/II/III，另加重组式 ×3）与耗电 270 / 540 / 1080 / 2700 kW，与导出数据逐位吻合。
4. **中文 Wiki（中等，兼作中文名对照）**：[公式合集](https://wiki.biligame.com/dsp/%E5%85%AC%E5%BC%8F%E5%90%88%E9%9B%86)（配方行）、[晶石爆破单元](https://wiki.biligame.com/dsp/%E6%99%B6%E7%9F%B3%E7%88%86%E7%A0%B4%E5%8D%95%E5%85%83)。
5. **二手旁证（最弱，只有数量、没有耗时）**：[游民星空 2021-06-20](https://www.gamersky.com/handbook/202106/1399093.shtml)「燃料棒金属材料减半」把湮灭约束球 / 钛合金从 2 降到 1，此后未再变——正好解释数据集里为什么是 1 个。

**证据等级**：原始 tick + 数字 ID 的导出数据最高；Wiki 是模板渲染，可能滞后；二手公告最弱，只用来解释「为什么是 1 个」。三类来源对三条配方的投入、产出、周期结论一致。

**遗留风险**：本轮仍是外部交叉确认，**没有实机游戏内实测**（本机无游戏）。来源都停在 0.10.3x，若官方其后改过配方就看不到旧值；但 2024–2026 多次抓取数值未变，风险低。

附注：中文官方名是「制造台 Mk.I/II/III」+「重组式制造台」（「组装机」是 Factorio 的叫法）；deuterium 中文是「重氢」；晶石爆破单元随 2023-12 免费大版本「黑雾来袭」加入，不是付费 DLC，仍在配方表里。

**结论**：三条配方的批量与周期与游戏一致，`recipes/DSP.yaml` 不需要改；引擎「每次合成量 × 设备速度 ÷ 周期」的换算逐条验算通过——反物质燃料棒 2 × 3 ÷ 24 = 0.25/s、氘核燃料棒 2 × 3 ÷ 12 = 0.5/s、晶石爆破单元 8 × 2 ÷ 24 = 0.6667/s，与文件里的 `amount` 逐位相同。

## 六、遗留

1. **游戏内实测**：`df-crystal-explosive-unit` / `antimatter-fuel-rod` / `deuteron-fuel-rod` 三条配方的批量口径已由外部来源交叉确认（见 §五），仍未在实机里核对。
2. **网页数值对照**（可选）：现在对的是 FactorioLab 的**数据集** + 独立 LP 求解，不是它网页上显示的数字（它在前端算，没有 API）。要对网页数字得上浏览器自动化。
3. **副产物替代**（引擎按「每个物品一条配方」展开，不拿别条配方的副产物顶需求）：`space-warper` 1/s 引擎 1103.8 台、LP 1078.3 台，差 2.4%。差异全在氢：引擎只让氢走等离子精炼（40 台油精炼厂），LP 用「质能存储」的副产氢顶掉（省 34 台）。其它设备逐个对得上，不是算术错误。
4. ~~`universe-matrix` 无路径~~ **已修**（同日稍晚，两轮）：先加「贪心链」兜底，随后把整块路径枚举退役——建树只取目标物品的配方，替代路径从树上推导，`max_path_length` / `max_route_candidates` / 深度退避全删。现在 `universe-matrix` 8 ms 算出 49 个节点、703 台设备（LP 671 台，差 4.8%，与 `space-warper` 同因）。
5. **选路最优**：主路径仍是「文件里第一条」，多配方物品靠 `alts`/`use-path` 手动切；要做全组合最优得把 LP 接进引擎（现在只在 `tools/dsp_recon.py` 里）。

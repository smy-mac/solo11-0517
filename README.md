# 沥青路面拌和、压实与接缝灌封实绩簿

离线使用 Python 3.11+ 标准库。工作账与演示均使用 SQLite。所有材料、参数和判定属于合成训练，适用范围为本账内的实绩及施工质量移交。

```sh
python3 -B -m pave --help
python3 -B -m pave init --db /tmp/pave-training.sqlite
python3 -B -m pave demo --scenario new-edge
python3 -B -m unittest
```

`demo` 每次从独立临时账本开始，返回回执和最终报告。场景还有 `mix-ok`、`mix-denied`、`strip-ok`、`strip-denied`、`joint-ok`、`joint-denied`、`cooling-interruption`、`thermal-refit`、`blend-ok`。演示中的载荷由 `pave/demo.py` 构造，手工建账可以通过同样的公开命令逐条载入。

## 写入和查询

写入命令以 `--event /tmp/event.json` 读取本地 UTF-8 文件，也可用 `--json`。`event_id` 全库唯一。`object` 是锅、条带、缝或所发布版本等主对象的名称。`minute` 是非负整数，`type` 可省略，填写时须与命令一致。`generation` 用于单格或单段实作，首代为 1。卸料单中的每个分配项分别指定代次。

```sh
python3 -B -m pave strip external-batch --db /tmp/pave-training.sqlite --json \
  '{"event_id":"supply-1","object":"outside","minute":0,"data":{"mass":25000,"temperature":1540,"proof":"训练外供证明"}}'
python3 -B -m pave show --db /tmp/pave-training.sqlite batch outside
python3 -B -m pave show --db /tmp/pave-training.sqlite event supply-1
```

`show` 也可用 `aggregate A`、`binder D`、`sealant standard` 查逐源账，或用 `strip road`、`joint seam` 查当前全貌，或用 `blend T` 查合铺单（格代次、建议配料、各锅实时余额、逐格开闸回执与残料依据）。`cell road a`、`section seam x` 可加 `--generation 1` 查旧代，或用 `--minute 20` 查询有效碾压余时或清理时效。查询分钟用于当前快照的公式求值，历史决定保留原有评价时点和证据。

相同事件键及规范化载荷返回原回执。`EVENT_CONFLICT` 表示同键异文。业务拒绝保留回执，补办使用新键并以 `retry_of` 引用原事件。SQLite 故障回滚业务和回执，查无原回执后可以重传原键。分钟在实际影响对象、库存与依赖上单调递增，同分钟按提交序号排序。退出码 `0` 对应 `accepted` 和 `accepted_nonconforming`，`2` 对应 `rejected`，`3` 对应 `storage_failure`。`accepted_nonconforming` 表示已经发生的实作或已记录的核定未满足条件。

## 拌和生产

| 命令 | `data` 字段 |
| --- | --- |
| `mix publish-grading` | `sieves` 递增孔径数组，`passing` 对应累计通过率数组 |
| `mix aggregate-bin` | `mass`, `component`, `grading`（筛分版本） |
| `mix binder-lot` | `mass`, `component` |
| `mix publish-recipe` | `sieves` 为 `[孔径, [下限, 上限]]` 数组，另有 `binder_ratio`, `mass_range`, `temperature`, `heat_capacity`（组分到热容映射）, `evaporation` |
| `mix produce` | `recipe`，可选 `plan`（`target_mass` 和 `sources`，每条来源含 `kind` 与 `source`） |
| `mix charge` | 投料单 `id` 和 `lines`，每行含 `kind`（`aggregate_bin` 或 `binder_lot`）、`source`、`mass`、`temperature`，集料另填 `moisture` |
| `mix release-batch` / `mix discard` | `{}` |

锅从 `in-pot` 开始。投料扣湿料和沥青账。干料进入筛分分母，干料与沥青均进入热容之和。训练模型全蒸发且无锅体散热。`release-batch` 将合格锅转为 `released`，失败锅转为 `held`，可沿用原配方追加真实投料再核定或 `discarded` 报废。`SIEVE_LOW/HIGH` 的证据按孔列出，另有 `BINDER_RATIO`、`BATCH_MASS`、`BATCH_TEMPERATURE`、`NO_DRY_AGGREGATE`、`NO_BINDER`、`NO_HEAT_CAPACITY`。正常小锅产量 220 g，实水 10 g，筛分 4400、7100，热量 372000，扣项 2400，热容 240，出锅温度 1540。沥青温度降低 6 单位时，出锅温度为 1539。

## 条带施工

| 命令 | `data` 字段 |
| --- | --- |
| `strip publish-rule` | `density`, `thickness`, `cooling`, `roller_temperature`, `initial`, `increment`, `prediction_min`, `core_min`, `cool_max` |
| `strip open` | 默认 `rule` 和 `cells`，每格含 `id`, `rect`（`[x0,y0,x1,y1]`），可选 `area`, `rule` |
| `strip external-batch` | `mass`, `temperature`, `proof` |
| `strip unload` | 卸料单 `id`, `batch`, `mass`, 实测 `temperature`, `allocations`（每项 `cell`, `generation`, `mass`） |
| `strip compact` | `cell`, 遍次 `id` |
| `strip core` | `cell`, 芯样 `id`, `x`, `y`, `density`（基点） |
| `strip handover` | `cell` |
| `strip remove` | `cell`, 实清 `mass`，可选新代 `rule` |

条带格从 `awaiting-unload` 到 `awaiting-handover`，达标后 `handed-over`。未移交格可清除至 `removed`，原扣锅质量转废。已放行自产锅和独立外供锅共享卸料入口。每格厚度使用该格实卸量、面积和规则密度。25000 g、1000000 mm²、5/2 g/cm³ 得到 10 mm，少 1 g 发出 `THICKNESS_LOW`。越过冷却有效窗的遍次保留 `ROLLER_TOO_COLD` 或 `ROLLER_TOO_HOT`，预测值保持不变。移交同时检查 `PREDICTED_DENSITY_LOW`、`CORE_MISSING`、`CORE_DENSITY_LOW`、`NOT_COOL` 等。`CORE_OUTSIDE_CELL` 使用半开矩形判定。

## 合铺（blend）

几个已放行锅合铺一条带、但各格筛分门槛不同时，用合铺单逐格兑现。主实现为 `pave/blend.py`，经同一事件入口接入（系统名 `blend`），重复测试在 `test_blend.py`（`python3 -B -m unittest` 一并运行）。

开条带时可给个别格绑定合铺配方版本（`mix publish-recipe` 发布的版本，取其各筛孔上下限与油石比限值；格自身的 `rule` 仍是厚度/密度/碾压用的施工规则）：

```json
{"id":"a","rect":[0,0,100,40],"blend_recipe":"RA"}
```

`blend_recipe` 也接受别名 `recipe`；未绑定的格仍是普通格，照常走 `strip unload`，也可以使用这些锅的未扣余额。绑定了合铺配方的格不能再走普通单锅卸料（`BLEND_TICKET_REQUIRED`）。

| 命令 | `data` 字段 |
| --- | --- |
| `blend ticket` | `strip`，`cells`（每项 `cell`、整克 `mass`，可选 `generation` 核对当前代次、`recipe` 覆盖格绑定），`pots`（可用锅号数组） |
| `blend unload` | 卸料单 `id`、`cell`、实测 `temperature`、`draws`（每项 `batch`、整克 `mass`）；格代次走事件顶层 `generation`，事件 `object` 为合铺单号（`data.ticket` 可显式给出） |

锅成分只认 `mix release-batch` 已落账的放行结果：`decision.mass/dry/binder/sieves[].passing`。同一锅视为均匀混合，从一锅取 `x` 整克即按 `x / 原放行质量` 比例带走干集料、沥青和各孔干料通过量；合铺先加总，再以合计干集料为分母算各孔通过率与油石比，全程 `Fraction` 精确运算。待放行锅（`BATCH_NOT_RELEASED`）、筛分证据不齐的锅和只有凭证/重量/温度的外供锅（`BLEND_SOURCE_EVIDENCE_MISSING`）不能作料源；某格配方需要而锅证据缺少的孔径不参与该格配料。

**日常签发口径选定为“可兑现范围”（`mode="feasible-range"`，申请人无需填模式）。** `blend ticket` 签发前用精确整数规划为整张单找出一套可行配料：每格配方（全部筛孔与油石比）达标、`mass` 按该格面积与施工规则密度算出的厚度落在 `thickness` 区间、各格从同一锅取量合计不超过实账 `remaining`。签发文只存建议配料 `plan`、逐格依据 `basis`（精确通过率/油石比/厚度）和预计余额，**不扣料、不预占锅**；整单无解返回 `BLEND_INFEASIBLE`。

开闸 `blend unload` 对一格按秤上实际的逐锅克数受理，先核该格实配与厚度，再按扣除本笔后的锅余额，证明同单所有未铺格仍存在一套合格整数配料（残料方案写入回执 `residual`，实际克数与逐锅实带干料/沥青写入 `draws`）。任一层不过即整笔回滚：该格实配不合格给 `SIEVE_LOW/SIEVE_HIGH/BINDER_RATIO`；锅余额不足给 `INSUFFICIENT_BATCH`；本格自身合格但会使其余格做不完给 `BLEND_RESIDUAL_INFEASIBLE`。受理后在同一事务内逐锅扣账并写 `inventory_movement`（带 `ticket/cell/generation` 链接）、记 `unload_receipt`（属条带 `road` 的卸料实绩），并把格推进到 `awaiting-handover`，其 `unload` 含现场 `temperature` 与事件 `minute`，后续 `strip compact/core/handover` 与 `compaction.py` 原规则完全不变。同一 `event_id` 重送返回原回执；合铺单与回执可用 `show blend <ticket>`、`show event <event_id>`、`show strip <strip>`（`unloads` 含合铺卸料）查询。拆除未移交格走原 `strip remove`：旧代质量转废、新代次继承 `blend_recipe`；旧单只快照旧代次，不能给新代次开闸（`STALE_GENERATION`），新代次需另开合铺单。

训练核对数：细锅 F 单孔通过率 100%、粗锅 C 为 0%，两锅干集料∶沥青均为 4∶1（油石比 1/4）；A 格允许该孔 40%–60%（`[4000,6000]` 基点），B 格恰好 50%（`[5000,5000]`），两格各 100 g、厚度规则允许。F 余 90、C 余 110 时，签发唯一紧平衡为 A `F40/C60`、B `F50/C50`；此时 A 报 `F41/C59` 虽自身达标，开闸必被 `BLEND_RESIDUAL_INFEASIBLE` 挡住。另一账 F 被普通卸料先用 1 g（余 89）、C 补到 111（总重仍 200），同样申请签发即 `BLEND_INFEASIBLE`。两锅均余 110 时，A 实报 `F60/C40`（恰在 60% 边界）可当场受理，回执残料证明 B 仍可 `F50/C50`；此后普通格从 F 卸 1 g（F 余 49），B 的 `F50/C50` 报送即被拒。

## 分段灌封

| 命令 | `data` 字段 |
| --- | --- |
| `joint publish-rule` | `width`, `depth`, `cleaning_life`, `alpha`, `offsets`, `cure_temperature`, `cure_minutes` |
| `joint publish-sealant` | `temperature`, `strain`, `life` |
| `joint sealant-batch` | `spec`, `volume`，可选 `made_at` |
| `joint substrate` | `grid_length`, `edge_length`, `temperature`, `proof` |
| `joint open` | `source`, `rule`, `sections`（每项 `id`, `span`，可选 `rule`, `reference_cell`, `neighbors`） |
| `joint cut` | `section`, 实切单 `id`, `length`, `width`, `depth` |
| `joint prep` | `section`, `action`（`clean`, `dry`, `wet`） |
| `joint seal` | `section`, `batch`, 实灌 `volume`, `substrate_temperature` 与胶料 `temperature` |
| `joint thermal` | `section`, 新 `targets` |
| `joint cure` | `section`, `start`, `end`, 实测 `temperature` |
| `joint finish` | `section` |
| `joint remove` | `section`, 实拆 `volume`，可选新代 `rule` |

既有道路 `source` 形如 `{"substrate":"old"}`。施工来源形如 `{"strip":"road","cell":"a","edge":"right","neighbors":["b"]}`，边名可取 `left`、`right`、`bottom`、`top`。内部段另用 `reference_cell` 指定其中一侧为热位移参照。`span` 表示从边的较小坐标起算的半开距离区间。应在邻接关系改变的位置划分段，并可用段内 `neighbors` 覆盖共同默认值。`EDGE_NOT_HANDED_OVER` 表示引用关系中有未移交格。

每段从 `awaiting-cut` 经 `cut`、`ready` 到 `curing`、`complete`。最新实切重置准备证据。清理寿命与胶料有效期为半开区间，过期分别报告 `CLEANING_EXPIRED` 与 `SEALANT_EXPIRED`。受潮拒绝灌注时报告 `SUBSTRATE_WET`。100 × 10 × 5 mm 的槽体积为 5000 mm³，`SEAL_VOLUME` 适用于 4500 至 5500 mm³ 之外的申请。初始温区取参照温度加版本偏移，观测可更新温区。按两端槽宽和绝对应变检查 `GAP_TOO_WIDE`、`GAP_TOO_NARROW`、`GAP_NONPOSITIVE`、`STRAIN_EXCEEDED`。已灌失配进入 `refit-required`，实拆转 `removed`，废胶不回库存。固化只累计温窗内已结束、不重叠的区间，`CURE_OVERLAP` 拒绝重叠，`CURE_INCOMPLETE` 表示当前证据仍不足。

## 单位和版本

实测质量、面积、温度、长度、胶量分别为 g、mm²、0.1 °C、mm、mm³，时间为分钟。含水率、筛分和密实度读数用基点。密度、热容、膨胀系数等可写为整数或 `"5/2"` 形式的分数字符串。输出中精确量带 `numerator`、`denominator` 与两位小数 `display`，舍入发生在显示时。规格和温度范围包括两端。发布后的规则名不可重用。新锅、格代次和段代次选用对应规则名，已绑定的版本与原有决定保留在账内。`MISSING_SOURCE`、`OUT_OF_ORDER`、`STALE_GENERATION` 分别表示找不到来源、早于已提交水位、代次与当前实作不符。

# 沥青路面拌和、压实与接缝灌封实绩簿

离线使用 Python 3.11+ 标准库。工作账与演示均使用 SQLite。所有材料、参数和判定属于合成训练，适用范围为本账内的实绩及施工质量移交。

```sh
python3 -B -m pave --help
python3 -B -m pave init --db /tmp/pave-training.sqlite
python3 -B -m pave demo --scenario new-edge
python3 -B -m unittest
```

`demo` 每次从独立临时账本开始，返回回执和最终报告。场景还有 `mix-ok`、`mix-denied`、`strip-ok`、`strip-denied`、`joint-ok`、`joint-denied`、`cooling-interruption`、`thermal-refit`。演示中的载荷由 `pave/demo.py` 构造，手工建账可以通过同样的公开命令逐条载入。

## 写入和查询

写入命令以 `--event /tmp/event.json` 读取本地 UTF-8 文件，也可用 `--json`。`event_id` 全库唯一。`object` 是锅、条带、缝或所发布版本等主对象的名称。`minute` 是非负整数，`type` 可省略，填写时须与命令一致。`generation` 用于单格或单段实作，首代为 1。卸料单中的每个分配项分别指定代次。

```sh
python3 -B -m pave strip external-batch --db /tmp/pave-training.sqlite --json \
  '{"event_id":"supply-1","object":"outside","minute":0,"data":{"mass":25000,"temperature":1540,"proof":"训练外供证明"}}'
python3 -B -m pave show --db /tmp/pave-training.sqlite batch outside
python3 -B -m pave show --db /tmp/pave-training.sqlite event supply-1
```

`show` 也可用 `aggregate A`、`binder D`、`sealant standard` 查逐源账，或用 `strip road`、`joint seam` 查当前全貌。`cell road a`、`section seam x` 可加 `--generation 1` 查旧代，或用 `--minute 20` 查询有效碾压余时或清理时效。查询分钟用于当前快照的公式求值，历史决定保留原有评价时点和证据。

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

## 铣刨交接（同条带单格全厚度维修）

| 命令 | `data` 字段 |
| --- | --- |
| `milling assess` | `strip`, `cell`, `generation`（随事件 `generation` 同传）, `damage`（`[x0,y0,x1,y1]` 半开矩形）, `cuts`（南北向直切线 x 坐标，可含原格右边） |
| `milling mill` | `plan`, 选中的 `cut`, `removals`（每项 `joint`, `section`, `generation`, 实拆 `removed_volume`） |

核定把每条切线还原成铣刨矩形（格底到格顶、线以西），核对破损矩形是否完整落在内侧，并把 `pave/joint.py` 已登记的当前施工段从段上相对坐标还原为现场边坐标。独立基面（`substrate`）开出的段不参与。段按几何分为整段落在拆除侧、整段留在原位、被切线从中截断三类；单点相碰不算拆除，切穿段内部则该线报 `SECTION_SPLIT` 拒绝，从邻格一侧开出的共边段同样纳入核定。查询 `show milling <计划>` 可看每条线的铣刨面积、须拆段及实灌胶量、保留段，以及挡住被拒切线的段。

日常推荐口径固定为 `least-milling`：在完全覆盖破损且不截断任何既有段的合格线中，取铣刨面积最小（并列再取须拆实灌胶量最小）。班组仍可在合格线中另选一条实作；不同合格线给出的接缝施工清单不同。短于原格右边的切线会在维修块与保留块之间留下一条格内新边，登记为留给接班人的另行开缝工作，须等维修块移交后才能开。

实作引用核定时的铺格代次、切线和完整拆缝清单，逐条确认实拆胶量：已灌段按实灌量全拆（`REMOVAL_VOLUME_MISMATCH`），无胶段也须关闭（`removed_volume` 为 0）。核定后若有新受影响段开工、换代或须拆段实灌量变化，重算指纹不符即报 `PLAN_STALE`，旧清单作废；清单缺段或多段报 `REMOVAL_LIST_MISMATCH`，两笔实作争用同一代时第二笔报 `PLAN_ALREADY_USED`，失败不留下半次铣刨。铺料按原格均匀摊铺以面积比分摊，废料与原位保留料精确保留分数克、加总等于原实卸量，均不回锅。拆胶、废料、现行格与接缝状态在同一事务入账。退役段状态为 `removed`，不能再灌胶、固化或靠一次 `thermal` 测温复活（`SECTION_RETIRED`），历史完工回执与实耗仍可查；重开账簿重送原事件只取回原回执。

局部铣刨后，保留块以 `格id#retained-代次` 建为新格，移交依据注明原格、原代与实际保留范围；维修块取下一代并经 `pave/strip.py` 原有的实卸、碾压、取芯、移交流程，不能借原格芯样提前开缝（维修块移交前开格内新边报 `EDGE_NOT_HANDED_OVER`）。留在保留侧的共边段，其在役依据改指保留块，但热位移计算仍用实灌时原参考长度（如 1000 mm）与原灌胶快照，不采用缩窄后的宽度；例如原灌宽 10、基温 200、宽窗 [8,12]、热系数 1/10000、应变上限 1/5，报目标 [179,221] 时算出 12.10 与 7.90，段转 `refit-required`，原完工回执保留，且测温不撤销两侧铺格移交。整格方案（切线等于原格右边）不建保留块，所有贴边段连同胶量一并退役，邻格自身的铺格移交仍然有效。

## 单位和版本

实测质量、面积、温度、长度、胶量分别为 g、mm²、0.1 °C、mm、mm³，时间为分钟。含水率、筛分和密实度读数用基点。密度、热容、膨胀系数等可写为整数或 `"5/2"` 形式的分数字符串。输出中精确量带 `numerator`、`denominator` 与两位小数 `display`，舍入发生在显示时。规格和温度范围包括两端。发布后的规则名不可重用。新锅、格代次和段代次选用对应规则名，已绑定的版本与原有决定保留在账内。`MISSING_SOURCE`、`OUT_OF_ORDER`、`STALE_GENERATION` 分别表示找不到来源、早于已提交水位、代次与当前实作不符。

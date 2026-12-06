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

## 压路机离线排班

| 命令 | `data` 字段 |
| --- | --- |
| `roller open-shift` | `roller`, `strip`, `start`, `start_minute`, `cells`（每项 `cell`, `generation`, `point`, `duration`），作业点用 `points`（`id` 与整数 `coordinate`）或整数分钟 `travel` 矩阵（每项 `from`, `to`, `minutes`）给出，可选 `policy`（`robust` 或 `earliest`，默认 `robust`） |
| `roller downtime` | 停机单 `id`, `start`, `minutes` |
| `roller continue` | 可选 `policy`，否则沿用上一版口径 |

开班登记一台压路机、起始作业点和分钟、各作业点之间的整数转场用时、每格一道碾压的正整数用时，以及本班负责的当前格代次。每班最多八格、十二道待做碾压。欠道数由原 `prediction_min` 门槛与格上已有有效遍次算出；尚未实卸、没有碾压窗或不欠道的格不能入班。排班只读原 `compaction.window` 的温窗裁定，按每道**完成分钟**是否落入半开温窗判定，允许在作业点等待越过高温上限，也允许同一格的多道碾压分开做。`NO_ROLLER_WINDOW`、`WINDOW_MISSED` 表示排不出可执行表，此时机器和各格均不被占用。

`earliest` 最小化全班预计完工分钟；默认的 `robust` 以该表为底，仅当换一个首道能换来严格更大的停机余量时才改道。回执给出 `finish`（预计完工分钟）、`slack`（首道完成后还能容纳的最长停机分钟）和逐条授权（`cell`, `point`, `start`, `end`, `arrival`, `waited`）。

转场与实碾独占机器。受班表管理的格在 `strip compact` 中须同时报 `shift`, `version`, `start`, `end`：机读回执与原 `roller_pass` 实绩在同一事务提交，并核对从上一实作位置出发的转场是否来得及。省略班表字段（`SCHEDULE_FIELDS_REQUIRED`）、引用旧版（`STALE_PLAN_VERSION`）、与授权分钟或停机区间重叠（`PASS_NOT_AUTHORISED`、`ROLLER_OCCUPIED`）都不能另记一道；同键重传只回原回执、不重复计遍。未纳入班表的格仍按原口径直接报送。

首道完成后报送停机：剩余授权立即置为 `invalidated`，班表进入 `awaiting-continuation`。`roller continue` 从压路机实际停下的作业点和停机结束分钟续排，已兑现的前缀不动，绝不把机器挪回原点或重做已完成的道；续排成功生成新版本授权，失窗则拒绝（`WINDOW_MISSED`，回执 `detail.losses` 给出失窗格和原因），班表由 `show shift` 判为 `failed`。先完成的格仍可照常取芯、移交，失窗格即使芯样合格也会因预测密实度不足被移交挡住。`show shift <id>` 可查当前作业表、计划与停机历史、已做遍次、续排拒绝与失窗原因。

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

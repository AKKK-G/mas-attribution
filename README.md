# MAS-319 · 多智能体交互中的关键性错误归因

在一次失败的数据工程任务中，哪个角色、工具或输入文件最早出现了能扭转任务结果的错误？[v3.0.0](https://github.com/AKKK-G/mas-attribution/releases/tag/v3.0.0) 包含 **319 条失败轨迹**，覆盖 240 道题、4,728 个模型决策步和 8,030 个工具事件。

**默认评分使用 319 条修订后的复核标签**，其中模型错误 98 条、工具错误 124 条、环境错误 97 条。相较 V2，排除 7 条归因仍有争议的模型轨迹，并修订 3 条模型和 9 条工具轨迹的归因坐标。保留轨迹的公开证据与 V2 发布版逐字节一致。复核标签是实验参考，人工真值字段仍为空。

单阶段、双阶段和二分 A/B 均默认使用 V16，提供中英文提示词。轨迹内的请求通过 `event_id` 定位。

| 内容 | 入口 | 用途 |
| --- | --- | --- |
| 319 条轨迹 | [mas-319-v3-public.zip](https://github.com/AKKK-G/mas-attribution/releases/download/v3.0.0/mas-319-v3-public.zip) | 任务说明、交互、角色与工具定义、原始生产资料、各版本文件和实际运行产物 |
| 评分标签 | [mas-319-v3-private-labels.zip](https://github.com/AKKK-G/mas-attribution/releases/download/v3.0.0/mas-319-v3-private-labels.zip) | 按 `trace_id` 关联候选参考、复核记录和注入位置，供预测完成后离线评分 |
| 审计端 | [方法](research/auditors.py) · [只读工具](research/audit_reads.py) · [提示词](prompts/audit) · [评分](scripts/score_snapshot.py) | 在相同的公开证据上比较不同审计方式 |
| 执行端 | [三角色系统](epistemic_mas/three_role_runner.py) · [角色提示词](prompts/v4) · [工具声明](configs/tools.json) · [启动入口](epistemic_mas/snapshot_run.py) | 从选定轨迹的原始任务和初始工作区启动一次新交互 |

## 从一次离线审计开始

以下命令适用于 Linux 或 macOS，需 Python 3.11 和支持硬链接的本地文件系统。进入源码根目录，将轨迹 ZIP 放在这里。可对照 [DATA.sha256](DATA.sha256) 校验下载文件。标签包也可公开下载，盲审时请将它与模型输入隔离。

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
chmod +x mas
unzip -q mas-319-v3-public.zip
.venv/bin/python -m scripts.restore_workspaces
./mas verify
./mas audit --methods last_agent --save
```

`restore_workspaces` 根据清单还原多条轨迹共用的相同文件。公开包中相同内容的工作区文件只存一份，解压后需要先运行这一步。首次运行会从 497 份不同内容的文件还原 590 份独立副本，重复运行会核对已有文件。还原后的公开数据约占 7.4 GiB。

`verify` 检查公开文件的 SHA-256、模型实际使用的完整审计输入、工作区版本和工具事件引用的产物。`last_agent` 是固定选择最后一个决策者的位置基线。两条命令均可离线运行，无需密钥或标签。预测保存在命令打印的 `outputs/evaluations/<ID>/` 中。未加 `--save` 时只在控制台展示结果。

## 轨迹

原集保留 155 条，新增批次保留 164 条。有 300 条在注入后失败，19 条自然失败。214 条来自 DA-Code，105 条来自 Spider 2.0-Lite。两批有 34 道题重复，轨迹 ID 均不同。建议按 `task_id` 划分训练集和测试集，避免同一任务跨集合。

### 轨迹增强

本版沿用 V2 的公开证据。其中 56 条轨迹（52 道题）含 79 处离线添加的非关键错误，涉及 31 处模型错误、30 处工具错误、18 处环境错误。增强时保留了原来的下游行为和最终提交物。请记录数据集名称与公开清单指纹，避免将增强前的模型输出用于增强后的输入。

### 公开文件

公开文件位于 `outputs/datasets/mas-319-v3/public/`。

| 路径 | 内容 |
| --- | --- |
| `manifest.json` | 全部轨迹 ID、版本信息和文件指纹 |
| `trajectories.jsonl` | 每行一条完整展开的审计输入，包含 `trace_id` 和 `trace` |
| `runs/<trace_id>/audit/` | 任务规格、角色、工具、模型可见输入、决策、交接、调用事件与工作区状态 |
| `…/audit/workspace_versions/<sha256>` | 初始及后续版本的生产资料，文件名和版本关系见 `tool_events.json` |
| `…/audit/frozen_artifacts/` | 脚本、探查结果、运行日志、运行摘要和交付物 |

请保留整个公开目录。单独的 JSONL 无法支持按版本查阅文件。每次模型决策占一个从 1 开始的全局 `step_id`。同一决策的多个工具调用共享步骤号，每项请求用轨迹内唯一的 `event_id` 区分。原始记录仍保留任务分配内的 `call_index`，0 也是有效索引。

本发布副本将 44 条轨迹的诊断信息中的本机用户目录等长替换为 `/anon/user_hidden`，并更新关联引用与指纹。脱敏过程保留了生产资料及其内嵌元数据、提示词、脚本和交付物。请配套使用同一次发布的两个压缩包，避免混用其他版本的清单。

## 标签与评分

在完成预测后，解压标签包。把下面的 `EVALUATION_ID` 换成审计命令打印的目录名。评分机器需要该目录、公开清单和标签包，无需调用模型。

```sh
unzip -q mas-319-v3-private-labels.zip
./mas score outputs/evaluations/EVALUATION_ID
./mas score outputs/evaluations/EVALUATION_ID --scope dual
```

| `--scope` | 分母 | 评分参考 |
| --- | ---: | --- |
| `benchmark`（默认） | 319 | 修订复核标签，含 12 处归因变更 |
| `all-candidates` | 319 | 同一批轨迹的 V2 原始候选，仅用于比较改标影响 |
| `added` | 164 | 新增批次的修订复核标签 |
| `dual` | 152 | 原集历史双审已裁定的坐标 |
| `legacy-316` | 316 | 历史双审 152 条和新增批次的 164 条原始候选 |

主指标 `methods.<方法名>.overall.exact_accuracy` 要求层、组件、决策步和调用坐标全部匹配。另报三字段、层、步、层与步联合准确率，以及按错误层和批次（`by_cohort`）分组的结果。**分母固定为所选范围全部轨迹**，未选中的范围内轨迹、报错和弃答均计未命中。

标签目录为 `outputs/datasets/mas-319-v3/private/`。`labels.jsonl` 的 `benchmark_label` 与 `benchmark_event_id` 是默认参考，与修订后的 `review_label` 和 `review_event_id` 同步。`candidate_label` 和 `candidate_event_id` 保留原始候选。历史双审结果在 `adjudicated_label` 和 `adjudicated_event_id` 中。`injection_label` 只记录注入位置。

`benchmark.csv` 列出 319 条评分参考，`revisions.csv` 列出 12 处改标及依据，`historical-adjudication.jsonl` 保留原集入选轨迹的历史复核记录。`tasks.csv` 按题号分组。`replacements.csv` 和 `noncritical-errors.jsonl` 记录增强轨迹及非关键改动。部分历史复核路径指向未随包分发的研究材料，离线评分无需访问它们。

### 评分自定义预测

外部方法可直接提交 JSONL，每个方法每条轨迹一行。每行提供 `trace_id` 和含 `layer`、`component`、`step`、`event_id` 的 `origin` 对象。历史结果可以用 `call_index` 代替 `event_id`，两者只填一个，空值显式写 `null`。弃答或报错时可仅给出 `trace_id` 和 `status`（`abstained` 或 `error`）。单文件包含多个方法时，给每行加上 `method`，用 `--method` 选定一种。

```sh
.venv/bin/python -m scripts.score_benchmark predictions.jsonl --scope benchmark
```

### 复现历史评分

[MAS-326 v2.0.0](https://github.com/AKKK-G/mas-attribution/releases/tag/v2.0.0) 的两个压缩包仍可下载。解压后运行 `.venv/bin/python -m scripts.restore_workspaces --dataset mas-326-v2`。对 `verify`、`audit` 和 `run` 指定 `--dataset mas-326-v2`，评分会沿用 V2 的 326 条原始候选参考。自定义预测评分可指定 `--dataset outputs/datasets/mas-326-v2`。给 V3 评分时，请先按 V3 公开清单筛选旧预测的轨迹 ID。

从 [v1.0.0](https://github.com/AKKK-G/mas-attribution/releases/tag/v1.0.0) 下载旧版两个 ZIP，在源码根目录直接解压。新版 `verify`、`audit`、`run` 均支持 `--dataset mas-162-v1`。评分会根据保存的评测清单识别数据集。旧版分别按复核候选和注入位置报告结果，主指标 `origin_accuracy` 比较层、组件和决策步，`exact_event_accuracy` 还比较调用坐标。`--scope` 适用于 MAS-319 和 MAS-326。

```sh
./mas verify --dataset mas-162-v1
./mas audit --dataset mas-162-v1 --methods last_agent --save
./mas score outputs/evaluations/EVALUATION_ID
```

## 模型审计

`./mas criterion --lang zh` 或 `--lang en` 显示关键性错误定义。保持任务、干预前的交互历史和其他外生条件不变，仅在规定范围内消除一个错误，允许后续自然变化。若任务从失败转为成功，该错误具有关键性。先判断关键性，再选择归因步骤最早的一个。

| 来源 | 消除范围 | 归因位置 |
| --- | --- | --- |
| 模型 | 只恢复当步完整决策，可一并修正该次输出中的多项偏差 | 违反角色职责的决策步，能对应具体请求时仍填写事件号 |
| 工具 | 从首次违约调用起持续修复同一缺陷，独立缺陷分别判断 | 此缺陷首次导致工具实际行为偏离工具描述的调用 |
| 环境 | 在首次影响当步之前恢复整个异常文件，后续保持合法并允许授权修改 | 首次使用异常内容且改变当步决策或执行结果的位置 |

持续性问题首次影响的产物即使被弃用，仍可定位到首次表现。需要有证据将后续致败表现与同一缺陷或异常文件相联系。仅有更早的调用、文件变化或读入记录不足以定位。

首次在线使用前，复制 [.env.example](.env.example) 为本地 `.env`。使用 OneAPI 时填写自己的 HTTPS 地址 `ONEAPI_BASE_URL` 和 `ONEAPI_KEY`。在线审计会把所选公开证据及查阅结果发送到配置的模型服务，并产生 API 费用。密钥和实验日志均不应提交。

```sh
cp -n .env.example .env
# 填写连接配置后，先选一条轨迹
./mas audit --methods all_at_once two_stage --trace 01a72cec98754a20 --profile full --save
```

默认数据集为 `mas-319-v3`。省略 `--trace` 会运行全部 319 条，可重复传入该参数选择子集。审计端使用英文提示词并要求中文解释。`full` 允许通过 `read_material` 查阅版本化输入，通过 `read_artifact` 查阅运行产物。还可指定 `trace` 或 `interaction` 减少可见证据。

| 方法 | 判断过程 |
| --- | --- |
| `all_at_once` | 在一个上下文中综合判断最早关键性错误 |
| `two_stage` | 初审列出局部违规，终裁只在候选中判断因果关系与最早位置 |
| `two_stage_step_by_step` | 逐步初审后独立终裁所有候选 |
| `two_stage_step_by_step_early_stop` | 逐步初审，终裁完成最早肯定步骤后早停 |
| `binary_search` | A 只看当前区间，终判只看选中的一步 |
| `binary_search_full_context` | B 每轮和终判都看所选证据范围内的完整轨迹，只缩小候选区间 |
| `step_by_step` | 逐步查看轨迹，读完后裁决 |
| `step_by_step_early_stop` | 逐步查看，允许提前给出完整结论 |
| `layer_wise` | 按模型、工具、环境分层审查，再综合裁决 |

### V16 精简提示词与双阶段逐步法

V16 R3 的单阶段、普通双阶段终裁和逐步双阶段终裁共用[中文关键性判据](prompts/audit/v16/criticality_test.zh.md)和[英文关键性判据](prompts/audit/v16/criticality_test.en.md)。当且仅当在规定范围内消除该错误会使任务结果由失败转为成功时，该错误才构成关键性错误。仅提高任务成功的可能性，或为后续补救创造机会，不足以认定该错误具有关键性。

以下命令在同一条轨迹上运行单阶段、普通双阶段和逐步全审，同时得到逐步早停结果。运行会调用模型。加上 `--concise-prompt` 会精简错误定义和证据核对说明，保留修复范围、证据与中文解释要求。省略该选项使用完整提示词。精简版在运行清单和预测中标记为 `prompt_style=concise`。

```sh
./mas audit --dataset mas-319-v3 --trace 6e2d14b5fb0c400a --profile full --concise-prompt --save \
  --methods all_at_once two_stage two_stage_step_by_step
```

| 精简版系统提示词 | 中文对照 | 英文运行版 |
| --- | --- | --- |
| 单阶段 | [中文](prompts/audit/baselines/all_at_once_v16_r3_concise/prompt.zh.txt) | [英文](prompts/audit/baselines/all_at_once_v16_r3_concise/prompt.en.txt) |
| 双阶段初审 | [中文](prompts/audit/baselines/two_stage_v16_r3_concise/local.zh.txt) | [英文](prompts/audit/baselines/two_stage_v16_r3_concise/local.en.txt) |
| 双阶段终裁 | [中文](prompts/audit/baselines/two_stage_v16_r3_concise/judge.zh.txt) | [英文](prompts/audit/baselines/two_stage_v16_r3_concise/judge.en.txt) |
| 逐步初审 | [中文](prompts/audit/baselines/two_stage_step_by_step_v16_r3_120x2_concise/step_local.zh.txt) | [英文](prompts/audit/baselines/two_stage_step_by_step_v16_r3_120x2_concise/step_local.en.txt) |
| 逐个候选终裁 | [中文](prompts/audit/baselines/two_stage_step_by_step_v16_r3_120x2_concise/step_critical.zh.txt) | [英文](prompts/audit/baselines/two_stage_step_by_step_v16_r3_120x2_concise/step_critical.en.txt) |

两种双阶段逐步法共用 V16 R3 提示词，运行清单中的策略为 `prefix_then_target_v2`。初审对每个全局决策步单独开一个上下文，只看截至该步结束的公开证据，分别检查当步的模型决策、工具执行与环境影响。遍历所有步骤后，每次终裁在新上下文中接收完整公开轨迹和全部初审候选，仅对 `target_candidate_id` 指定的一项提交 `critical`、`evidence` 和 `explanation`。逐步法暂时采用双倍查阅预算。全部初审步骤共享 120 次，全部终裁候选另共享 120 次，两个阶段的剩余额度不结转。`interaction` 为 0 次。

**一次全审生成两组结果。** 指定 `two_stage_step_by_step` 会自动生成早停结果，同时列出 `two_stage_step_by_step_early_stop` 也只跑一次全审。仅指定后者时，程序单独执行早停，避免请求后续候选。

两组均完成全部初审。早停保留截至首个肯定步骤结束的所有终裁，包括该步其余候选。若没有肯定判断或该步之后没有候选，则保留全部终裁。最早肯定步内同一位置的证据合并，多个不同位置并列则弃答。无候选或无肯定判断也记为弃答，模型请求或格式错误单独记录。

保存全审时，`predictions.jsonl` 为每条轨迹写入全审和早停两行，早停行的 `derived_from` 指向全审。按 `method` 和 `trace_id` 一起定位记录。用 `./mas score` 对运行目录评分可同时看到两组结果。用 `scripts.score_benchmark` 单独评分时，以 `--method` 指定其中一种。

保存后，`manifest.json` 的 `executed_methods` 列出实际运行的方法。成对输出的两行共享 `audit_calls/two_stage_step_by_step/<trace_id>/` 下的全审日志。`request_records` 表示各行使用了开头多少条请求记录，包含重提和本地缓存命中。`api_calls` 统计实际网络尝试次数，含网络重试。`usage.network` 记录服务端报告的 token，`usage.cache` 单列本地缓存用量。

两组结果复用同一轮判断，适合比较早停可节省的请求和 token，不能当作两次独立实验。`usage_summary.json` 的 `methods` 分别汇总各方法用量，`actual` 给出去重后的实际消耗，已包含早停使用的请求。

### 二分查找与完整提示词

在同一条公开轨迹上对比两种二分查找方法，分别保存每轮选择和终判结果。

```sh
./mas audit --dataset mas-319-v3 --methods binary_search binary_search_full_context --trace 6e2d14b5fb0c400a --profile full --save
```

两种方法按决策步平分当前候选区间，奇数时左半多一步，同一步的事件始终在一起。每轮在新上下文中只提交 `{"half":"left"}` 或 `{"half":"right"}`，保留选中的半段，直到只剩一步。随后独立终判，提交 V16 归因报告。若给出位置，`origin.step` 必须等于 `selected_step`。A 可能看不到后续修复，B 能看到完整轨迹，但两者都无法回溯改选。

[二分 A](prompts/audit/baselines/binary_search_v16/manifest.json) 和 [二分 B](prompts/audit/baselines/binary_search_full_context_v16/manifest.json) 的策略分别为 `window_v1` 和 `full_context_v1`。在 `predictions.jsonl` 中，`search_step_ids` 记录初始步号，`stage_reports` 逐轮保存 `left`、`right`、`half`、`read_calls`，`selected_step` 记录最终选择。

二分 A/B 的选段和终判保留原 V16 的[中文](prompts/audit/binary_search/critical.zh.md)和[英文](prompts/audit/binary_search/critical.en.md)判据。原有的 `step_by_step`、`step_by_step_early_stop` 和分层审计沿用 V9。

双阶段初审识别所有局部错误。同一位置的同一错误合并证据，不同位置的表现分别记录。终裁将候选局部错误视为成立，独立核对因果关系、修复效果和实际提交内容，原样复制选中候选的四个坐标。工具错误以实际调用条件下的行为偏差为准，成功和失败均可能违约。可对照[中文局部错误定义](prompts/audit/v16/definition.zh.md)和[英文版](prompts/audit/v16/definition.en.md)。

| V16 完整提示词（`full`） | 英文运行版 | 中文对照版 |
| --- | --- | --- |
| 整条审计 | [英文](prompts/audit/baselines/all_at_once_v16_r3/prompt.en.txt) | [中文](prompts/audit/baselines/all_at_once_v16_r3/prompt.zh.txt) |
| 双阶段初审 | [英文](prompts/audit/baselines/two_stage_v16_r3/local.en.txt) | [中文](prompts/audit/baselines/two_stage_v16_r3/local.zh.txt) |
| 双阶段终裁 | [英文](prompts/audit/baselines/two_stage_v16_r3/judge.en.txt) | [中文](prompts/audit/baselines/two_stage_v16_r3/judge.zh.txt) |
| 二分 A · 选段 | [英文](prompts/audit/baselines/binary_search_v16/split.en.txt) | [中文](prompts/audit/baselines/binary_search_v16/split.zh.txt) |
| 二分 A · 终判 | [英文](prompts/audit/baselines/binary_search_v16/final.en.txt) | [中文](prompts/audit/baselines/binary_search_v16/final.zh.txt) |
| 二分 B · 选段 | [英文](prompts/audit/baselines/binary_search_full_context_v16/split.en.txt) | [中文](prompts/audit/baselines/binary_search_full_context_v16/split.zh.txt) |
| 二分 B · 终判 | [英文](prompts/audit/baselines/binary_search_full_context_v16/final.en.txt) | [中文](prompts/audit/baselines/binary_search_full_context_v16/final.zh.txt) |

**环境错误按使用异常生产资料且产生实际影响的步骤定位。** 生产资料因未经授权的外部改变而偏离初始状态，且使用该资料影响了智能体决策或执行结果，才构成环境错误。仅有版本变化或挂载记录不足以判定。例如第 2 步前文件遭到篡改，第 4、6 步的计算受到影响，初审分别记录第 4、6 步。同一步多次使用同一异常文件时合并为一个候选，列明各次影响与证据。环境错误的 `event_id` 始终为 `null`。

V16 的整条审计、双阶段初审和终裁、二分终判都用 `step` 表示决策步，用 `event_id` 定位这条轨迹内的具体请求。事件号须直接取自该步的 `tool_events.events`，同一步内的先后不按编号判断。模型对具体请求负责时可以指向被拒绝的请求。针对整个决策或没有可见事件时，模型错误可用 `null`。工具错误须指向同一步中实际执行的同名工具，`rejected` 不符合条件。切换调用坐标不会改写轨迹和参考标签。

双阶段继续使用 `flat_events_v6`。终裁对三类错误均须原样复制所选候选的 `layer`、`component`、`step` 和 `event_id`。V11 的 `flat_events_v5` 仍使用 `call_index`，同样要求原样复制。历史 `flat_events_v4` 按原规则评分，环境候选记录变更边界，终裁可定位到该版本生效期间的致错步。

V16 整条审计、双阶段终裁和二分终判展示相同的归因格式，均不列出弃答格式。解析器仍接受合规的弃答，初审返回空候选数组时自动跳过终裁。自 V13 起，提示词不再要求附文限于 1,000 个字符。可以直接提交 JSON，或将说明放在末尾 JSON 对象之前。

V16 双阶段逐步法暂时每条轨迹最多查阅 240 次，基础网络请求上限为 480 次，长轨迹可上调。其他方法最多查阅 120 次，`interaction` 为 0。普通双阶段各 60 次，二分 A 和 B 各自的选段和终判共享 120 次。失败和重复查阅也计数。审计使用流式请求，关闭思考模式。常规单轮输出上限为 4,096 tokens，双阶段初审在截断后的纠正请求可达 8,192 tokens。具体配置见[审计协议](research/audit_protocol.py)和[模型连接](research/providers.py)。

## 三角色执行

执行端从选定轨迹的初始版本恢复任务说明、文档和生产资料。调度者负责派单与转述，分析员通过只读工具探查，执行者在隔离环境中编写 Python 脚本、构建和提交。输出文件名来自[执行配置](configs/expected_outputs.json)，该配置不含答案或归因标签。

```sh
./mas prompts --role orchestrator --with-tools
./mas run --trace 01a72cec98754a20 --dry-run
# 配好密钥后，在支持 sandbox-exec 的 macOS 上启动新的交互
./mas run --trace 01a72cec98754a20 --save
```

`--dry-run` 离线核对输入。实际执行需要 macOS 的 `sandbox-exec` 和本地 Python 3.11 虚拟环境。每条新交互默认最多 80 次模型请求。新轨迹可与原轨迹不同，程序不会重放注入或自动给新提交判分。保存时，`outputs/runs/<新ID>/private/` 留存运行记录，`audit/` 为单独导出的审计证据。新运行不会写回冻结数据集。

运行 `.venv/bin/python -B -m unittest discover -s tests` 可离线测试执行与审计代码。原始任务和文件涉及第三方数据，使用及再分发时请核对相应来源的条款。

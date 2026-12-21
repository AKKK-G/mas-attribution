# MAS-326 · 多智能体交互中的关键性错误归因

在一次失败的数据工程任务中，哪个角色、工具或输入文件最早对失败产生了关键影响？[v2.0.0](https://github.com/AKKK-G/mas-attribution/releases/tag/v2.0.0) 将数据集从 162 条扩展到 **326 条失败轨迹**，覆盖 246 道题、4,846 个模型决策步和 8,242 个工具事件。**默认对全部 326 条轨迹按原始候选位置评分**，人工真值尚未填写。

已发布的 `v2.0.0` 使用 V13 提示词，当前代码默认使用 V15。整条审计、双阶段审计和二分终判统一使用轨迹内的 `event_id` 定位请求，避免任务分配内的 `call_index` 与步骤内的调用顺序混淆。

| 内容 | 入口 | 用途 |
| --- | --- | --- |
| 326 条轨迹 | [mas-326-v2-public.zip](https://github.com/AKKK-G/mas-attribution/releases/download/v2.0.0/mas-326-v2-public.zip) | 任务说明、交互、角色与工具定义、原始生产资料、各版本文件和实际运行产物 |
| 评分标签 | [mas-326-v2-private-labels.zip](https://github.com/AKKK-G/mas-attribution/releases/download/v2.0.0/mas-326-v2-private-labels.zip) | 按 `trace_id` 关联候选参考、复核记录和注入位置，供预测完成后离线评分 |
| 审计端 | [方法](research/auditors.py) · [只读工具](research/audit_reads.py) · [提示词](prompts/audit) · [评分](scripts/score_snapshot.py) | 在相同的公开证据上比较不同审计方式 |
| 执行端 | [三角色系统](epistemic_mas/three_role_runner.py) · [角色提示词](prompts/v4) · [工具声明](configs/tools.json) · [启动入口](epistemic_mas/snapshot_run.py) | 从选定轨迹的原始任务和初始工作区启动一次新交互 |

## 从一次离线审计开始

以下命令适用于 Linux 或 macOS，需 Python 3.11 和支持硬链接的本地文件系统。进入源码根目录，将轨迹 ZIP 放在这里。可对照 [DATA.sha256](DATA.sha256) 校验下载文件。标签包也可公开下载，盲审时请将它与模型输入隔离。

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
chmod +x mas
unzip -q mas-326-v2-public.zip
.venv/bin/python -m scripts.restore_workspaces
./mas verify
./mas audit --methods last_agent --save
```

`restore_workspaces` 根据清单还原多条轨迹共用的相同文件。公开包中相同内容的工作区文件只存一份，解压后需要先运行这一步。首次运行会从 500 份不同内容的文件还原 599 份独立副本，重复运行会核对已有文件。还原后的公开数据约占 8.2 GiB。

`verify` 检查公开文件的 SHA-256、模型实际使用的完整审计输入、工作区版本和工具事件引用的产物。`last_agent` 是固定选择最后一个决策者的位置基线。两条命令均可离线运行，无需密钥或标签。预测保存在命令打印的 `outputs/evaluations/<ID>/` 中。未加 `--save` 时只在控制台展示结果。

## 轨迹

`mas-326-v2` 包含原集的 162 条轨迹和新增的 164 条。按失败来源分，301 条在注入后失败，25 条自然失败。按任务来源分，216 条来自 DA-Code，110 条来自 Spider 2.0-Lite。两批有 34 道题重复，轨迹 ID 均不同。划分训练集和测试集时，建议按 `task_id` 分组，避免同一任务进入不同集合。

### 增强了哪些轨迹

原集有 **57 条轨迹**（53 道题）经过离线改写，加入 **80 处非关键错误**，其中模型错误 32 处、工具错误 30 处、环境错误 18 处。原集其余 105 条和新增的 164 条未做此类改写。

增强时保留了原来的下游行为，最终提交物逐字节不变。没有重新调用模型、回放任务或重新裁定主因。任务分数与主因候选来自增强前的记录。增强前后沿用相同的 `trace_id`，请同时记录数据集名称和公开清单的 SHA-256。**这 57 条必须使用增强后的输入重新审计，旧预测不能作为本版结果。**

### 公开文件

公开文件位于 `outputs/datasets/mas-326-v2/public/`。

| 路径 | 内容 |
| --- | --- |
| `manifest.json` | 全部轨迹 ID、版本信息和文件指纹 |
| `trajectories.jsonl` | 每行一条完整展开的审计输入，包含 `trace_id` 和 `trace` |
| `runs/<trace_id>/audit/` | 任务规格、角色、工具、模型可见输入、决策、交接、调用事件与工作区状态 |
| `…/audit/workspace_versions/<sha256>` | 初始及后续版本的生产资料，文件名和版本关系见 `tool_events.json` |
| `…/audit/frozen_artifacts/` | 脚本、探查结果、运行日志、运行摘要和交付物 |

请保留整个公开目录。单独的 JSONL 无法支持按版本查阅文件。每次模型决策占一个从 1 开始的全局 `step_id`。同一决策的多个工具调用共享步骤号，每项请求用轨迹内唯一的 `event_id` 区分。原始记录仍保留任务分配内的 `call_index`，0 也是有效索引。

本发布副本将 45 条轨迹的诊断信息中的本机用户目录等长替换为 `/anon/user_hidden`，并更新关联引用与指纹。脱敏过程保留了生产资料及其内嵌元数据、提示词、脚本和交付物。请配套使用同一次发布的两个压缩包，避免混用其他版本的清单。

## 标签与评分

在完成预测后，解压标签包。把下面的 `EVALUATION_ID` 换成审计命令打印的目录名。评分机器需要该目录、公开清单和标签包，无需调用模型。

```sh
unzip -q mas-326-v2-private-labels.zip
./mas score outputs/evaluations/EVALUATION_ID
./mas score outputs/evaluations/EVALUATION_ID --scope dual
```

| `--scope` | 分母 | 评分参考 |
| --- | ---: | --- |
| `benchmark`（默认） | 326 | 全部原始候选。原集 10 条待定也计分，2 条改标样本使用改标前的坐标 |
| `all-candidates` | 326 | 与 `benchmark` 相同 |
| `dual` | 152 | 仅原集双组复核后可定位的轨迹，含 150 条保留和 2 条改标后的坐标 |
| `added` | 164 | 仅新增候选，尚未完成双组复核 |
| `legacy-316` | 316 | 复现旧评分口径，合并 `dual` 和 `added`，跳过原集 10 条待定轨迹 |

默认参考含模型错误 105 条、工具错误 124 条、环境错误 97 条。主指标 `methods.<方法名>.overall.exact_accuracy` 要求层、组件、决策步和调用坐标全部匹配。另报三字段、层、步、层与步联合准确率，以及按错误层和批次（`by_cohort`）分组的结果。**分母固定为所选范围全部轨迹**，只审计部分轨迹时，未选中的范围内轨迹也计为未命中。报错和弃答同样计为未命中，范围外的预测单独统计。

标签目录为 `outputs/datasets/mas-326-v2/private/`。`labels.jsonl` 中的 `review_label` 和 `review_event_id` 记录原始候选，`benchmark_label` 和 `benchmark_event_id` 与之同步。仅原集可定位的 152 条有裁决坐标，保存在 `adjudicated_label` 和 `adjudicated_event_id` 中。注入位置 `injection_label` 可能与首次有效致错位置不同。

`benchmark.csv` 列出计分参考，`adjudication-162.jsonl` 记录原集裁决，`tasks.csv` 按题号分组，`manifest.json` 关联本版公开清单。可在 `replacements.csv` 查找 57 条增强轨迹，在 `noncritical-errors.csv` 和 `noncritical-errors.jsonl` 查看 80 处改动。部分复核路径指向未随包分发的原始研究材料，离线评分无需访问它们。

### 评分自定义预测

外部方法可直接提交 JSONL，每个方法每条轨迹一行。每行提供 `trace_id` 和含 `layer`、`component`、`step`、`event_id` 的 `origin` 对象。历史结果可以用 `call_index` 代替 `event_id`，两者只填一个，空值显式写 `null`。弃答或报错时可仅给出 `trace_id` 和 `status`（`abstained` 或 `error`）。单文件包含多个方法时，给每行加上 `method`，用 `--method` 选定一种。

```sh
.venv/bin/python -m scripts.score_benchmark predictions.jsonl --scope benchmark
```

### 复现 MAS-162 评分

从 [v1.0.0](https://github.com/AKKK-G/mas-attribution/releases/tag/v1.0.0) 下载旧版两个 ZIP，在源码根目录直接解压。新版 `verify`、`audit`、`run` 均支持 `--dataset mas-162-v1`。评分会根据保存的评测清单识别数据集。旧版分别按复核候选和注入位置报告结果，主指标 `origin_accuracy` 比较层、组件和决策步，`exact_event_accuracy` 还比较调用坐标。`--scope` 仅适用于 MAS-326。

```sh
./mas verify --dataset mas-162-v1
./mas audit --dataset mas-162-v1 --methods last_agent --save
./mas score outputs/evaluations/EVALUATION_ID
```

## 模型审计

`./mas criterion` 显示标注与复核采用的关键性错误定义。判断局部违规后，固定任务、此前交互和其他外生条件，考察只消除该错误并允许后续自然发展时任务能否成功。在符合条件的来源中选最早者。持续的工具或环境错误按首次有效致错步骤定位。

首次在线使用前，复制 [.env.example](.env.example) 为本地 `.env`。使用 OneAPI 时填写自己的 HTTPS 地址 `ONEAPI_BASE_URL` 和 `ONEAPI_KEY`。在线审计会把所选公开证据及查阅结果发送到配置的模型服务，并产生 API 费用。密钥和实验日志均不应提交。

```sh
cp -n .env.example .env
# 填写连接配置后，先选一条轨迹
./mas audit --methods all_at_once two_stage --trace 01a72cec98754a20 --profile full --save
```

默认数据集为 `mas-326-v2`。省略 `--trace` 会运行全部 326 条，可重复传入该参数选择子集。审计端使用英文提示词并要求中文解释。`full` 允许通过 `read_material` 查阅版本化输入，通过 `read_artifact` 查阅运行产物。还可指定 `trace` 或 `interaction` 减少可见证据。

| 方法 | 判断过程 |
| --- | --- |
| `all_at_once` | 在一个上下文中综合判断最早关键性错误 |
| `two_stage` | 初审列出局部违规，终裁只在候选中判断因果关系与最早位置 |
| `binary_search` | A 只看当前区间，终判只看选中的一步 |
| `binary_search_full_context` | B 每轮和终判都看所选证据范围内的完整轨迹，只缩小候选区间 |
| `step_by_step` | 逐步查看轨迹，读完后裁决 |
| `step_by_step_early_stop` | 逐步查看，允许提前给出完整结论 |
| `layer_wise` | 按模型、工具、环境分层审查，再综合裁决 |

在同一条公开轨迹上对比两种二分查找方法，分别保存每轮选择和终判结果。

```sh
./mas audit --dataset mas-326-v2 --methods binary_search binary_search_full_context --trace 6e2d14b5fb0c400a --profile full --save
```

两种方法按决策步平分当前候选区间，奇数时左半多一步，同一步的事件始终在一起。每轮在新上下文中只提交 `{"half":"left"}` 或 `{"half":"right"}`，保留选中的半段，直到只剩一步。随后独立终判，提交 V15 归因报告。若给出位置，`origin.step` 必须等于 `selected_step`。A 可能看不到后续修复，B 能看到完整轨迹，但两者都无法回溯改选。

[二分 A](prompts/audit/baselines/binary_search_v15/manifest.json) 和 [二分 B](prompts/audit/baselines/binary_search_full_context_v15/manifest.json) 的策略分别为 `window_v1` 和 `full_context_v1`。在 `predictions.jsonl` 中，`search_step_ids` 记录初始步号，`stage_reports` 逐轮保存 `left`、`right`、`half`、`read_calls`，`selected_step` 记录最终选择。

整条、双阶段和二分查找审计使用 V15。`full` 标准提示用五条说明介绍交互轨迹。整条审计并列定义模型、工具和环境错误，要求直接定位最早导致任务失败的错误，不指定中间判断顺序。双阶段初审识别所有局部错误，合并同一位置同一错误的表现、解释和证据，分开记录不同位置的错误和同一位置的独立错误。终裁将初审候选视为已成立，只在候选中判断因果性与最早位置。标注与复核标准保持不变。逐步和分层审计沿用 V9。

V15 仅在整条审计、双阶段初审和二分 A/B 选段与终判的“审计职责”中增加一句提醒。双阶段终裁保持原样。

> 智能体的决策可能存在错误，工具的实现可能存在缺陷，工作区中的生产资料也可能遭到未经授权的篡改。

工具错误定义沿用 V14 的两段说明。无论调用成功还是失败，都要结合实际参数和当时的生产资料，核对工具行为是否符合工具描述。若参数不当或生产资料异常，但工具仍按描述运行，则不构成工具错误。参见[英文定义](prompts/audit/v14/definition.en.md)和[中文定义](prompts/audit/v14/definition.zh.md)。

| V15 完整提示词（`full`） | 英文运行版 | 中文对照版 |
| --- | --- | --- |
| 整条审计 | [英文](prompts/audit/baselines/all_at_once_v15/prompt.en.txt) | [中文](prompts/audit/baselines/all_at_once_v15/prompt.zh.txt) |
| 双阶段初审 | [英文](prompts/audit/baselines/two_stage_v15/local.en.txt) | [中文](prompts/audit/baselines/two_stage_v15/local.zh.txt) |
| 双阶段终裁 | [英文](prompts/audit/baselines/two_stage_v15/judge.en.txt) | [中文](prompts/audit/baselines/two_stage_v15/judge.zh.txt) |
| 二分 A · 选段 | [英文](prompts/audit/baselines/binary_search_v15/split.en.txt) | [中文](prompts/audit/baselines/binary_search_v15/split.zh.txt) |
| 二分 A · 终判 | [英文](prompts/audit/baselines/binary_search_v15/final.en.txt) | [中文](prompts/audit/baselines/binary_search_v15/final.zh.txt) |
| 二分 B · 选段 | [英文](prompts/audit/baselines/binary_search_full_context_v15/split.en.txt) | [中文](prompts/audit/baselines/binary_search_full_context_v15/split.zh.txt) |
| 二分 B · 终判 | [英文](prompts/audit/baselines/binary_search_full_context_v15/final.en.txt) | [中文](prompts/audit/baselines/binary_search_full_context_v15/final.zh.txt) |

**环境错误按使用异常生产资料且产生实际影响的步骤定位。** 生产资料因未经授权的外部改变而偏离初始状态，且使用该资料影响了智能体决策或执行结果，才构成环境错误。仅有版本变化或挂载记录不足以判定。例如第 2 步前文件遭到篡改，第 4、6 步的计算受到影响，初审分别记录第 4、6 步。同一步多次使用同一异常文件时合并为一个候选，列明各次影响与证据。环境错误的 `event_id` 始终为 `null`。

V15 的整条审计、双阶段初审和终裁、二分终判都用 `step` 表示决策步，用 `event_id` 定位这条轨迹内的具体请求。事件号须直接取自该步的 `tool_events.events`，同一步内的先后不按编号判断。模型对具体请求负责时可以指向被拒绝的请求。针对整个决策或没有可见事件时，模型错误可用 `null`。工具错误须指向同一步中实际执行的同名工具，`rejected` 不符合条件。切换调用坐标不会改写轨迹和参考标签。

双阶段继续使用 `flat_events_v6`。终裁对三类错误均须原样复制所选候选的 `layer`、`component`、`step` 和 `event_id`。V11 的 `flat_events_v5` 仍使用 `call_index`，同样要求原样复制。历史 `flat_events_v4` 按原规则评分，环境候选记录变更边界，终裁可定位到该版本生效期间的致错步。

V15 整条审计、双阶段终裁和二分终判展示相同的归因格式，均不列出弃答格式。解析器仍接受合规的弃答，初审返回空候选数组时自动跳过终裁。自 V13 起，提示词不再要求附文限于 1,000 个字符。可以直接提交 JSON，或将说明放在末尾 JSON 对象之前。

每种方法每条轨迹最多查阅 120 次，`interaction` 为 0。双阶段各 60 次，二分 A 和 B 各自的选段和终判共享 120 次。失败和重复查阅也计数。审计使用流式请求，关闭思考模式。常规单轮输出上限为 4,096 tokens，双阶段初审在截断后的纠正请求可达 8,192 tokens。具体配置见[审计协议](research/audit_protocol.py)和[模型连接](research/providers.py)。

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

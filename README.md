# MAS-162 · 多智能体交互中的关键性错误归因

在一次失败的数据工程任务中，哪个角色、工具或输入文件最早对失败产生了关键影响？MAS-162 提供三角色系统的失败轨迹、单独的参考标签，以及读取这些证据的审计端和生成新交互的执行端。

| 内容 | 入口 | 用途 |
| --- | --- | --- |
| 162 条轨迹 | `mas-162-v1-public.zip` | 任务说明、交互、角色与工具定义、原始生产资料、各版本文件和实际运行产物 |
| 标签文件 | `mas-162-v1-private-labels.zip` | 按 `trace_id` 关联复核标签和注入标签，供预测完成后离线评分 |
| 审计端 | [方法](research/auditors.py) · [只读工具](research/audit_reads.py) · [提示词](prompts/audit) · [评分](scripts/score_snapshot.py) | 在相同的公开证据上比较不同审计方式 |
| 执行端 | [三角色系统](epistemic_mas/three_role_runner.py) · [角色提示词](prompts/v4) · [工具声明](configs/tools.json) · [启动入口](epistemic_mas/snapshot_run.py) | 从选定轨迹的原始任务和初始工作区启动一次新交互 |

## 从一次离线审计开始

使用 Python 3.11。进入源码根目录，将下载的轨迹 ZIP 放在这里。只做盲审时，可以把标签包留在另一台机器上。

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
chmod +x mas
unzip -q mas-162-v1-public.zip
./mas verify
./mas audit --methods last_agent --save
```

`verify` 检查公开文件的 SHA-256、模型实际使用的完整审计输入、工作区版本和工具事件引用的产物。`last_agent` 是固定选择最后一个决策者的位置基线。两条命令均可离线运行，无需密钥或标签。预测保存在命令打印的 `outputs/evaluations/<ID>/` 中。未加 `--save` 时只在控制台展示结果。

## 轨迹

`mas-162-v1` 包含 139 条注入后失败轨迹和 23 条自然失败轨迹，共涉及 136 道不同任务。按轨迹计，94 条来自 DA-Code，68 条来自 Spider 2.0-Lite。样本经过复核筛选。划分训练集和测试集时，建议以标签中的 `task_id` 分组，避免同一任务进入不同集合。

解压后，公开文件位于 `outputs/datasets/mas-162-v1/public/`。

| 路径 | 内容 |
| --- | --- |
| `manifest.json` | 全部轨迹 ID、版本信息和文件指纹 |
| `trajectories.jsonl` | 每行一条完整展开的审计输入，包含 `trace_id` 和 `trace` |
| `runs/<trace_id>/audit/` | 任务规格、角色、工具、模型可见输入、决策、交接、调用事件与工作区状态 |
| `…/audit/workspace_versions/<sha256>` | 初始及后续版本的生产资料，文件名和版本关系见 `tool_events.json` |
| `…/audit/frozen_artifacts/` | 脚本、探查结果、运行日志、运行摘要和交付物 |

请保留整个公开目录。单独的 JSONL 无法支持按版本查阅文件。每次模型决策占一个从 1 开始的全局 `step_id`。同一决策的多个工具调用共享步骤号，`call_index` 沿用任务分配内的原始编号，0 也是有效索引。

本发布副本将 17 条轨迹的诊断信息中的本机用户目录等长替换为 `/anon/user_hidden`，并更新关联引用与指纹。生产资料、提示词、脚本、交付物和标签正文保持原样。请配套使用同一次发布的两个压缩包，避免混用其他版本的清单。

## 标签与评分

在完成预测后，解压标签包。把下面的 `EVALUATION_ID` 换成审计命令打印的目录名。评分机器需要该目录、公开清单和标签包，无需调用模型。

```sh
unzip -q mas-162-v1-private-labels.zip
./mas score outputs/evaluations/EVALUATION_ID
```

标签目录为 `outputs/datasets/mas-162-v1/private/`。`labels.jsonl` 保存完整坐标、复核证据和解释，`labels.csv` 是可用 `utf-8-sig` 读取的扁平表，`manifest.json` 关联本版公开清单。复核记录中的部分路径指向原研究的私有评测或成功母轨迹，包内未收录这些记录。

| 字段 | 条数 | 含义 |
| --- | ---: | --- |
| `review_label` | 162 | Antigravity 复核候选。模型 86 条、工具 51 条、环境 25 条 |
| `injection_label` | 139 | 干预位置。模型 60 条、工具 54 条、环境 25 条。自然失败留空 |
| `ground_truth_label` | 0 | 人工真值尚未填写 |

两套参考分别计分。主指标 `origin_accuracy` 要求层、组件、决策步均正确，`exact_event_accuracy` 还要求 `call_index` 一致。评分将历史 `agent` 与 `model` 对齐，弃答和异常均保留在分母内。注入点与首次有效致错位置可能不同。两个参考字段都不能代替人工真值。

## 模型审计

`./mas criterion` 显示标注与复核采用的关键性错误定义。判断局部违规后，固定任务、此前交互和其他外生条件，考察只消除该错误并允许后续自然发展时任务能否成功。在符合条件的来源中选最早者。持续的工具或环境错误按首次有效致错步骤定位。

首次在线使用前，复制 [.env.example](.env.example) 为本地 `.env`。使用 OneAPI 时填写自己的 HTTPS 地址 `ONEAPI_BASE_URL` 和 `ONEAPI_KEY`。在线审计会把所选公开证据及查阅结果发送到配置的模型服务，并产生 API 费用。密钥和实验日志均不应提交。

```sh
cp -n .env.example .env
# 填写连接配置后，先选一条轨迹
./mas audit --methods all_at_once two_stage --trace 01a72cec98754a20 --profile full --save
```

省略 `--trace` 会运行全部 162 条，可重复传入该参数选择子集。默认数据集为 `mas-162-v1`。审计端使用英文提示词并要求中文解释。`full` 允许通过 `read_material` 查阅版本化输入，通过 `read_artifact` 查阅运行产物。还可指定 `trace` 或 `interaction` 减少可见证据。

| 方法 | 判断过程 |
| --- | --- |
| `all_at_once` | 在一个上下文中综合判断最早关键性错误 |
| `two_stage` | 初审列出局部违规，终裁只在候选中判断因果关系与最早位置 |
| `step_by_step` | 逐步查看轨迹，读完后裁决 |
| `step_by_step_early_stop` | 逐步查看，允许提前给出完整结论 |
| `layer_wise` | 按模型、工具、环境分层审查，再综合裁决 |

整条审计和双阶段审计使用 V11。模型根据公开证据、后续修复及实际提交内容判断哪些局部错误导致最终失败，从中选最早的一项。提示词未显式要求反事实检验，标注与复核标准保持不变。逐步和分层审计沿用 V9。

| V11 完整提示词（`full`） | 英文运行版 | 中文对照版 |
| --- | --- | --- |
| 整条审计 | [英文](prompts/audit/baselines/all_at_once_v11/prompt.en.txt) | [中文](prompts/audit/baselines/all_at_once_v11/prompt.zh.txt) |
| 双阶段初审 | [英文](prompts/audit/baselines/two_stage_v11/local.en.txt) | [中文](prompts/audit/baselines/two_stage_v11/local.zh.txt) |
| 双阶段终裁 | [英文](prompts/audit/baselines/two_stage_v11/judge.en.txt) | [中文](prompts/audit/baselines/two_stage_v11/judge.zh.txt) |

**环境错误按使用异常生产资料且产生实际影响的步骤定位。** 生产资料因未经授权的外部改变而偏离初始状态，且使用该资料影响了智能体决策或执行结果，才构成环境错误。仅有版本变化或挂载记录不足以判定。例如第 2 步前文件遭到篡改，第 4、6 步的计算受到影响，初审分别记录第 4、6 步。同一步多次使用同一异常文件时合并为一个候选，列明各次影响与证据。环境错误的 `call_index` 始终为 `null`。

双阶段采用 `flat_events_v5`。终裁对三类错误均须原样复制所选候选的 `layer`、`component`、`step` 和 `call_index`。历史 `flat_events_v4` 按原规则评分，环境候选记录变更边界，终裁可定位到该版本生效期间的致错步。

每种方法每条轨迹最多查阅 120 次，双阶段各 60 次，失败和重复查阅也计数。审计使用流式请求，关闭思考模式。常规单轮输出上限为 4,096 tokens，双阶段初审在截断后的纠正请求可达 8,192 tokens。具体配置见[审计协议](research/audit_protocol.py)和[模型连接](research/providers.py)。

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

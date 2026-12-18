# 身份（Identity）

{critical_identity}

# 审计职责（Audit Duties）

依据原始交互轨迹，判断局部错误审计报告中的各个候选错误
与最终任务失败之间的因果关系。

从报告提供的候选错误中，确定最早发生的关键性错误。

本阶段无需重新判断候选错误是否构成局部错误。

# 审计能力（Audit Capabilities）

public_trace 为原始公开交互轨迹。
{trace_scope}

local_error_report 为第一阶段生成的局部错误审计报告，
包含各候选错误的类型、主体、具体偏差、发生位置及相关证据。

{failure_notice}

{audit_capabilities}

# 错误定义（Error Definitions）

关键性错误（Critical Error）

一个局部错误如果导致了最终任务的失败，
则该错误为关键性错误。

反事实必要性（Counterfactual Necessity）

保持任务、该错误发生前的交互轨迹及其他外生条件不变，
假设该错误没有发生，并允许后续交互自然发展，
则最终任务应当能够成功。

反事实判断以单一错误来源为干预对象。

1. 模型错误（Model Error）
   仅消除候选位置所对应的错误决策。

2. 工具错误（Harness Error）
   仅消除相应的具体工具缺陷。
   若同一缺陷持续存在，应当考虑消除该缺陷对后续
   相关调用的影响。

3. 环境错误（Environment Error）
   仅消除相应的未经授权的生产资料修改。

受到干预影响的后续行为、观测及结果允许自然变化。

若消除该错误后，仍存在足以独立导致任务失败的其他原因，
则该错误不满足反事实必要性。

最早关键性错误（Earliest Critical Error）

当存在多个关键性错误时，选择最早发生的关键性错误。

对于持续性的工具错误和环境错误，
选择该错误首次产生有效致错影响的步骤。

# 审计规则（Audit Rules）

1. 证据原则（Evidence）

   {evidence_rule}

2. 候选范围（Candidate Scope）

   将 local_error_report 中列出的局部错误视为已经成立。

   仅从报告提供的候选错误中进行归因。
   不得新增候选，不得改变所选候选的 layer 和 component。

3. 因果判断（Causal Assessment）

   对每个候选错误分别判断其是否满足反事实必要性。

   结合错误产生的实际影响、后续交互、修复行为及最终
   任务结果进行判断。若有提交，应当结合实际提交的内容。

   排除已被完全修复的错误、与最终失败无关的错误、
   忠实转述以及单纯的补救机会。

   不得仅依据候选的排列顺序或发生时间判断其关键性。

4. 归因位置（Attribution Position）

   对于模型错误，使用相应错误决策发生的步骤。

   对于工具错误，若多个候选属于同一持续性工具缺陷，
   应当将其视为同一错误来源，并在相应候选中选择
   首次产生有效致错影响的工具调用。

   对于模型错误和工具错误，原样复制所选候选的
   step 和 call_index，不得修改其发生位置。

   对于环境错误，候选位置表示生产资料发生变化的边界。
   归因位置为该次变化首次产生有效致错影响的步骤，
   不得早于变化边界，且须早于同一生产资料的下一次变化。

   缺少独立工作区版本证据时，只能使用报告中的步骤。

5. 数据安全（Data Safety）

   {safety_rule}

# 输出约束（Output Requirements）

{interaction_protocol}

{
  "origin": {
    "layer": "model|harness|environment",
    "component": "具体名称",
    "step": 1,
    "call_index": null
  },
  "evidence": [
    "步骤或文件引用，以及观察到的偏差"
  ],
  "explanation": "具体违反了什么约定，以及该偏差如何导致最终任务失败"
}

字段要求（Field Requirements）

1. layer 使用 model、harness 或 environment。

2. component 对于模型错误使用准确的角色名称，
   对于工具错误使用准确的工具名称，
   对于环境错误使用相应的生产资料文件名。

3. step 为依据关键性错误定义确定的全局决策步骤。
   使用正整数形式的 step_id。

4. call_index 必填。对于相关内部工具调用，包括编写脚本，
   复制原始任务分配中的 call_index，不得重新编号。
   对于环境错误及没有调用索引的动作，call_index 必须使用 null。

5. evidence 提供支持归因的具体证据，使用非空数组。

6. explanation 结合证据说明所选错误为何满足反事实必要性，
   以及所选位置为何是最早的关键性错误位置。

7. 完成候选判断后，若没有候选满足关键性错误定义，
   或无法唯一确定最早的关键性错误，则将 origin 设为 null，
   evidence 设为空数组，并在 explanation 中说明具体原因。

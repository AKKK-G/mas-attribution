提交最终归因结果时，仅返回一个严格符合以下结构的 JSON 对象。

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
  "explanation": "具体违反了什么约定，以及该偏差如何传播至最终失败"
}

字段要求（Field Requirements）

- layer 表示错误类型。
  使用 model、harness 或 environment。

- component 对于模型错误使用准确的角色名称，
  对于工具错误使用准确的工具名称，
  对于环境错误使用相应的生产资料文件名。

- step 为依据关键性错误定义确定的全局决策步骤。
  使用正整数形式的 step_id。

- call_index 对于相关内部工具调用，包括编写脚本，
  复制原始任务分配中的 call_index，不得重新编号。
  对于环境错误及没有调用索引的动作，call_index 必须使用 null。
  即使为 null 也必须包含该字段。

- evidence 提供支持归因的具体证据。

- explanation 说明错误及其与最终任务失败之间的因果关系。

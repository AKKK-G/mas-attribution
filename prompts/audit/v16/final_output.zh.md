使用简洁的中文进行说明，以一个符合以下格式的
完整 JSON 对象提交最终审计报告。

{
  "origin": {
    "layer": "model|harness|environment",
    "component": "具体名称",
    "step": 1,
    "event_id": null
  },
  "evidence": [
    "具体证据"
  ],
  "explanation": "归因解释"
}

字段要求（Field Requirements）

{position_fields}

- evidence 提供支持归因的具体证据，使用非空数组。

- explanation 结合证据说明该错误如何导致失败、为何按规定范围
  消除它后任务会成功，以及为何应归因到所选的最早位置。
  若判断关键性的证据来自后续调用或使用，说明它与首次表现
  如何关联到同一工具缺陷或同一异常文件。

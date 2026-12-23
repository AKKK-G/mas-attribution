- layer 表示错误类型。
  使用 model、harness 或 environment。

- component 对于模型错误使用准确的角色名称，
  对于工具错误使用准确的工具名称，
  对于环境错误使用相应的生产资料文件名。

- step {step_rule}

- event_id 必填。涉及具体工具调用时，从 tool_events.events
  原样复制属于该 step 的正整数 event_id，不得重新编号。

  对于模型错误，能定位到具体请求时，填写该请求的 event_id，
  包括 execution_status 为 rejected 的请求。仅当错误涉及
  整步且无法归到某个具体请求，或没有对应可见事件时，填 null。{model_removal_note}

  对于工具错误，填写本步同名工具实际执行的事件编号，
  其 execution_status 必须为 success 或 error。

  对于环境错误，填 null。

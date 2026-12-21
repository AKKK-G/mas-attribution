- layer identifies the error type.
  Use model, harness or environment.

- component is the exact role name for a model error, the exact
  tool name for a harness error or the corresponding input resource
  filename for an environment error.

- step {step_rule}

- event_id is required. For a specific tool call, copy the positive
  integer event_id for that step from tool_events.events unchanged.
  Do not renumber events.

  For a model error in a specific request, use that request's event_id,
  including when execution_status is rejected. Use null for a decision
  as a whole or if no corresponding event is visible.

  For a harness error, use the event_id of an actual execution of
  the named tool at this step. Its execution_status must be success or error.

  For an environment error, use null.

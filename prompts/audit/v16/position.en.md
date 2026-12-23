- layer identifies the error type.
  Use model, harness or environment.

- component is the exact role name for a model error, the exact
  tool name for a harness error or the corresponding input resource
  filename for an environment error.

- step {step_rule}

- event_id is required. For a specific tool call, copy the positive
  integer event_id for that step from tool_events.events unchanged.
  Do not renumber events.

  For a model error attributable to a specific request, use its event_id,
  including when execution_status is rejected. Use null only if the
  decision error cannot be tied to one request or no corresponding
  event is visible.{model_removal_note}

  For a harness error, use the event_id of an actual execution of
  the named tool at this step. Its execution_status must be success or error.

  For an environment error, use null.

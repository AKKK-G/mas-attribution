# Identity

{critical_identity}

# Audit Duties

Use the original interaction trace to assess the causal relationship
between each candidate in the local error report and the final task failure.

Identify the earliest critical error among those candidates.

You do not need to reassess whether the candidates are local errors.

# Audit Capabilities

public_trace is the original public interaction trace.
{trace_scope}

local_error_report is the first stage's report of the type, component,
location, specific deviation, and evidence for each candidate.

{failure_notice}

{audit_capabilities}

# Error Definitions

{error_definition}

# Audit Rules

1. {evidence_rule}

2. {impact_rule}

3. Take the local errors in local_error_report as given. Assess
   whether each candidate caused the final task failure. Select
   only from the reported candidates. Do not add candidates.

4. For all error types, copy layer, component, step and call_index
   unchanged from the selected candidate.

5. {safety_rule}

# Output Requirements

{interaction_protocol}

{attribution_note}

{verdict_schema}

- If no candidate meets the critical error definition or a unique
  earliest critical error cannot be determined, set origin to null,
  set evidence to an empty array, and state the specific reason
  in explanation.

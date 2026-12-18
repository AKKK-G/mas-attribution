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
specific deviation, location, and evidence for each candidate.

{failure_notice}

{audit_capabilities}

# Error Definitions

CRITICAL ERROR

A local error is a critical error if it causes the ultimate failure
of the task.

Counterfactual Necessity

Hold the task, the interaction history preceding the error, and other
exogenous conditions fixed. Had the error not occurred and subsequent
interactions been allowed to develop naturally, the task would have
succeeded.

Intervene on a single source of error at a time.

1. Model Error
   Correct only the erroneous decision at the candidate position.

2. Harness Error
   Remove only the specific tool defect. If the same defect persists,
   account for how removing it affects subsequent relevant invocations.

3. Environment Error
   Remove only the corresponding unauthorized change to the input resource.

Allow subsequent actions, observations, and outcomes affected by the
intervention to change naturally.

If another cause would still suffice on its own to make the task fail
after removing the error, the error does not meet counterfactual necessity.

Earliest Critical Error

When multiple critical errors exist, select the earliest one.

For persistent harness and environment errors, identify the first step
at which the error has an effective causal impact on task failure.

# Audit Rules

1. Evidence

   {evidence_rule}

2. Candidate Scope

   Take the local errors in local_error_report as given.

   Select only from the reported candidates. Do not add candidates
   or change the selected candidate's layer or component.

3. Causal Assessment

   Assess counterfactual necessity for each candidate.

   Consider the actual effects of the error, subsequent interactions,
   repairs, and the final outcome. If a deliverable was submitted,
   take its actual contents into account.

   Rule out fully repaired errors, errors unrelated to the final failure,
   faithful relays, and mere opportunities to remedy an error.

   Do not infer criticality solely from the order of the candidates
   or when they occurred.

4. Attribution Position

   For a model error, use the step of the erroneous decision.

   If multiple candidates reflect the same persistent tool defect,
   treat them as a single source. Among those candidates, select the
   first invocation that had an effective causal impact on task failure.

   For model and harness errors, copy step and call_index together
   from the selected candidate without changing either value.

   For an environment error, the reported position marks the boundary
   of a change to an input resource. Attribute the first effective
   harmful impact of that change, at or after the boundary and before
   the next change to the same resource.

   Without independent workspace version evidence, use only the
   reported step.

5. Data Safety

   {safety_rule}

# Output Requirements

{interaction_protocol}

{
  "origin": {
    "layer": "model|harness|environment",
    "component": "exact name",
    "step": 1,
    "call_index": null
  },
  "evidence": [
    "step or file reference and the observed discrepancy"
  ],
  "explanation": "the specific violation and how it caused the final task failure"
}

FIELD REQUIREMENTS

1. layer must be model, harness or environment.

2. component is the exact role name for a Model Error, the exact tool name
   for a Harness Error, or the input filename for an Environment Error.

3. step is the positive integer global step_id determined by the
   critical error definition.

4. Always include call_index. For internal tool calls, including script
   writing, copy the original assignment-local call_index without renumbering.
   For environment errors and unindexed actions, call_index MUST be null.

5. evidence is a nonempty array of concrete evidence supporting the attribution.

6. In explanation, use the evidence to explain why the selected error
   meets counterfactual necessity and why the selected position is
   the earliest critical error.

7. After assessing the candidates, if none meets the critical error
   definition or a unique earliest critical error cannot be determined,
   set origin to null, set evidence to an empty array, and state the
   specific reason in explanation.

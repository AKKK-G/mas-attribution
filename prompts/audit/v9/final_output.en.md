When submitting the final attribution, return exactly one JSON object matching the following schema.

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
  "explanation": "the specific violation and how it propagated to task failure"
}

FIELD REQUIREMENTS

- layer
  The error type. Use model, harness, or environment.

- component
  For a Model Error, use the exact role name.
  For a Harness Error, use the exact tool name.
  For an Environment Error, use the corresponding input
  resource filename.

- step
  The global decision step identified according to the
  Critical Error definition.
  Use a positive integer step_id.

- call_index
  For an implicated internal tool call, including script
  writing, copy the original assignment-local call_index
  without renumbering.
  For environment errors and unindexed actions,
  call_index MUST be null.
  Always include this field, even when null.

- evidence
  Provide specific evidence supporting the attribution.

- explanation
  Describe the error and its causal relationship to the
  ultimate task failure.

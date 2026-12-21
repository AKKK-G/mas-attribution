Use concise Chinese explanations. Submit the final audit report
as one complete JSON object in the following format.

{
  "origin": {
    "layer": "model|harness|environment",
    "component": "exact name",
    "step": 1,
    "event_id": null
  },
  "evidence": [
    "specific evidence"
  ],
  "explanation": "attribution rationale"
}

FIELD REQUIREMENTS

{position_fields}

- evidence is a nonempty array of specific evidence supporting
  the attribution.

- explanation uses the evidence to explain why the selected error
  is the earliest critical error.

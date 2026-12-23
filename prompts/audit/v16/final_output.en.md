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

- explanation uses evidence to explain how the error caused failure,
  why removal within the specified scope would make the task succeed,
  and why the selected position is the earliest qualifying one.
  If criticality is supported by a later call or use, explain how
  it and the first occurrence are linked to the same tool defect
  or abnormal file.

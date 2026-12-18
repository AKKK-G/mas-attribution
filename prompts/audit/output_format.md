INTERACTION REQUIREMENTS

Choose one response type per turn. {length_warning}

1. Evidence Lookup

   Use native tool_calls. You may call tools directly or
   include a brief note stating the purpose of the lookup,
   confirmed key findings, or outstanding questions.

   Text accompanying tool calls MUST NOT exceed 1000 characters
   in total per response, excluding tool arguments.
   Avoid repeating previous content or providing a full analysis.
   This text is retained verbatim in the current conversation.

   A response containing tool calls does not constitute
   a report submission.
   Never simulate tool calls in text.

2. Report Submission

   Submit only the stage's JSON object, with concise Chinese explanations
   in the specified fields. Omit tool calls, extra text, tags and code fences.

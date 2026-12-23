Critical Error

Hold the task, the interaction history before the intervention and
all other exogenous conditions fixed. Remove one error within the
scope below and allow subsequent decisions and actions to change
naturally in response. The error is critical if the task would then
succeed.

Scope of Error Removal and Attribution

1. Model Error

   Replace the full model output for that step alone. The new decision
   must fulfill the agent's Role Duties given the information and
   capabilities available at the time. Multiple deviations in that
   output may be corrected together. Attribute the error to that step.

2. Harness Error

   Starting with the first call where the defect causes the tool to
   deviate from its Tool Description, repair that defect for this and
   all subsequent calls to the tool. Attribute the error to that first
   noncompliant call. Assess independent defects in the same tool
   separately.

3. Environment Error

   Immediately before the first use of the affected content that
   changes a decision or execution result, restore the entire file
   to its legitimate version before the unauthorized change. Keep it
   in a legitimate state thereafter, allowing authorized updates.
   Attribute the error to the first step at which using that content
   changes the decision or execution result.

Do not correct any other errors.

For a persistent tool defect or file anomaly, assess criticality by
whether sustained repair would make the task succeed. Locate it at
the first step with the local effect defined above. Keep that position
even if the first affected artifact was later discarded. A step with
no such effect does not qualify merely because intervening early
would have prevented failure.

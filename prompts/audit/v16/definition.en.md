1. Model Error

   Given the information and capabilities available to the agent
   at the time, the decision reflected in the model's output fails
   to fulfill the agent's Role Duties.

2. Harness Error

   Given the actual arguments and workspace resources at the time
   of the call, the tool's behavior differs from its Tool Description.

   Compare the expected behavior with what the tool actually returned,
   wrote, delivered or archived. For calls that produce files, you can
   check the request against the artifact produced by that specific call.

   A successful or failed call can involve a harness error. If invalid
   arguments or abnormal input resources lead to a result consistent
   with the Tool Description, that result is not a harness error.

3. Environment Error

   An unauthorized external change during the task causes an input
   resource to differ from its initial state. An environment error
   occurs when the agent uses the affected content and the anomaly
   changes the decision or execution result at that step.

   A version change, an access record or the loading of data alone
   does not establish an environment error.

A downstream step that carries forward an upstream error constitutes
a new error only if the step itself meets the relevant definition.

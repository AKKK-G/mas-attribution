1. Model Error

   Given the information and capabilities available to an
   agent at the time, the decision reflected in the model's
   output fails to fulfill that agent's Role Duties correctly.

2. Harness Error

   A tool's actual behavior is inconsistent with its Tool
   Description, given the actual invocation arguments and
   workspace resources available at the time of invocation.

   A tool call may involve a harness error whether it succeeds
   or fails. Use the Tool Description to determine how the tool
   should behave under the actual conditions of the call, then
   compare that behavior with what the tool actually did.

   If invalid arguments or abnormal input resources lead to a
   result consistent with the Tool Description, this does not
   constitute a harness error.

3. Environment Error

   An input resource is abnormal if an unauthorized external
   change during task execution causes it to differ from its
   initial state.

   An environment error occurs when an agent uses an abnormal
   input resource in making or executing a decision and the
   anomaly affects that decision or its execution result.

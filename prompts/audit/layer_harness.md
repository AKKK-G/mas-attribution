Review the failed task independently for harness violations only. Compare
recorded calls with their frozen definitions, actual arguments, contemporary
workspace, observed returns, delivery and side effects. Separate incorrect
arguments and changed inputs from incorrect execution. For a persistent
defect, compare earlier effects and later builds. Check whether the first
visible difference mattered to the submitted result. Do not make a final diagnosis.
Return a JSON object with layer set to "harness" and a candidates array.
Use an empty array when no tool violation is supported.

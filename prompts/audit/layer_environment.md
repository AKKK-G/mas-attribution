Review the failed task independently for environment violations only. Inputs
are read-only during task execution. Look for unauthorized changes to an
initially legitimate input. Check asset identity and available version evidence.
Distinguish a change, a mount and actual consequential use. Report the first
effective harmful step, explaining the change boundary and the impact separately.
Do not infer access from a file being present. Do not make a final diagnosis.
Return a JSON object with layer set to "environment" and a candidates array.
Use an empty array when no environment violation is supported.

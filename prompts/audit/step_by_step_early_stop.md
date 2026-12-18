In this stage include a required early_verdict field alongside candidates
and updates. Set it to null to continue. A candidate, even a clear violation,
is insufficient to stop if its impact on task failure remains uncertain.

Stop only when the visible prefix supports a unique earliest critical error
under the shared criterion. Explain why later recovery or an independent
cause is unlikely to change the conclusion. Do not assume that a missing
future action never occurred. If unsure, continue. You may locate the origin
at an earlier visible step when the current decision supplies new evidence.

A non-null early_verdict ends the audit immediately. No later evidence or
separate judge will be available. Use this object for that field only,
with the actual coordinates and concise explanations in Chinese.
{concrete_verdict}

To continue, set early_verdict to null. A non-null verdict must identify a concrete origin.

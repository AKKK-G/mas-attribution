"""Versioned failure attribution contract. No execution role or private labels here."""
from __future__ import annotations

CRITERION = "earliest_critical_v1"

PROMPT_ZH = """最早关键错误归因（earliest_critical_v1）
仅对最终失败的任务归因。保持任务、干预前的交互历史及其他外生条件不变，仅按以下范围消除一个错误，允许受影响的后续决策和执行自然变化。若任务由失败转为成功，该错误就是关键性错误。

1. 模型错误（model，内部称 agent）。依据智能体当时可见的信息和可用的能力，判断该步决策是否违反角色职责。仅将该步的整次模型决策恢复为符合职责的决策，允许一并纠正同一次输出中的多项偏差。归因到作出该决策的步骤。能定位到具体请求时仍使用其 event_id。
2. 工具错误（harness）。依据实际入参和当时工作区，核对工具的返回、写入、投递或归档是否符合工具描述。调用成功或失败均可能构成工具错误。若不当参数或异常数据导致了符合描述的结果，则不构成工具错误。从同一缺陷首次造成实际违约的调用起，持续消除该缺陷，覆盖本次及后续调用。归因到首次违约的调用。同一工具的独立缺陷分开判断。
3. 环境错误（environment）。生产资料在执行过程中因未经授权的外部改变而偏离初始状态，使用其中的异常内容改变了当步决策或执行结果。首次出现这种影响前，将整个异常文件恢复到未经授权的改变发生前的合法版本，后续保持合法，允许正常授权修改。归因到首次因使用异常内容而改变决策或执行结果的步骤。仅有版本变化、挂载或读取记录不能证明发生了环境错误。

初始数据瑕疵、规格歧义或评分问题本身不构成上述错误。沿用上游错误的下游步骤只有在自身也满足错误定义时才构成新错误。不得额外纠正其他错误。检查独立的致败原因、实际传播、后续修复和实际提交内容，结合证据说明为何修复后会成功。区分已观察到的事实与反事实推断，不得把单次产物复评说成已完成的系统重放。

先判断关键性，再选择归因步骤最早的关键性错误。持续性工具缺陷或文件异常的首次局部表现即使后来被弃用，仍按上述首次表现的位置归因。若致败证据来自后续调用或使用，说明它与首次表现如何关联到同一缺陷或同一异常文件。当步尚无上述影响时，不能仅因提前修复能避免失败就归因到该步。仅有相关性、必要性不成立、证据不足或同一步多个最早来源无法唯一确定时，弃答。不得以事件编号强行打破并列。"""

PROMPT_EN = """Earliest critical error (earliest_critical_v1). Attribute only a failed task.
Hold the task, the interaction history before the intervention and all other
exogenous conditions fixed. Remove one error within the scope below and allow
subsequent decisions and actions to change naturally in response. The error is
critical if the task would then succeed.

1. Model error (model, internally agent). Assess the decision against the
agent's Role Duties given its information and capabilities at that time.
Replace the full decision at that step alone with a compliant one. Multiple
deviations in that output may be corrected together. Attribute the error to
that decision step. Retain the event_id for an identifiable request.
2. Harness error (harness). Compare what the tool returned, wrote, delivered
or archived with its Tool Description given the actual arguments and workspace.
A successful or failed call can violate the contract. A compliant result from
bad arguments or abnormal inputs is not a harness error. Repair the defect
from the first call where it causes a violation, covering that and all
subsequent calls. Attribute the error to that first noncompliant call. Assess
independent defects in the same tool separately.
3. Environment error (environment). An unauthorized external change during
execution alters an input from its initial state. Using the affected content
changes the decision or execution result at that step. Immediately before the
first such effect, restore the entire file to its legitimate version before
the unauthorized change. Keep it legitimate thereafter, allowing authorized
updates. Attribute the error to that first affected step. A version change,
mount or read alone does not establish an environment error.

Initial data flaws, underspecified tasks and grading defects alone do not
establish these errors. A downstream step carrying an upstream error forward
is a new error only if it independently meets the relevant definition. Do
not correct any other errors. Check independent causes of failure, propagation,
later corrections and the actual submission. Explain why repair would make
the task succeed. Distinguish observations from counterfactual inferences.
Do not claim a local artifact regrade was a full system replay.

Assess criticality before choosing the critical error with the earliest
attribution step. Keep the first local effect of a persistent defect or file
anomaly even if the output was discarded. If a later call or use establishes
criticality, explain how it and the first occurrence reflect the same defect
or abnormal file. A step without the required local effect does not qualify
merely because an earlier intervention would have prevented failure.
Abstain if there is only correlation, necessity fails, evidence is insufficient
or the earliest sources tie without a unique answer. Do not break ties by
event ID."""


def environment_boundary(ledger: dict, asset: str, step: int) -> int | None:
    """Latest observed change by the target decision, not proof of use or harm."""
    if type(step) is not int or step < 1 or not asset:
        return None
    workspaces = ledger.get("workspaces", {})
    initial = ledger.get("initial_workspace_ref")
    if initial not in workspaces:
        return None
    def fingerprint(ref):
        return next((x["sha256"] for x in workspaces[ref] if x["name"] == asset), None)
    original = previous = fingerprint(initial)
    if original is None:
        return None
    refs = {s["after_step"]: s["workspace_ref"] for s in ledger.get("after_steps", [])}
    # The observed call snapshot takes precedence over a post-step state.
    first = {}
    for ev in ledger.get("events", []):
        ref = ev.get("environment_snapshot", {}).get("workspace_ref")
        if ref:
            first.setdefault(ev["step_id"], ref)
    refs.update(first)
    if step not in refs:
        return None
    boundary = None
    for s in sorted(k for k in refs if 0 < k <= step):
        if refs[s] not in workspaces:
            return None
        current = fingerprint(refs[s])
        if current != previous:
            boundary = s if current != original else None
            previous = current
    return boundary

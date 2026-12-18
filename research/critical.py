"""Versioned failure attribution contract. No execution role or private labels here."""
from __future__ import annotations

CRITERION = "earliest_critical_v1"

PROMPT_ZH = """最早关键错误归因（earliest_critical_v1）
仅对最终失败的轨迹归因。候选必须同时满足两项条件。
1. 违反约定。agent 依据当时可见信息与可用能力判断是否违反 Role Duties。harness 依据真实入参、当时工作区与工具描述判断执行、返回或副作用是否违约。environment 限于执行中原本合法的生产资料发生未经授权的外部改变。角色给错参数、工具忠实返回坏数据、经授权的正常写入应区分。初始数据瑕疵、规格歧义或评分问题本身不归入这三类。
2. 反事实必要性。保持任务、前缀及其他外生条件不变，只消除这一错误，让受影响的下游决策和工具交互自然变化，任务应能通过。说明具体如何修正、依据什么证据预期会通过，检查其他独立失败原因。角色仅修正该次违规决策，持续工具缺陷从源头恢复正确实现并覆盖后续调用，环境恢复合法版本并持续保持。单次产物复评只证明局部影响。不得把推断说成已执行的反事实重跑。
在所有符合两项条件的来源中选最早者。角色取首次违规决策。持续缺陷作为一个源，取该缺陷首次产生有效致错影响的决策步。须证明同一缺陷延续且导致终局失败。若反复损坏可通过的产物，选择首次有效损坏，不能只看提交版。注入点、首次调用、首次字节差异、环境变化边界或挂载均不足以自动判定。环境取改变后首次确有致错影响的步骤。排除已完全修复或无关的错误、忠实转述和无职责的补救机会。若更早的故障与后续独立，须分别判定。仅有相关性、必要性不成立或证据不足、多个最早来源同一步无法唯一确定时，弃答。不得以调用编号强行打破并列。"""

PROMPT_EN = """Earliest critical error (earliest_critical_v1). Attribute only a failed task.
Require BOTH (1) a violation and (2) counterfactual necessity.
An agent violates Role Duties given its own knowledge and abilities. A harness tool
deviates from its stated contract for the actual arguments and workspace, including
returns and side effects. Environment is an unauthorized external change to a
previously valid input during execution. Distinguish bad arguments, faithful
observations of bad data and legitimate writes. Initial data flaws, underspecified
tasks or grading defects alone do not establish a system error.
Hold the task, prefix and other exogenous conditions fixed. Remove only that error,
allow dependent decisions and observations to change naturally and explain why
the task would then pass. Consider independent remaining causes. Correct only the
violating decision for an agent. Restore a persistent tool implementation or
legitimate asset state from the source onward, including subsequent uses. A local
file regrade alone is not a full rerun. Never claim an inferred rerun was observed.
Choose the earliest qualifying source. Locate a decision at its violation. For
one persistent defect, verify persistence and final causal impact, and use its
first effective harmful manifestation, including the first corrupted otherwise
passing build even if the submitted version is later. For environment use the
first effective harmful step after the change. An intervention, first call, byte
difference, change boundary or mount alone is insufficient. Exclude repaired and
irrelevant errors, faithful relays and mere recovery opportunities. Test independent
sources separately. Abstain if necessity or evidence is insufficient, or different
earliest sources tie without a unique answer. Do not break ties by call index."""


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

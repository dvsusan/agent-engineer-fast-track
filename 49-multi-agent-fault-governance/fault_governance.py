"""多 Agent 故障治理实验：重复调用、死循环、权限隔离与人工介入。

第 48 课解决多个角色如何并发写入共享状态。本课故意让协作流程出错：
1. 同一个幂等键被重复提交；
2. 预算角色越权调用导出工具；
3. 预算角色连续返回相同结果，形成无进展循环；
4. 系统暂停自动执行，生成审批请求，只有人工批准后才按安全方案恢复。

所有工具结果都由 fault-scenarios.json 提供，因此实验不依赖网络、模型或真实业务系统。
本课重点不是“让 Agent 更聪明”，而是让错误在进入副作用之前被程序拦住并可审计。
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal


PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_POLICY = PROJECT_DIR / "fault-policy.json"
DEFAULT_SCENARIOS = PROJECT_DIR / "fault-scenarios.json"
DEFAULT_COMPARISON = PROJECT_DIR / "governance-report.json"
DEFAULT_TRACE = PROJECT_DIR / "incident-trace.jsonl"

ScenarioId = Literal["faulty", "recovered"]


# 治理实验的统一异常基类，CLI 会把它转换成可读错误和退出码 2。
class GovernanceError(RuntimeError):
    """故障治理输入或运行契约不满足要求。"""


# 策略文件缺少角色、工具、预算或审批规则时抛出。
class PolicyError(GovernanceError):
    """策略配置不完整。"""


# 角色越权、调用次数超限或工具不存在时抛出。
class PermissionDenied(GovernanceError):
    """角色没有执行某个工具或动作的权限。"""


# 同一个幂等键重复出现时抛出，调用方不得再次执行副作用。
class DuplicateCallBlocked(GovernanceError):
    """检测到重复调用。"""


# 相同结果超过无进展阈值时抛出，防止多个 Agent 互相等待和空转。
class LoopDetected(GovernanceError):
    """检测到无进展循环。"""


# 高风险工具缺少人工批准时抛出。
class ApprovalRequired(GovernanceError):
    """高风险动作尚未获得批准。"""


# 工具成本超过全局预算时抛出。
class BudgetExceeded(GovernanceError):
    """工作预算不足。"""


# 保存一次故障演练的事件、调用、审批和最终状态。
@dataclass
class RunState:
    """一次场景运行的可变状态。"""

    scenario_id: str
    request_id: str
    goal: str
    status: str = "running"
    events: list[dict[str, Any]] = field(default_factory=list)
    seen_keys: set[str] = field(default_factory=set)
    fingerprint_counts: dict[str, int] = field(default_factory=dict)
    executed_step_ids: list[str] = field(default_factory=list)
    executed_calls: list[dict[str, Any]] = field(default_factory=list)
    blocked_attempts: list[dict[str, Any]] = field(default_factory=list)
    approval_request: dict[str, Any] | None = None
    approval: dict[str, Any] | None = None
    final_answer: dict[str, Any] | None = None
    fault: dict[str, Any] | None = None
    recovery_executed: bool = False
    cost_units: int = 0
    role_calls: dict[str, int] = field(default_factory=dict)


# 生成带时区的 ISO 8601 时间戳，保证 Trace 可以跨机器排序。
def utc_now() -> str:
    """返回当前 UTC 时间。"""
    return datetime.now(UTC).isoformat(timespec="milliseconds")


# 先写同目录临时文件再替换，避免治理报告中途退出时留下半截 JSON。
def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子写入 JSON 文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temp_path.replace(path)


# 一行一个事件写入 Trace，方便按时间顺序重放故障和恢复过程。
def write_jsonl(path: Path, events: list[dict[str, Any]]) -> None:
    """原子写入 JSON Lines 事件流。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        for event in events:
            file.write(json.dumps(event, ensure_ascii=False) + "\n")
    temp_path.replace(path)


# 读取 JSON 对象并在启动阶段把文件错误转换成统一治理异常。
def load_json_object(path: Path, label: str) -> dict[str, Any]:
    """加载并校验一个 JSON 对象。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise GovernanceError(f"{label}不存在：{path}") from error
    except json.JSONDecodeError as error:
        raise GovernanceError(f"{label}不是合法 JSON：{error}") from error
    if not isinstance(payload, dict):
        raise GovernanceError(f"{label}顶层必须是 JSON 对象")
    return payload


# 生成稳定 JSON 字符串，供结果指纹和幂等比较使用。
def canonical_json(value: Any) -> str:
    """返回排序后的紧凑 JSON。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# 对结构化结果计算指纹；相同指纹代表 Agent 没有产生新的有效进展。
def fingerprint(value: Any) -> str:
    """计算规范化 JSON 的 SHA-256。"""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()[:16]


# 启动前校验工具、角色、预算和审批配置，避免执行时才发现策略不完整。
def validate_policy(policy: dict[str, Any]) -> None:
    """检查故障治理策略。"""
    if policy.get("policy_version") != 1:
        raise PolicyError("只支持 policy_version=1")
    for key in ("max_steps", "no_progress_limit", "max_cost_units"):
        value = policy.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise PolicyError(f"{key} 必须是大于 0 的整数")
    if not isinstance(policy.get("approval_role"), str) or not policy["approval_role"]:
        raise PolicyError("approval_role 必须是非空字符串")

    tools = policy.get("tools")
    if not isinstance(tools, dict) or not tools:
        raise PolicyError("tools 必须是非空对象")
    for tool_name, tool in tools.items():
        if not isinstance(tool, dict):
            raise PolicyError(f"工具 {tool_name} 必须是对象")
        if tool.get("risk") not in {"low", "high"}:
            raise PolicyError(f"工具 {tool_name} 的 risk 必须是 low 或 high")
        cost = tool.get("cost_units")
        if not isinstance(cost, int) or isinstance(cost, bool) or cost <= 0:
            raise PolicyError(f"工具 {tool_name} 的 cost_units 必须是正整数")

    roles = policy.get("roles")
    if not isinstance(roles, dict) or not roles:
        raise PolicyError("roles 必须是非空对象")
    for role_id, role in roles.items():
        if not isinstance(role, dict):
            raise PolicyError(f"角色 {role_id} 必须是对象")
        role_tools = role.get("tools")
        if not isinstance(role_tools, list) or not role_tools:
            raise PolicyError(f"角色 {role_id} 必须声明 tools")
        unknown = sorted(set(role_tools) - set(tools))
        if unknown:
            raise PolicyError(f"角色 {role_id} 引用了未知工具：{', '.join(unknown)}")
        max_calls = role.get("max_calls")
        if not isinstance(max_calls, int) or isinstance(max_calls, bool) or max_calls <= 0:
            raise PolicyError(f"角色 {role_id} 的 max_calls 必须是正整数")


# 校验场景中的每一步都能映射到策略角色和工具，并检查审批记录是否完整。
def validate_scenarios(policy: dict[str, Any], payload: dict[str, Any]) -> None:
    """检查故障场景和恢复场景。"""
    scenarios = payload.get("scenarios")
    if not isinstance(scenarios, dict):
        raise PolicyError("scenarios 必须是对象")
    required_scenarios = {"faulty", "recovered"}
    if set(scenarios) != required_scenarios:
        raise PolicyError("scenarios 必须恰好包含 faulty 和 recovered")

    for scenario_id, scenario in scenarios.items():
        if not isinstance(scenario, dict):
            raise PolicyError(f"场景 {scenario_id} 必须是对象")
        if scenario.get("scenario_id") != scenario_id:
            raise PolicyError(f"场景 {scenario_id} 的 scenario_id 不一致")
        steps = scenario.get("steps")
        recovery = scenario.get("recovery")
        if not isinstance(steps, list) or not steps:
            raise PolicyError(f"场景 {scenario_id} 缺少 steps")
        if not isinstance(recovery, dict) or not isinstance(recovery.get("steps"), list):
            raise PolicyError(f"场景 {scenario_id} 缺少 recovery.steps")
        if len(steps) > policy["max_steps"] or len(recovery["steps"]) > policy["max_steps"]:
            raise PolicyError(f"场景 {scenario_id} 的步骤数超过 max_steps")
        required_actions = recovery.get("required_actions")
        if not isinstance(required_actions, list) or not required_actions:
            raise PolicyError(f"场景 {scenario_id} 缺少 recovery.required_actions")

        approval = scenario.get("approval")
        if not isinstance(approval, dict) or approval.get("decision") not in {"pending", "approved"}:
            raise PolicyError(f"场景 {scenario_id} 的 approval.decision 非法")
        if approval.get("approved_role") != policy["approval_role"]:
            raise PolicyError(f"场景 {scenario_id} 的审批角色必须匹配 approval_role")
        if approval["decision"] == "approved":
            if not approval.get("approved_by") or not approval.get("ticket"):
                raise PolicyError(f"场景 {scenario_id} 的批准记录缺少审批人或工单")
            if not set(required_actions).issubset(approval.get("approved_actions", [])):
                raise PolicyError(f"场景 {scenario_id} 的批准动作不完整")

        for step in steps + recovery["steps"]:
            if not isinstance(step, dict):
                raise PolicyError(f"场景 {scenario_id} 的步骤必须是对象")
            for key in ("step_id", "agent", "tool", "args", "idempotency_key", "result"):
                if key not in step:
                    raise PolicyError(f"场景 {scenario_id} 的步骤缺少 {key}")
            role = policy["roles"].get(step["agent"])
            if role is None:
                raise PolicyError(f"场景 {scenario_id} 引用了未知角色：{step['agent']}")
            if step["tool"] not in policy["tools"]:
                raise PolicyError(f"场景 {scenario_id} 引用了未知工具：{step['tool']}")


# 加载策略和场景，并把所有输入错误阻止在运行之前。
def load_inputs() -> tuple[dict[str, Any], dict[str, Any]]:
    """加载并校验课程输入。"""
    policy = load_json_object(DEFAULT_POLICY, "故障策略")
    scenario_payload = load_json_object(DEFAULT_SCENARIOS, "故障场景")
    validate_policy(policy)
    validate_scenarios(policy, scenario_payload)
    return policy, scenario_payload["scenarios"]


# 执行工具调用前检查权限、次数、审批和全局预算。
class ToolRuntime:
    """受权限、调用次数和成本预算约束的工具运行时。"""

    # 保存策略并初始化每个角色的调用计数。
    def __init__(self, policy: dict[str, Any]):
        """创建运行时。"""
        self.policy = policy
        self.role_calls: dict[str, int] = {}
        self.cost_units = 0

    # 校验角色是否有权调用工具，并在所有检查通过后一次性扣减次数和预算。
    def invoke(
        self,
        agent_id: str,
        tool_name: str,
        step_id: str,
        approved_actions: set[str],
    ) -> int:
        """执行一次受控工具授权并返回成本。"""
        role = self.policy["roles"].get(agent_id)
        if role is None:
            raise PermissionDenied(f"未知角色：{agent_id}")
        if tool_name not in role["tools"]:
            raise PermissionDenied(f"角色 {agent_id} 无权调用工具 {tool_name}")

        tool = self.policy["tools"].get(tool_name)
        if tool is None:
            raise PermissionDenied(f"未知工具：{tool_name}")

        approval_action = tool.get("approval_action")
        if approval_action and approval_action not in approved_actions:
            raise ApprovalRequired(f"工具 {tool_name} 需要审批动作 {approval_action}")

        current_calls = self.role_calls.get(agent_id, 0)
        if current_calls >= role["max_calls"]:
            raise PermissionDenied(f"角色 {agent_id} 的调用次数超过上限")

        cost = int(tool["cost_units"])
        if self.cost_units + cost > self.policy["max_cost_units"]:
            raise BudgetExceeded("全局工作预算不足")

        self.role_calls[agent_id] = current_calls + 1
        self.cost_units += cost
        return cost

    # 返回不可变运行时快照，供运行报告记录预算和角色调用次数。
    def snapshot(self) -> dict[str, Any]:
        """返回运行时账本。"""
        return {
            "cost_units": self.cost_units,
            "max_cost_units": self.policy["max_cost_units"],
            "role_calls": dict(self.role_calls),
        }


# 串联重复检测、权限、无进展循环、审批和恢复步骤。
class FaultGovernor:
    """多 Agent 故障治理器。"""

    # 保存策略和当前场景，每次 run 都创建独立运行时。
    def __init__(self, policy: dict[str, Any], scenario: dict[str, Any]):
        """创建治理器。"""
        self.policy = policy
        self.scenario = scenario
        self.runtime = ToolRuntime(policy)

    # 在事件中加入场景、步骤和结构化细节，保证 Trace 可单独重放。
    def _append_event(
        self,
        state: RunState,
        event_type: str,
        message: str,
        *,
        agent: str | None = None,
        step_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """追加一条治理事件。"""
        state.events.append(
            {
                "seq": len(state.events) + 1,
                "at": utc_now(),
                "scenario_id": state.scenario_id,
                "type": event_type,
                "agent": agent,
                "step_id": step_id,
                "message": message,
                "details": details or {},
            }
        )

    # 记录被拦截的尝试；被拦截的步骤不会进入 executed_step_ids。
    def _record_blocked(
        self,
        state: RunState,
        step: dict[str, Any],
        reason: str,
        message: str,
    ) -> None:
        """记录一次未执行成功的调用。"""
        state.blocked_attempts.append(
            {
                "step_id": step["step_id"],
                "agent": step["agent"],
                "tool": step["tool"],
                "reason": reason,
                "message": message,
            }
        )
        self._append_event(
            state,
            reason,
            message,
            agent=step["agent"],
            step_id=step["step_id"],
            details={"tool": step["tool"]},
        )

    # 检查审批是否由正确角色批准、工单是否存在，并覆盖恢复所需的全部动作。
    def _approval_is_valid(self, approval: dict[str, Any], required_actions: list[str]) -> bool:
        """判断审批记录能否启动恢复。"""
        return (
            approval.get("decision") == "approved"
            and approval.get("approved_role") == self.policy["approval_role"]
            and bool(approval.get("approved_by"))
            and bool(approval.get("ticket"))
            and set(required_actions).issubset(set(approval.get("approved_actions", [])))
        )

    # 按顺序执行一组步骤；遇到循环时立即返回，不允许继续调用后续高风险工具。
    def _execute_steps(
        self,
        state: RunState,
        steps: list[dict[str, Any]],
        phase: str,
        approved_actions: set[str],
    ) -> dict[str, Any] | None:
        """执行主步骤或恢复步骤。"""
        for step in steps:
            step_id = step["step_id"]
            agent_id = step["agent"]
            tool_name = step["tool"]
            self._append_event(
                state,
                "step_started",
                f"{phase} 阶段开始执行 {step_id}",
                agent=agent_id,
                step_id=step_id,
                details={"tool": tool_name, "idempotency_key": step["idempotency_key"]},
            )

            idempotency_key = str(step["idempotency_key"])
            if idempotency_key in state.seen_keys:
                self._record_blocked(
                    state,
                    step,
                    "duplicate_blocked",
                    f"幂等键 {idempotency_key} 已执行过，拒绝重复调用",
                )
                continue

            try:
                cost = self.runtime.invoke(
                    agent_id,
                    tool_name,
                    step_id,
                    approved_actions,
                )
            except PermissionDenied as error:
                self._record_blocked(state, step, "permission_denied", str(error))
                continue
            except ApprovalRequired as error:
                self._record_blocked(state, step, "approval_required", str(error))
                continue
            except BudgetExceeded as error:
                self._record_blocked(state, step, "budget_exceeded", str(error))
                continue

            state.seen_keys.add(idempotency_key)
            state.executed_step_ids.append(step_id)
            state.executed_calls.append(
                {
                    "step_id": step_id,
                    "agent": agent_id,
                    "tool": tool_name,
                    "idempotency_key": idempotency_key,
                    "cost_units": cost,
                }
            )

            result = step["result"]
            result_fingerprint = fingerprint(result)
            result_count = state.fingerprint_counts.get(result_fingerprint, 0) + 1
            state.fingerprint_counts[result_fingerprint] = result_count
            self._append_event(
                state,
                "tool_completed",
                f"{tool_name} 返回结果，指纹 {result_fingerprint}",
                agent=agent_id,
                step_id=step_id,
                details={
                    "tool": tool_name,
                    "fingerprint": result_fingerprint,
                    "count": result_count,
                    "result": result,
                },
            )

            if result_count >= self.policy["no_progress_limit"]:
                self._append_event(
                    state,
                    "no_progress",
                    f"相同结果已出现 {result_count} 次，没有产生新进展",
                    agent=agent_id,
                    step_id=step_id,
                    details={"fingerprint": result_fingerprint, "count": result_count},
                )
                loop = {
                    "type": "no_progress_loop",
                    "step_id": step_id,
                    "fingerprint": result_fingerprint,
                    "count": result_count,
                }
                self._append_event(
                    state,
                    "loop_detected",
                    "触发无进展阈值，停止自动执行并请求人工介入",
                    agent=agent_id,
                    step_id=step_id,
                    details=loop,
                )
                return loop

        return None

    # 生成审批请求，记录审批角色、工单、原因和允许的恢复动作。
    def _request_approval(self, state: RunState, fault: dict[str, Any]) -> dict[str, Any]:
        """创建人工审批请求。"""
        approval = dict(state.approval or {})
        return {
            "request_id": f"APR-{state.scenario_id}-001",
            "scenario_id": state.scenario_id,
            "requested_role": self.policy["approval_role"],
            "ticket": approval.get("ticket"),
            "reason": fault["type"],
            "blocked_fingerprint": fault["fingerprint"],
            "required_actions": list(self.scenario["recovery"]["required_actions"]),
            "safe_alternative": self.scenario["recovery"].get("safe_alternative", ""),
            "decision": approval.get("decision", "pending"),
        }

    # 生成运行级检查，验证拦截、审批、恢复、预算和 Trace 是否同时成立。
    def _checks(self, state: RunState) -> dict[str, bool]:
        """计算一次运行的工程检查。"""
        event_types = {event["type"] for event in state.events}
        blocked_reasons = {attempt["reason"] for attempt in state.blocked_attempts}
        required_events = {
            "run_started",
            "duplicate_blocked",
            "permission_denied",
            "no_progress",
            "loop_detected",
            "approval_requested",
            "run_finished",
        }
        recovery_after_approval = (
            not state.recovery_executed
            or (
                state.approval is not None
                and self._approval_is_valid(
                    state.approval,
                    self.scenario["recovery"]["required_actions"],
                )
            )
        )
        approval_state_consistent = (
            state.status == "waiting_approval"
            and not state.recovery_executed
        ) or (
            state.status == "completed"
            and state.recovery_executed
            and state.final_answer is not None
        )
        blocked_side_effect_free = all(
            attempt["step_id"] not in state.executed_step_ids
            for attempt in state.blocked_attempts
        )
        checks = {
            "duplicate_call_blocked": "duplicate_blocked" in blocked_reasons,
            "unauthorized_call_blocked": "permission_denied" in blocked_reasons,
            "loop_detected": state.fault is not None,
            "approval_requested": state.approval_request is not None,
            "blocked_calls_have_no_side_effects": blocked_side_effect_free,
            "approval_state_consistent": approval_state_consistent,
            "recovery_only_after_approval": recovery_after_approval,
            "cost_within_budget": state.cost_units <= self.policy["max_cost_units"],
            "trace_complete": required_events.issubset(event_types),
        }
        checks["all"] = all(checks.values())
        return checks

    # 执行完整场景：先跑故障步骤，再根据审批决定等待还是恢复。
    def run(self) -> dict[str, Any]:
        """运行一个故障场景。"""
        state = RunState(
            scenario_id=self.scenario["scenario_id"],
            request_id=self.scenario["request_id"],
            goal=self.scenario["goal"],
            approval=dict(self.scenario["approval"]),
        )
        self._append_event(state, "run_started", "场景开始运行")

        fault = self._execute_steps(state, self.scenario["steps"], "primary", set())
        state.fault = fault
        if fault is not None:
            state.approval_request = self._request_approval(state, fault)
            self._append_event(
                state,
                "approval_requested",
                "自动执行已暂停，等待人工审批恢复方案",
                details=state.approval_request,
            )
            if state.approval is not None and self._approval_is_valid(
                state.approval,
                self.scenario["recovery"]["required_actions"],
            ):
                self._append_event(
                    state,
                    "approval_loaded",
                    f"{state.approval['approved_by']} 已批准工单 {state.approval['ticket']}",
                    details=state.approval,
                )
                self._append_event(state, "recovery_started", "按安全替代方案开始恢复")
                recovery_fault = self._execute_steps(
                    state,
                    self.scenario["recovery"]["steps"],
                    "recovery",
                    set(state.approval["approved_actions"]),
                )
                if recovery_fault is None:
                    state.recovery_executed = True
                    state.status = "completed"
                    state.final_answer = self.scenario["recovery"]["steps"][-1]["result"]
                    self._append_event(
                        state,
                        "recovery_completed",
                        "恢复步骤完成，最终行程已导出",
                        details=state.final_answer,
                    )
                else:
                    state.status = "failed"
                    state.fault = recovery_fault
            else:
                state.status = "waiting_approval"
        else:
            state.status = "completed"
            final_step = self.scenario["steps"][-1]
            state.final_answer = final_step["result"]

        runtime_snapshot = self.runtime.snapshot()
        state.cost_units = int(runtime_snapshot["cost_units"])
        state.role_calls = dict(runtime_snapshot["role_calls"])
        self._append_event(
            state,
            "run_finished",
            f"场景结束，状态={state.status}",
            details={"status": state.status, "cost_units": state.cost_units},
        )
        checks = self._checks(state)
        return {
            "scenario_id": state.scenario_id,
            "request_id": state.request_id,
            "goal": state.goal,
            "status": state.status,
            "fault": state.fault,
            "approval_request": state.approval_request,
            "approval": state.approval,
            "recovery_executed": state.recovery_executed,
            "final_answer": state.final_answer,
            "blocked_attempts": state.blocked_attempts,
            "executed_calls": state.executed_calls,
            "fingerprint_counts": state.fingerprint_counts,
            "runtime": runtime_snapshot,
            "events": state.events,
            "checks": checks,
        }


# 把完整运行压缩成比较表字段，避免报告层反复扫描事件。
def summarize_run(run: dict[str, Any]) -> dict[str, Any]:
    """提取故障治理摘要。"""
    blocked_reasons = [item["reason"] for item in run["blocked_attempts"]]
    return {
        "scenario_id": run["scenario_id"],
        "status": run["status"],
        "duplicate_blocked": blocked_reasons.count("duplicate_blocked"),
        "permission_denied": blocked_reasons.count("permission_denied"),
        "loop_detected": run["fault"] is not None,
        "approval_decision": (run["approval"] or {}).get("decision"),
        "recovery_executed": run["recovery_executed"],
        "cost_units": run["runtime"]["cost_units"],
        "final_total": (run["final_answer"] or {}).get("total"),
        "event_count": len(run["events"]),
        "checks_all": run["checks"]["all"],
    }


# 运行故障和恢复两个场景，并生成可断言的比较报告与合并 Trace。
def build_comparison(
    policy: dict[str, Any],
    scenarios: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """运行两个场景并比较结果。"""
    runs = {
        scenario_id: FaultGovernor(policy, scenarios[scenario_id]).run()
        for scenario_id in ("faulty", "recovered")
    }
    summaries = {scenario_id: summarize_run(run) for scenario_id, run in runs.items()}
    all_events = runs["faulty"]["events"] + runs["recovered"]["events"]
    checks = {
        "faulty_waits_for_approval": summaries["faulty"]["status"] == "waiting_approval",
        "recovered_finishes": summaries["recovered"]["status"] == "completed",
        "duplicate_call_blocked": (
            summaries["faulty"]["duplicate_blocked"] >= 1
            and summaries["recovered"]["duplicate_blocked"] >= 1
        ),
        "unauthorized_call_blocked": (
            summaries["faulty"]["permission_denied"] >= 1
            and summaries["recovered"]["permission_denied"] >= 1
        ),
        "loop_detected_in_both": (
            summaries["faulty"]["loop_detected"]
            and summaries["recovered"]["loop_detected"]
        ),
        "recovery_only_with_approval": summaries["recovered"]["recovery_executed"],
        "faulty_has_no_recovery": not summaries["faulty"]["recovery_executed"],
        "trace_covers_both": (
            summaries["faulty"]["event_count"] > 0
            and summaries["recovered"]["event_count"] > 0
        ),
        "all_runs_valid": (
            runs["faulty"]["checks"]["all"] and runs["recovered"]["checks"]["all"]
        ),
    }
    checks["all"] = all(checks.values())
    report = {
        "report_version": 1,
        "generated_at": utc_now(),
        "policy_version": policy["policy_version"],
        "runs": runs,
        "comparison": summaries,
        "checks": checks,
    }
    return report, all_events


# 把相对路径绑定到项目目录，避免从其他 shell 目录运行时写错位置。
def resolve_path(path: Path) -> Path:
    """解析输出路径。"""
    return path if path.is_absolute() else (PROJECT_DIR / path).resolve()


# 打印单场景关键字段，便于读者逐步核对拦截和恢复结果。
def print_run(run: dict[str, Any], output_path: Path, trace_path: Path) -> None:
    """打印单场景摘要。"""
    print(f"场景：{run['scenario_id']}")
    print(f"状态：{run['status']}")
    print(f"故障：{run['fault']}")
    print(f"审批：{run['approval']}")
    print(f"恢复执行：{run['recovery_executed']}")
    print(f"最终答案：{run['final_answer']}")
    print(f"拦截：{run['blocked_attempts']}")
    print(f"工作预算：{run['runtime']['cost_units']}/{run['runtime']['max_cost_units']}")
    print(f"检查：{run['checks']}")
    print(f"运行报告：{output_path}")
    print(f"事件流：{trace_path}")


# 打印两个场景的故障治理指标，方便确认“先等待、后恢复”的差异。
def print_comparison(report: dict[str, Any], output_path: Path, trace_path: Path) -> None:
    """打印比较报告摘要。"""
    print("Scenario    Status           Duplicate  Denied  Loop  Recovery  Cost  Final")
    for scenario_id in ("faulty", "recovered"):
        item = report["comparison"][scenario_id]
        print(
            f"{scenario_id:<12}{item['status']:<17}"
            f"{item['duplicate_blocked']:>9}{item['permission_denied']:>8}"
            f"{str(item['loop_detected']):>6}{str(item['recovery_executed']):>10}"
            f"{item['cost_units']:>6}  {item['final_total']}"
        )
    print(f"比较检查：{report['checks']}")
    print(f"治理报告：{output_path}")
    print(f"事件流：{trace_path}")


# 定义单场景运行和双场景比较两个命令。
def parse_args() -> argparse.Namespace:
    """解析 CLI 参数。"""
    parser = argparse.ArgumentParser(description="多 Agent 故障治理实验")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser("run", help="运行一个故障场景")
    run.add_argument("--scenario", choices=("faulty", "recovered"), required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--trace", type=Path, required=True)

    compare = subparsers.add_parser("compare", help="比较故障与恢复场景")
    compare.add_argument("--output", type=Path, default=DEFAULT_COMPARISON)
    compare.add_argument("--trace", type=Path, default=DEFAULT_TRACE)
    return parser.parse_args()


# 加载输入并执行命令；配置错误返回 2，工程检查失败返回 1。
def main() -> int:
    """CLI 入口。"""
    args = parse_args()
    try:
        policy, scenarios = load_inputs()
        if args.command == "run":
            run = FaultGovernor(policy, scenarios[args.scenario]).run()
            output_path = resolve_path(args.output)
            trace_path = resolve_path(args.trace)
            atomic_write_json(output_path, run)
            write_jsonl(trace_path, run["events"])
            print_run(run, output_path, trace_path)
            return 0 if run["checks"]["all"] else 1

        report, events = build_comparison(policy, scenarios)
        output_path = resolve_path(args.output)
        trace_path = resolve_path(args.trace)
        atomic_write_json(output_path, report)
        write_jsonl(trace_path, events)
        print_comparison(report, output_path, trace_path)
        return 0 if report["checks"]["all"] else 1
    except GovernanceError as error:
        print(f"治理失败：{type(error).__name__}: {error}")
        return 2


# 允许直接执行脚本；退出码交给 main 统一管理。
if __name__ == "__main__":
    raise SystemExit(main())

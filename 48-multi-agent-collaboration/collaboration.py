"""多 Agent 共享状态、并发、预算和冲突仲裁实验。

本课用三个专业角色协作完成杭州两日行程：
1. 景点编排 Agent：根据偏好生成日程草案；
2. 预算 Agent：核算住宿、餐饮、交通、门票和应急费用；
3. 天气与安全 Agent：检查雨天风险并提出替代地点。

三个角色先并发写入同一个共享看板，再由主管按策略处理版本冲突和业务冲突。
本文件不调用大模型，所有角色都是确定性函数，便于观察并发、预算和仲裁本身。
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal


# 策略、数据和产物都以脚本目录为基准，避免读者在项目根目录运行时输出到别处。
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_POLICY = PROJECT_DIR / "collaboration-policy.json"
DEFAULT_DATA = PROJECT_DIR / "travel-data.json"
DEFAULT_REQUESTS = PROJECT_DIR / "requests.json"
DEFAULT_COMPARISON = PROJECT_DIR / "comparison-report.json"

Scenario = Literal["normal", "overbudget"]
AgentId = Literal["place_agent", "budget_agent", "safety_agent"]


# 协作实验统一异常基类，CLI 只捕获它并转换为可读退出码。
class CollaborationError(RuntimeError):
    """协作实验的输入、预算或仲裁契约不满足要求。"""


# 策略文件缺少角色、预算或仲裁配置时抛出。
class PolicyError(CollaborationError):
    """策略文件缺少角色、预算或仲裁配置。"""


# 全局预算、角色预算或事件预算不足时抛出。
class BudgetExceeded(CollaborationError):
    """角色或全局工作预算不足。"""


# 写入方使用过期共享版本时抛出，由角色重试循环处理。
class StateConflictError(CollaborationError):
    """共享状态版本已经变化，写入方使用了过期快照。"""


# 冲突候选缺少可执行的安全优先级时抛出。
class ArbitrationError(CollaborationError):
    """冲突候选没有可执行的仲裁优先级。"""


# 生成带时区时间戳，保证并发事件在不同机器上可排序。
def utc_now() -> str:
    """返回带时区的 ISO 8601 时间戳。"""
    return datetime.now(UTC).isoformat(timespec="milliseconds")


# 以同目录临时文件替换目标文件，保证 JSON 报告原子落盘。
def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """先写临时文件再替换，避免进程中断留下半截报告。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    # 同一目录内替换才是原子操作，先写完再替换可避免报告只写了一半。
    temp_path.replace(path)


# 按追加顺序写入 JSON Lines 事件流，便于逐条重放并发过程。
def write_jsonl(path: Path, events: list[dict[str, Any]]) -> None:
    """按一行一个事件写入事件流，方便后续逐条审计并发顺序。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        for event in events:
            file.write(json.dumps(event, ensure_ascii=False) + "\n")
    # JSON Lines 保留事件追加顺序，后续可以逐行重放并发和冲突过程。
    temp_path.replace(path)


# 读取并校验 JSON 对象，把文件错误转换为统一协作异常。
def load_json_object(path: Path, label: str) -> dict[str, Any]:
    """读取 JSON 对象；文件不存在或顶层类型错误时在启动前失败。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise CollaborationError(f"{label}不存在：{path}") from error
    except json.JSONDecodeError as error:
        raise CollaborationError(f"{label}不是合法 JSON：{error}") from error
    if not isinstance(payload, dict):
        raise CollaborationError(f"{label}顶层必须是 JSON 对象")
    return payload


# 按两位小数格式化金额，统一报告展示精度。
def money(value: Decimal) -> str:
    """统一输出两位小数，避免报告里混有不同精度。"""
    return format(value.quantize(Decimal("0.01")), "f")


# 严格解析非负金额，拒绝 NaN、无穷大和非法输入。
def decimal_value(value: Any, label: str) -> Decimal:
    """把金额配置或请求转换为 Decimal，拒绝负数和非法数字。"""
    try:
        parsed = Decimal(str(value))
    except Exception as error:  # Decimal 的异常类型随输入类型变化
        raise CollaborationError(f"{label}不是合法金额：{value!r}") from error
    if not parsed.is_finite() or parsed < 0:
        raise CollaborationError(f"{label}必须是非负有限金额：{value!r}")
    return parsed


# 启动前校验并发、预算、天气和仲裁策略，防止运行中才暴露配置错误。
def validate_policy(policy: dict[str, Any]) -> None:
    """检查角色、并发上限、工作预算和仲裁优先级。"""
    # 版本、预算和上限属于运行契约，必须在创建 Agent 之前全部成立。
    if policy.get("policy_version") != 1:
        raise PolicyError("只支持 policy_version=1")
    for key in ("max_parallel_agents", "max_work_units", "retry_cost_units", "max_events", "max_retries"):
        value = policy.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise PolicyError(f"{key} 必须是大于 0 的整数")
    if not 0 < float(policy.get("rain_threshold", -1)) <= 1:
        raise PolicyError("rain_threshold 必须在 0 到 1 之间")

    priority = policy.get("arbitration_priority")
    # 安全优先是天气冲突的硬约束；缺少 safety 时不能用一个看似合法的顺序继续运行。
    if not isinstance(priority, list) or "safety" not in priority:
        raise PolicyError("arbitration_priority 必须包含 safety")
    slots = policy.get("slots")
    if not isinstance(slots, list) or not slots:
        raise PolicyError("slots 必须是非空数组")

    roles = policy.get("roles")
    expected_roles = {"place_agent", "budget_agent", "safety_agent"}
    if not isinstance(roles, dict) or set(roles) != expected_roles:
        raise PolicyError("roles 必须恰好包含 place_agent、budget_agent、safety_agent")
    if len(roles) > policy["max_parallel_agents"]:
        raise PolicyError("角色数量超过 max_parallel_agents")
    for role_id, role in roles.items():
        if not isinstance(role, dict):
            raise PolicyError(f"角色 {role_id} 必须是对象")
        for key in ("base_units", "max_units", "delay_ms"):
            value = role.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise PolicyError(f"角色 {role_id} 的 {key} 必须是非负整数")
        # 基础消耗已经超过个人上限时，角色第一次执行就会失败，应在启动前拒绝。
        if role["base_units"] > role["max_units"]:
            raise PolicyError(f"角色 {role_id} 的基础工作单位超过个人上限")


# 启动前校验地点、天气 slot 和价格字段，保证角色输入完整。
def validate_data(data: dict[str, Any], slots: list[str]) -> None:
    """检查地点、天气和价格字段，避免运行到预算阶段才发现缺数据。"""
    attractions = data.get("attractions")
    if not isinstance(attractions, list) or not attractions:
        raise CollaborationError("travel-data.json 缺少 attractions")
    seen_ids: set[str] = set()
    for attraction in attractions:
        required = {
            "place_id",
            "name",
            "tags",
            "duration_hours",
            "ticket_per_person",
            "indoor",
            "weather_sensitive",
            "rain_replacement",
        }
        if not isinstance(attraction, dict) or not required.issubset(attraction):
            raise CollaborationError("地点记录字段不完整")
        # 地点 ID 同时用于日程、冲突和陈旧提案追踪，重复会让仲裁目标不唯一。
        if attraction["place_id"] in seen_ids:
            raise CollaborationError(f"地点 ID 重复：{attraction['place_id']}")
        # 天气敏感地点必须有室内替代，否则安全角色只能发现问题却无法给出行动。
        if attraction["weather_sensitive"] and not attraction["rain_replacement"]:
            raise CollaborationError(f"天气敏感地点缺少雨天替代：{attraction['place_id']}")
        seen_ids.add(attraction["place_id"])

    weather = data.get("weather")
    forecast = weather.get("forecast") if isinstance(weather, dict) else None
    # 每个日程 slot 都必须有天气记录，不能等到运行中才发现某个时段缺少预测。
    if not isinstance(forecast, dict) or not set(slots).issubset(forecast):
        raise CollaborationError("天气预测必须覆盖策略中的所有 slot")
    for slot in slots:
        probability = forecast[slot].get("rain_probability")
        if not isinstance(probability, (int, float)) or not 0 <= probability <= 1:
            raise CollaborationError(f"slot {slot} 的 rain_probability 必须在 0 到 1 之间")

    prices = data.get("prices")
    required_prices = {
        "currency",
        "hotel_per_room_night",
        "food_per_person_day",
        "local_transport_per_day",
        "contingency_rate",
    }
    if not isinstance(prices, dict) or not required_prices.issubset(prices):
        raise CollaborationError("travel-data.json 缺少价格字段")


# 在执行角色前校验请求结构、人数、天数和预算类型。
def validate_request(request: dict[str, Any]) -> None:
    """检查请求必填字段、人数、天数和预算。"""
    required = {
        "request_id",
        "user_id",
        "prompt",
        "days",
        "travelers",
        "budget",
        "interests",
        "constraints",
    }
    missing = sorted(required - set(request))
    if missing:
        raise CollaborationError(f"请求缺少字段：{', '.join(missing)}")
    if not isinstance(request["days"], int) or request["days"] <= 0:
        raise CollaborationError("days 必须是大于 0 的整数")
    if not isinstance(request["travelers"], int) or request["travelers"] <= 0:
        raise CollaborationError("travelers 必须是大于 0 的整数")
    if not isinstance(request["interests"], list) or not request["interests"]:
        raise CollaborationError("interests 必须是非空数组")
    if not isinstance(request["constraints"], list):
        raise CollaborationError("constraints 必须是数组")
    decimal_value(request["budget"], "budget")


# 加载并校验策略、数据和场景请求，返回可直接运行的输入。
def load_inputs() -> tuple[dict[str, Any], dict[str, Any], dict[str, dict[str, Any]]]:
    """加载策略、旅行数据和按场景索引的请求集。"""
    policy = load_json_object(DEFAULT_POLICY, "策略文件")
    data = load_json_object(DEFAULT_DATA, "旅行数据")
    request_set = load_json_object(DEFAULT_REQUESTS, "请求文件")
    validate_policy(policy)
    validate_data(data, policy["slots"])

    raw_requests = request_set.get("requests")
    if not isinstance(raw_requests, dict) or not raw_requests:
        raise CollaborationError("requests.json 缺少 requests 对象")
    requests: dict[str, dict[str, Any]] = {}
    for scenario, request in raw_requests.items():
        if not isinstance(request, dict):
            raise CollaborationError(f"场景 {scenario} 的请求必须是对象")
        validate_request(request)
        requests[scenario] = request
    return policy, data, requests


# 把地点数据转换成带 slot 的日程项，保留价格和天气属性用于审计。
def plan_item(attraction: dict[str, Any], slot: str) -> dict[str, Any]:
    """把地点数据转换成日程项，保留审计需要的价格和天气属性。"""
    return {
        "slot": slot,
        "place_id": attraction["place_id"],
        "name": attraction["name"],
        "tags": attraction["tags"],
        "duration_hours": attraction["duration_hours"],
        "ticket_per_person": attraction["ticket_per_person"],
        "indoor": attraction["indoor"],
        "weather_sensitive": attraction["weather_sensitive"],
    }


# 按地点 ID 查找完整数据，找不到时阻止生成不完整替代方案。
def find_attraction(data: dict[str, Any], place_id: str) -> dict[str, Any]:
    """按地点 ID 查找地点；找不到时阻止生成不完整日程。"""
    for attraction in data["attractions"]:
        if attraction["place_id"] == place_id:
            return attraction
    raise CollaborationError(f"旅行数据中不存在地点：{place_id}")


# 按兴趣匹配度选择地点，并用原始索引保证同分排序稳定。
def select_places(request: dict[str, Any], data: dict[str, Any], slots: list[str]) -> list[dict[str, Any]]:
    """按兴趣匹配度选地点；同分时保持数据文件顺序，保证结果可复现。"""
    interests = set(request["interests"])
    outdoor = [item for item in data["attractions"] if not item["indoor"]]
    # 第一排序键是兴趣匹配度，第二排序键是原始索引；不能让同分结果随运行变化。
    ranked = sorted(
        enumerate(outdoor),
        key=lambda row: (-len(interests.intersection(row[1]["tags"])), row[0]),
    )
    selected = [item for _, item in ranked[: len(slots)]]
    if len(selected) < len(slots):
        raise CollaborationError("可用户外地点不足以填满日程 slot")
    return [plan_item(item, slot) for item, slot in zip(selected, slots)]


# 根据人数、天数和最终日程生成费用拆分与预算判断。
def estimate_cost(request: dict[str, Any], data: dict[str, Any], plan: list[dict[str, Any]]) -> dict[str, Any]:
    """根据人数、天数和日程项生成可解释的费用拆分。"""
    prices = data["prices"]
    days = int(request["days"])
    travelers = int(request["travelers"])
    budget = decimal_value(request["budget"], "budget")
    # 两天行程只住一晚，房间按每间两人估算；这是教学假设，必须体现在可审计报告里。
    nights = max(0, days - 1)
    rooms = max(1, (travelers + 1) // 2)

    hotel = decimal_value(prices["hotel_per_room_night"], "hotel") * nights * rooms
    food = decimal_value(prices["food_per_person_day"], "food") * travelers * days
    transport = decimal_value(prices["local_transport_per_day"], "transport") * days
    tickets = sum(
        decimal_value(item["ticket_per_person"], "ticket") * travelers
        for item in plan
    )
    subtotal = hotel + food + transport + tickets
    # 应急费用基于未四舍五入的小计计算，最终只在展示层统一保留两位小数。
    contingency = subtotal * decimal_value(prices["contingency_rate"], "contingency")
    total = subtotal + contingency
    return {
        "currency": prices["currency"],
        "breakdown": {
            "hotel": money(hotel),
            "food": money(food),
            "local_transport": money(transport),
            "tickets": money(tickets),
            "contingency": money(contingency),
        },
        "subtotal": money(subtotal),
        "total": money(total),
        "budget": money(budget),
        "within_budget": total <= budget,
        "evidence": ["travel-data:prices", "request:budget"],
    }


# 找出达到雨概率阈值的敏感地点，并生成室内替代建议。
def weather_risks(data: dict[str, Any], plan: list[dict[str, Any]], threshold: float) -> list[dict[str, Any]]:
    """找出雨天敏感的日程项，并给出室内替代地点。"""
    risks: list[dict[str, Any]] = []
    for item in plan:
        attraction = find_attraction(data, item["place_id"])
        forecast = data["weather"]["forecast"][item["slot"]]
        probability = float(forecast["rain_probability"])
        # 只有同时满足“地点怕雨”和“雨概率达到阈值”才替换，避免过度保守地改掉所有日程。
        if attraction["weather_sensitive"] and probability >= threshold:
            replacement = find_attraction(data, attraction["rain_replacement"])
            risks.append(
                {
                    "slot": item["slot"],
                    "from": item["place_id"],
                    "from_name": item["name"],
                    "to": replacement["place_id"],
                    "to_name": replacement["name"],
                    "rain_probability": probability,
                    "condition": forecast["condition"],
                    "reason": f"{item['slot']} 雨概率 {probability:.2f}，{item['name']}不适合雨天",
                }
            )
    return risks


# 按角色生成结构化提案，共享公共输入但不共享角色内部判断。
def build_proposal(
    agent_id: AgentId,
    request: dict[str, Any],
    data: dict[str, Any],
    policy: dict[str, Any],
) -> dict[str, Any]:
    """按角色生成提案；角色共享输入，但各自只负责一种判断。"""
    # 三个角色读取同一份公共输入，但每个分支只返回自己的结构化判断。
    plan = select_places(request, data, policy["slots"])
    if agent_id == "place_agent":
        return {"kind": "plan", "plan": plan, "interest_count": len(request["interests"])}
    if agent_id == "budget_agent":
        return {"kind": "budget", "plan": plan, "cost": estimate_cost(request, data, plan)}
    if agent_id == "safety_agent":
        risks = weather_risks(data, plan, float(policy["rain_threshold"]))
        return {"kind": "safety", "risks": risks, "priority": "safety"}
    raise CollaborationError(f"未知角色：{agent_id}")


# 记录全局和每个角色的工作单位消耗，为并发协作提供预算边界。
@dataclass
class WorkBudgetLedger:
    """记录全局和每个角色的工作单位消耗。"""

    # 本课只在单线程 asyncio 事件循环里调用；跨线程共享时需要换成线程安全账本。
    policy: dict[str, Any]
    used_units: int = 0
    agent_used: dict[str, int] = field(default_factory=dict)
    charges: list[dict[str, Any]] = field(default_factory=list)

    # 预留工作单位；任何额度不足都必须在修改账本前拒绝。
    def charge(self, agent_id: str, units: int, reason: str) -> dict[str, Any]:
        """预留工作单位；全局或个人额度不足时拒绝，不让协作继续烧预算。"""
        role = self.policy["roles"].get(agent_id)
        if role is None:
            raise BudgetExceeded(f"未知角色的预算：{agent_id}")
        if units <= 0:
            raise BudgetExceeded("工作单位必须大于 0")
        # 先完成全部额度检查，再一次性修改账本，避免扣了全局额度才发现角色超限。
        if self.used_units + units > self.policy["max_work_units"]:
            raise BudgetExceeded("全局工作预算不足")
        current = self.agent_used.get(agent_id, 0)
        if current + units > role["max_units"]:
            raise BudgetExceeded(f"角色 {agent_id} 的个人工作预算不足")

        self.used_units += units
        self.agent_used[agent_id] = current + units
        charge = {
            "agent": agent_id,
            "units": units,
            "reason": reason,
            "total_after_charge": self.used_units,
        }
        self.charges.append(charge)
        return charge

    # 返回不可变预算快照，避免报告层直接修改内部账本。
    def snapshot(self) -> dict[str, Any]:
        """返回报告需要的预算快照，而不是可变内部对象。"""
        return {
            "max_work_units": self.policy["max_work_units"],
            "used_units": self.used_units,
            "remaining_units": self.policy["max_work_units"] - self.used_units,
            "agent_used": dict(self.agent_used),
            "agent_limits": {
                role_id: role["max_units"]
                for role_id, role in self.policy["roles"].items()
            },
            "charges": list(self.charges),
        }


# 带版本号和事件上限的异步共享看板，用于检测过期写入。
class SharedBoard:
    """带版本号的异步共享看板，用乐观锁阻止过期写入覆盖新状态。"""

    # 初始化版本、记录和锁，锁只在当前 asyncio 事件循环内使用。
    def __init__(self, max_events: int):
        """初始化版本、记录和事件上限；锁只在当前 asyncio 事件循环中使用。"""
        self.revision = 0
        self.records: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.max_events = max_events
        self._sequence = 0
        self._lock = asyncio.Lock()

    # 在已持有锁的前提下追加事件，并强制检查事件日志预算。
    def _append_event_locked(self, agent_id: str, event_type: str, message: str, revision: int) -> None:
        """在锁内追加事件；事件上限是并发写日志的硬边界。"""
        # 事件上限既控制日志体积，也防止异常重试把磁盘写满。
        if len(self.events) >= self.max_events:
            raise BudgetExceeded("事件日志预算已耗尽")
        self._sequence += 1
        self.events.append(
            {
                "seq": self._sequence,
                "at": utc_now(),
                "agent": agent_id,
                "type": event_type,
                "revision": revision,
                "message": message,
            }
        )

    # 异步追加不改变共享版本的审计事件。
    async def log(self, agent_id: str, event_type: str, message: str) -> None:
        """异步追加一条不改变版本的审计事件。"""
        async with self._lock:
            self._append_event_locked(agent_id, event_type, message, self.revision)

    # 在锁内比较版本并提交提案，过期写入会记录冲突后抛出异常。
    async def write(self, agent_id: str, value: dict[str, Any], expected_revision: int) -> int:
        """提交角色提案；版本不一致时抛出冲突，由调用方重新读取后重试。"""
        async with self._lock:
            # 版本比较和状态写入必须在同一把锁内完成，否则两个写方可能同时通过检查。
            if expected_revision != self.revision:
                self._append_event_locked(
                    agent_id,
                    "state_conflict",
                    f"期望版本 {expected_revision}，实际版本 {self.revision}",
                    self.revision,
                )
                raise StateConflictError(
                    f"{agent_id} 使用过期版本 {expected_revision}，当前版本 {self.revision}"
                )
            self.revision += 1
            # 只有版本检查通过才写记录；冲突分支只记事件，不修改共享状态。
            self.records[agent_id] = {
                "agent": agent_id,
                "revision": self.revision,
                "value": value,
            }
            self._append_event_locked(
                agent_id,
                "proposal_committed",
                f"提案写入共享状态：{value['kind']}",
                self.revision,
            )
            return self.revision

    # 返回共享看板快照，供最终报告和冲突复盘使用。
    def snapshot(self) -> dict[str, Any]:
        """返回最终共享状态，供报告和冲突复盘使用。"""
        return {"revision": self.revision, "records": self.records}


# 并发执行一个角色：读取版本、等待模拟延迟、提交提案并处理冲突重试。
async def run_specialist(
    agent_id: AgentId,
    request: dict[str, Any],
    data: dict[str, Any],
    policy: dict[str, Any],
    board: SharedBoard,
    ledger: WorkBudgetLedger,
) -> dict[str, Any]:
    """并发执行一个角色；角色先读取版本，再在延迟后提交自己的提案。"""
    role = policy["roles"][agent_id]
    # 基础工作单位在角色启动时扣除，后续冲突重试还要按策略追加费用。
    ledger.charge(agent_id, role["base_units"], "base")
    await board.log(agent_id, "started", f"{role['display_name']} 开始工作")

    # 三个角色几乎同时读取同一版本；等待模拟模型调用，后提交者会因版本过期收到 state_conflict。
    expected_revision = board.revision
    await asyncio.sleep(role["delay_ms"] / 1000)
    proposal = build_proposal(agent_id, request, data, policy)
    retries = 0

    while True:
        try:
            revision = await board.write(agent_id, proposal, expected_revision)
            await board.log(agent_id, "finished", f"{role['display_name']} 提交成功，版本={revision}")
            return {
                "agent": agent_id,
                "status": "completed",
                "proposal": proposal,
                "revision": revision,
                "retries": retries,
                "work_units": ledger.agent_used[agent_id],
            }
        except StateConflictError as error:
            retries += 1
            if retries > policy["max_retries"]:
                raise
            # 重试不是免费的：先扣预算再重读版本，预算不足时立刻终止协作。
            retry_charge = ledger.charge(agent_id, policy["retry_cost_units"], f"retry-{retries}")
            await board.log(
                agent_id,
                "retry",
                f"{error}；追加 {retry_charge['units']} 个工作单位后重读版本",
            )
            expected_revision = board.revision


# 按安全优先策略合并提案，并在替换地点后重新计算预算。
def arbitrate(
    request: dict[str, Any],
    data: dict[str, Any],
    policy: dict[str, Any],
    proposals: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any] | None, list[str]]:
    """按安全优先策略合并提案；预算不足时仍然返回可解释的阻断结果。"""
    plan = [dict(item) for item in proposals["place_agent"]["plan"]]
    risks = proposals["safety_agent"]["risks"]
    conflict: dict[str, Any] | None = None

    # 二次检查安全优先级，防止调用方绕过 validate_policy 直接进入仲裁。
    if "safety" not in policy["arbitration_priority"]:
        raise ArbitrationError("安全优先级缺失，不能处理天气冲突")
    for risk in risks:
        original = next((item for item in plan if item["slot"] == risk["slot"]), None)
        if original is None:
            continue
        # 先替换日程项，再用新计划重新计价；不能沿用旧计划的费用做预算结论。
        replacement = find_attraction(data, risk["to"])
        plan = [
            plan_item(replacement, risk["slot"]) if item["slot"] == risk["slot"] else item
            for item in plan
        ]
        conflict = {
            "conflict_id": "C001",
            "type": "weather_vs_preference",
            "slot": risk["slot"],
            "winner": "safety",
            "loser": "preference",
            "from": risk["from"],
            "to": risk["to"],
            "reason": risk["reason"],
            "candidates": [risk["from"], risk["to"]],
            "status": "resolved",
        }
        break

    # 仲裁后的计划必须重新计算费用，替换地点可能改变门票和时长成本。
    cost = estimate_cost(request, data, plan)
    issues: list[str] = []
    if not cost["within_budget"]:
        issues.append(f"预估费用 {cost['total']} 元超过预算 {cost['budget']} 元")
    status = "blocked" if issues else "passed"
    return plan, cost, conflict, issues


# 把最终日程压缩成终端和报告可读的文本。
def itinerary_text(plan: list[dict[str, Any]]) -> str:
    """把日程项压缩成一段可读文本，便于终端和复盘报告展示。"""
    return "\n".join(f"{item['slot']}：{item['name']}" for item in plan)


# 并发运行三个角色，汇总共享状态、冲突、预算和最终行程。
async def run_scenario(
    scenario: Scenario,
    policy: dict[str, Any],
    data: dict[str, Any],
    requests: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """并发运行三个角色，完成共享状态合并、冲突仲裁和最终预算判断。"""
    if scenario not in requests:
        raise CollaborationError(f"未知场景：{scenario}")
    request = requests[scenario]
    board = SharedBoard(policy["max_events"])
    ledger = WorkBudgetLedger(policy)
    roles: list[AgentId] = ["place_agent", "budget_agent", "safety_agent"]

    # gather 让三个角色真正并发启动；每个角色自行处理版本冲突和重试。
    specialist_runs = await asyncio.gather(
        *(run_specialist(role, request, data, policy, board, ledger) for role in roles)
    )
    proposals = {run["agent"]: run["proposal"] for run in specialist_runs}
    plan, cost, conflict, issues = arbitrate(request, data, policy, proposals)
    final_status = "blocked" if issues else "passed"
    retry_count = sum(run["retries"] for run in specialist_runs)

    # 检查项同时覆盖并发完成、版本推进、冲突重试、安全仲裁和预算一致性。
    checks = {
        "all_agents_completed": all(run["status"] == "completed" for run in specialist_runs),
        "shared_state_revision_advanced": board.revision == len(roles),
        "retry_after_conflict": retry_count >= 1,
        "conflict_resolved": conflict is not None and conflict["status"] == "resolved",
        "budget_decision_consistent": (not cost["within_budget"]) == (final_status == "blocked"),
        "work_budget_within_limit": ledger.used_units <= policy["max_work_units"],
        "event_log_complete": len(board.events) >= len(roles) * 2,
    }
    checks["all"] = all(checks.values())
    return {
        "report_version": 1,
        "generated_at": utc_now(),
        "scenario": scenario,
        "request": request,
        "specialists": specialist_runs,
        "shared_state": board.snapshot(),
        "conflict": conflict,
        "final": {
            "status": final_status,
            "plan": plan,
            "itinerary": itinerary_text(plan),
            "cost": cost,
            "issues": issues,
        },
        "budget": ledger.snapshot(),
        "events": board.events,
        "checks": checks,
    }


# 提取比较报告需要的并发、预算、冲突和最终状态字段。
def summarize_run(run: dict[str, Any]) -> dict[str, Any]:
    """提取比较报告需要的并发、预算、冲突和最终状态字段。"""
    return {
        "scenario": run["scenario"],
        "status": run["final"]["status"],
        "agent_count": len(run["specialists"]),
        "shared_state_revision": run["shared_state"]["revision"],
        "retries": sum(item["retries"] for item in run["specialists"]),
        "work_units": run["budget"]["used_units"],
        "conflict": run["conflict"],
        "total_cost": run["final"]["cost"]["total"],
        "budget": run["final"]["cost"]["budget"],
        "issues": run["final"]["issues"],
    }


# 对照正常与低预算场景，并生成可断言的工程检查结果。
def build_comparison(normal: dict[str, Any], overbudget: dict[str, Any]) -> dict[str, Any]:
    """比较正常协作和低预算协作，并生成可直接断言的检查结果。"""
    normal_summary = summarize_run(normal)
    overbudget_summary = summarize_run(overbudget)
    # 比较不是只看最终 passed/blocked，还要验证并发冲突和共享版本确实发生过。
    checks = {
        "normal_passed": normal_summary["status"] == "passed",
        "overbudget_blocked": overbudget_summary["status"] == "blocked",
        "normal_conflict_resolved": normal_summary["conflict"] is not None,
        "parallel_agents_used": normal_summary["agent_count"] == 3,
        "shared_state_versions_advanced": (
            normal_summary["shared_state_revision"] == 3
            and overbudget_summary["shared_state_revision"] == 3
        ),
        "concurrent_conflicts_retried": (
            normal_summary["retries"] >= 1 and overbudget_summary["retries"] >= 1
        ),
        "budget_blocks_overage": bool(overbudget_summary["issues"]),
        "work_budget_within_limit": (
            normal_summary["work_units"] <= normal["budget"]["max_work_units"]
            and overbudget_summary["work_units"] <= overbudget["budget"]["max_work_units"]
        ),
        "all_runs_valid": normal["checks"]["all"] and overbudget["checks"]["all"],
    }
    checks["all"] = all(checks.values())
    return {
        "report_version": 1,
        "generated_at": utc_now(),
        "scenarios": {
            "normal": normal_summary,
            "overbudget": overbudget_summary,
        },
        "checks": checks,
    }


# 把相对产物路径绑定到项目目录，避免依赖当前 shell 位置。
def resolve_path(path: Path) -> Path:
    """把相对路径绑定到项目目录，避免依赖当前 shell 所在位置。"""
    return path if path.is_absolute() else (PROJECT_DIR / path).resolve()


# 把一次协作拆成运行总览、共享状态、冲突、预算和事件流五份证据。
def write_bundle(report: dict[str, Any], output_dir: Path) -> Path:
    """把一次协作运行拆成可审计的多份证据文件。"""
    directory = resolve_path(output_dir)
    # 运行总览、最终状态、冲突、预算和事件流各自独立，便于按问题类型排查。
    atomic_write_json(directory / "run.json", report)
    atomic_write_json(
        directory / "shared-state.json",
        {
            "revision": report["shared_state"]["revision"],
            "records": report["shared_state"]["records"],
            "final_plan": report["final"]["plan"],
            "conflict": report["conflict"],
        },
    )
    atomic_write_json(
        directory / "conflict-report.json",
        report["conflict"] or {
            "conflict_id": None,
            "status": "none",
            "message": "本次运行没有发现需要仲裁的冲突",
        },
    )
    atomic_write_json(directory / "budget-report.json", report["budget"])
    write_jsonl(directory / "event-log.jsonl", report["events"])
    return directory


# 打印单场景协作摘要，保留并发、预算和冲突证据。
def print_run(report: dict[str, Any], output_dir: Path) -> None:
    """打印一次协作运行的摘要，保留可人工核对的并发证据。"""
    print(f"场景：{report['scenario']}")
    print(f"并行角色：{[item['agent'] for item in report['specialists']]}")
    print(f"共享状态版本：{report['shared_state']['revision']}")
    print(f"角色重试：{[{'agent': item['agent'], 'retries': item['retries']} for item in report['specialists']]}")
    print(f"工作预算：{report['budget']['used_units']}/{report['budget']['max_work_units']}")
    print(f"冲突：{report['conflict']}")
    print(f"最终状态：{report['final']['status']}")
    print(f"最终行程：\n{report['final']['itinerary']}")
    print(f"费用：{report['final']['cost']['total']} / {report['final']['cost']['budget']}")
    if report["final"]["issues"]:
        print(f"阻塞原因：{report['final']['issues']}")
    print(f"运行检查：{report['checks']}")
    print(f"产物目录：{output_dir}")


# 打印正常与低预算场景的协作指标对照。
def print_comparison(report: dict[str, Any], output_path: Path) -> None:
    """打印正常与低预算场景的协作指标对照。"""
    print("Scenario     Status   Agents  Revision  Retries  WorkUnits  Cost/Budget")
    for scenario in ("normal", "overbudget"):
        item = report["scenarios"][scenario]
        print(
            f"{item['scenario']:<13}{item['status']:<9}"
            f"{item['agent_count']:>6}{item['shared_state_revision']:>10}"
            f"{item['retries']:>9}{item['work_units']:>10}"
            f"  {item['total_cost']}/{item['budget']}"
        )
    print(f"比较检查：{report['checks']}")
    print(f"比较报告：{output_path}")


# 定义 run 与 compare 两个 CLI 子命令及其参数。
def parse_args() -> argparse.Namespace:
    """定义单场景运行和双场景比较两个命令。"""
    parser = argparse.ArgumentParser(description="多 Agent 共享状态与冲突仲裁实验")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser("run", help="运行一个场景")
    run.add_argument("--scenario", choices=("normal", "overbudget"), default="normal")
    run.add_argument("--artifacts-dir", type=Path, default=None)

    compare = subparsers.add_parser("compare", help="比较正常与低预算场景")
    compare.add_argument("--output", type=Path, default=DEFAULT_COMPARISON)
    return parser.parse_args()


# 统一处理 CLI 流程，并用退出码区分配置错误和检查失败。
def main() -> int:
    """加载输入并执行命令；配置错误返回 2，检查失败返回 1。"""
    args = parse_args()
    try:
        policy, data, requests = load_inputs()
        if args.command == "run":
            report = asyncio.run(run_scenario(args.scenario, policy, data, requests))
            output_dir = args.artifacts_dir or (Path("artifacts") / args.scenario)
            directory = write_bundle(report, output_dir)
            print_run(report, directory)
            # 退出码 0 表示所有运行检查通过，1 表示契约或检查失败。
            return 0 if report["checks"]["all"] else 1

        normal = asyncio.run(run_scenario("normal", policy, data, requests))
        overbudget = asyncio.run(run_scenario("overbudget", policy, data, requests))
        comparison = build_comparison(normal, overbudget)
        output_path = resolve_path(args.output)
        atomic_write_json(output_path, comparison)
        print_comparison(comparison, output_path)
        # 比较报告中任一并发、预算或仲裁断言失败，都不能以 0 退出。
        return 0 if comparison["checks"]["all"] else 1
    except CollaborationError as error:
        print(f"协作失败：{type(error).__name__}: {error}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

"""用 Redis 为 DataPilot Agent 加上缓存、限流、模型路由和成本预算。

本文件执行 32 条确定性请求，覆盖答案缓存、TTL 过期、固定窗口限流、简单/复杂
问题路由、DeepSeek 故障回落通义千问、用户预算、全局预算和模型全故障。Redis 命令
由 fakeredis 在本地执行；传入 --redis-url 时会连接真实 Redis，业务代码不变。

所有金额都使用“微美元”整数记账，避免浮点误差。成本单价是课程计费口径，不是供应商
实时账单。套件只有在缓存边界、限流边界、路由、预算拒绝、退款、指标和看板全部符合
预期时才返回 0。
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import math
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Sequence

import fakeredis
import redis
from redis.exceptions import RedisError


# 所有产物都落在脚本同级，读者从课程目录执行时不需要额外配置输出路径。
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_REPORT = PROJECT_DIR / "traffic-report.json"
DEFAULT_DASHBOARD = PROJECT_DIR / "traffic-dashboard.html"
DEFAULT_TRACE = PROJECT_DIR / "traffic-trace.jsonl"

# 统一的 Redis 前缀让课程可以安全清理自己的键，不会误删同一实例中的其他业务数据。
REDIS_PREFIX = "datapilot:gov:58"

# 逻辑基准时间固定，窗口编号、预算日期和报告内容因此可以重复复现。
BASE_TIME_MS = 1_764_576_000_000

# 60 秒固定窗口内最多允许 20 次请求，第 21 次拒绝，下个窗口恢复。
RATE_LIMIT = 20
RATE_WINDOW_MS = 60_000

# 默认缓存 10 分钟；第一条缓存单独使用 1 秒，用来验证真实 TTL 过期。
CACHE_TTL_SECONDS = 600

# 课程计费口径：单价按每百万 token 计算，不代表任何供应商的实时报价。
PRICING = {
    "qwen": {
        "model": "qwen-plus",
        "input_usd_per_million": 0.12,
        "output_usd_per_million": 0.36,
        "latency_ms": 180,
    },
    "deepseek": {
        "model": "deepseek-chat",
        "input_usd_per_million": 0.28,
        "output_usd_per_million": 1.10,
        "latency_ms": 260,
    },
}

# 默认用户预算 1 美元；个别场景覆盖成更小额度，专门验证用户预算拒绝。
DEFAULT_USER_BUDGET_USD = 1.0
USER_BUDGET_OVERRIDES = {
    "alice": 1.0,
    "bob": 1.0,
    "rate-user": 100.0,
    "budget-user": 0.0005,
    "global-user": 10.0,
    "down-user": 1.0,
}

# 全局预算 0.01 美元足够覆盖正常请求，但会被一条超大上下文请求触发拒绝。
GLOBAL_BUDGET_USD = 0.01

# 命中缓存、限流和预算拒绝也要有可比较的治理耗时，不能记成 0 而掩盖控制面成本。
CACHE_LOOKUP_LATENCY_MS = 2
CONTROL_LATENCY_MS = 1

# 日志中不允许出现供应商密钥样式；测试会主动写入假密钥，确认输出已经脱敏。
SECRET_PATTERN = re.compile(r"sk-[A-Za-z0-9_-]{8,}")

# Redis Lua 在服务端原子完成“先判断再计数”，避免并发请求同时看到旧值而超限。
RATE_LIMIT_LUA = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
  redis.call('PEXPIRE', KEYS[1], ARGV[1])
end
return current
"""

# 预算预占同时检查用户和全局额度；任一不足都不扣款，返回 0 表示用户拒绝，-1 表示全局拒绝。
BUDGET_RESERVE_LUA = """
local user_spent = tonumber(redis.call('GET', KEYS[1]) or '0')
local global_spent = tonumber(redis.call('GET', KEYS[2]) or '0')
local amount = tonumber(ARGV[1])
local user_limit = tonumber(ARGV[2])
local global_limit = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
if user_spent + amount > user_limit then
  return {0, user_spent, global_spent}
end
if global_spent + amount > global_limit then
  return {-1, user_spent, global_spent}
end
redis.call('INCRBY', KEYS[1], amount)
redis.call('INCRBY', KEYS[2], amount)
redis.call('EXPIRE', KEYS[1], ttl)
redis.call('EXPIRE', KEYS[2], ttl)
return {1, user_spent + amount, global_spent + amount}
"""


# 输入不合法、Redis 不可用或治理状态损坏时抛出，CLI 统一转成中文错误和退出码 1。
class GovernanceError(RuntimeError):
    """流量治理的可预期失败。"""


# 预算不足是可解释的拒绝，不当作程序异常；scope 说明是用户额度还是全局额度。
class BudgetDenied(GovernanceError):
    """用户或全局预算不足。"""

    # 保存拒绝范围，报告和看板据此区分 user 与 global。
    def __init__(self, scope: str, message: str) -> None:
        super().__init__(message)
        self.scope = scope


# 模型不可用用于触发主备回落；latency_ms 保留失败尝试的耗时，指标才不会少算。
class ModelUnavailable(GovernanceError):
    """模型提供方暂时不可用。"""

    # provider 和耗时是故障切换证据，调用方必须把它们写入 Trace。
    def __init__(self, provider: str, latency_ms: int = 40) -> None:
        super().__init__(f"模型 {provider} 不可用")
        self.provider = provider
        self.latency_ms = latency_ms


# 一个场景声明用户、问题、复杂度、逻辑时间和故障注入，套件按顺序执行。
@dataclass(frozen=True)
class Scenario:
    """一条可重复的治理场景。"""

    scenario_id: str
    group: str
    user_id: str
    prompt: str
    complexity: str
    expected_outcome: str
    at_ms: int
    input_tokens: int = 420
    output_tokens: int = 180
    down_providers: tuple[str, ...] = ()
    cost_cap_usd: float | None = None
    cache_ttl_seconds: int | None = None
    wait_before_seconds: float = 0.0


# 模型价格把供应商、模型名、单价和模拟延迟绑定在一起，路由和成本计算共用同一份配置。
@dataclass(frozen=True)
class ModelPrice:
    """一个模型提供方的计费与延迟配置。"""

    provider: str
    model: str
    input_usd_per_million: float
    output_usd_per_million: float
    latency_ms: int


# 路由计划记录首选、备选和选择原因，报告不把“为什么换模型”藏在代码分支里。
@dataclass(frozen=True)
class RoutePlan:
    """一次模型路由决策。"""

    primary: str
    fallback: str | None
    reason: str


# 缓存查询结果区分命中与未命中，并保留缓存中记录的模型提供方。
@dataclass(frozen=True)
class CacheLookup:
    """一次答案缓存查询结果。"""

    hit: bool
    value: dict[str, Any] | None
    latency_ms: int


# 限流决策保留当前计数、窗口编号和重试等待时间，便于解释第 21 次为什么被拒绝。
@dataclass(frozen=True)
class RateDecision:
    """一次固定窗口限流结果。"""

    allowed: bool
    count: int
    limit: int
    window_id: int
    retry_after_ms: int


# 预算预占记录已经扣下的最大估算金额；调用成功结算差额，调用失败全额退回。
@dataclass
class BudgetReservation:
    """一次用户与全局预算的预占。"""

    user_id: str
    amount_micros: int
    date_key: str
    settled: bool = False


# 模型调用结果包含 token、成本、延迟和文本，成本由实际 token 重新计算而不是复制预占值。
@dataclass(frozen=True)
class ModelCall:
    """一次确定性模型调用结果。"""

    provider: str
    model: str
    text: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int


# 治理结果是一条请求的最终事实；缓存、路由、预算、模型和失败原因都在这里汇合。
@dataclass(frozen=True)
class GovernanceResult:
    """一条请求经过治理链路后的结果。"""

    scenario_id: str
    group: str
    user_id: str
    prompt: str
    outcome: str
    provider: str
    providers_used: tuple[str, ...]
    route_reason: str
    cache_status: str
    latency_ms: int
    cost_usd: float
    input_tokens: int
    output_tokens: int
    model_calls: int
    degraded: bool
    reason: str
    budget_scope: str
    trace_id: str
    cache_ttl_seconds: int | None = None

    # 输出稳定字典供报告、看板和断言共同读取，避免三处各自解释字段。
    def to_dict(self) -> dict[str, Any]:
        """序列化治理结果。"""
        return {
            "scenario_id": self.scenario_id,
            "group": self.group,
            "user_id": self.user_id,
            "prompt": self.prompt,
            "outcome": self.outcome,
            "provider": self.provider,
            "providers_used": list(self.providers_used),
            "route_reason": self.route_reason,
            "cache_status": self.cache_status,
            "latency_ms": self.latency_ms,
            "cost_usd": round(self.cost_usd, 8),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "model_calls": self.model_calls,
            "degraded": self.degraded,
            "reason": self.reason,
            "budget_scope": self.budget_scope,
            "trace_id": self.trace_id,
        }


# 成本模型只负责把 token 换算成微美元，所有预算比较都用整数，避免 0.1+0.2 类误差。
class CostModel:
    """按课程计费口径计算模型成本。"""

    # 价格表在构造时转成不可变配置，后续路由和预算读取同一份数据。
    def __init__(self, pricing: dict[str, dict[str, Any]]) -> None:
        self.prices = {
            provider: ModelPrice(
                provider=provider,
                model=config["model"],
                input_usd_per_million=config["input_usd_per_million"],
                output_usd_per_million=config["output_usd_per_million"],
                latency_ms=config["latency_ms"],
            )
            for provider, config in pricing.items()
        }

    # 按实际 token 计算美元成本；调用方负责在展示时四舍五入。
    def cost_usd(self, provider: str, input_tokens: int, output_tokens: int) -> float:
        """计算一次模型调用的美元成本。"""
        price = self.prices[provider]
        return (
            input_tokens * price.input_usd_per_million
            + output_tokens * price.output_usd_per_million
        ) / 1_000_000

    # 预算必须向上取整到微美元，否则小额请求会被截成 0 而绕过额度。
    def cost_micros(self, provider: str, input_tokens: int, output_tokens: int) -> int:
        """把成本向上取整为微美元。"""
        return math.ceil(self.cost_usd(provider, input_tokens, output_tokens) * 1_000_000)

    # 预占金额取首选和备选中的较大值，主模型失败后回落也不会突破已检查的预算。
    def reservation_micros(self, scenario: Scenario, route: RoutePlan) -> int:
        """计算一次请求需要预占的最大成本。"""
        providers = [route.primary]
        if route.fallback is not None:
            providers.append(route.fallback)
        return max(
            self.cost_micros(provider, scenario.input_tokens, scenario.output_tokens)
            for provider in providers
        )


# 答案缓存把用户和问题哈希成稳定键；缓存值仍保存提供方和生成时间，便于审计。
class AnswerCache:
    """使用 Redis 保存带 TTL 的答案。"""

    # 缓存客户端和前缀由外部注入，真实 Redis 与 fakeredis 可以共用这一实现。
    def __init__(self, client: redis.Redis, prefix: str, default_ttl_seconds: int) -> None:
        self.client = client
        self.prefix = prefix
        self.default_ttl_seconds = default_ttl_seconds

    # 用户 ID 进入哈希，避免不同用户看到彼此相同问题下的私有答案。
    def key(self, user_id: str, prompt: str) -> str:
        """生成用户隔离的缓存键。"""
        digest = hashlib.sha256(f"{user_id}\0{prompt}".encode("utf-8")).hexdigest()
        return f"{self.prefix}:cache:{digest}"

    # 命中时返回缓存值和命中状态；Redis 内容损坏时按未命中处理，避免坏缓存阻断请求。
    def get(self, user_id: str, prompt: str) -> CacheLookup:
        """读取缓存并返回命中状态。"""
        try:
            raw = self.client.get(self.key(user_id, prompt))
        except RedisError as error:
            raise GovernanceError(f"读取 Redis 缓存失败：{error}") from error
        if raw is None:
            return CacheLookup(False, None, CACHE_LOOKUP_LATENCY_MS)
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return CacheLookup(False, None, CACHE_LOOKUP_LATENCY_MS)
        return CacheLookup(True, value, CACHE_LOOKUP_LATENCY_MS)

    # 写入时使用 Redis 原生过期时间；ttl 只允许正整数，防止误写成永久缓存。
    def set(
        self,
        user_id: str,
        prompt: str,
        value: dict[str, Any],
        ttl_seconds: int | None = None,
    ) -> int:
        """写入答案并返回实际 TTL。"""
        ttl = ttl_seconds or self.default_ttl_seconds
        if ttl <= 0:
            raise GovernanceError("缓存 TTL 必须大于 0")
        try:
            self.client.set(self.key(user_id, prompt), json.dumps(value, ensure_ascii=False), ex=ttl)
        except RedisError as error:
            raise GovernanceError(f"写入 Redis 缓存失败：{error}") from error
        return ttl


# 固定窗口限流把时间切成 60 秒一段，同一用户同一窗口共享一个 Redis 计数器。
class FixedWindowRateLimiter:
    """用 Redis Lua 原子执行固定窗口限流。"""

    # 注册 Lua 脚本，后续调用只发送 SHA 和参数，服务端保证计数与过期设置原子完成。
    def __init__(self, client: redis.Redis, prefix: str, limit: int, window_ms: int) -> None:
        if limit <= 0 or window_ms <= 0:
            raise GovernanceError("限流上限和窗口长度必须大于 0")
        self.client = client
        self.prefix = prefix
        self.limit = limit
        self.window_ms = window_ms
        self.script = client.register_script(RATE_LIMIT_LUA)

    # 窗口编号由整数除法得到；同一编号内的请求共享计数，跨编号自动进入新窗口。
    def allow(self, user_id: str, now_ms: int) -> RateDecision:
        """检查并增加固定窗口计数。"""
        window_id = now_ms // self.window_ms
        key = f"{self.prefix}:rate:{user_id}:{window_id}"
        try:
            count = int(self.script(keys=[key], args=[self.window_ms]))
        except RedisError as error:
            raise GovernanceError(f"Redis 限流失败：{error}") from error
        retry_after = self.window_ms - (now_ms % self.window_ms)
        return RateDecision(count <= self.limit, count, self.limit, window_id, retry_after)


# 预算账本按天保存用户和全局消耗；预占、结算、退回都使用微美元整数。
class BudgetLedger:
    """维护用户与全局的每日预算。"""

    # 用户限额从覆盖表读取，没有覆盖时使用默认值；全局限额由构造参数固定。
    def __init__(
        self,
        client: redis.Redis,
        prefix: str,
        global_limit_usd: float,
        user_limits_usd: dict[str, float],
        default_user_limit_usd: float,
    ) -> None:
        self.client = client
        self.prefix = prefix
        self.global_limit_micros = math.ceil(global_limit_usd * 1_000_000)
        self.user_limits_micros = {
            user_id: math.ceil(limit * 1_000_000) for user_id, limit in user_limits_usd.items()
        }
        self.default_user_limit_micros = math.ceil(default_user_limit_usd * 1_000_000)
        self.reserve_script = client.register_script(BUDGET_RESERVE_LUA)

    # 日期键使用 UTC 自然日，保证跨机器、跨时区运行同一套测试时得到相同账期。
    def date_key(self, now_ms: int) -> str:
        """返回预算所属的 UTC 日期。"""
        return datetime.fromtimestamp(now_ms / 1000, UTC).strftime("%Y%m%d")

    # 用户限额优先读取覆盖表，未知用户回落到默认额度。
    def user_limit_micros(self, user_id: str) -> int:
        """返回用户的每日预算上限。"""
        return self.user_limits_micros.get(user_id, self.default_user_limit_micros)

    # 日终后额外保留一小时，避免边界时刻的请求在两个键之间丢失计数。
    def ttl_seconds(self, now_ms: int) -> int:
        """返回预算键距离过期的秒数。"""
        seconds_in_day = 86_400
        elapsed = (now_ms // 1000) % seconds_in_day
        return seconds_in_day - elapsed + 3_600

    # 预占在 Lua 中同时检查用户和全局额度；任一不足都不扣款，并抛出带范围的拒绝。
    def reserve(self, user_id: str, amount_micros: int, now_ms: int) -> BudgetReservation:
        """原子预占用户与全局预算。"""
        if amount_micros <= 0:
            raise GovernanceError("预算预占金额必须大于 0")
        date_key = self.date_key(now_ms)
        user_key = f"{self.prefix}:budget:user:{user_id}:{date_key}"
        global_key = f"{self.prefix}:budget:global:{date_key}"
        try:
            result = self.reserve_script(
                keys=[user_key, global_key],
                args=[
                    amount_micros,
                    self.user_limit_micros(user_id),
                    self.global_limit_micros,
                    self.ttl_seconds(now_ms),
                ],
            )
        except RedisError as error:
            raise GovernanceError(f"Redis 预算预占失败：{error}") from error
        code = int(result[0])
        if code == 0:
            raise BudgetDenied("user", f"用户 {user_id} 的每日预算不足")
        if code == -1:
            raise BudgetDenied("global", "全局每日预算不足")
        return BudgetReservation(user_id, amount_micros, date_key)

    # 成功调用后按实际成本结算；预占多出的部分同时退回用户和全局账户。
    def settle(self, reservation: BudgetReservation, actual_micros: int) -> int:
        """按实际成本结算预占并返回退款金额。"""
        if reservation.settled:
            raise GovernanceError("预算预占已经结算，不能重复结算")
        refund = reservation.amount_micros - actual_micros
        if refund < 0:
            raise GovernanceError("实际成本超过预占金额，预算保护失效")
        if refund:
            self._adjust(reservation, -refund)
        reservation.settled = True
        return refund

    # 模型全部失败时全额退回，用户不能为没有拿到的答案付费。
    def release(self, reservation: BudgetReservation) -> None:
        """全额退回未完成调用的预占。"""
        if reservation.settled:
            raise GovernanceError("预算预占已经结算，不能重复退回")
        self._adjust(reservation, -reservation.amount_micros)
        reservation.settled = True

    # 内部调整同时更新用户和全局键；键在预占时已经存在，因此这里只做增量。
    def _adjust(self, reservation: BudgetReservation, delta_micros: int) -> None:
        user_key = f"{self.prefix}:budget:user:{reservation.user_id}:{reservation.date_key}"
        global_key = f"{self.prefix}:budget:global:{reservation.date_key}"
        try:
            pipeline = self.client.pipeline()
            pipeline.incrby(user_key, delta_micros)
            pipeline.incrby(global_key, delta_micros)
            pipeline.execute()
        except RedisError as error:
            raise GovernanceError(f"Redis 预算结算失败：{error}") from error

    # 快照读取所有出现过的用户和全局账户，供报告与看板展示剩余额度。
    def snapshot(self, now_ms: int, user_ids: Sequence[str]) -> dict[str, Any]:
        """返回当前预算使用快照。"""
        date_key = self.date_key(now_ms)
        global_key = f"{self.prefix}:budget:global:{date_key}"
        try:
            global_spent = int(self.client.get(global_key) or 0)
            users: dict[str, Any] = {}
            for user_id in sorted(set(user_ids)):
                spent = int(self.client.get(f"{self.prefix}:budget:user:{user_id}:{date_key}") or 0)
                limit = self.user_limit_micros(user_id)
                users[user_id] = {
                    "spent_usd": round(spent / 1_000_000, 8),
                    "limit_usd": round(limit / 1_000_000, 8),
                    "remaining_usd": round(max(limit - spent, 0) / 1_000_000, 8),
                    "used_ratio": round(spent / limit, 4) if limit else 0.0,
                }
        except RedisError as error:
            raise GovernanceError(f"读取 Redis 预算快照失败：{error}") from error
        return {
            "date_key": date_key,
            "global": {
                "spent_usd": round(global_spent / 1_000_000, 8),
                "limit_usd": round(self.global_limit_micros / 1_000_000, 8),
                "remaining_usd": round(max(self.global_limit_micros - global_spent, 0) / 1_000_000, 8),
                "used_ratio": round(global_spent / self.global_limit_micros, 4)
                if self.global_limit_micros
                else 0.0,
            },
            "users": users,
        }


# 模型路由把业务复杂度翻译成提供方顺序；简单问题走低价模型，复杂问题走推理更强的模型。
class ModelRouter:
    """根据复杂度、成本上限和故障注入选择模型。"""

    # 路由器只依赖成本模型，不访问网络，因此路由决策可以在测试中完全复现。
    def __init__(self, cost_model: CostModel) -> None:
        self.cost_model = cost_model

    # 复杂问题首选 DeepSeek 并保留 Qwen 备选；超出单请求成本上限时直接降到 Qwen。
    def route(self, scenario: Scenario) -> RoutePlan:
        """返回首选、备选和路由原因。"""
        if scenario.complexity == "simple":
            return RoutePlan("qwen", None, "simple_low_cost")
        if scenario.cost_cap_usd is not None:
            primary_cost = self.cost_model.cost_usd(
                "deepseek", scenario.input_tokens, scenario.output_tokens
            )
            if primary_cost > scenario.cost_cap_usd:
                return RoutePlan("qwen", None, "cost_cap_fallback")
        return RoutePlan("deepseek", "qwen", "complex_primary")


# 确定性模型网关不调用外部 API；它按场景 token 生成固定答案，专门验证治理链路。
class DeterministicModelGateway:
    """模拟可按场景注入故障的模型提供方。"""

    # 价格表同时提供模型名和延迟，调用结果与成本模型使用同一份配置。
    def __init__(self, pricing: dict[str, dict[str, Any]]) -> None:
        self.prices = pricing

    # 指定提供方故障时抛出 ModelUnavailable；正常路径返回固定文本和真实成本计算结果。
    def call(self, provider: str, scenario: Scenario) -> ModelCall:
        """执行一次确定性模型调用。"""
        if provider not in self.prices:
            raise GovernanceError(f"未知模型提供方：{provider}")
        if provider in scenario.down_providers:
            raise ModelUnavailable(provider)
        config = self.prices[provider]
        cost = (
            scenario.input_tokens * config["input_usd_per_million"]
            + scenario.output_tokens * config["output_usd_per_million"]
        ) / 1_000_000
        return ModelCall(
            provider=provider,
            model=config["model"],
            text=f"{provider} 为「{scenario.prompt[:24]}」生成了受控答案。",
            input_tokens=scenario.input_tokens,
            output_tokens=scenario.output_tokens,
            cost_usd=cost,
            latency_ms=config["latency_ms"],
        )


# Trace 记录器把治理阶段写成 JSONL；每条记录都带 trace_id、逻辑时间和脱敏后的事件。
class TraceRecorder:
    """写入流量治理的审计 Trace。"""

    # 套件启动时清空旧文件，单次查询不会改动历史 Trace。
    def __init__(self, path: Path, truncate: bool = True) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if truncate:
            self.path.write_text("", encoding="utf-8")

    # 事件字段先递归脱敏再写盘，避免密钥通过异常信息或调试字段进入审计文件。
    def write(self, trace_id: str, scenario_id: str, now_ms: int, event: str, **fields: Any) -> None:
        """追加一条治理事件。"""
        payload = {
            "trace_id": trace_id,
            "scenario_id": scenario_id,
            "timestamp_ms": now_ms,
            "event": event,
            "fields": redact_value(fields),
        }
        try:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        except OSError as error:
            raise GovernanceError(f"无法写入治理 Trace：{self.path}") from error


# 治理引擎按“限流 -> 缓存 -> 路由 -> 预算 -> 模型 -> 结算 -> 写缓存”执行一条请求。
class GovernanceEngine:
    """串起缓存、限流、路由、预算和模型调用。"""

    # 依赖全部通过构造注入，测试可以替换 Redis 或模型而不改业务分支。
    def __init__(
        self,
        cache: AnswerCache,
        limiter: FixedWindowRateLimiter,
        budgets: BudgetLedger,
        router: ModelRouter,
        gateway: DeterministicModelGateway,
        cost_model: CostModel,
        trace: TraceRecorder,
    ) -> None:
        self.cache = cache
        self.limiter = limiter
        self.budgets = budgets
        self.router = router
        self.gateway = gateway
        self.cost_model = cost_model
        self.trace = trace

    # 限流先于缓存，防止有人用重复问题绕过请求频率限制；命中缓存仍算一次请求。
    def execute(self, scenario: Scenario) -> GovernanceResult:
        """执行一条治理请求。"""
        trace_id = hashlib.sha256(
            f"{scenario.scenario_id}:{scenario.at_ms}:{scenario.user_id}".encode("utf-8")
        ).hexdigest()[:32]
        self.trace.write(
            trace_id,
            scenario.scenario_id,
            scenario.at_ms,
            "request.start",
            user_id=scenario.user_id,
            auth="sk-live-demo-never-real",
            complexity=scenario.complexity,
        )

        decision = self.limiter.allow(scenario.user_id, scenario.at_ms)
        self.trace.write(
            trace_id,
            scenario.scenario_id,
            scenario.at_ms,
            "rate_limit.checked",
            allowed=decision.allowed,
            count=decision.count,
            limit=decision.limit,
            window_id=decision.window_id,
        )
        if not decision.allowed:
            return self._result(
                scenario,
                trace_id,
                outcome="rate_limited",
                provider="none",
                providers_used=(),
                route_reason="rate_limit",
                cache_status="skipped",
                latency_ms=CONTROL_LATENCY_MS,
                cost_usd=0.0,
                model_calls=0,
                reason=f"window_limit_{decision.limit}",
                budget_scope="",
            )

        cached = self.cache.get(scenario.user_id, scenario.prompt)
        self.trace.write(
            trace_id,
            scenario.scenario_id,
            scenario.at_ms,
            "cache.checked",
            hit=cached.hit,
            latency_ms=cached.latency_ms,
        )
        if cached.hit and cached.value is not None:
            return self._result(
                scenario,
                trace_id,
                outcome="answered",
                provider=str(cached.value.get("provider", "cache")),
                providers_used=(),
                route_reason="cache_hit",
                cache_status="hit",
                latency_ms=cached.latency_ms,
                cost_usd=0.0,
                model_calls=0,
                reason="served_from_cache",
                budget_scope="",
            )

        route = self.router.route(scenario)
        self.trace.write(
            trace_id,
            scenario.scenario_id,
            scenario.at_ms,
            "route.selected",
            primary=route.primary,
            fallback=route.fallback,
            reason=route.reason,
        )
        reservation_micros = self.cost_model.reservation_micros(scenario, route)
        try:
            reservation = self.budgets.reserve(
                scenario.user_id, reservation_micros, scenario.at_ms
            )
        except BudgetDenied as error:
            self.trace.write(
                trace_id,
                scenario.scenario_id,
                scenario.at_ms,
                "budget.denied",
                scope=error.scope,
                amount_micros=reservation_micros,
            )
            return self._result(
                scenario,
                trace_id,
                outcome="budget_denied",
                provider="none",
                providers_used=(),
                route_reason=route.reason,
                cache_status="miss",
                latency_ms=CONTROL_LATENCY_MS,
                cost_usd=0.0,
                model_calls=0,
                reason=str(error),
                budget_scope=error.scope,
            )

        self.trace.write(
            trace_id,
            scenario.scenario_id,
            scenario.at_ms,
            "budget.reserved",
            amount_micros=reservation_micros,
        )

        providers_used: list[str] = []
        latency_ms = 0
        call: ModelCall | None = None
        degraded = False
        failure_reason = ""
        primary = route.primary
        try:
            try:
                providers_used.append(primary)
                call = self.gateway.call(primary, scenario)
            except ModelUnavailable as error:
                latency_ms += error.latency_ms
                failure_reason = f"{primary}_unavailable"
                self.trace.write(
                    trace_id,
                    scenario.scenario_id,
                    scenario.at_ms,
                    "model.failed",
                    provider=primary,
                    latency_ms=error.latency_ms,
                )
                if route.fallback is None:
                    raise
                providers_used.append(route.fallback)
                self.trace.write(
                    trace_id,
                    scenario.scenario_id,
                    scenario.at_ms,
                    "model.fallback",
                    from_provider=primary,
                    to_provider=route.fallback,
                )
                call = self.gateway.call(route.fallback, scenario)
                degraded = True
        except ModelUnavailable as error:
            latency_ms += error.latency_ms
            self.budgets.release(reservation)
            self.trace.write(
                trace_id,
                scenario.scenario_id,
                scenario.at_ms,
                "budget.released",
                amount_micros=reservation_micros,
                reason="all_models_unavailable",
            )
            return self._result(
                scenario,
                trace_id,
                outcome="failed",
                provider="none",
                providers_used=tuple(providers_used),
                route_reason=route.reason,
                cache_status="miss",
                latency_ms=latency_ms,
                cost_usd=0.0,
                model_calls=len(providers_used),
                reason="all_models_unavailable",
                budget_scope="",
            )

        actual_micros = self.cost_model.cost_micros(
            call.provider, call.input_tokens, call.output_tokens
        )
        refund = self.budgets.settle(reservation, actual_micros)
        latency_ms += call.latency_ms
        self.trace.write(
            trace_id,
            scenario.scenario_id,
            scenario.at_ms,
            "budget.settled",
            actual_micros=actual_micros,
            refund_micros=refund,
        )
        ttl = self.cache.set(
            scenario.user_id,
            scenario.prompt,
            {
                "answer": call.text,
                "provider": call.provider,
                "created_at_ms": scenario.at_ms,
                "cost_usd": round(call.cost_usd, 8),
            },
            scenario.cache_ttl_seconds,
        )
        self.trace.write(
            trace_id,
            scenario.scenario_id,
            scenario.at_ms,
            "cache.stored",
            provider=call.provider,
            ttl_seconds=ttl,
        )
        outcome = "answered_degraded" if degraded else "answered"
        reason = f"fallback_{route.primary}_to_{call.provider}" if degraded else failure_reason or route.reason
        self.trace.write(
            trace_id,
            scenario.scenario_id,
            scenario.at_ms,
            "request.finish",
            outcome=outcome,
            provider=call.provider,
            cost_micros=actual_micros,
        )
        return self._result(
            scenario,
            trace_id,
            outcome=outcome,
            provider=call.provider,
            providers_used=tuple(providers_used),
            route_reason=route.reason,
            cache_status="miss",
            latency_ms=latency_ms,
            cost_usd=call.cost_usd,
            model_calls=len(providers_used),
            reason=reason,
            budget_scope="",
            input_tokens=call.input_tokens,
            output_tokens=call.output_tokens,
            degraded=degraded,
        )

    # 统一构造结果并补上场景字段，避免每个拒绝分支重复抄写用户、问题和 token。
    def _result(
        self,
        scenario: Scenario,
        trace_id: str,
        *,
        outcome: str,
        provider: str,
        providers_used: tuple[str, ...],
        route_reason: str,
        cache_status: str,
        latency_ms: int,
        cost_usd: float,
        model_calls: int,
        reason: str,
        budget_scope: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        degraded: bool = False,
    ) -> GovernanceResult:
        """构造并返回一条治理结果。"""
        return GovernanceResult(
            scenario_id=scenario.scenario_id,
            group=scenario.group,
            user_id=scenario.user_id,
            prompt=scenario.prompt,
            outcome=outcome,
            provider=provider,
            providers_used=providers_used,
            route_reason=route_reason,
            cache_status=cache_status,
            latency_ms=latency_ms,
            cost_usd=cost_usd,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            model_calls=model_calls,
            degraded=degraded,
            reason=reason,
            budget_scope=budget_scope,
            trace_id=trace_id,
            cache_ttl_seconds=scenario.cache_ttl_seconds,
        )


# 递归脱敏字符串、列表和字典；密钥即使藏在异常详情里也不能进入 Trace。
def redact_value(value: Any) -> Any:
    """递归遮住密钥样式。"""
    if isinstance(value, str):
        return SECRET_PATTERN.sub("[REDACTED]", value)
    if isinstance(value, dict):
        return {str(key): redact_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    return value


# nearest-rank 百分位把样本排序后取最近的秩，结果一定是真实出现过的延迟值。
def percentile(values: Sequence[float], rank: int) -> float:
    """计算 nearest-rank 百分位。"""
    if not values:
        return 0.0
    if rank <= 0 or rank > 100:
        raise GovernanceError("百分位必须在 1 到 100 之间")
    ordered = sorted(values)
    index = max(0, math.ceil(rank / 100 * len(ordered)) - 1)
    return round(ordered[index], 2)


# 指标构建器只从结果列表计算，避免报告手写数字与逐条结果不一致。
class MetricsBuilder:
    """汇总请求、缓存、限流、模型、成本和延迟指标。"""

    # 汇总请求、成功、缓存、限流、预算、失败、成本和延迟。
    def build(self, results: Sequence[GovernanceResult]) -> dict[str, Any]:
        """计算治理指标。"""
        requests = len(results)
        outcomes = Counter(result.outcome for result in results)
        providers = Counter(
            provider for result in results for provider in result.providers_used
        )
        cache_status = Counter(result.cache_status for result in results)
        successful = outcomes["answered"] + outcomes["answered_degraded"]
        total_cost = sum(result.cost_usd for result in results)
        latencies = [result.latency_ms for result in results]
        cache_hits = cache_status["hit"]
        cache_misses = cache_status["miss"]
        return {
            "requests": requests,
            "successful": successful,
            "cache_hits": cache_hits,
            "cache_misses": cache_misses,
            "cache_hit_rate": round(cache_hits / requests, 4) if requests else 0.0,
            "rate_limited": outcomes["rate_limited"],
            "budget_denied": outcomes["budget_denied"],
            "model_failures": outcomes["failed"],
            "degraded": outcomes["answered_degraded"],
            "model_calls": sum(result.model_calls for result in results),
            "total_cost_usd": round(total_cost, 8),
            "cost_per_success_usd": round(total_cost / successful, 8) if successful else 0.0,
            "latency": {
                "p50_ms": percentile(latencies, 50),
                "p95_ms": percentile(latencies, 95),
                "max_ms": round(max(latencies), 2) if latencies else 0.0,
            },
            "outcomes": dict(sorted(outcomes.items())),
            "cache_status": dict(sorted(cache_status.items())),
            "model_provider_counts": dict(sorted(providers.items())),
        }


# 看板构建器把报告渲染成自包含 HTML；不加载外部字体、脚本或图片，离线也能打开。
class DashboardBuilder:
    """生成中文性能与成本看板。"""

    # 报告是唯一输入，页面数字与 JSON 来自同一次运行，避免人工抄写。
    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report

    # 渲染完整 HTML，所有动态文本都经过 html.escape，避免问题内容破坏结构。
    def render(self) -> str:
        """返回看板 HTML。"""
        report = self.report
        summary = report["summary"]
        budget = report["budget_snapshot"]
        results = report["results"]
        healthy = report["checks"]["all"]
        status_text = "治理门禁通过" if healthy else "存在未通过检查"
        status_class = "ok" if healthy else "bad"
        rows = "\n".join(self._row(result) for result in results)
        provider_bars = self._provider_bars(summary["model_provider_counts"])
        user_bars = self._user_bars(budget["users"])
        sparkline = self._sparkline([float(result["latency_ms"]) for result in results])
        return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DataPilot 流量治理看板</title>
<style>
:root {{
  --bg: #f6f7fb;
  --panel: #ffffff;
  --ink: #0f172a;
  --muted: #64748b;
  --line: #e2e8f0;
  --blue: #2563eb;
  --blue-soft: #eff6ff;
  --green: #16a34a;
  --green-soft: #ecfdf5;
  --amber: #d97706;
  --amber-soft: #fffbeb;
  --red: #dc2626;
  --red-soft: #fef2f2;
  --shadow: 0 1px 2px rgba(15,23,42,.04), 0 12px 32px rgba(15,23,42,.06);
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  background: radial-gradient(circle at 8% 0%, #e8efff 0, transparent 34rem), var(--bg);
  color: var(--ink);
  font: 14px/1.6 -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
  -webkit-font-smoothing: antialiased;
}}
.wrap {{ max-width: 1240px; margin: 0 auto; padding: 28px 24px 56px; }}
.topbar {{ display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 26px; }}
.brand {{ display: flex; align-items: center; gap: 12px; }}
.logo {{
  width: 42px; height: 42px; border-radius: 12px; display: grid; place-items: center;
  background: linear-gradient(135deg, #1d4ed8, #38bdf8); color: #fff; font-weight: 800; letter-spacing: -.04em;
  box-shadow: 0 8px 20px rgba(37,99,235,.25);
}}
.brand h1 {{ font-size: 19px; line-height: 1.2; margin: 0; letter-spacing: -.01em; }}
.brand p {{ margin: 2px 0 0; color: var(--muted); font-size: 12px; }}
.pill {{ display: inline-flex; align-items: center; gap: 8px; padding: 8px 12px; border-radius: 999px; font-weight: 700; font-size: 12px; }}
.pill::before {{ content: ""; width: 8px; height: 8px; border-radius: 50%; background: currentColor; }}
.pill.ok {{ color: #166534; background: var(--green-soft); border: 1px solid #bbf7d0; }}
.pill.bad {{ color: #991b1b; background: var(--red-soft); border: 1px solid #fecaca; }}
.hero {{
  position: relative; overflow: hidden; border-radius: 20px; padding: 28px 30px; color: #fff;
  background: linear-gradient(120deg, #0f172a 0%, #172554 58%, #1d4ed8 100%);
  box-shadow: var(--shadow); margin-bottom: 18px;
}}
.hero::after {{ content: ""; position: absolute; width: 380px; height: 380px; right: -100px; top: -170px; border-radius: 50%; background: rgba(56,189,248,.18); }}
.hero h2 {{ margin: 0 0 8px; font-size: 26px; letter-spacing: -.02em; }}
.hero p {{ margin: 0; max-width: 760px; color: #cbd5e1; }}
.hero .meta {{ display: flex; flex-wrap: wrap; gap: 10px 22px; margin-top: 18px; color: #bfdbfe; font-size: 12px; }}
.kpis {{ display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 14px; margin-bottom: 18px; }}
.card {{ background: var(--panel); border: 1px solid var(--line); border-radius: 16px; box-shadow: var(--shadow); }}
.kpi {{ padding: 18px; }}
.kpi span {{ color: var(--muted); font-size: 12px; display: block; }}
.kpi strong {{ display: block; margin-top: 6px; font-size: 25px; letter-spacing: -.03em; font-variant-numeric: tabular-nums; }}
.kpi small {{ color: var(--muted); font-size: 11px; }}
.kpi .accent {{ color: var(--blue); }}
.grid {{ display: grid; grid-template-columns: 1.45fr 1fr; gap: 18px; margin-bottom: 18px; }}
.panel {{ padding: 20px; }}
.panel h3 {{ margin: 0 0 4px; font-size: 16px; }}
.panel .sub {{ margin: 0 0 16px; color: var(--muted); font-size: 12px; }}
.bars {{ display: grid; gap: 12px; }}
.bar-row {{ display: grid; grid-template-columns: 82px 1fr 44px; gap: 10px; align-items: center; font-size: 12px; }}
.bar-track {{ height: 9px; border-radius: 999px; background: #eef2f7; overflow: hidden; }}
.bar-fill {{ height: 100%; border-radius: inherit; background: linear-gradient(90deg, #2563eb, #38bdf8); }}
.bar-fill.green {{ background: linear-gradient(90deg, #16a34a, #4ade80); }}
.bar-fill.amber {{ background: linear-gradient(90deg, #d97706, #fbbf24); }}
.bar-fill.red {{ background: linear-gradient(90deg, #dc2626, #f87171); }}
.bar-row b {{ text-align: right; font-variant-numeric: tabular-nums; }}
.budget-grid {{ display: grid; gap: 12px; }}
.budget-item {{ padding: 12px 0; border-bottom: 1px dashed var(--line); }}
.budget-item:last-child {{ border-bottom: 0; }}
.budget-head {{ display: flex; justify-content: space-between; gap: 12px; font-size: 12px; margin-bottom: 6px; }}
.budget-head span {{ color: var(--muted); }}
.meter {{ height: 10px; border-radius: 999px; background: #eef2f7; overflow: hidden; }}
.meter > i {{ display: block; height: 100%; border-radius: inherit; background: linear-gradient(90deg, #2563eb, #60a5fa); }}
.meter.warn > i {{ background: linear-gradient(90deg, #d97706, #fbbf24); }}
.meter.danger > i {{ background: linear-gradient(90deg, #dc2626, #f87171); }}
.spark {{ margin-top: 14px; }}
.spark svg {{ width: 100%; height: 84px; display: block; }}
.table-panel {{ padding: 0; overflow: hidden; }}
.table-head {{ display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 20px; border-bottom: 1px solid var(--line); }}
.table-head h3 {{ margin: 0; }}
.table-head p {{ margin: 4px 0 0; color: var(--muted); font-size: 12px; }}
.scroll {{ overflow-x: auto; }}
table {{ width: 100%; border-collapse: collapse; min-width: 980px; }}
th, td {{ padding: 12px 16px; text-align: left; border-bottom: 1px solid #f1f5f9; white-space: nowrap; }}
th {{ background: #f8fafc; color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .04em; }}
td {{ font-size: 12px; font-variant-numeric: tabular-nums; }}
tr:hover td {{ background: #fbfdff; }}
.tag {{ display: inline-flex; padding: 3px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; }}
.tag.ok {{ color: #166534; background: var(--green-soft); }}
.tag.warn {{ color: #92400e; background: var(--amber-soft); }}
.tag.bad {{ color: #991b1b; background: var(--red-soft); }}
.tag.neutral {{ color: #334155; background: #f1f5f9; }}
.mono {{ font-family: "SFMono-Regular", Consolas, monospace; font-size: 11px; color: var(--muted); }}
.foot {{ margin-top: 20px; color: var(--muted); font-size: 11px; display: flex; justify-content: space-between; gap: 16px; flex-wrap: wrap; }}
@media (max-width: 1050px) {{ .kpis {{ grid-template-columns: repeat(3, 1fr); }} .grid {{ grid-template-columns: 1fr; }} }}
@media (max-width: 640px) {{ .wrap {{ padding: 18px 14px 40px; }} .kpis {{ grid-template-columns: repeat(2, 1fr); }} .hero {{ padding: 22px; }} .hero h2 {{ font-size: 22px; }} .topbar {{ align-items: flex-start; flex-direction: column; }} }}
</style>
</head>
<body>
<div class="wrap">
  <header class="topbar">
    <div class="brand">
      <div class="logo">DP</div>
      <div><h1>DataPilot 流量治理看板</h1><p>缓存、限流、路由与预算的同一份事实</p></div>
    </div>
    <span class="pill {status_class}">{status_text}</span>
  </header>

  <section class="hero">
    <h2>每一次请求，都有延迟、成本和拒绝理由</h2>
    <p>本页由第 58 课治理套件直接生成。Redis 负责缓存、窗口计数和预算账本，模型路由负责在质量、成本和可用性之间做选择。</p>
    <div class="meta">
      <span>请求 {summary["requests"]} 条</span>
      <span>成功率 {self._pct(summary["successful"], summary["requests"])}</span>
      <span>生成时间 {html.escape(report["generated_at"])}</span>
      <span>账期 {html.escape(budget["date_key"])}</span>
    </div>
  </section>

  <section class="kpis">
    {self._kpi("请求总数", str(summary["requests"]), "含缓存、限流与预算拒绝")}
    {self._kpi("缓存命中率", self._pct(summary["cache_hits"], summary["requests"]), f'{summary["cache_hits"]} 次命中 / {summary["cache_misses"]} 次未命中', "accent")}
    {self._kpi("P95 延迟", f'{summary["latency"]["p95_ms"]:.0f} ms', f'P50 {summary["latency"]["p50_ms"]:.0f} ms')}
    {self._kpi("总成本", self._usd(summary["total_cost_usd"]), "课程计费口径")}
    {self._kpi("每成功请求成本", self._usd(summary["cost_per_success_usd"]), f'{summary["successful"]} 条成功请求', "accent")}
    {self._kpi("拒绝请求", str(summary["rate_limited"] + summary["budget_denied"]), f'限流 {summary["rate_limited"]} / 预算 {summary["budget_denied"]}')}
  </section>

  <section class="grid">
    <article class="card panel">
      <h3>模型流量分布</h3>
      <p class="sub">只统计真正发生的模型调用；缓存命中不会产生模型费用。</p>
      <div class="bars">{provider_bars}</div>
      <div class="spark">{sparkline}</div>
    </article>
    <article class="card panel">
      <h3>预算水位</h3>
      <p class="sub">用户与全局预算都按 UTC 自然日重置，金额以微美元整数记账。</p>
      <div class="budget-grid">{user_bars}</div>
    </article>
  </section>

  <section class="card table-panel">
    <div class="table-head">
      <div><h3>请求明细</h3><p>按执行顺序展示每一条请求的入口、缓存、模型、成本与最终状态。</p></div>
      <span class="tag neutral">共 {len(results)} 条</span>
    </div>
    <div class="scroll">
      <table>
        <thead><tr><th>场景</th><th>用户</th><th>状态</th><th>模型</th><th>缓存</th><th>延迟</th><th>成本</th><th>原因</th></tr></thead>
        <tbody>{rows}</tbody>
      </table>
    </div>
  </section>

  <footer class="foot">
    <span>课程计费口径：Qwen 输入 $0.12 / 输出 $0.36 每百万 token；DeepSeek 输入 $0.28 / 输出 $1.10 每百万 token。</span>
    <span>该价格仅用于教学，不是供应商实时账单。</span>
  </footer>
</div>
</body>
</html>
"""

    # 单条 KPI 卡片统一结构，强调色只用于最需要比较的指标。
    def _kpi(self, label: str, value: str, note: str, accent: str = "") -> str:
        """渲染一个 KPI 卡片。"""
        return (
            f'<article class="card kpi"><span>{html.escape(label)}</span>'
            f'<strong class="{accent}">{html.escape(value)}</strong>'
            f"<small>{html.escape(note)}</small></article>"
        )

    # 模型分布条按最大调用数归一化；没有调用时显示为空轨道而不是除零。
    def _provider_bars(self, counts: dict[str, int]) -> str:
        """渲染模型调用分布条。"""
        if not counts:
            return '<div class="bar-row"><span>暂无调用</span><div class="bar-track"></div><b>0</b></div>'
        maximum = max(counts.values())
        colors = {"deepseek": "", "qwen": "green"}
        rows = []
        for provider, count in counts.items():
            width = max(6, round(count / maximum * 100)) if maximum else 0
            color = colors.get(provider, "amber")
            rows.append(
                f'<div class="bar-row"><span>{html.escape(provider)}</span>'
                f'<div class="bar-track"><div class="bar-fill {color}" style="width:{width}%"></div></div>'
                f"<b>{count}</b></div>"
            )
        return "".join(rows)

    # 预算条同时展示用户和全局，超过 70% 变橙、超过 90% 变红，提醒真实运营风险。
    def _user_bars(self, users: dict[str, dict[str, Any]]) -> str:
        """渲染预算水位条。"""
        global_row = self.report["budget_snapshot"]["global"]
        items = [self._budget_item("全局预算", global_row)]
        items.extend(self._budget_item(user_id, row) for user_id, row in users.items())
        return "".join(items)

    # 单个预算项把已用比例限制在 0 到 100，避免异常记账把进度条画到容器外。
    def _budget_item(self, label: str, row: dict[str, Any]) -> str:
        """渲染一项预算水位。"""
        ratio = min(max(float(row["used_ratio"]), 0.0), 1.0)
        cls = "danger" if ratio >= 0.9 else "warn" if ratio >= 0.7 else ""
        return (
            f'<div class="budget-item"><div class="budget-head"><b>{html.escape(label)}</b>'
            f'<span>{self._usd(row["spent_usd"])} / {self._usd(row["limit_usd"])}</span></div>'
            f'<div class="meter {cls}"><i style="width:{ratio * 100:.1f}%"></i></div></div>'
        )

    # 折线图把延迟序列映射到 0-100 的 SVG 坐标，最多保留全部请求点。
    def _sparkline(self, values: Sequence[float]) -> str:
        """渲染延迟趋势折线。"""
        if not values:
            return ""
        width, height = 600, 84
        maximum = max(values) or 1
        points = []
        for index, value in enumerate(values):
            x = index * width / max(len(values) - 1, 1)
            y = height - (value / maximum * (height - 12)) - 6
            points.append(f"{x:.1f},{y:.1f}")
        return (
            f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="请求延迟趋势">'
            f'<polyline fill="none" stroke="#2563eb" stroke-width="2.5" '
            f'points="{" ".join(points)}" stroke-linejoin="round" stroke-linecap="round"/>'
            f'<line x1="0" y1="{height - 1}" x2="{width}" y2="{height - 1}" stroke="#e2e8f0"/></svg>'
        )

    # 明细行按状态选择语义色；原因列保留机器可读字段，便于与 JSON 对照。
    def _row(self, result: dict[str, Any]) -> str:
        """渲染一条请求明细。"""
        outcome = result["outcome"]
        tag_class = {
            "answered": "ok",
            "answered_degraded": "warn",
            "rate_limited": "warn",
            "budget_denied": "bad",
            "failed": "bad",
        }.get(outcome, "neutral")
        return (
            f"<tr><td>{html.escape(result['scenario_id'])}</td>"
            f"<td>{html.escape(result['user_id'])}</td>"
            f'<td><span class="tag {tag_class}">{html.escape(outcome)}</span></td>'
            f"<td>{html.escape(result['provider'])}</td>"
            f"<td>{html.escape(result['cache_status'])}</td>"
            f"<td>{result['latency_ms']} ms</td>"
            f"<td>{self._usd(result['cost_usd'])}</td>"
            f'<td class="mono">{html.escape(result["reason"])}</td></tr>'
        )

    # 百分比用于命中率和成功率，保留一位小数便于看板快速比较。
    def _pct(self, numerator: int, denominator: int) -> str:
        """格式化百分比。"""
        return f"{(numerator / denominator * 100) if denominator else 0:.1f}%"

    # 美元金额保留六位小数，小额模型调用不会被四舍五入成 0。
    def _usd(self, value: float) -> str:
        """格式化美元金额。"""
        return f"${float(value):.6f}"


# 原子写 JSON：先写同目录临时文件再替换，进程中断不会留下半份报告。
def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子写入 JSON 文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


# 原子写文本供 HTML 和 Markdown 使用，编码固定 UTF-8，避免中文在 Windows 变成乱码。
def atomic_write_text(path: Path, content: str) -> None:
    """原子写入 UTF-8 文本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.replace(path)


# 只清理本课程的 Redis 前缀；生产环境也必须按前缀删除，不能直接 FLUSHDB。
def clear_namespace(client: redis.Redis, prefix: str) -> int:
    """删除本课程命名空间下的所有键。"""
    removed = 0
    try:
        for key in client.scan_iter(match=f"{prefix}:*", count=200):
            removed += int(client.delete(key))
    except RedisError as error:
        raise GovernanceError(f"清理 Redis 命名空间失败：{error}") from error
    return removed


# 默认创建 fakeredis；传入 URL 时连接真实 Redis，并在开始前 ping 一次确认可用。
def create_redis(url: str | None, prefix: str) -> tuple[redis.Redis, str]:
    """创建 Redis 客户端并返回连接模式。"""
    if url is None:
        return fakeredis.FakeRedis(decode_responses=True), "fakeredis"
    try:
        client = redis.Redis.from_url(url, decode_responses=True)
        client.ping()
    except RedisError as error:
        raise GovernanceError(f"无法连接 Redis：{error}") from error
    return client, "redis"


# 场景顺序就是执行顺序；同一用户的窗口突发请求全部落在同一个 60 秒窗口内。
def build_scenarios() -> list[Scenario]:
    """构造 32 条治理场景。"""
    base = BASE_TIME_MS
    scenarios = [
        Scenario("S01", "cache", "alice", "杭州两天怎么安排", "simple", "answered", base, cache_ttl_seconds=1),
        Scenario("S02", "cache", "alice", "杭州两天怎么安排", "simple", "answered", base + 50),
        Scenario("S03", "cache", "alice", "杭州两天怎么安排", "simple", "answered", base + 1_200, wait_before_seconds=1.1),
        Scenario("S04", "route", "bob", "西湖附近吃什么", "simple", "answered", base + 2_000),
        Scenario("S05", "route", "bob", "结合预算、天气和老人同行安排三天杭州行程", "complex", "answered", base + 2_100, input_tokens=1_200, output_tokens=500),
        Scenario("S06", "route", "bob", "对比三家酒店并给出复杂预算方案", "complex", "answered_degraded", base + 2_200, input_tokens=1_200, output_tokens=500, down_providers=("deepseek",)),
        Scenario("S07", "route", "bob", "生成包含交通接驳的复杂三日行程", "complex", "answered_degraded", base + 2_300, input_tokens=1_200, output_tokens=500, cost_cap_usd=0.0003),
        Scenario("S08", "budget", "budget-user", "规划一个复杂的三日杭州行程", "complex", "budget_denied", base + 2_400, input_tokens=1_200, output_tokens=500),
        Scenario("S09", "budget", "global-user", "分析十万字游客反馈后规划行程", "complex", "budget_denied", base + 2_500, input_tokens=200_000, output_tokens=50_000),
        Scenario("S10", "failure", "down-user", "主备模型都不可用时生成复杂行程", "complex", "failed", base + 2_600, input_tokens=1_200, output_tokens=500, down_providers=("deepseek", "qwen")),
    ]
    burst_start = base + 120_000
    for index in range(21):
        scenarios.append(
            Scenario(
                f"R{index + 1:02d}",
                "rate",
                "rate-user",
                "帮我规划周末杭州行程",
                "simple",
                "rate_limited" if index == 20 else "answered",
                burst_start + index * 100,
            )
        )
    scenarios.append(
        Scenario("R22", "rate", "rate-user", "帮我规划周末杭州行程", "simple", "answered", burst_start + 60_000)
    )
    return scenarios


# 套件负责建连、清理、执行、汇总、写报告和看板；任何检查失败都会体现在 checks.all。
def run_suite(
    redis_url: str | None,
    report_path: Path,
    dashboard_path: Path,
    trace_path: Path,
) -> dict[str, Any]:
    """执行完整流量治理套件。"""
    client, mode = create_redis(redis_url, REDIS_PREFIX)
    removed = clear_namespace(client, REDIS_PREFIX)
    cost_model = CostModel(PRICING)
    trace = TraceRecorder(trace_path, truncate=True)
    cache = AnswerCache(client, REDIS_PREFIX, CACHE_TTL_SECONDS)
    limiter = FixedWindowRateLimiter(client, REDIS_PREFIX, RATE_LIMIT, RATE_WINDOW_MS)
    budgets = BudgetLedger(
        client,
        REDIS_PREFIX,
        GLOBAL_BUDGET_USD,
        USER_BUDGET_OVERRIDES,
        DEFAULT_USER_BUDGET_USD,
    )
    engine = GovernanceEngine(
        cache,
        limiter,
        budgets,
        ModelRouter(cost_model),
        DeterministicModelGateway(PRICING),
        cost_model,
        trace,
    )

    results: list[GovernanceResult] = []
    scenarios = build_scenarios()
    for scenario in scenarios:
        if scenario.wait_before_seconds:
            # 真实等待只用于验证 Redis TTL；其他时间推进使用场景中的逻辑时间。
            time.sleep(scenario.wait_before_seconds)
        results.append(engine.execute(scenario))

    metrics = MetricsBuilder().build(results)
    last_ms = max(scenario.at_ms for scenario in scenarios)
    budget_snapshot = budgets.snapshot(last_ms, [scenario.user_id for scenario in scenarios])
    checks = build_checks(results, metrics, budget_snapshot)
    report = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "redis_mode": mode,
        "namespace": REDIS_PREFIX,
        "cleared_keys": removed,
        "config": {
            "rate_limit": RATE_LIMIT,
            "window_ms": RATE_WINDOW_MS,
            "cache_ttl_seconds": CACHE_TTL_SECONDS,
            "global_budget_usd": GLOBAL_BUDGET_USD,
            "pricing_note": "课程计费口径，不是供应商实时账单",
            "pricing": PRICING,
        },
        "summary": metrics,
        "budget_snapshot": budget_snapshot,
        "checks": checks,
        "results": [result.to_dict() for result in results],
        "artifacts": {
            "dashboard": str(dashboard_path),
            "trace": str(trace_path),
        },
    }
    dashboard = DashboardBuilder(report).render()
    report["checks"]["dashboard_contains_kpis"] = all(
        marker in dashboard
        for marker in ("缓存命中率", "P95 延迟", "每成功请求成本", "预算水位", "请求明细")
    )
    report["checks"]["no_secret_leak"] = "sk-live-" not in json.dumps(
        report, ensure_ascii=False
    ) and "sk-live-" not in trace_path.read_text(encoding="utf-8")
    # all 必须排除自身，否则 checks 里预置的 all=False 会让汇总永远失败。
    report["checks"]["all"] = all(
        passed for key, passed in report["checks"].items() if key != "all"
    )
    # 状态徽标依赖 checks.all，因此最终检查完成后重新渲染一次看板。
    dashboard = DashboardBuilder(report).render()
    atomic_write_json(report_path, report)
    atomic_write_text(dashboard_path, dashboard)
    return report


# 检查函数把教程承诺逐条变成布尔值，避免控制台只打印一个“成功”。
def build_checks(
    results: Sequence[GovernanceResult],
    metrics: dict[str, Any],
    budget_snapshot: dict[str, Any],
) -> dict[str, bool]:
    """生成治理门禁检查。"""
    by_id = {result.scenario_id: result for result in results}
    rate_rows = [by_id[f"R{index:02d}"] for index in range(1, 22)]
    expected_cost = round(sum(result.cost_usd for result in results), 8)
    return {
        "requests_32": len(results) == 32,
        "cache_miss_then_hit": by_id["S01"].cache_status == "miss"
        and by_id["S02"].cache_status == "hit"
        and by_id["S02"].model_calls == 0,
        "cache_expired": by_id["S03"].cache_status == "miss"
        and by_id["S03"].model_calls == 1,
        "rate_limit_boundary": all(row.outcome == "answered" for row in rate_rows[:20])
        and rate_rows[20].outcome == "rate_limited",
        "rate_limit_reset": by_id["R22"].outcome == "answered",
        "simple_route": by_id["S04"].provider == "qwen"
        and by_id["S04"].route_reason == "simple_low_cost",
        "complex_route": by_id["S05"].provider == "deepseek"
        and by_id["S05"].route_reason == "complex_primary",
        "fallback_provider": by_id["S06"].provider == "qwen"
        and by_id["S06"].degraded
        and by_id["S06"].providers_used == ("deepseek", "qwen"),
        "cost_cap_fallback": by_id["S07"].provider == "qwen"
        and by_id["S07"].route_reason == "cost_cap_fallback",
        "user_budget_denied": by_id["S08"].outcome == "budget_denied"
        and by_id["S08"].budget_scope == "user",
        "global_budget_denied": by_id["S09"].outcome == "budget_denied"
        and by_id["S09"].budget_scope == "global",
        "model_failure_refunded": by_id["S10"].outcome == "failed"
        and by_id["S10"].cost_usd == 0.0,
        "metrics_correct": abs(metrics["total_cost_usd"] - expected_cost) < 1e-12
        and metrics["requests"] == 32
        and metrics["latency"]["p95_ms"] >= metrics["latency"]["p50_ms"],
        "budget_snapshot_present": budget_snapshot["global"]["spent_usd"] > 0,
        "dashboard_contains_kpis": False,
        "no_secret_leak": False,
        "all": False,
    }


# 命令行 suite 负责打印关键数字；只有 checks.all 为 true 时才返回 0。
def command_suite(args: argparse.Namespace) -> int:
    """执行 suite 子命令。"""
    report_path = Path(args.output)
    dashboard_path = Path(args.dashboard)
    trace_path = Path(args.trace)
    report = run_suite(args.redis_url, report_path, dashboard_path, trace_path)
    summary = report["summary"]
    print(f"Redis 模式：{report['redis_mode']}")
    print(f"请求：{summary['requests']}")
    print(f"成功：{summary['successful']}")
    print(f"缓存命中率：{summary['cache_hit_rate']:.2%}")
    print(f"限流拒绝：{summary['rate_limited']}")
    print(f"预算拒绝：{summary['budget_denied']}")
    print(f"P50/P95：{summary['latency']['p50_ms']:.0f}/{summary['latency']['p95_ms']:.0f} ms")
    print(f"总成本：${summary['total_cost_usd']:.8f}")
    print(f"每成功请求成本：${summary['cost_per_success_usd']:.8f}")
    print(f"检查：{report['checks']}")
    print(f"报告：{report_path}")
    print(f"看板：{dashboard_path}")
    return 0 if report["checks"]["all"] else 1


# show 子命令从已生成报告读取一条场景，便于读者不必手工翻 32 条 JSON。
def command_show(args: argparse.Namespace) -> int:
    """展示指定场景的治理结果。"""
    path = Path(args.report)
    if not path.exists():
        raise GovernanceError(f"报告不存在：{path}")
    report = json.loads(path.read_text(encoding="utf-8"))
    for row in report["results"]:
        if row["scenario_id"] == args.scenario:
            print(json.dumps(row, ensure_ascii=False, indent=2))
            return 0
    raise GovernanceError(f"场景不存在：{args.scenario}")


# 参数解析只暴露本课需要的四个输出路径和一个可选 Redis URL。
def build_parser() -> argparse.ArgumentParser:
    """构建命令行参数解析器。"""
    parser = argparse.ArgumentParser(description="DataPilot 第 58 课流量治理套件")
    subparsers = parser.add_subparsers(dest="command", required=True)
    suite = subparsers.add_parser("suite", help="执行 32 条治理场景")
    suite.add_argument("--redis-url", default=None, help="真实 Redis URL；省略时使用 fakeredis")
    suite.add_argument("--output", default=str(DEFAULT_REPORT))
    suite.add_argument("--dashboard", default=str(DEFAULT_DASHBOARD))
    suite.add_argument("--trace", default=str(DEFAULT_TRACE))
    suite.set_defaults(handler=command_suite)
    show = subparsers.add_parser("show", help="查看一条场景结果")
    show.add_argument("scenario", help="场景编号，例如 R21")
    show.add_argument("--report", default=str(DEFAULT_REPORT))
    show.set_defaults(handler=command_show)
    return parser


# main 统一捕获可预期错误并返回 1；未预期异常保留堆栈，方便开发者定位真正的 bug。
def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (GovernanceError, RedisError) as error:
        print(f"治理错误：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

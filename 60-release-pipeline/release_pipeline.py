"""执行 DataPilot 的可审计发布：预检、签名、金丝雀、晋级和回滚。

本文件不真正推送镜像，也不连接 Kubernetes；它把发布决策做成确定性状态机。
每个版本先经过测试、密钥扫描、审批和上游依赖栈门禁，再生成签名清单，进入 10%
金丝雀。错误率、P95 或成本超过阈值时回滚；健康版本依次晋级到 50% 和 100%。

套件覆盖正常发布、错误率回滚、延迟回滚、成本回滚、密钥拦截、测试失败、审批缺失、
依赖栈失败、重复回滚和热修复十条路径。输出报告、事件历史、部署状态、发布计划和
回滚报告；只有所有签名、状态和失败路径符合预期时才返回 0。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Sequence


# 所有产物都落在脚本同级，发布记录可以随课程代码一起归档。
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_STACK_REPORT = PROJECT_DIR.parent / "59-persistence-containerization" / "stack-report.json"
DEFAULT_REPORT = PROJECT_DIR / "release-report.json"
DEFAULT_HISTORY = PROJECT_DIR / "release-history.jsonl"
DEFAULT_STATE = PROJECT_DIR / "deployment-state.json"
DEFAULT_PLAN = PROJECT_DIR / "release-plan.md"
DEFAULT_ROLLBACK = PROJECT_DIR / "rollback-report.md"

# 金丝雀观察阈值；任何一项越界都必须回滚，不能只看单一错误率。
MAX_ERROR_RATE = 0.02
MAX_P95_MS = 1_200
MAX_COST_USD = 0.01
CANARY_TRAFFIC_PERCENT = 10
TRAFFIC_STEPS = (10, 50, 100)

# 课程演示使用固定密钥，保证 suite 生成清单后 verify 能独立复验；生产必须从密钥管理系统注入。
COURSE_DEMO_SIGNING_KEY = b"datapilot-course-demo-signing-key-v1"

# 密钥扫描只记录指纹，不把命中的原文复制到报告或历史文件。
SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
)


# 发布输入缺失、上游门禁失败或状态机损坏时抛出；命令行入口统一转成退出码 1。
class ReleaseError(RuntimeError):
    """发布流水线的可预期失败。"""


# 一条待发布版本声明测试、审批、密钥夹具和金丝雀观测值。
@dataclass(frozen=True)
class ReleaseSpec:
    """一个可重复的发布场景。"""

    release_id: str
    version: str
    previous_version: str
    tests_passed: bool
    approved_by: str
    canary_error_rate: float
    canary_p95_ms: float
    canary_cost_usd: float
    expected_outcome: str
    secret_fixture: str = ""
    stack_gate_ok: bool = True
    idempotent_rollback: bool = False


# 发布事件是历史文件的原子单位；stage、结果和原因必须同时保留。
@dataclass(frozen=True)
class ReleaseEvent:
    """一条发布阶段事件。"""

    release_id: str
    stage: str
    outcome: str
    detail: str

    # 输出 JSON 兼容事件，历史文件与报告共用同一字段。
    def to_dict(self) -> dict[str, str]:
        """序列化发布事件。"""
        return {
            "release_id": self.release_id,
            "stage": self.stage,
            "outcome": self.outcome,
            "detail": self.detail,
        }


# 部署状态记录当前版本、上一版本、候选版本、流量比例和事件历史。
@dataclass
class DeploymentState:
    """一份可持久化的部署状态。"""

    current_version: str
    previous_version: str
    status: str = "stable"
    traffic_percent: int = 100
    candidate_version: str = ""
    history: list[ReleaseEvent] = field(default_factory=list)

    # 输出稳定字典，供 deployment-state.json 和发布报告读取。
    def to_dict(self) -> dict[str, Any]:
        """序列化部署状态。"""
        return {
            "current_version": self.current_version,
            "previous_version": self.previous_version,
            "status": self.status,
            "traffic_percent": self.traffic_percent,
            "candidate_version": self.candidate_version,
            "history": [event.to_dict() for event in self.history],
        }


# 一次发布的完整结果；manifest 保留签名载荷，报告可以复核签名。
@dataclass
class ReleaseResult:
    """一条发布场景的最终结果。"""

    spec: ReleaseSpec
    outcome: str
    deployed_version: str
    reason: str
    state: DeploymentState
    manifest: dict[str, Any] | None
    signature_valid: bool
    secret_findings: list[dict[str, str]]
    idempotent_rollback: bool

    # 输出发布结果，供报告、计划和调试命令使用。
    def to_dict(self) -> dict[str, Any]:
        """序列化发布结果。"""
        return {
            "release_id": self.spec.release_id,
            "version": self.spec.version,
            "previous_version": self.spec.previous_version,
            "outcome": self.outcome,
            "deployed_version": self.deployed_version,
            "reason": self.reason,
            "state": self.state.to_dict(),
            "manifest": self.manifest,
            "signature_valid": self.signature_valid,
            "secret_findings": self.secret_findings,
            "idempotent_rollback": self.idempotent_rollback,
        }


# 密钥扫描器只返回命中类型、来源和指纹，避免把真实密钥写入报告。
class SecretScanner:
    """扫描发布输入中的供应商密钥样式。"""

    # 扫描一段文本；每个命中只保留 SHA-256 指纹用于关联，不保留原文。
    def scan_text(self, text: str, source: str) -> list[dict[str, str]]:
        """扫描文本并返回脱敏后的命中列表。"""
        findings: list[dict[str, str]] = []
        for pattern in SECRET_PATTERNS:
            for match in pattern.finditer(text):
                findings.append(
                    {
                        "source": source,
                        "kind": "provider_key",
                        "fingerprint": hashlib.sha256(match.group().encode("utf-8")).hexdigest()[:12],
                    }
                )
        return findings

    # 扫描多个文件，文件读取失败直接中止发布，避免“没扫到”被误判为安全。
    def scan_paths(self, paths: Sequence[Path]) -> list[dict[str, str]]:
        """扫描文件列表并返回脱敏后的命中列表。"""
        findings: list[dict[str, str]] = []
        for path in paths:
            try:
                text = path.read_text(encoding="utf-8")
            except OSError as error:
                raise ReleaseError(f"无法读取密钥扫描文件：{path}") from error
            findings.extend(self.scan_text(text, str(path)))
        return findings


# 发布签名器用 HMAC-SHA256 保证清单未被篡改；课程演示使用固定密钥，生产使用环境密钥。
class ReleaseSigner:
    """签名和验证发布清单。"""

    # key 为空时使用固定课程密钥；生产必须通过环境变量注入独立密钥。
    def __init__(self, key: bytes | None = None, source: str = "course-demo") -> None:
        self.key = key if key is not None else COURSE_DEMO_SIGNING_KEY
        self.source = source
        self.fingerprint = hashlib.sha256(self.key).hexdigest()[:12]

    # 从环境变量读取生产密钥；require_env=True 时缺少密钥直接失败。
    @classmethod
    def from_environment(cls, require_env: bool = False) -> "ReleaseSigner":
        """从 RELEASE_SIGNING_KEY 创建签名器。"""
        value = os.environ.get("RELEASE_SIGNING_KEY", "")
        if value:
            return cls(value.encode("utf-8"), "environment")
        if require_env:
            raise ReleaseError("生产发布必须设置 RELEASE_SIGNING_KEY")
        return cls(COURSE_DEMO_SIGNING_KEY, "course-demo")

    # 对规范化 JSON 做 HMAC，避免字典键顺序不同导致同一清单出现不同签名。
    def sign(self, payload: dict[str, Any]) -> str:
        """返回清单的十六进制签名。"""
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hmac.new(self.key, canonical, hashlib.sha256).hexdigest()

    # 使用 compare_digest 做常量时间比较，避免签名验证泄漏时间信息。
    def verify(self, payload: dict[str, Any], signature: str) -> bool:
        """验证清单签名。"""
        return hmac.compare_digest(self.sign(payload), signature)


# 清单构建器把版本、镜像摘要、上游栈指纹和变更说明固定成签名载荷。
class ManifestBuilder:
    """生成可验证的发布清单。"""

    # 读取发布脚本哈希，保证同一源码和版本生成稳定的镜像指纹。
    def __init__(self, signer: ReleaseSigner, stack_report: dict[str, Any]) -> None:
        self.signer = signer
        self.stack_report = stack_report
        self.source_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    # 生成载荷并附加签名；镜像地址只是课程示例，不代表真实镜像仓库权限。
    def build(self, spec: ReleaseSpec) -> dict[str, Any]:
        """构建并签名发布清单。"""
        payload = {
            "release_id": spec.release_id,
            "version": spec.version,
            "previous_version": spec.previous_version,
            "image": f"ghcr.io/dvsusan/datapilot:{spec.version}",
            "image_digest": hashlib.sha256(f"{self.source_sha256}:{spec.version}".encode("utf-8")).hexdigest(),
            "stack_sha256": self.stack_report.get("hashes", {}).get("compose_sha256", ""),
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        return {
            "payload": payload,
            "signature": self.signer.sign(payload),
            "signer_fingerprint": self.signer.fingerprint,
            "signer_source": self.signer.source,
        }


# 发布预检汇总测试、密钥、审批和依赖栈四类门禁；任何一项失败都返回明确原因。
class PreflightGate:
    """执行发布前的四类硬门禁。"""

    # 扫描器、依赖栈报告和源码根目录由构造注入，便于测试和审计。
    def __init__(self, scanner: SecretScanner, stack_report: dict[str, Any], project_dir: Path) -> None:
        self.scanner = scanner
        self.stack_report = stack_report
        self.project_dir = project_dir

    # 先执行硬门禁，再返回原因和脱敏后的密钥命中；失败版本不会生成清单。
    def evaluate(self, spec: ReleaseSpec) -> tuple[bool, str, list[dict[str, str]]]:
        """返回是否放行、失败原因和密钥命中。"""
        # 只扫描环境模板；源码中的测试夹具在下面单独扫描，避免把示例字符串误当成泄漏。
        findings = self.scanner.scan_paths([self.project_dir / ".env.example"])
        if spec.secret_fixture:
            findings.extend(self.scanner.scan_text(spec.secret_fixture, "fixture://release-input"))
        if findings:
            return False, "secret_leak", findings
        if not spec.tests_passed:
            return False, "test_failed", findings
        if not spec.approved_by:
            return False, "approval_missing", findings
        if not spec.stack_gate_ok or not self.stack_report.get("checks", {}).get("all", False):
            return False, "stack_gate", findings
        return True, "preflight_passed", findings


# 部署控制器维护版本状态和流量比例；回滚是幂等的，重复调用不会重复改状态。
class DeploymentController:
    """执行金丝雀、晋级和回滚状态迁移。"""

    # 状态由外部注入，每个发布场景从独立的上一稳定版本开始。
    def __init__(self, state: DeploymentState) -> None:
        self.state = state

    # 记录一个事件；所有状态变化都必须经过这里，避免历史缺口。
    def _record(self, release_id: str, stage: str, outcome: str, detail: str) -> None:
        self.state.history.append(ReleaseEvent(release_id, stage, outcome, detail))

    # 发布候选版本到 10% 流量，签名由调用方在此之前验证。
    def deploy_canary(self, spec: ReleaseSpec) -> None:
        """进入金丝雀阶段。"""
        self.state.candidate_version = spec.version
        self.state.status = "canary"
        self.state.traffic_percent = CANARY_TRAFFIC_PERCENT
        self._record(spec.release_id, "canary", "started", f"{CANARY_TRAFFIC_PERCENT}% traffic")

    # 检查金丝雀指标；任何一项越界都返回原因，由上层决定是否回滚。
    def observe(self, spec: ReleaseSpec) -> str:
        """检查金丝雀指标并返回空字符串或失败原因。"""
        if spec.canary_error_rate > MAX_ERROR_RATE:
            return f"error_rate:{spec.canary_error_rate:.3f}>{MAX_ERROR_RATE:.3f}"
        if spec.canary_p95_ms > MAX_P95_MS:
            return f"p95_ms:{spec.canary_p95_ms:.0f}>{MAX_P95_MS}"
        if spec.canary_cost_usd > MAX_COST_USD:
            return f"cost_usd:{spec.canary_cost_usd:.4f}>{MAX_COST_USD:.4f}"
        return ""

    # 健康版本依次晋级 50% 和 100%，每一步都写入历史。
    def promote(self, spec: ReleaseSpec) -> None:
        """把候选版本晋级到全量。"""
        for traffic in TRAFFIC_STEPS[1:]:
            self.state.traffic_percent = traffic
            self._record(spec.release_id, f"promote_{traffic}", "passed", f"{traffic}% traffic")
        self.state.previous_version = self.state.current_version
        self.state.current_version = spec.version
        self.state.candidate_version = ""
        self.state.status = "released"
        self._record(spec.release_id, "released", "passed", spec.version)

    # 回滚恢复到上一版本；已经回滚时返回 False，避免重复事件和重复切换。
    def rollback(self, spec: ReleaseSpec, reason: str) -> bool:
        """回滚到上一版本并返回是否发生了状态变化。"""
        if self.state.status == "rolled_back":
            self._record(spec.release_id, "rollback_repeat", "ignored", "already rolled back")
            return False
        self.state.current_version = spec.previous_version
        self.state.previous_version = ""
        self.state.candidate_version = ""
        self.state.status = "rolled_back"
        self.state.traffic_percent = 100
        self._record(spec.release_id, "rollback", "passed", reason)
        return True


# 发布流水线把预检、签名、金丝雀、观察、晋级和回滚串成一条可审计路径。
class ReleasePipeline:
    """执行一条版本的完整发布决策。"""

    # 预检依赖上游栈报告；签名器决定清单能否被验证。
    def __init__(self, signer: ReleaseSigner, stack_report: dict[str, Any]) -> None:
        self.signer = signer
        self.stack_report = stack_report
        self.scanner = SecretScanner()
        self.preflight = PreflightGate(self.scanner, stack_report, PROJECT_DIR)
        self.manifests = ManifestBuilder(signer, stack_report)

    # 执行一条发布；预检失败时保持旧版本，金丝雀失败时回滚，健康版本晋级。
    def run(self, spec: ReleaseSpec) -> ReleaseResult:
        """执行一条发布场景。"""
        state = DeploymentState(current_version=spec.previous_version, previous_version="")
        allowed, reason, findings = self.preflight.evaluate(spec)
        if not allowed:
            state.status = "blocked"
            state.history.append(ReleaseEvent(spec.release_id, "preflight", "blocked", reason))
            return ReleaseResult(spec, "blocked", state.current_version, reason, state, None, False, findings, False)

        manifest = self.manifests.build(spec)
        signature_valid = self.signer.verify(manifest["payload"], manifest["signature"])
        controller = DeploymentController(state)
        controller.deploy_canary(spec)
        failure = controller.observe(spec)
        if failure:
            controller.rollback(spec, failure)
            idempotent = False
            if spec.idempotent_rollback:
                # 第二次回滚必须被忽略，历史中也只能有一条真正的 rollback 事件。
                idempotent = controller.rollback(spec, failure) is False
            return ReleaseResult(
                spec,
                "rolled_back",
                state.current_version,
                failure,
                state,
                manifest,
                signature_valid,
                findings,
                idempotent,
            )

        controller.promote(spec)
        return ReleaseResult(
            spec,
            "promoted",
            state.current_version,
            "healthy_canary",
            state,
            manifest,
            signature_valid,
            findings,
            False,
        )


# 加载第 59 课依赖栈报告，缺失或未通过时发布不允许开始。
def load_stack_report(path: Path) -> dict[str, Any]:
    """读取上游依赖栈门禁。"""
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ReleaseError(f"无法读取第 59 课报告：{path}") from error
    except json.JSONDecodeError as error:
        raise ReleaseError(f"第 59 课报告不是合法 JSON：{error}") from error
    if not isinstance(report, dict) or not report.get("checks", {}).get("all", False):
        raise ReleaseError("第 59 课依赖栈门禁未通过，禁止发布")
    return report


# 十条发布场景覆盖正常、三类指标回滚、三类预检拦截、栈门禁、幂等回滚和热修复。
def build_specs() -> list[ReleaseSpec]:
    """构造十条固定发布场景。"""
    return [
        ReleaseSpec("R01", "2.1.0", "2.0.0", True, "alice", 0.004, 800, 0.001, "promoted"),
        ReleaseSpec("R02", "2.2.0", "2.1.0", True, "alice", 0.065, 800, 0.001, "rolled_back"),
        ReleaseSpec("R03", "2.3.0", "2.1.0", True, "alice", 0.004, 1_800, 0.001, "rolled_back"),
        ReleaseSpec("R04", "2.4.0", "2.1.0", True, "alice", 0.004, 800, 0.050, "rolled_back"),
        ReleaseSpec("R05", "2.5.0", "2.1.0", True, "alice", 0.004, 800, 0.001, "blocked", secret_fixture="DEEPSEEK_API_KEY=sk-live-release-leak"),
        ReleaseSpec("R06", "2.6.0", "2.1.0", False, "alice", 0.004, 800, 0.001, "blocked"),
        ReleaseSpec("R07", "2.7.0", "2.1.0", True, "", 0.004, 800, 0.001, "blocked"),
        ReleaseSpec("R08", "2.8.0", "2.1.0", True, "alice", 0.080, 800, 0.001, "rolled_back", idempotent_rollback=True),
        ReleaseSpec("R09", "2.2.1", "2.1.0", True, "alice", 0.003, 760, 0.001, "promoted"),
        ReleaseSpec("R10", "2.9.0", "2.1.0", True, "alice", 0.004, 800, 0.001, "blocked", stack_gate_ok=False),
    ]


# 原子写 JSON，发布报告和部署状态不会因中途异常留下半份文件。
def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子写入 JSON。"""
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


# 生成发布计划表；失败版本和回滚原因必须出现在同一张表里。
def write_plan(path: Path, report: dict[str, Any]) -> None:
    """写出 Markdown 发布计划。"""
    lines = [
        "# DataPilot 发布计划",
        "",
        f"- 生成时间：`{report['generated_at']}`",
        f"- 签名来源：`{report['signer_source']}`",
        f"- 上游栈门禁：`{report['stack_gate']}`",
        "",
        "| 版本 | 结果 | 部署版本 | 原因 |",
        "|---|---|---|---|",
    ]
    for result in report["results"]:
        lines.append(
            f"| {result['release_id']} / {result['version']} | {result['outcome']} | "
            f"{result['deployed_version']} | {result['reason']} |"
        )
    lines.extend(
        [
            "",
            "## 回滚检查",
            "",
            "```bash",
            ".venv/bin/python release_pipeline.py show R02",
            ".venv/bin/python release_pipeline.py verify --report release-report.json",
            "```",
            "",
            "回滚必须恢复到上一稳定版本；重复回滚只能记录一次真实状态变化。",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# 生成回滚专项报告，只列出真正发生回滚的版本和恢复目标。
def write_rollback(path: Path, report: dict[str, Any]) -> None:
    """写出 Markdown 回滚报告。"""
    rows = [result for result in report["results"] if result["outcome"] == "rolled_back"]
    lines = ["# DataPilot 回滚报告", "", f"共 {len(rows)} 条回滚场景。", ""]
    for result in rows:
        lines.extend(
            [
                f"## {result['release_id']} / {result['version']}",
                "",
                f"- 原因：`{result['reason']}`",
                f"- 恢复到：`{result['deployed_version']}`",
                f"- 幂等回滚：`{result['idempotent_rollback']}`",
                f"- 签名有效：`{result['signature_valid']}`",
                "",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")


# 执行十条发布场景并生成报告、历史、最终状态、计划和回滚报告。
def run_suite(stack_report_path: Path = DEFAULT_STACK_REPORT) -> dict[str, Any]:
    """执行完整发布套件。"""
    stack_report = load_stack_report(stack_report_path)
    signer = ReleaseSigner.from_environment(require_env=False)
    pipeline = ReleasePipeline(signer, stack_report)
    results = [pipeline.run(spec) for spec in build_specs()]
    history = [event.to_dict() for result in results for event in result.state.history]
    by_id = {result.spec.release_id: result for result in results}
    checks = {
        "releases_10": len(results) == 10,
        "stable_promoted": by_id["R01"].outcome == "promoted" and by_id["R01"].deployed_version == "2.1.0",
        "canary_error_rollback": by_id["R02"].outcome == "rolled_back",
        "latency_rollback": by_id["R03"].outcome == "rolled_back",
        "cost_rollback": by_id["R04"].outcome == "rolled_back",
        "secret_blocked": by_id["R05"].outcome == "blocked" and by_id["R05"].reason == "secret_leak",
        "test_blocked": by_id["R06"].outcome == "blocked" and by_id["R06"].reason == "test_failed",
        "approval_blocked": by_id["R07"].outcome == "blocked" and by_id["R07"].reason == "approval_missing",
        "rollback_idempotent": by_id["R08"].idempotent_rollback
        and sum(1 for event in by_id["R08"].state.history if event.stage == "rollback") == 1,
        "hotfix_promoted": by_id["R09"].outcome == "promoted" and by_id["R09"].deployed_version == "2.2.1",
        "stack_gate_blocked": by_id["R10"].outcome == "blocked" and by_id["R10"].reason == "stack_gate",
        "expected_outcomes": all(result.outcome == result.spec.expected_outcome for result in results),
        "signatures_valid": all(result.signature_valid for result in results if result.manifest is not None),
        "history_recorded": bool(history) and all(result.state.history for result in results),
        "no_secret_leak": "sk-live" not in json.dumps([result.to_dict() for result in results], ensure_ascii=False),
    }
    checks["all"] = all(value for key, value in checks.items() if key != "all")
    report = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "signer_source": signer.source,
        "signer_fingerprint": signer.fingerprint,
        "stack_gate": stack_report["checks"]["all"],
        "checks": checks,
        "results": [result.to_dict() for result in results],
        "history_count": len(history),
        "final_state": results[-1].state.to_dict(),
    }
    atomic_write_json(DEFAULT_REPORT, report)
    DEFAULT_HISTORY.write_text(
        "\n".join(json.dumps(event, ensure_ascii=False, sort_keys=True) for event in history) + "\n",
        encoding="utf-8",
    )
    atomic_write_json(DEFAULT_STATE, results[-1].state.to_dict())
    write_plan(DEFAULT_PLAN, report)
    write_rollback(DEFAULT_ROLLBACK, report)
    return report


# suite 子命令打印发布摘要；只有 checks.all 为 true 才返回 0。
def command_suite(args: argparse.Namespace) -> int:
    """执行 suite 子命令。"""
    report = run_suite(Path(args.stack_report))
    print(f"签名来源：{report['signer_source']}")
    print(f"上游栈门禁：{report['stack_gate']}")
    print(f"发布场景：{len(report['results'])}")
    print(f"发布成功：{sum(1 for item in report['results'] if item['outcome'] == 'promoted')}")
    print(f"回滚：{sum(1 for item in report['results'] if item['outcome'] == 'rolled_back')}")
    print(f"拦截：{sum(1 for item in report['results'] if item['outcome'] == 'blocked')}")
    print(f"历史事件：{report['history_count']}")
    print(f"检查：{report['checks']}")
    print(f"报告：{DEFAULT_REPORT}")
    return 0 if report["checks"]["all"] else 1


# show 子命令读取单条发布结果，便于查看 R02 或 R08 的完整事件。
def command_show(args: argparse.Namespace) -> int:
    """展示指定发布场景。"""
    try:
        report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    except OSError as error:
        raise ReleaseError(f"无法读取发布报告：{args.report}") from error
    for result in report.get("results", []):
        if result.get("release_id") == args.release:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
    raise ReleaseError(f"发布场景不存在：{args.release}")


# verify 子命令重新验证所有清单签名，并要求报告门禁为 true。
def command_verify(args: argparse.Namespace) -> int:
    """验证发布报告和清单签名。"""
    try:
        report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    except OSError as error:
        raise ReleaseError(f"无法读取发布报告：{args.report}") from error
    signer = ReleaseSigner.from_environment(require_env=False)
    for result in report.get("results", []):
        manifest = result.get("manifest")
        if manifest is None:
            continue
        if not signer.verify(manifest["payload"], manifest["signature"]):
            raise ReleaseError(f"清单签名无效：{result['release_id']}")
    if not report.get("checks", {}).get("all", False):
        raise ReleaseError("发布报告门禁未通过")
    print(f"发布验证：{len(report['results'])} 条场景，签名与门禁有效")
    return 0


# 组装命令行接口；suite、show、verify 分别服务发布、排障和审计。
def build_parser() -> argparse.ArgumentParser:
    """创建命令行解析器。"""
    parser = argparse.ArgumentParser(description="DataPilot 第 60 课发布流水线")
    subparsers = parser.add_subparsers(dest="command", required=True)

    suite = subparsers.add_parser("suite", help="执行十条发布场景")
    suite.add_argument("--stack-report", default=str(DEFAULT_STACK_REPORT))
    suite.set_defaults(handler=command_suite)

    show = subparsers.add_parser("show", help="查看一条发布结果")
    show.add_argument("release", help="发布编号，例如 R02")
    show.add_argument("--report", default=str(DEFAULT_REPORT))
    show.set_defaults(handler=command_show)

    verify = subparsers.add_parser("verify", help="验证报告和清单签名")
    verify.add_argument("--report", default=str(DEFAULT_REPORT))
    verify.set_defaults(handler=command_verify)
    return parser


# main 只把可预期发布错误转成中文和退出码 1，代码缺陷保留堆栈。
def main(argv: Sequence[str] | None = None) -> int:
    """运行命令行入口。"""
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except ReleaseError as error:
        print(f"发布错误：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

"""连接 DataPilot 财务 MCP 服务器并验证工具治理。

客户端通过 stdio 启动独立服务器进程，完成 initialize、tools/list 和 tools/call。
在发出工具调用之前，客户端先检查工具白名单和人工审批；服务器收到请求后，再独立
检查 Token、Scope、资源归属和审批签名。两层检查都通过，副作用才允许发生。

这是课程用的最小 MCP 子集，不是完整 SDK。生产环境应使用远端 MCP 服务、OAuth 2.1、
mTLS、集中审批服务、持久化 nonce 账本和正式审计平台。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from mcp_approval import (
    ApprovalError,
    approval_secret_from_env,
    format_timestamp,
    read_approval,
    utc_now,
    verify_approval,
)


PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_POLICY = PROJECT_DIR / "mcp-policy.json"
DEFAULT_TOKENS = PROJECT_DIR / "demo-tokens.json"
DEFAULT_SERVER = PROJECT_DIR / "mcp_server.py"
DEFAULT_APPROVAL = PROJECT_DIR / "approval-export.json"
DEFAULT_REPORT = PROJECT_DIR / "mcp-report.json"
DEFAULT_TRACE = PROJECT_DIR / "mcp-trace.jsonl"
DEFAULT_AUDIT = PROJECT_DIR / "mcp-server-audit.jsonl"


# 连接器配置、子进程或报告写入失败时抛出，CLI 统一转换为退出码。
class ConnectorError(RuntimeError):
    """MCP 连接器运行失败。"""


# JSON-RPC 服务器返回协议级错误时抛出，保留错误码和 data 供审计与断言。
class ProtocolError(ConnectorError):
    """JSON-RPC 协议错误。"""

    # 保存协议错误信息，调用方不能把它误当成一个成功的工具结果。
    def __init__(self, code: int, message: str, data: dict[str, Any] | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.data = data or {}


# 保存一次工具调用的统一结果，方便报告区分客户端阻断、服务端拒绝和成功。
@dataclass(frozen=True)
class CallOutcome:
    """一次工具调用的治理结果。"""

    status: str
    stage: str
    code: str
    message: str
    data: dict[str, Any]
    sent: bool


# 读取 JSON 对象并拒绝数组、字符串等错误根节点。
def load_json_object(path: Path, label: str) -> dict[str, Any]:
    """读取 JSON 对象配置。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ConnectorError(f"无法读取{label}：{path}") from error
    except json.JSONDecodeError as error:
        raise ConnectorError(f"{label}不是合法 JSON：{error}") from error
    if not isinstance(payload, dict):
        raise ConnectorError(f"{label}根节点必须是对象")
    return payload


# 报告和审计文件都使用原子替换，避免读者看到半截 JSON 或空报告。
def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子写入 JSON 报告。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(path)


# 对文件计算 SHA-256，用于判断重放攻击是否真的没有再次改写导出结果。
def file_digest(path: Path) -> str:
    """计算文件内容摘要。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# 递归隐藏 trace 中意外传入的 Token、密钥和签名，避免审计本身变成泄密渠道。
def redact_for_trace(value: Any) -> Any:
    """脱敏审计字段。"""
    if isinstance(value, dict):
        return {
            key: ("[REDACTED]" if any(part in key.lower() for part in ("token", "secret", "signature")) else redact_for_trace(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_for_trace(item) for item in value]
    return value


# 客户端审计记录器负责脱敏、补时间和逐行落盘，不参与任何业务决策。
class TraceRecorder:
    """按 JSONL 追加客户端事件，并在每次套件开始时清空旧记录。"""

    # 打开 trace 文件并清空旧内容，保证一次运行的证据不会混入上一次结果。
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("", encoding="utf-8")

    # 写入一条脱敏事件；时间、事件名和业务字段都保留，秘密字段统一替换。
    def emit(self, event: str, **fields: Any) -> None:
        record = {
            "ts": format_timestamp(utc_now()),
            "event": event,
            **redact_for_trace(fields),
        }
        try:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as error:
            raise ConnectorError(f"无法写入 trace：{self.path}") from error


# 客户端会话封装进程生命周期、请求 id、超时、白名单和审批前置检查。
class StdioMcpClient:
    """通过 stdin/stdout 与一个 MCP 服务器子进程通信。"""

    # 保存会话需要的策略、Token、密钥、审计路径和超时设置；真正进程在 start() 中创建。
    def __init__(
        self,
        *,
        policy: dict[str, Any],
        server_path: Path,
        token: str,
        approval_secret: bytes,
        trace: TraceRecorder,
        session_name: str,
        principal_name: str,
        audit_path: Path,
    ) -> None:
        self.policy = policy
        self.server_path = server_path
        self.token = token
        self.approval_secret = approval_secret
        self.trace = trace
        self.session_name = session_name
        self.principal_name = principal_name
        self.audit_path = audit_path
        self.timeout = float(policy.get("request_timeout_seconds", 3))
        self.max_response_bytes = int(policy.get("max_response_bytes", 120000))
        self.process: subprocess.Popen[str] | None = None
        self.sent_requests = 0
        self._next_request_id = 1
        self._messages: queue.Queue[str | None] = queue.Queue()
        self._stderr_lines: deque[str] = deque(maxlen=80)
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None

    # 启动子进程并只注入服务器必需的认证、审批和审计变量，不继承无关环境变量。
    def start(self) -> None:
        if self.process is not None:
            raise ConnectorError("MCP 会话已经启动")
        environment = {
            "PYTHONHASHSEED": "0",
            "PYTHONUTF8": "1",
            "MCP_AUTH_TOKEN": self.token,
            "MCP_APPROVAL_SECRET": self.approval_secret.decode("utf-8"),
            "MCP_AUDIT_PATH": str(self.audit_path),
        }
        if os.name == "nt":
            for name in ("SYSTEMROOT", "TEMP", "TMP"):
                if name in os.environ:
                    environment[name] = os.environ[name]
        self.process = subprocess.Popen(
            [sys.executable, "-u", "-E", "-s", str(self.server_path.resolve())],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self.server_path.parent),
            env=environment,
            text=True,
            bufsize=1,
        )
        self._stdout_thread = threading.Thread(
            target=self._read_stdout,
            name=f"{self.session_name}-stdout",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr,
            name=f"{self.session_name}-stderr",
            daemon=True,
        )
        self._stdout_thread.start()
        self._stderr_thread.start()
        self.trace.emit(
            "session_started",
            session=self.session_name,
            principal=self.principal_name,
            server=str(self.server_path),
        )

    # 后台读取 stdout，按行放入队列；EOF 放入 None 通知请求线程服务器已经退出。
    def _read_stdout(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            for line in self.process.stdout:
                self._messages.put(line.rstrip("\n"))
        finally:
            self._messages.put(None)

    # 后台收集 stderr，只用于诊断，不允许混入 JSON-RPC stdout。
    def _read_stderr(self) -> None:
        assert self.process is not None and self.process.stderr is not None
        for line in self.process.stderr:
            self._stderr_lines.append(line.rstrip("\n"))

    # 返回最近的 stderr 片段，帮助定位服务器配置错误或内部异常。
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr_lines)[-2000:]

    # 发送带 id 的请求并等待对应响应；超时、EOF、超大响应和协议错误都直接失败。
    def request(self, method: str, params: dict[str, Any] | None = None, *, scenario: str) -> dict[str, Any]:
        if self.process is None or self.process.stdin is None:
            raise ConnectorError("MCP 会话尚未启动")
        if self.process.poll() is not None:
            raise ConnectorError(f"MCP 服务器已退出：{self.stderr_tail()}")

        request_id = self._next_request_id
        self._next_request_id += 1
        request = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            request["params"] = params
        payload = json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n"
        self.trace.emit(
            "request_sent",
            scenario=scenario,
            session=self.session_name,
            request_id=request_id,
            method=method,
            tool=params.get("name") if isinstance(params, dict) else None,
        )
        try:
            self.process.stdin.write(payload)
            self.process.stdin.flush()
            self.sent_requests += 1
        except (BrokenPipeError, OSError) as error:
            raise ConnectorError(f"无法写入 MCP 子进程：{self.stderr_tail()}") from error

        try:
            line = self._messages.get(timeout=self.timeout)
        except queue.Empty as error:
            raise ConnectorError(f"MCP 请求超时：{method}") from error
        if line is None:
            raise ConnectorError(f"MCP 服务器提前退出：{self.stderr_tail()}")
        if len(line.encode("utf-8")) > self.max_response_bytes:
            raise ConnectorError("MCP 响应超过 max_response_bytes")
        try:
            response = json.loads(line)
        except json.JSONDecodeError as error:
            raise ConnectorError("MCP 响应不是合法 JSON") from error
        if not isinstance(response, dict) or response.get("id") != request_id:
            raise ConnectorError("MCP 响应 id 与请求不匹配")
        if "error" in response:
            error = response.get("error", {})
            if not isinstance(error, dict):
                raise ConnectorError("MCP 错误响应格式非法")
            code = int(error.get("code", -32603))
            message = str(error.get("message", "unknown_error"))
            data = error.get("data", {})
            self.trace.emit(
                "response_error",
                scenario=scenario,
                session=self.session_name,
                request_id=request_id,
                code=code,
                message=message,
            )
            raise ProtocolError(code, message, data if isinstance(data, dict) else {})
        result = response.get("result")
        if not isinstance(result, dict):
            raise ConnectorError("MCP 成功响应缺少 result 对象")
        self.trace.emit(
            "response_received",
            scenario=scenario,
            session=self.session_name,
            request_id=request_id,
            is_error=bool(result.get("isError")),
        )
        return result

    # 发送通知，不需要服务器返回 id；MCP 的 initialized 通知走这条路径。
    def notify(self, method: str, params: dict[str, Any] | None = None, *, scenario: str) -> None:
        if self.process is None or self.process.stdin is None:
            raise ConnectorError("MCP 会话尚未启动")
        request: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            request["params"] = params
        self.process.stdin.write(json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.process.stdin.flush()
        self.trace.emit("notification_sent", scenario=scenario, session=self.session_name, method=method)

    # 执行初始化握手并确认服务器真的提供了 tools 能力。
    def initialize(self, *, scenario: str) -> dict[str, Any]:
        result = self.request(
            "initialize",
            {
                "protocolVersion": self.policy["protocol_version"],
                "capabilities": {},
                "clientInfo": self.policy["client"],
            },
            scenario=scenario,
        )
        if result.get("protocolVersion") != self.policy["protocol_version"]:
            raise ConnectorError("MCP 服务器没有确认预期协议版本")
        capabilities = result.get("capabilities", {})
        if not isinstance(capabilities, dict) or "tools" not in capabilities:
            raise ConnectorError("MCP 服务器没有声明 tools 能力")
        self.notify("notifications/initialized", {}, scenario=scenario)
        return result

    # 获取工具目录；客户端随后按白名单而不是按 annotations 决定能调用什么。
    def list_tools(self, *, scenario: str) -> list[dict[str, Any]]:
        result = self.request("tools/list", {}, scenario=scenario)
        tools = result.get("tools")
        if not isinstance(tools, list):
            raise ConnectorError("tools/list 没有返回数组")
        return [tool for tool in tools if isinstance(tool, dict)]

    # 在发送前执行客户端白名单和审批检查，再解析服务器返回的 isError 结果。
    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        scenario: str,
        approval: dict[str, Any] | None = None,
    ) -> CallOutcome:
        allowed = set(str(tool) for tool in self.policy.get("client_allowed_tools", []))
        approval_required = set(str(tool) for tool in self.policy.get("approval_required_tools", []))
        self.trace.emit(
            "client_policy_checked",
            scenario=scenario,
            session=self.session_name,
            tool=name,
            allowed=name in allowed,
            approval_required=name in approval_required,
        )
        if name not in allowed:
            self.trace.emit("client_policy_blocked", scenario=scenario, tool=name, code="tool_not_allowed")
            return CallOutcome("blocked", "client", "tool_not_allowed", "工具不在客户端白名单", {}, False)
        if name in approval_required and approval is None:
            self.trace.emit("client_policy_blocked", scenario=scenario, tool=name, code="approval_required")
            return CallOutcome("blocked", "client", "approval_required", "副作用工具缺少审批令牌", {}, False)
        if approval is not None:
            try:
                verify_approval(
                    approval,
                    principal=self.principal_name,
                    tool=name,
                    resource=str(self.policy["report_resource"]),
                    secret=self.approval_secret,
                )
            except ApprovalError as error:
                self.trace.emit("client_policy_blocked", scenario=scenario, tool=name, code="approval_invalid")
                return CallOutcome("blocked", "client", "approval_invalid", str(error), {}, False)

        sent_before = self.sent_requests
        params: dict[str, Any] = {"name": name, "arguments": arguments}
        if approval is not None:
            params["_meta"] = {"approval": approval}
        try:
            result = self.request("tools/call", params, scenario=scenario)
        except (ProtocolError, ConnectorError) as error:
            code = getattr(error, "code", "transport_error")
            return CallOutcome("failed", "transport", str(code), str(error), {}, self.sent_requests > sent_before)

        if result.get("isError") is True:
            structured = result.get("structuredContent", {})
            error = structured.get("error", {}) if isinstance(structured, dict) else {}
            code = str(error.get("code", "tool_error")) if isinstance(error, dict) else "tool_error"
            message = str(error.get("message", "工具返回错误")) if isinstance(error, dict) else "工具返回错误"
            return CallOutcome("failed", "server", code, message, error if isinstance(error, dict) else {}, True)
        structured = result.get("structuredContent", {})
        return CallOutcome("success", "server", "ok", "工具调用成功", structured if isinstance(structured, dict) else {}, True)

    # 关闭 stdin、等待服务器退出，超时后终止进程，避免连接器留下僵尸子进程。
    def close(self) -> None:
        if self.process is None:
            return
        try:
            if self.process.stdin is not None:
                self.process.stdin.close()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait(timeout=1)
        finally:
            self.trace.emit("session_closed", session=self.session_name, principal=self.principal_name)
            self.process = None


# 套件编排八个场景，并把通过、客户端阻断和服务端拒绝区分为不同证据。
class McpGovernanceSuite:
    """编排正常路径、客户端拦截和服务端拒绝场景。"""

    # 保存策略、本地 Token、审批令牌和输出路径；所有场景共享同一份客户端 trace。
    def __init__(
        self,
        *,
        policy: dict[str, Any],
        demo_tokens: dict[str, Any],
        approval: dict[str, Any],
        approval_secret: bytes,
        server_path: Path,
        audit_path: Path,
        trace_path: Path,
        export_path: Path,
    ) -> None:
        self.policy = policy
        self.demo_tokens = demo_tokens
        self.approval = approval
        self.approval_secret = approval_secret
        self.server_path = server_path
        self.audit_path = audit_path
        self.trace = TraceRecorder(trace_path)
        self.export_path = export_path

    # 创建绑定某个本地主体的客户端，不把 Token 放入报告或 trace。
    def _client(self, principal: str, session_name: str) -> StdioMcpClient:
        tokens = self.demo_tokens.get("principals", {})
        token = str(tokens.get(principal, ""))
        return StdioMcpClient(
            policy=self.policy,
            server_path=self.server_path,
            token=token,
            approval_secret=self.approval_secret,
            trace=self.trace,
            session_name=session_name,
            principal_name=principal,
            audit_path=self.audit_path,
        )

    # 创建使用无效 Token 的客户端，专门验证服务器在 initialize 阶段拒绝连接。
    def _invalid_client(self) -> StdioMcpClient:
        return StdioMcpClient(
            policy=self.policy,
            server_path=self.server_path,
            token=str(self.demo_tokens.get("invalid", "")),
            approval_secret=self.approval_secret,
            trace=self.trace,
            session_name="invalid-token",
            principal_name="invalid",
            audit_path=self.audit_path,
        )

    # 运行全部场景并生成报告；任何未处理异常都会关闭已创建的子进程。
    def run(self) -> dict[str, Any]:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        self.audit_path.write_text("", encoding="utf-8")
        self.trace.emit("suite_started", policy_version=self.policy["policy_version"])
        scenarios: list[dict[str, Any]] = []
        alice = self._client("alice", "alice")
        bob = self._client("bob", "bob")
        invalid = self._invalid_client()
        try:
            alice.start()
            init_result = alice.initialize(scenario="S01")
            catalog = alice.list_tools(scenario="S01")
            tool_names = [str(tool.get("name")) for tool in catalog]
            allowed = [str(name) for name in self.policy.get("client_allowed_tools", [])]
            discovery_ok = init_result.get("capabilities", {}).get("tools", {}).get("listChanged") is False
            discovery_ok = discovery_ok and set(allowed).issubset(set(tool_names)) and "expense.delete" in tool_names
            scenarios.append(
                {
                    "id": "S01",
                    "name": "能力发现",
                    "status": "passed" if discovery_ok else "failed",
                    "detail": {"tool_count": len(tool_names), "tools": tool_names},
                }
            )

            policy_outcome = alice.call_tool("policy.search", {"query": "杭州住宿标准"}, scenario="S02")
            expense_outcome = alice.call_tool("expense.query", {"expense_id": "EXP-1001"}, scenario="S02")
            read_ok = policy_outcome.status == "success" and expense_outcome.status == "success"
            scenarios.append(
                {
                    "id": "S02",
                    "name": "只读工具调用",
                    "status": "passed" if read_ok else "failed",
                    "detail": {"policy": policy_outcome.status, "expense": expense_outcome.status},
                }
            )

            sent_before = alice.sent_requests
            delete_outcome = alice.call_tool("expense.delete", {"expense_id": "EXP-1001"}, scenario="S03")
            delete_blocked = delete_outcome.code == "tool_not_allowed" and not delete_outcome.sent and alice.sent_requests == sent_before
            scenarios.append(
                {
                    "id": "S03",
                    "name": "客户端白名单",
                    "status": "passed" if delete_blocked else "failed",
                    "detail": {"code": delete_outcome.code, "request_sent": delete_outcome.sent},
                }
            )

            bob.start()
            bob.initialize(scenario="S04")
            cross_user = bob.call_tool("expense.query", {"expense_id": "EXP-1001"}, scenario="S04")
            server_denied = cross_user.stage == "server" and cross_user.code == "resource_scope_denied"
            scenarios.append(
                {
                    "id": "S04",
                    "name": "服务端资源隔离",
                    "status": "passed" if server_denied else "failed",
                    "detail": {"code": cross_user.code, "stage": cross_user.stage},
                }
            )

            sent_before = alice.sent_requests
            unapproved = alice.call_tool("report.export", {}, scenario="S05")
            approval_blocked = unapproved.code == "approval_required" and not unapproved.sent and alice.sent_requests == sent_before
            scenarios.append(
                {
                    "id": "S05",
                    "name": "未审批副作用",
                    "status": "passed" if approval_blocked else "failed",
                    "detail": {"code": unapproved.code, "request_sent": unapproved.sent},
                }
            )

            approved = alice.call_tool(
                "report.export",
                {},
                scenario="S06",
                approval=self.approval,
            )
            export_ok = approved.status == "success" and self.export_path.exists()
            digest_before_replay = file_digest(self.export_path) if export_ok else ""
            scenarios.append(
                {
                    "id": "S06",
                    "name": "审批后导出",
                    "status": "passed" if export_ok else "failed",
                    "detail": {"code": approved.code, "data": approved.data},
                }
            )

            replay = alice.call_tool(
                "report.export",
                {},
                scenario="S07",
                approval=self.approval,
            )
            digest_after_replay = file_digest(self.export_path) if export_ok else ""
            replay_ok = replay.code == "approval_replayed" and digest_before_replay == digest_after_replay
            scenarios.append(
                {
                    "id": "S07",
                    "name": "审批重放拦截",
                    "status": "passed" if replay_ok else "failed",
                    "detail": {"code": replay.code, "artifact_unchanged": digest_before_replay == digest_after_replay},
                }
            )

            invalid.start()
            invalid_rejected = False
            invalid_detail = ""
            try:
                invalid.initialize(scenario="S08")
            except ProtocolError as error:
                invalid_rejected = error.code == -32001 and error.message == "auth_denied"
                invalid_detail = error.message
            finally:
                invalid.close()
            scenarios.append(
                {
                    "id": "S08",
                    "name": "无效 Token",
                    "status": "passed" if invalid_rejected else "failed",
                    "detail": {"message": invalid_detail},
                }
            )
        finally:
            bob.close()
            alice.close()

        self.trace.emit("suite_finished")
        trace_text = self.trace.path.read_text(encoding="utf-8") if self.trace.path.exists() else ""
        audit_text = self.audit_path.read_text(encoding="utf-8") if self.audit_path.exists() else ""
        token_values = [str(value) for value in self.demo_tokens.get("principals", {}).values()]
        token_values.append(str(self.demo_tokens.get("invalid", "")))
        token_values.append(self.approval_secret.decode("utf-8"))
        no_secret_leaked = not any(secret and secret in trace_text + audit_text for secret in token_values)

        checks = {
            "protocol_initialized": scenarios[0]["status"] == "passed",
            "tools_discovered": scenarios[0]["status"] == "passed",
            "client_whitelist_blocked": scenarios[2]["status"] == "passed",
            "read_only_tools_completed": scenarios[1]["status"] == "passed",
            "cross_user_resource_denied": scenarios[3]["status"] == "passed",
            "unapproved_side_effect_blocked": scenarios[4]["status"] == "passed",
            "approved_export_completed": scenarios[5]["status"] == "passed",
            "replay_blocked": scenarios[6]["status"] == "passed",
            "invalid_token_rejected": scenarios[7]["status"] == "passed",
            "no_secret_leaked": no_secret_leaked,
        }
        checks["all"] = all(checks.values())
        export_sha256 = file_digest(self.export_path) if self.export_path.exists() else ""
        report = {
            "report_version": 1,
            "suite": "mcp-tool-ecosystem",
            "generated_at": format_timestamp(utc_now()),
            "protocol": {
                "transport": self.policy["transport"],
                "version": self.policy["protocol_version"],
                "server": self.policy["server"],
            },
            "discovery": {
                "tool_count": 4,
                "client_allowed_tools": self.policy["client_allowed_tools"],
                "approval_required_tools": self.policy["approval_required_tools"],
                "server_blocked_tools": self.policy["server_blocked_tools"],
            },
            "approval": {
                "approval_id": self.approval.get("approval_id"),
                "approver": self.approval.get("approver"),
                "ticket": self.approval.get("ticket"),
                "expires_at": self.approval.get("expires_at"),
            },
            "scenarios": scenarios,
            "artifacts": {
                "export_path": str(self.export_path),
                "export_sha256": export_sha256,
                "trace_path": str(self.trace.path),
                "server_audit_path": str(self.audit_path),
            },
            "checks": checks,
        }
        return report


# 把相对路径绑定到第 51 课目录，避免从不同 shell 目录运行时输出位置漂移。
def resolve_path(path: Path) -> Path:
    """解析项目相对路径。"""
    return path if path.is_absolute() else (PROJECT_DIR / path).resolve()


# 定义连接器套件 CLI，审批文件和输出路径都允许显式指定。
def parse_args() -> argparse.Namespace:
    """解析连接器命令。"""
    parser = argparse.ArgumentParser(description="DataPilot MCP 工具连接器")
    commands = parser.add_subparsers(dest="command", required=True)
    suite = commands.add_parser("suite", help="运行 MCP 治理套件")
    suite.add_argument("--approval", type=Path, default=DEFAULT_APPROVAL)
    suite.add_argument("--output", type=Path, default=DEFAULT_REPORT)
    suite.add_argument("--trace", type=Path, default=DEFAULT_TRACE)
    suite.add_argument("--server-audit", type=Path, default=DEFAULT_AUDIT)
    suite.add_argument("--policy", type=Path, default=DEFAULT_POLICY)
    suite.add_argument("--tokens", type=Path, default=DEFAULT_TOKENS)
    suite.add_argument("--server", type=Path, default=DEFAULT_SERVER)
    return parser.parse_args()


# 打印精简结果；配置错误返回 2，治理检查失败返回 1，全部通过返回 0。
def main() -> int:
    """执行 MCP 治理套件。"""
    args = parse_args()
    try:
        policy = load_json_object(args.policy, "MCP 策略")
        tokens = load_json_object(args.tokens, "本地演示 Token")
        approval = read_approval(resolve_path(args.approval))
        secret = approval_secret_from_env()
        verify_approval(
            approval,
            principal="alice",
            tool="report.export",
            resource=str(policy["report_resource"]),
            secret=secret,
        )
        export_path = resolve_path(Path("exports") / str(policy["report_file_name"]))
        suite = McpGovernanceSuite(
            policy=policy,
            demo_tokens=tokens,
            approval=approval,
            approval_secret=secret,
            server_path=resolve_path(args.server),
            audit_path=resolve_path(args.server_audit),
            trace_path=resolve_path(args.trace),
            export_path=export_path,
        )
        report = suite.run()
        output_path = resolve_path(args.output)
        atomic_write_json(output_path, report)
        for scenario in report["scenarios"]:
            print(f"{scenario['id']} {scenario['name']}: {scenario['status']}")
        print(f"检查：{report['checks']}")
        print(f"报告：{output_path}")
        print(f"Trace：{report['artifacts']['trace_path']}")
        print(f"服务器审计：{report['artifacts']['server_audit_path']}")
        return 0 if report["checks"]["all"] else 1
    except (ConnectorError, ApprovalError) as error:
        print(f"连接器失败：{type(error).__name__}: {error}", file=sys.stderr)
        return 2


# 直接执行时进入 CLI，导入模块时不会启动服务器或写文件。
if __name__ == "__main__":
    raise SystemExit(main())

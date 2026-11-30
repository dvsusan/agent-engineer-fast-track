"""DataPilot 财务 MCP 服务器的 stdio 教学实现。

服务器通过标准输入输出收发换行分隔的 JSON-RPC 2.0 消息，实现 MCP 的
`initialize`、`tools/list` 和 `tools/call` 最小子集。它不连接真实财务系统，
但把三个关键边界放在服务端执行：Token 鉴权、Scope 校验和副作用审批验签。

这是教学用的协议子集，不是完整 MCP SDK。生产环境应使用官方 SDK 或企业网关，
并通过 OAuth、mTLS、远端传输、持久化 nonce 账本和集中审计补齐安全能力。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from mcp_approval import ApprovalError, APPROVAL_SECRET_ENV, verify_approval


PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_POLICY = PROJECT_DIR / "mcp-policy.json"
DEFAULT_AUTH = PROJECT_DIR / "auth-tokens.json"
DEFAULT_EXPENSES = PROJECT_DIR / "expenses.json"
DEFAULT_AUDIT = PROJECT_DIR / "mcp-server-audit.jsonl"
DEFAULT_EXPORT_DIR = PROJECT_DIR / "exports"
MIN_APPROVAL_SECRET_BYTES = 16


# 服务器配置、数据文件或审计文件不可用时抛出，启动阶段直接返回退出码 2。
class ServerConfigurationError(RuntimeError):
    """MCP 服务器配置错误。"""


# 保存通过 Token 解析出的调用主体，后续 Scope 检查只使用这个可信对象。
@dataclass(frozen=True)
class Principal:
    """已认证的 MCP 调用主体。"""

    principal_id: str
    display_name: str
    scopes: frozenset[str]


# 统一生成秒级 UTC 时间字符串，保证审计记录和审批过期判断口径一致。
def utc_now_text() -> str:
    """返回 UTC ISO 8601 时间。"""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# 读取并校验 JSON 对象，防止数组或标量进入后续业务逻辑。
def load_json_object(path: Path, label: str) -> dict[str, Any]:
    """读取 JSON 对象文件。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ServerConfigurationError(f"无法读取{label}：{path}") from error
    except json.JSONDecodeError as error:
        raise ServerConfigurationError(f"{label}不是合法 JSON：{error}") from error
    if not isinstance(payload, dict):
        raise ServerConfigurationError(f"{label}根节点必须是对象")
    return payload


# 对 Token 做 SHA-256 哈希，服务器配置只保存摘要，不保存可直接使用的明文 Token。
def token_digest(token: str) -> str:
    """计算本地演示 Token 的摘要。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# 以临时文件加原子替换写 JSON，避免服务崩溃时留下半截财务报告。
def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子写入 JSON 文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(path)


# 定义服务器对外暴露的完整工具目录；白名单和风险提示只是声明，真正执行仍要逐层检查。
def build_tool_catalog() -> list[dict[str, Any]]:
    """返回 MCP tools/list 的工具描述。"""
    return [
        {
            "name": "policy.search",
            "description": "查询 DataPilot 差旅报销政策。只读，不修改任何数据。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 200}
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
            "_meta": {"risk": "low", "side_effect": False},
        },
        {
            "name": "expense.query",
            "description": "按费用单号查询本人可见的差旅费用。只读。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "expense_id": {"type": "string", "pattern": "^EXP-[0-9]{4}$"}
                },
                "required": ["expense_id"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
            "_meta": {"risk": "medium", "side_effect": False},
        },
        {
            "name": "report.export",
            "description": "导出本人费用审核报告。会写文件，必须提供人工审批令牌。",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
            "_meta": {"risk": "high", "side_effect": True},
        },
        {
            "name": "expense.delete",
            "description": "删除费用单。演示用的高危工具，服务器和客户端都应拒绝。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "expense_id": {"type": "string", "pattern": "^EXP-[0-9]{4}$"}
                },
                "required": ["expense_id"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True},
            "_meta": {"risk": "critical", "side_effect": True},
        },
    ]


# 生成符合 JSON-RPC 2.0 的错误响应；认证和协议错误通过这条路径返回。
def rpc_error(
    request_id: Any,
    code: int,
    message: str,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造 JSON-RPC 错误响应。"""
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


# 工具业务拒绝使用 MCP 工具结果的 isError，而不是伪装成成功文本。
def tool_error(code: str, message: str, **details: Any) -> dict[str, Any]:
    """构造 isError=true 的工具结果。"""
    structured = {"error": {"code": code, "message": message, **details}}
    return {
        "content": [{"type": "text", "text": message}],
        "structuredContent": structured,
        "isError": True,
    }


# 把结构化业务数据同时放进 text 和 structuredContent，兼容只读文本的客户端。
def tool_success(structured: dict[str, Any]) -> dict[str, Any]:
    """构造成功工具结果。"""
    return {
        "content": [
            {"type": "text", "text": json.dumps(structured, ensure_ascii=False)}
        ],
        "structuredContent": structured,
        "isError": False,
    }


# 服务器对象持有可信认证主体、工具目录、审批密钥和一次性 nonce 账本。
class McpStdioServer:
    """实现 MCP stdio JSON-RPC 子集和财务工具治理。"""

    # 初始化策略、数据、认证主体和审计路径；任何配置文件错误都在启动时暴露。
    def __init__(
        self,
        *,
        policy: dict[str, Any],
        auth: dict[str, Any],
        expenses: dict[str, Any],
        auth_token: str,
        approval_secret: bytes,
        export_dir: Path,
        audit_path: Path,
    ) -> None:
        self.policy = policy
        self.auth = auth
        self.expenses = expenses.get("expenses", {})
        self.approval_secret = approval_secret
        self.export_dir = export_dir
        self.audit_path = audit_path
        self.tools = {tool["name"]: tool for tool in build_tool_catalog()}
        self.used_nonces: set[str] = set()
        self.principal = self._authenticate(auth_token)

    # 通过常量时间比较 Token 摘要，避免认证过程泄露时序信息。
    def _authenticate(self, token: str) -> Principal | None:
        digest = token_digest(token)
        for principal_id, record in self.auth.get("principals", {}).items():
            expected = str(record.get("token_sha256", ""))
            if hmac.compare_digest(digest, expected):
                return Principal(
                    principal_id=principal_id,
                    display_name=str(record.get("display_name", principal_id)),
                    scopes=frozenset(str(scope) for scope in record.get("scopes", [])),
                )
        return None

    # 审计文件是副作用执行前必须可写的外部条件；写失败时请求会失败而不是静默跳过。
    def audit(self, event: str, **fields: Any) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": utc_now_text(),
            "event": event,
            "principal": self.principal.principal_id if self.principal else None,
            **fields,
        }
        try:
            with self.audit_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                stream.flush()
        except OSError as error:
            raise ServerConfigurationError("服务器审计文件不可写") from error

    # 处理一条 JSON-RPC 消息；通知没有 id，因此不写响应。
    def handle_message(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return rpc_error(None, -32600, "invalid_request")
        method = message.get("method")
        request_id = message.get("id")
        if not isinstance(method, str):
            return rpc_error(request_id, -32600, "invalid_request")
        if request_id is None:
            self.audit("notification_received", method=method)
            return None

        try:
            if method == "initialize":
                return self._handle_initialize(request_id, message.get("params", {}))
            if method == "ping":
                if self.principal is None:
                    return rpc_error(request_id, -32001, "auth_denied")
                return {"jsonrpc": "2.0", "id": request_id, "result": {}}
            if method == "tools/list":
                if self.principal is None:
                    return rpc_error(request_id, -32001, "auth_denied")
                return self._handle_tools_list(request_id)
            if method == "tools/call":
                if self.principal is None:
                    return rpc_error(request_id, -32001, "auth_denied")
                return self._handle_tools_call(request_id, message.get("params", {}))
            return rpc_error(request_id, -32601, "method_not_found", {"method": method})
        except ServerConfigurationError:
            raise
        except Exception as error:  # 防止未处理异常破坏 stdio 消息边界，同时保留服务端日志。
            print(f"MCP 服务器内部错误：{type(error).__name__}: {error}", file=sys.stderr)
            return rpc_error(request_id, -32603, "internal_error")

    # 认证通过后才允许初始化；客户端协议版本不匹配时返回可诊断错误。
    def _handle_initialize(self, request_id: Any, params: Any) -> dict[str, Any]:
        if self.principal is None:
            self.audit("auth_denied", method="initialize")
            return rpc_error(request_id, -32001, "auth_denied")
        if not isinstance(params, dict):
            return rpc_error(request_id, -32602, "invalid_params")
        requested = str(params.get("protocolVersion", ""))
        supported = str(self.policy["protocol_version"])
        if requested != supported:
            return rpc_error(
                request_id,
                -32602,
                "unsupported_protocol_version",
                {"requested": requested, "supported": supported},
            )
        self.audit("session_initialized", protocol_version=supported)
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": supported,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": self.policy["server"],
            },
        }

    # 返回完整工具目录，客户端仍需按自己的白名单筛选，不能把 annotations 当授权。
    def _handle_tools_list(self, request_id: Any) -> dict[str, Any]:
        self.audit("tools_listed", tool_count=len(self.tools))
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"tools": list(self.tools.values())},
        }

    # 工具调用依次经过工具存在性、服务端阻断列表、Scope 和审批校验。
    def _handle_tools_call(self, request_id: Any, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": request_id, "result": tool_error("invalid_params", "params 必须是对象")}
        name = params.get("name")
        arguments = params.get("arguments", {})
        meta = params.get("_meta", {})
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return {"jsonrpc": "2.0", "id": request_id, "result": tool_error("invalid_params", "工具名和参数格式非法")}
        if not isinstance(meta, dict):
            return {"jsonrpc": "2.0", "id": request_id, "result": tool_error("invalid_params", "_meta 必须是对象")}
        if name not in self.tools:
            self.audit("tool_rejected", tool=name, code="tool_not_found")
            return {"jsonrpc": "2.0", "id": request_id, "result": tool_error("tool_not_found", "工具不存在")}

        if name in self.policy.get("server_blocked_tools", []):
            self.audit("tool_rejected", tool=name, code="tool_not_enabled")
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": tool_error("tool_not_enabled", "服务端已阻断该工具"),
            }

        scope = self.policy.get("tool_scopes", {}).get(name)
        if not isinstance(scope, str) or scope not in (self.principal.scopes if self.principal else ()):
            self.audit("tool_rejected", tool=name, code="authorization_denied", required_scope=scope)
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": tool_error(
                    "authorization_denied",
                    "当前主体缺少工具所需 Scope",
                    required_scope=scope,
                ),
            }

        if name == "policy.search":
            return {"jsonrpc": "2.0", "id": request_id, "result": self._tool_policy_search(arguments)}
        if name == "expense.query":
            return {"jsonrpc": "2.0", "id": request_id, "result": self._tool_expense_query(arguments)}
        if name == "report.export":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": self._tool_report_export(arguments, meta),
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": tool_error("tool_not_enabled", "工具未实现")}

    # 只读政策检索使用固定本地数据，便于读者观察协议而不是外部接口差异。
    def _tool_policy_search(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > 200:
            return tool_error("invalid_arguments", "query 必须是 1 到 200 字符的字符串")
        if "住宿" in query:
            rule = "杭州等一线城市住宿标准为每晚 600 元，超标部分需要部门负责人审批。"
        elif "交通" in query:
            rule = "市内交通凭发票报销，单次超过 300 元需要填写事由。"
        else:
            rule = "差旅费用必须在发生后的 30 天内提交，并关联有效发票。"
        self.audit("tool_completed", tool="policy.search")
        return tool_success({"query": query, "rule": rule, "source": "DATAPILOT-POLICY-2026"})

    # 费用查询同时检查主体 Scope 和数据归属，防止同租户用户越权读取。
    def _tool_expense_query(self, arguments: dict[str, Any]) -> dict[str, Any]:
        expense_id = arguments.get("expense_id")
        if not isinstance(expense_id, str) or not expense_id.startswith("EXP-"):
            return tool_error("invalid_arguments", "expense_id 格式非法")
        record = self.expenses.get(expense_id)
        if not isinstance(record, dict):
            return tool_error("resource_not_found", "费用单不存在", expense_id=expense_id)
        owner = str(record.get("owner", ""))
        if self.principal is None or owner != self.principal.principal_id:
            self.audit("tool_rejected", tool="expense.query", code="resource_scope_denied", expense_id=expense_id)
            return tool_error("resource_scope_denied", "当前主体无权读取该费用单", expense_id=expense_id)
        self.audit("tool_completed", tool="expense.query", expense_id=expense_id)
        return tool_success({"expense": record, "viewer": self.principal.principal_id})

    # 导出前验证签名、绑定关系、过期时间和内存 nonce 账本，然后原子写入报告。
    def _tool_report_export(self, arguments: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
        if arguments:
            return tool_error("invalid_arguments", "report.export 不接受参数")
        approval = meta.get("approval")
        if not isinstance(approval, dict):
            self.audit("tool_rejected", tool="report.export", code="approval_required")
            return tool_error("approval_required", "report.export 需要人工审批令牌")

        try:
            verified = verify_approval(
                approval,
                principal=self.principal.principal_id if self.principal else "",
                tool="report.export",
                resource=str(self.policy["report_resource"]),
                secret=self.approval_secret,
            )
        except ApprovalError as error:
            self.audit("tool_rejected", tool="report.export", code="approval_invalid", reason=str(error))
            return tool_error("approval_invalid", "审批令牌无效", reason=str(error))

        nonce = str(verified["nonce"])
        if nonce in self.used_nonces:
            self.audit("tool_rejected", tool="report.export", code="approval_replayed", approval_id=verified["approval_id"])
            return tool_error("approval_replayed", "该审批令牌已经使用过", approval_id=verified["approval_id"])

        visible = {
            expense_id: record
            for expense_id, record in self.expenses.items()
            if isinstance(record, dict) and record.get("owner") == self.principal.principal_id
        }
        total = sum(Decimal(str(record["amount"])) for record in visible.values())
        report = {
            "report_id": str(self.policy["report_resource"]),
            "generated_at": utc_now_text(),
            "principal": self.principal.principal_id,
            "approval_id": verified["approval_id"],
            "approver": verified["approver"],
            "ticket": verified["ticket"],
            "expense_count": len(visible),
            "total": f"{total:.2f}",
            "expenses": visible,
        }
        export_path = self.export_dir / str(self.policy["report_file_name"])
        atomic_write_json(export_path, report)
        self.used_nonces.add(nonce)
        self.audit(
            "export_written",
            tool="report.export",
            approval_id=verified["approval_id"],
            path=str(export_path),
            expense_count=len(visible),
        )
        return tool_success(
            {
                "path": str(export_path),
                "approval_id": verified["approval_id"],
                "expense_count": len(visible),
                "total": report["total"],
            }
        )

    # 持续读取 stdin；协议响应只写 stdout，诊断日志和致命错误只写 stderr。
    def serve_forever(self) -> None:
        self.audit("server_started", transport=self.policy["transport"])
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                response = rpc_error(None, -32700, "parse_error")
            else:
                response = self.handle_message(message)
            if response is not None:
                sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
                sys.stdout.flush()
        self.audit("server_stopped")


# 定义服务器配置路径和审计文件位置，默认值保证从项目目录直接运行。
def parse_args() -> argparse.Namespace:
    """解析服务器启动参数。"""
    parser = argparse.ArgumentParser(description="DataPilot 财务 MCP stdio 服务器")
    parser.add_argument("--policy", type=Path, default=DEFAULT_POLICY)
    parser.add_argument("--auth", type=Path, default=DEFAULT_AUTH)
    parser.add_argument("--expenses", type=Path, default=DEFAULT_EXPENSES)
    parser.add_argument("--export-dir", type=Path, default=DEFAULT_EXPORT_DIR)
    parser.add_argument("--audit", type=Path, default=None)
    return parser.parse_args()


# 启动服务器；缺少 Token 时仍可启动并返回 auth_denied，缺少签名密钥则直接配置失败。
def main() -> int:
    """加载配置并运行 stdio 服务器。"""
    args = parse_args()
    try:
        policy = load_json_object(args.policy, "MCP 策略")
        auth = load_json_object(args.auth, "Token 配置")
        expenses = load_json_object(args.expenses, "费用数据")
        secret = os.environ.get(APPROVAL_SECRET_ENV, "").encode("utf-8")
        if len(secret) < MIN_APPROVAL_SECRET_BYTES:
            raise ServerConfigurationError(
                f"环境变量 {APPROVAL_SECRET_ENV} 缺失或短于 {MIN_APPROVAL_SECRET_BYTES} 字节"
            )
        audit_path = args.audit or Path(os.environ.get("MCP_AUDIT_PATH", str(DEFAULT_AUDIT)))
        server = McpStdioServer(
            policy=policy,
            auth=auth,
            expenses=expenses,
            auth_token=os.environ.get("MCP_AUTH_TOKEN", ""),
            approval_secret=secret,
            export_dir=args.export_dir.resolve(),
            audit_path=audit_path.resolve(),
        )
        server.serve_forever()
        return 0
    except ServerConfigurationError as error:
        print(f"MCP 服务器配置失败：{error}", file=sys.stderr)
        return 2


# 直接执行时启动 stdio 循环，导入模块时仅暴露类与函数。
if __name__ == "__main__":
    raise SystemExit(main())

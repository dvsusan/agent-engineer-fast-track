"""MCP 副作用审批令牌的签发与校验。

审批令牌把“谁批准了哪个主体，对哪个资源执行哪个工具”绑定成一个可签名对象。
客户端只能携带令牌，不能自行声称已经批准；服务端会用共享密钥重新验签，并检查
主体、工具、资源和过期时间。生产环境应把签发逻辑放在独立审批服务中，密钥存放在
KMS 或密钥管理系统里，不能和 Agent 进程共享硬编码值。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


APPROVAL_SECRET_ENV = "MCP_APPROVAL_SECRET"
MIN_SECRET_BYTES = 16


# 审批令牌缺失、格式错误、签名不匹配或已经过期时抛出。
class ApprovalError(RuntimeError):
    """审批校验失败。"""


# 从环境变量读取签名密钥，避免把真实密钥写进源码、JSON 或教程。
def approval_secret_from_env() -> bytes:
    """读取并校验审批签名密钥。"""
    secret = os.environ.get(APPROVAL_SECRET_ENV, "").encode("utf-8")
    if len(secret) < MIN_SECRET_BYTES:
        raise ApprovalError(
            f"环境变量 {APPROVAL_SECRET_ENV} 缺失或短于 {MIN_SECRET_BYTES} 字节"
        )
    return secret


# 统一使用 UTC，避免服务器、审批服务和开发者电脑处于不同时区时产生过期判断偏差。
def utc_now() -> datetime:
    """返回当前 UTC 时间。"""
    return datetime.now(UTC)


# 令牌中的时间只保留秒，既方便阅读，也避免微秒精度在不同调用方之间产生差异。
def format_timestamp(value: datetime) -> str:
    """把时间格式化为 UTC ISO 8601 字符串。"""
    normalized = value.astimezone(UTC).replace(microsecond=0)
    return normalized.isoformat().replace("+00:00", "Z")


# 解析令牌时间时必须要求带时区；无时区字符串会让过期判断变得不可预测。
def parse_timestamp(value: str) -> datetime:
    """解析带时区的 ISO 8601 时间。"""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as error:
        raise ApprovalError(f"审批时间格式非法：{value!r}") from error
    if parsed.tzinfo is None:
        raise ApprovalError("审批时间必须包含时区")
    return parsed.astimezone(UTC)


# 对字段排序并使用稳定分隔符，保证签发给服务端时得到完全相同的字节串。
def canonical_payload(approval: dict[str, Any]) -> bytes:
    """生成不含签名的确定性审批载荷。"""
    unsigned = {key: value for key, value in approval.items() if key != "signature"}
    return json.dumps(
        unsigned,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


# 用 HMAC-SHA256 生成签名；它能发现篡改，但不能替代 TLS 或密钥轮换。
def sign_payload(approval: dict[str, Any], secret: bytes) -> str:
    """计算审批载荷签名。"""
    return hmac.new(secret, canonical_payload(approval), hashlib.sha256).hexdigest()


# 签发新的审批令牌；nonce 让同一个批准动作在一次服务端会话内只能使用一次。
def issue_approval(
    *,
    principal: str,
    tool: str,
    resource: str,
    approver: str,
    ticket: str,
    ttl_seconds: int,
    secret: bytes | None = None,
) -> dict[str, Any]:
    """签发绑定主体、工具和资源的审批令牌。"""
    if not all(isinstance(value, str) and value.strip() for value in (principal, tool, resource, approver, ticket)):
        raise ApprovalError("审批主体、工具、资源、批准人和工单都不能为空")
    if ttl_seconds < 1 or ttl_seconds > 7 * 24 * 3600:
        raise ApprovalError("审批有效期必须在 1 秒到 7 天之间")

    signing_secret = secret or approval_secret_from_env()
    issued_at = utc_now()
    approval: dict[str, Any] = {
        "approval_id": f"APR-51-{secrets.token_hex(3).upper()}",
        "approver": approver,
        "ticket": ticket,
        "principal": principal,
        "tool": tool,
        "resource": resource,
        "issued_at": format_timestamp(issued_at),
        "expires_at": format_timestamp(issued_at + timedelta(seconds=ttl_seconds)),
        "nonce": secrets.token_hex(12),
    }
    approval["signature"] = sign_payload(approval, signing_secret)
    return approval


# 服务端和客户端都调用同一套校验；服务端校验才是最终信任边界。
def verify_approval(
    approval: dict[str, Any],
    *,
    principal: str,
    tool: str,
    resource: str,
    secret: bytes | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """校验审批签名、绑定关系、时间和 nonce 格式。"""
    if not isinstance(approval, dict):
        raise ApprovalError("审批令牌必须是 JSON 对象")

    required = {
        "approval_id",
        "approver",
        "ticket",
        "principal",
        "tool",
        "resource",
        "issued_at",
        "expires_at",
        "nonce",
        "signature",
    }
    missing = sorted(required - approval.keys())
    if missing:
        raise ApprovalError(f"审批令牌缺少字段：{', '.join(missing)}")
    if approval["principal"] != principal:
        raise ApprovalError("审批主体与当前调用主体不一致")
    if approval["tool"] != tool:
        raise ApprovalError("审批工具与当前工具不一致")
    if approval["resource"] != resource:
        raise ApprovalError("审批资源与当前资源不一致")
    if not isinstance(approval["nonce"], str) or len(approval["nonce"]) < 16:
        raise ApprovalError("审批 nonce 长度不足")

    current_time = now or utc_now()
    issued_at = parse_timestamp(str(approval["issued_at"]))
    expires_at = parse_timestamp(str(approval["expires_at"]))
    if issued_at > current_time + timedelta(seconds=60):
        raise ApprovalError("审批签发时间晚于当前时间")
    if current_time >= expires_at:
        raise ApprovalError("审批已经过期")
    if expires_at <= issued_at:
        raise ApprovalError("审批过期时间必须晚于签发时间")

    signing_secret = secret or approval_secret_from_env()
    expected = sign_payload(approval, signing_secret)
    if not isinstance(approval["signature"], str):
        raise ApprovalError("审批签名格式非法")
    if not hmac.compare_digest(expected, approval["signature"]):
        raise ApprovalError("审批签名不匹配")
    return approval


# 以原子方式写入审批文件，防止读者看到只写了一半的令牌。
def write_approval(path: Path, approval: dict[str, Any]) -> None:
    """把审批令牌写入 JSON 文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(approval, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(path)


# 读取审批文件并拒绝数组、字符串等非对象结构。
def read_approval(path: Path) -> dict[str, Any]:
    """读取审批令牌文件。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ApprovalError(f"无法读取审批文件：{path}") from error
    except json.JSONDecodeError as error:
        raise ApprovalError(f"审批文件不是合法 JSON：{error}") from error
    if not isinstance(payload, dict):
        raise ApprovalError("审批文件根节点必须是对象")
    return payload


# 定义审批签发和校验两个 CLI 子命令。
def parse_args() -> argparse.Namespace:
    """解析审批服务命令。"""
    parser = argparse.ArgumentParser(description="MCP 审批令牌工具")
    commands = parser.add_subparsers(dest="command", required=True)

    issue = commands.add_parser("issue", help="签发审批令牌")
    issue.add_argument("--principal", required=True)
    issue.add_argument("--tool", required=True)
    issue.add_argument("--resource", required=True)
    issue.add_argument("--approver", required=True)
    issue.add_argument("--ticket", required=True)
    issue.add_argument("--ttl-seconds", type=int, default=86400)
    issue.add_argument("--output", type=Path, required=True)

    verify = commands.add_parser("verify", help="校验审批令牌")
    verify.add_argument("--approval", type=Path, required=True)
    verify.add_argument("--principal", required=True)
    verify.add_argument("--tool", required=True)
    verify.add_argument("--resource", required=True)
    return parser.parse_args()


# CLI 成功返回 0，审批错误返回 2；不要把异常堆栈当成正常业务输出。
def main() -> int:
    """执行审批 CLI。"""
    args = parse_args()
    try:
        if args.command == "issue":
            approval = issue_approval(
                principal=args.principal,
                tool=args.tool,
                resource=args.resource,
                approver=args.approver,
                ticket=args.ticket,
                ttl_seconds=args.ttl_seconds,
            )
            write_approval(args.output, approval)
            print(f"审批令牌：{args.output}")
            print(f"审批编号：{approval['approval_id']}")
            print(f"过期时间：{approval['expires_at']}")
            return 0

        approval = read_approval(args.approval)
        verify_approval(
            approval,
            principal=args.principal,
            tool=args.tool,
            resource=args.resource,
        )
        print(f"审批校验通过：{approval['approval_id']}")
        return 0
    except ApprovalError as error:
        print(f"审批失败：{error}", file=sys.stderr)
        return 2


# 直接执行时进入 CLI，被其他模块导入时不会产生副作用。
if __name__ == "__main__":
    raise SystemExit(main())

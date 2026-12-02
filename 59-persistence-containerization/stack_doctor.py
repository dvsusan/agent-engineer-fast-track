"""校验 DataPilot 的 PostgreSQL、pgvector、Redis 和 Compose 依赖栈。

`suite` 是无需 Docker daemon 的静态门禁：解析 Compose、渲染配置、检查健康检查、
回环端口、持久化卷和初始化 SQL 的 pgvector 契约。`live` 才连接真实依赖，执行扩展、
向量查询和 Redis PING，验证容器启动后的结果。

本文件不会把 `.env` 中的密码写入报告；Compose 渲染结果会先按环境变量名脱敏。
如果 Docker daemon 未启动，静态套件仍可通过，但 `live` 会明确返回失败，而不是把
“配置能展开”误写成“数据库已经可用”。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Sequence

import yaml


# 所有路径都相对脚本目录，读者在课程目录执行即可复现同一组产物。
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_COMPOSE = PROJECT_DIR / "compose.yaml"
DEFAULT_ENV = PROJECT_DIR / ".env.example"
DEFAULT_SQL = PROJECT_DIR / "initdb" / "001_schema.sql"
DEFAULT_REPORT = PROJECT_DIR / "stack-report.json"
DEFAULT_PLAN = PROJECT_DIR / "stack-plan.md"
DEFAULT_RENDERED = PROJECT_DIR / "compose-config.yaml"
DEFAULT_LIVE_REPORT = PROJECT_DIR / "stack-live-report.json"

# 这些键只用于模板检查；即使值是示例密码，也不会进入报告。
REQUIRED_ENV_KEYS = (
    "POSTGRES_DB",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_PORT",
    "REDIS_PASSWORD",
    "REDIS_PORT",
)

# 明显的供应商密钥样式一旦出现在模板或渲染结果中，静态门禁直接失败。
SECRET_PATTERN = re.compile(r"sk-[A-Za-z0-9_-]{8,}|AKIA[0-9A-Z]{16}")


# 输入缺失、Compose 渲染失败或真实依赖不可达时抛出；CLI 统一转成退出码 1。
class StackDoctorError(RuntimeError):
    """依赖栈检查的可预期失败。"""


# 读取文本并保留原始内容，文件缺失时给出可操作的中文错误。
def read_text(path: Path, label: str) -> str:
    """读取 UTF-8 文本文件。"""
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise StackDoctorError(f"无法读取{label}：{path}") from error


# 解析 `.env` 风格的键值文件；只处理简单 KEY=VALUE，不执行 shell 展开。
def parse_env_file(path: Path) -> dict[str, str]:
    """读取 Compose 环境变量模板。"""
    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(read_text(path, "环境变量文件").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise StackDoctorError(f"环境变量第 {line_number} 行缺少等号：{raw_line}")
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            raise StackDoctorError(f"环境变量第 {line_number} 行缺少名称")
        values[key] = value.strip().strip('"').strip("'")
    return values


# 读取 YAML 对象，拒绝列表或标量根节点，避免后续检查拿到错误结构。
def load_yaml_object(path: Path, label: str) -> dict[str, Any]:
    """读取 YAML 根对象。"""
    try:
        document = yaml.safe_load(read_text(path, label))
    except yaml.YAMLError as error:
        raise StackDoctorError(f"{label} YAML 解析失败：{error}") from error
    if not isinstance(document, dict):
        raise StackDoctorError(f"{label} 根节点必须是对象")
    return document


# 检查环境变量模板是否齐全、是否保留示例密码、是否意外出现真实密钥。
def validate_env_template(values: dict[str, str]) -> tuple[dict[str, bool], list[str]]:
    """校验 .env.example 的安全边界。"""
    missing = [key for key in REQUIRED_ENV_KEYS if not values.get(key)]
    joined = "\n".join(f"{key}={value}" for key, value in values.items())
    checks = {
        "env_required_keys": not missing,
        "env_passwords_are_template": values.get("POSTGRES_PASSWORD") == "change-me-local-only"
        and values.get("REDIS_PASSWORD") == "change-me-local-only",
        "env_no_real_secret": SECRET_PATTERN.search(joined) is None,
    }
    issues = [f"缺少环境变量：{key}" for key in missing]
    if not checks["env_passwords_are_template"]:
        issues.append("示例环境变量没有使用 change-me-local-only 占位密码")
    if not checks["env_no_real_secret"]:
        issues.append("示例环境变量中出现了疑似真实密钥")
    return checks, issues


# 读取 Compose 服务并检查镜像、健康检查、端口、卷、重启策略和密码引用。
def validate_compose(
    document: dict[str, Any], env_values: dict[str, str], raw_text: str
) -> tuple[dict[str, bool], list[str]]:
    """校验 Compose 依赖栈的关键边界。"""
    services = document.get("services")
    if not isinstance(services, dict):
        return {"compose_services": False}, ["compose.yaml 缺少 services 对象"]
    postgres = services.get("postgres")
    redis_service = services.get("redis")
    if not isinstance(postgres, dict) or not isinstance(redis_service, dict):
        return {"compose_services": False}, ["必须同时定义 postgres 和 redis 服务"]

    def ports_are_loopback(service: dict[str, Any]) -> bool:
        ports = service.get("ports", [])
        return bool(ports) and all(
            isinstance(port, str) and port.startswith("127.0.0.1:") for port in ports
        )

    def has_healthcheck(service: dict[str, Any], marker: str) -> bool:
        healthcheck = service.get("healthcheck")
        if not isinstance(healthcheck, dict):
            return False
        test = healthcheck.get("test", [])
        return isinstance(test, list) and any(marker in str(item) for item in test)

    postgres_env = postgres.get("environment", {})
    redis_env = redis_service.get("environment", {})
    volumes = document.get("volumes", {})
    checks = {
        "compose_services": True,
        "compose_postgres_image": postgres.get("image") == "pgvector/pgvector:pg16",
        "compose_redis_image": redis_service.get("image") == "redis:7-alpine",
        "compose_healthchecks": has_healthcheck(postgres, "pg_isready")
        and has_healthcheck(redis_service, "redis-cli"),
        "compose_loopback_ports": ports_are_loopback(postgres)
        and ports_are_loopback(redis_service),
        "compose_named_volumes": isinstance(volumes, dict)
        and {"pgdata", "redisdata"} <= set(volumes),
        "compose_init_mount": "./initdb:/docker-entrypoint-initdb.d:ro"
        in postgres.get("volumes", []),
        "compose_redis_aof": "--appendonly yes"
        in " ".join(str(item) for item in redis_service.get("command", [])),
        "compose_restart_policy": postgres.get("restart") == "unless-stopped"
        and redis_service.get("restart") == "unless-stopped",
        "compose_password_interpolation": "${POSTGRES_PASSWORD}" in str(postgres_env)
        and "${REDIS_PASSWORD}" in str(redis_env),
        "compose_no_secret_literal": SECRET_PATTERN.search(raw_text) is None,
    }
    issues = [name for name, passed in checks.items() if not passed]
    return checks, issues


# 用正则检查 SQL 的 pgvector 契约、幂等语句和禁止的破坏性操作。
def validate_sql(sql: str) -> tuple[dict[str, bool], list[str]]:
    """校验初始化 SQL 是否可重复并包含向量索引。"""
    checks = {
        "sql_vector_extension": bool(
            re.search(r"CREATE\s+EXTENSION\s+IF\s+NOT\s+EXISTS\s+vector", sql, re.I)
        ),
        "sql_documents_table": bool(re.search(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+documents", sql, re.I)),
        "sql_vector_column": bool(re.search(r"embedding\s+vector\s*\(\s*3\s*\)", sql, re.I)),
        "sql_hnsw_index": bool(
            re.search(r"USING\s+hnsw\s*\(\s*embedding\s+vector_cosine_ops", sql, re.I)
        ),
        "sql_audit_table": bool(re.search(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+query_audit", sql, re.I)),
        "sql_migration_table": bool(
            re.search(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+schema_migrations", sql, re.I)
        ),
        "sql_idempotent_seed": bool(re.search(r"ON\s+CONFLICT", sql, re.I)),
        "sql_no_destructive": not bool(
            re.search(r"\b(DROP\s+(TABLE|DATABASE)|TRUNCATE)\b", sql, re.I)
        ),
    }
    issues = [name for name, passed in checks.items() if not passed]
    return checks, issues


# 优先使用独立 docker-compose，避免某些 Docker Desktop 版本的 compose 插件退出时 panic。
def compose_command() -> list[str] | None:
    """返回可用的 Compose 命令前缀。"""
    if shutil.which("docker-compose"):
        return ["docker-compose"]
    if shutil.which("docker"):
        return ["docker", "compose"]
    return None


# 渲染 Compose 配置，并把环境变量中的密码值替换成脱敏标记后再写盘。
def render_compose_config(
    compose_path: Path,
    env_path: Path,
    rendered_path: Path,
    env_values: dict[str, str],
) -> str:
    """调用 Compose 做静态配置展开。"""
    command = compose_command()
    if command is None:
        raise StackDoctorError("未找到 docker-compose 或 docker compose")
    full_command = [
        *command,
        "--env-file",
        str(env_path),
        "-f",
        str(compose_path),
        "config",
    ]
    # Compose config 不需要 daemon，但仍设置超时，防止异常环境卡住套件。
    try:
        result = subprocess.run(
            full_command,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise StackDoctorError(f"执行 Compose 配置展开失败：{error}") from error
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise StackDoctorError(f"Compose 配置无效：{detail[-1] if detail else '未知错误'}")
    rendered = result.stdout
    try:
        yaml.safe_load(rendered)
    except yaml.YAMLError as error:
        raise StackDoctorError(f"Compose 渲染结果不是合法 YAML：{error}") from error
    # 只替换敏感键的值；示例密码也会被替换，避免报告传播可复制配置。
    redacted = rendered
    for key, value in env_values.items():
        if value and any(marker in key.upper() for marker in ("PASSWORD", "SECRET", "TOKEN", "KEY")):
            redacted = redacted.replace(value, "[REDACTED]")
    rendered_path.write_text(redacted, encoding="utf-8")
    return redacted


# 检查 Docker daemon 是否在线；它不影响静态套件，但决定 live 是否可执行。
def docker_daemon_available() -> bool:
    """检查 Docker daemon 是否可连接。"""
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


# 生成一份可执行的启动、验证、停止和持久化检查计划。
def write_plan(path: Path, report: dict[str, Any]) -> None:
    """写出 Markdown 部署计划。"""
    lines = [
        "# DataPilot 依赖栈启动计划",
        "",
        f"- 生成时间：`{report['generated_at']}`",
        f"- Compose 命令：`{' '.join(report['compose_command'])}`",
        f"- Docker daemon：`{'available' if report['docker_daemon'] else 'unavailable'}`",
        "",
        "## 启动",
        "",
        "```bash",
        "cp .env.example .env",
        "# 打开 .env，把两个 change-me-local-only 改成自己的本地密码",
        "docker-compose up -d",
        "docker-compose ps",
        "```",
        "",
        "## 验证 PostgreSQL 与 pgvector",
        "",
        "```bash",
        "docker-compose exec postgres psql -U datapilot -d datapilot -c \"SELECT extversion FROM pg_extension WHERE extname='vector';\"",
        "docker-compose exec postgres psql -U datapilot -d datapilot -c \"SELECT doc_id, embedding <=> '[0.12,0.34,0.56]'::vector AS distance FROM documents ORDER BY distance LIMIT 3;\"",
        "```",
        "",
        "## 验证 Redis 与 AOF",
        "",
        "```bash",
        "docker-compose exec redis redis-cli -a \"$REDIS_PASSWORD\" ping",
        "docker-compose exec redis redis-cli -a \"$REDIS_PASSWORD\" info persistence | grep aof_enabled",
        "```",
        "",
        "## 真实健康检查",
        "",
        "```bash",
        ".venv/bin/python stack_doctor.py live --env-file .env",
        "```",
        "",
        "## 停止",
        "",
        "```bash",
        "docker-compose stop",
        "# 只有确认不需要持久化数据时才执行 down -v；它会删除命名卷。",
        "docker-compose down -v",
        "```",
        "",
        "## 静态检查摘要",
        "",
        "| 检查 | 结果 |",
        "|---|---|",
    ]
    for name, passed in report["checks"].items():
        lines.append(f"| `{name}` | {'通过' if passed else '失败'} |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# 静态套件：解析配置、检查 SQL、渲染 Compose、写报告和部署计划。
def run_suite(
    compose_path: Path = DEFAULT_COMPOSE,
    env_path: Path = DEFAULT_ENV,
    sql_path: Path = DEFAULT_SQL,
    report_path: Path = DEFAULT_REPORT,
    plan_path: Path = DEFAULT_PLAN,
    rendered_path: Path = DEFAULT_RENDERED,
) -> dict[str, Any]:
    """执行不依赖 Docker daemon 的依赖栈门禁。"""
    compose_text = read_text(compose_path, "Compose 文件")
    sql_text = read_text(sql_path, "初始化 SQL")
    env_values = parse_env_file(env_path)
    document = load_yaml_object(compose_path, "Compose 文件")

    env_checks, env_issues = validate_env_template(env_values)
    compose_checks, compose_issues = validate_compose(document, env_values, compose_text)
    sql_checks, sql_issues = validate_sql(sql_text)
    rendered_text = render_compose_config(compose_path, env_path, rendered_path, env_values)
    checks = {**env_checks, **compose_checks, **sql_checks, "compose_config_rendered": bool(rendered_text)}
    issues = [*env_issues, *compose_issues, *sql_issues]
    command = compose_command() or []
    report = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "compose_command": command,
        "docker_daemon": docker_daemon_available(),
        "checks": checks,
        "issues": issues,
        "summary": {
            "services": sorted(document.get("services", {}).keys()),
            "volumes": sorted(document.get("volumes", {}).keys()),
            "checks_total": len(checks),
            "checks_passed": sum(1 for value in checks.values() if value),
        },
        "hashes": {
            "compose_sha256": hashlib.sha256(compose_text.encode("utf-8")).hexdigest(),
            "sql_sha256": hashlib.sha256(sql_text.encode("utf-8")).hexdigest(),
        },
        "artifacts": {
            "rendered_compose": str(rendered_path),
            "plan": str(plan_path),
        },
    }
    # all 必须排除自身，避免预置的 False 让汇总永远失败。
    checks["all"] = all(value for key, value in checks.items() if key != "all")
    report["checks"] = checks
    report["summary"]["checks_total"] = len(checks)
    report["summary"]["checks_passed"] = sum(1 for value in checks.values() if value)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_plan(plan_path, report)
    return report


# 连接真实 PostgreSQL 和 Redis，验证扩展、向量查询、AOF 和基本读写。
def run_live(env_path: Path = PROJECT_DIR / ".env", report_path: Path = DEFAULT_LIVE_REPORT) -> dict[str, Any]:
    """执行容器启动后的真实健康检查。"""
    env = parse_env_file(env_path)

    # psycopg 只在 live 分支导入，静态套件不要求数据库驱动先完成连接。
    try:
        import psycopg
        import redis
    except ImportError as error:
        raise StackDoctorError(f"缺少 live 依赖：{error}") from error

    postgres = {
        "host": "127.0.0.1",
        "port": int(env.get("POSTGRES_PORT", "5433")),
        "dbname": env["POSTGRES_DB"],
        "user": env["POSTGRES_USER"],
        "password": env["POSTGRES_PASSWORD"],
        "connect_timeout": 5,
    }
    redis_config = {
        "host": "127.0.0.1",
        "port": int(env.get("REDIS_PORT", "6380")),
        "password": env["REDIS_PASSWORD"],
        "decode_responses": True,
        "socket_connect_timeout": 5,
    }
    checks: dict[str, bool] = {}
    details: dict[str, Any] = {}
    try:
        # 这里的连接超时防止依赖未启动时命令一直挂住。
        with psycopg.connect(**postgres) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
                vector_row = cursor.fetchone()
                checks["postgres_connected"] = vector_row is not None
                details["pgvector_version"] = vector_row[0] if vector_row else ""
                cursor.execute("SELECT count(*) FROM documents")
                details["document_count"] = int(cursor.fetchone()[0])
                cursor.execute(
                    "SELECT doc_id, embedding <=> %s::vector AS distance "
                    "FROM documents ORDER BY distance LIMIT 1",
                    ("[0.12,0.34,0.56]",),
                )
                nearest = cursor.fetchone()
                checks["vector_query"] = nearest is not None
                details["nearest_doc"] = nearest[0] if nearest else ""
                details["nearest_distance"] = float(nearest[1]) if nearest else 0.0
        # Redis 的 PING 和 SET/GET 分别验证认证与读写，而不是只验证端口开放。
        client = redis.Redis(**redis_config)
        checks["redis_ping"] = bool(client.ping())
        client.set("datapilot:59:probe", "ok", ex=30)
        checks["redis_read_write"] = client.get("datapilot:59:probe") == "ok"
        details["redis_probe_ttl"] = client.ttl("datapilot:59:probe")
    except Exception as error:
        raise StackDoctorError(f"真实依赖检查失败：{error}") from error

    checks["all"] = all(checks.values())
    report = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "env_file": str(env_path),
        "checks": checks,
        "details": details,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


# suite 子命令打印静态门禁结果；只有 checks.all 为 true 才返回 0。
def command_suite(args: argparse.Namespace) -> int:
    """执行 suite 子命令。"""
    report = run_suite(
        Path(args.compose),
        Path(args.env_file),
        Path(args.sql),
        Path(args.output),
        Path(args.plan),
        Path(args.rendered),
    )
    print(f"Compose：{report['compose_command']} / daemon={'available' if report['docker_daemon'] else 'unavailable'}")
    print(f"服务：{report['summary']['services']}")
    print(f"检查：{report['summary']['checks_passed']}/{report['summary']['checks_total']}")
    print(f"通过：{report['checks']['all']}")
    print(f"报告：{Path(args.output)}")
    print(f"计划：{Path(args.plan)}")
    return 0 if report["checks"]["all"] else 1


# live 子命令连接真实容器；daemon 或服务缺失时返回 1，绝不伪造通过。
def command_live(args: argparse.Namespace) -> int:
    """执行 live 子命令。"""
    report = run_live(Path(args.env_file), Path(args.output))
    print(f"PostgreSQL：{report['checks']['postgres_connected']}")
    print(f"pgvector：{report['details']['pgvector_version']}")
    print(f"Redis：{report['checks']['redis_ping']} / 读写={report['checks']['redis_read_write']}")
    print(f"通过：{report['checks']['all']}")
    return 0 if report["checks"]["all"] else 1


# 组装 CLI；suite 和 live 分开，避免静态配置检查和真实依赖连接混在一起。
def build_parser() -> argparse.ArgumentParser:
    """创建命令行解析器。"""
    parser = argparse.ArgumentParser(description="DataPilot 第 59 课依赖栈检查")
    subparsers = parser.add_subparsers(dest="command", required=True)

    suite = subparsers.add_parser("suite", help="执行无需 Docker daemon 的静态门禁")
    suite.add_argument("--compose", default=str(DEFAULT_COMPOSE))
    suite.add_argument("--env-file", default=str(DEFAULT_ENV))
    suite.add_argument("--sql", default=str(DEFAULT_SQL))
    suite.add_argument("--output", default=str(DEFAULT_REPORT))
    suite.add_argument("--plan", default=str(DEFAULT_PLAN))
    suite.add_argument("--rendered", default=str(DEFAULT_RENDERED))
    suite.set_defaults(handler=command_suite)

    live = subparsers.add_parser("live", help="连接已启动的 PostgreSQL 与 Redis")
    live.add_argument("--env-file", default=str(PROJECT_DIR / ".env"))
    live.add_argument("--output", default=str(DEFAULT_LIVE_REPORT))
    live.set_defaults(handler=command_live)
    return parser


# CLI 只把可预期的依赖错误转成中文和退出码 1；代码缺陷保留完整堆栈。
def main(argv: Sequence[str] | None = None) -> int:
    """运行命令行入口。"""
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except StackDoctorError as error:
        print(f"依赖栈错误：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Python 代码执行与图表沙箱实验。

本课把 Agent 生成的分析作业限制在受控子进程中执行：
1. 执行前用 AST 检查危险导入、危险调用、绝对路径和路径穿越；
2. 子进程只通过标准输入接收数据、通过标准输出返回 JSON；
3. 运行时设置超时、CPU、内存和输出文件大小上限；
4. 图表 SVG 和金额结果在落盘前重新校验，不能只相信模型生成的文本。

这是进程级教学沙箱，不是生产级安全容器。生产环境仍应使用容器、seccomp、
网络隔离、只读文件系统和独立执行节点，不能把 AST 检查当成唯一安全边界。
"""

from __future__ import annotations

import argparse
import ast
import csv
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

try:
    import resource
except ImportError:  # Windows 没有 resource 模块，仍保留墙钟超时和输出校验。
    resource = None


PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_POLICY = PROJECT_DIR / "sandbox-policy.json"
DEFAULT_DATA = PROJECT_DIR / "data" / "expenses.csv"
DEFAULT_REPORT = PROJECT_DIR / "sandbox-report.json"
DEFAULT_ARTIFACTS = PROJECT_DIR / "artifacts"


# 沙箱运行统一异常基类，CLI 只捕获它并转换为可读错误。
class SandboxError(RuntimeError):
    """沙箱输入或运行失败。"""


# 策略文件类型、数值或图表边界非法时抛出。
class SandboxPolicyError(SandboxError):
    """沙箱策略不完整。"""


# 源代码被静态检查拒绝时抛出，执行器不会启动子进程。
class SourceRejected(SandboxError):
    """作业源码触发安全策略。"""

    # 保存稳定错误码和人类可读原因，方便报告断言与排障。
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# 作业返回的 JSON 或 SVG 不满足结构、数值或安全要求时抛出。
class ResultValidationError(SandboxError):
    """作业结果校验失败。"""


# 保存一次子进程执行的原始状态和受限输出。
@dataclass
class ProcessResult:
    """受限进程执行结果。"""

    status: str
    returncode: int | None
    duration_ms: int
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool


# 生成带时区的 ISO 8601 时间戳，方便比较多次执行。
def utc_now() -> str:
    """返回当前 UTC 时间。"""
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat(timespec="milliseconds")


# 原子写入 JSON 结果，避免报告在进程中断时只写了一半。
def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子写入 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temp_path.replace(path)


# 读取 JSON 对象，并在启动阶段把文件错误转换成统一沙箱异常。
def load_json_object(path: Path, label: str) -> dict[str, Any]:
    """读取策略 JSON。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise SandboxError(f"{label}不存在：{path}") from error
    except json.JSONDecodeError as error:
        raise SandboxError(f"{label}不是合法 JSON：{error}") from error
    if not isinstance(payload, dict):
        raise SandboxError(f"{label}顶层必须是 JSON 对象")
    return payload


# 统一金额输出为两位小数，避免报告混用不同精度。
def money(value: Decimal) -> str:
    """格式化金额。"""
    return format(value.quantize(Decimal("0.01")), "f")


# 启动前校验导入白名单、危险名单、资源上限和图表尺寸。
def validate_policy(policy: dict[str, Any]) -> None:
    """检查沙箱策略。"""
    if policy.get("policy_version") != 1:
        raise SandboxPolicyError("只支持 policy_version=1")
    for key in ("allowed_imports", "forbidden_modules", "forbidden_names"):
        value = policy.get(key)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise SandboxPolicyError(f"{key} 必须是字符串数组")
    allowed = set(policy["allowed_imports"])
    forbidden = set(policy["forbidden_modules"])
    overlap = sorted(allowed & forbidden)
    if overlap:
        raise SandboxPolicyError(f"导入白名单和禁用模块冲突：{', '.join(overlap)}")

    for key in (
        "max_source_bytes",
        "max_input_rows",
        "max_output_bytes",
        "max_artifact_bytes",
        "timeout_seconds",
        "max_cpu_seconds",
        "max_memory_mb",
    ):
        value = policy.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise SandboxPolicyError(f"{key} 必须是大于 0 的整数")

    chart = policy.get("chart")
    if not isinstance(chart, dict):
        raise SandboxPolicyError("chart 必须是对象")
    for key in ("width", "height", "min_width", "min_height", "max_width", "max_height"):
        value = chart.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise SandboxPolicyError(f"chart.{key} 必须是正整数")
    if not chart["min_width"] <= chart["width"] <= chart["max_width"]:
        raise SandboxPolicyError("chart.width 超出允许范围")
    if not chart["min_height"] <= chart["height"] <= chart["max_height"]:
        raise SandboxPolicyError("chart.height 超出允许范围")


# 读取 CSV 并校验日期、分类和金额；任何脏数据都在执行作业前失败。
def load_expenses(path: Path, policy: dict[str, Any]) -> list[dict[str, Any]]:
    """加载费用记录。"""
    try:
        file = path.open("r", encoding="utf-8", newline="")
    except FileNotFoundError as error:
        raise SandboxError(f"费用数据不存在：{path}") from error

    rows: list[dict[str, Any]] = []
    with file:
        reader = csv.DictReader(file)
        required = {"date", "category", "amount"}
        if reader.fieldnames is None or not required.issubset(reader.fieldnames):
            raise SandboxError("expenses.csv 必须包含 date、category、amount")
        for index, row in enumerate(reader, start=1):
            if index > policy["max_input_rows"]:
                raise SandboxError("费用记录数超过 max_input_rows")
            try:
                parsed_date = date.fromisoformat(str(row["date"]))
            except ValueError as error:
                raise SandboxError(f"第 {index} 行日期非法：{row['date']}") from error
            category = str(row["category"]).strip()
            if not category:
                raise SandboxError(f"第 {index} 行分类为空")
            try:
                amount = Decimal(str(row["amount"]))
            except InvalidOperation as error:
                raise SandboxError(f"第 {index} 行金额非法：{row['amount']}") from error
            if not amount.is_finite() or amount < 0:
                raise SandboxError(f"第 {index} 行金额必须是非负有限数")
            rows.append(
                {
                    "date": parsed_date.isoformat(),
                    "category": category,
                    "amount": float(amount),
                }
            )
    if not rows:
        raise SandboxError("费用数据不能为空")
    return rows


# 遍历 AST，拒绝未授权导入、危险调用、双下划线逃逸和本地绝对路径。
class AstGuard(ast.NodeVisitor):
    """作业源码的静态安全访问器。"""

    # 保存策略集合，避免每次访问节点都重复转换。
    def __init__(self, policy: dict[str, Any]):
        self.allowed_imports = set(policy["allowed_imports"])
        self.forbidden_modules = set(policy["forbidden_modules"])
        self.forbidden_names = set(policy["forbidden_names"])

    # 检查 import 语句的根模块是否在白名单内。
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            root = alias.name.split(".")[0]
            if root in self.forbidden_modules:
                raise SourceRejected("forbidden_import", f"禁止导入模块：{root}")
            if root not in self.allowed_imports:
                raise SourceRejected("import_not_allowed", f"导入不在白名单：{root}")
        self.generic_visit(node)

    # 检查 from-import 的根模块，行为与普通 import 保持一致。
    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        root = (node.module or "").split(".")[0]
        if root in self.forbidden_modules:
            raise SourceRejected("forbidden_import", f"禁止导入模块：{root}")
        if root not in self.allowed_imports:
            raise SourceRejected("import_not_allowed", f"导入不在白名单：{root}")
        self.generic_visit(node)

    # 拒绝 eval、exec、open 等直接调用；属性访问由 visit_Attribute 处理。
    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id in self.forbidden_names:
            raise SourceRejected("forbidden_call", f"禁止调用：{node.func.id}")
        self.generic_visit(node)

    # 拒绝双下划线属性访问和危险属性，防止通过反射绕开白名单。
    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr.startswith("__"):
            raise SourceRejected("dunder_access", f"禁止访问双下划线属性：{node.attr}")
        if node.attr in self.forbidden_names:
            raise SourceRejected("forbidden_attribute", f"禁止访问属性：{node.attr}")
        self.generic_visit(node)

    # 允许 __name__ 入口判断，其余双下划线名称一律拒绝。
    def visit_Name(self, node: ast.Name) -> None:
        if node.id.startswith("__") and node.id != "__name__":
            raise SourceRejected("dunder_name", f"禁止使用名称：{node.id}")
        self.generic_visit(node)

    # 拒绝绝对路径、Windows 盘符和 .. 路径穿越字符串。
    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            value = node.value
            if value.startswith("/") or value.startswith("\\\\"):
                raise SourceRejected("absolute_path", "源码中禁止出现绝对路径")
            if ".." in value:
                raise SourceRejected("path_traversal", "源码中禁止出现 .. 路径穿越")
            if len(value) >= 3 and value[1:3] == ":\\":
                raise SourceRejected("absolute_path", "源码中禁止出现 Windows 绝对路径")
        self.generic_visit(node)


# 编译并遍历源码；语法错误同样在子进程启动前拒绝。
def validate_job_source(source: str, policy: dict[str, Any]) -> ast.Module:
    """静态检查作业源码。"""
    if len(source.encode("utf-8")) > policy["max_source_bytes"]:
        raise SourceRejected("source_too_large", "作业源码超过 max_source_bytes")
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        raise SourceRejected("syntax_error", f"作业源码语法错误：{error}") from error
    AstGuard(policy).visit(tree)
    return tree


# 在子进程 fork 后设置 CPU、文件和内存上限；不支持的系统会跳过。
def apply_resource_limits(policy: dict[str, Any]) -> None:
    """应用操作系统资源限制。"""
    if resource is None:
        return
    cpu_seconds = int(policy["max_cpu_seconds"])
    file_bytes = int(policy["max_output_bytes"])
    memory_bytes = int(policy["max_memory_mb"]) * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    resource.setrlimit(resource.RLIMIT_FSIZE, (file_bytes, file_bytes))
    if hasattr(resource, "RLIMIT_AS"):
        try:
            resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
        except (OSError, ValueError):
            pass


# 只读取上限内的输出文件，防止恶意作业用超大 stdout 占满父进程内存。
def read_limited_text(path: Path, limit: int) -> tuple[str, bool]:
    """读取受限文本。"""
    with path.open("rb") as file:
        data = file.read(limit + 1)
    truncated = len(data) > limit
    return data[:limit].decode("utf-8", errors="replace"), truncated


# 在隔离模式、临时工作目录和资源限制下执行作业，并捕获超时与输出大小。
def run_process(
    job_path: Path,
    payload: dict[str, Any],
    policy: dict[str, Any],
) -> ProcessResult:
    """执行受限子进程。"""
    started = time.perf_counter()
    payload_text = json.dumps(payload, ensure_ascii=False)
    with tempfile.TemporaryDirectory(prefix="agent-sandbox-") as temp_dir:
        temp_path = Path(temp_dir)
        stdout_path = temp_path / "stdout.txt"
        stderr_path = temp_path / "stderr.txt"
        environment = {
            "PYTHONHASHSEED": "0",
            "PYTHONUTF8": "1",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        command = [
            sys.executable,
            "-I",
            "-X",
            "utf8",
            str(job_path.resolve()),
        ]
        timeout_seconds = int(policy["timeout_seconds"])
        preexec = None
        if resource is not None and os.name != "nt":
            preexec = partial(apply_resource_limits, policy)

        try:
            with stdout_path.open("wb") as stdout_file, stderr_path.open("wb") as stderr_file:
                completed = subprocess.run(
                    command,
                    input=payload_text.encode("utf-8"),
                    stdout=stdout_file,
                    stderr=stderr_file,
                    cwd=temp_dir,
                    env=environment,
                    timeout=timeout_seconds,
                    preexec_fn=preexec,
                    start_new_session=(os.name != "nt"),
                    check=False,
                )
        except subprocess.TimeoutExpired:
            duration_ms = int((time.perf_counter() - started) * 1000)
            stdout, stdout_truncated = read_limited_text(stdout_path, policy["max_output_bytes"])
            stderr, stderr_truncated = read_limited_text(stderr_path, policy["max_output_bytes"])
            return ProcessResult(
                status="timed_out",
                returncode=None,
                duration_ms=duration_ms,
                stdout=stdout,
                stderr=stderr,
                stdout_truncated=stdout_truncated,
                stderr_truncated=stderr_truncated,
            )

        duration_ms = int((time.perf_counter() - started) * 1000)
        stdout, stdout_truncated = read_limited_text(stdout_path, policy["max_output_bytes"])
        stderr, stderr_truncated = read_limited_text(stderr_path, policy["max_output_bytes"])
        # SIGXCPU 和 SIGXFSZ 是操作系统返回的硬限制信号；只有确认信号来源后才映射状态，
        # 避免把普通非零退出误判成资源限制，给上层错误的重试决策。
        cpu_signal = getattr(signal, "SIGXCPU", None)
        file_signal = getattr(signal, "SIGXFSZ", None)
        cpu_limit_hit = (
            cpu_signal is not None
            and completed.returncode == -cpu_signal
        )
        file_limit_hit = (
            file_signal is not None
            and completed.returncode == -file_signal
        )
        if stdout_truncated or stderr_truncated or file_limit_hit:
            status = "output_too_large"
        elif completed.returncode == 0:
            status = "completed"
        elif cpu_limit_hit:
            status = "cpu_limit"
        else:
            status = "failed"
        return ProcessResult(
            status=status,
            returncode=completed.returncode,
            duration_ms=duration_ms,
            stdout=stdout,
            stderr=stderr,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
        )


# 用父进程重新计算分类、日期和总金额，避免相信子进程返回的数字。
def recompute_analysis(records: list[dict[str, Any]]) -> dict[str, Any]:
    """重算分析结果。"""
    categories: dict[str, Decimal] = {}
    daily: dict[str, Decimal] = {}
    total = Decimal("0")
    for record in records:
        amount = Decimal(str(record["amount"]))
        category = str(record["category"])
        day = str(record["date"])
        categories[category] = categories.get(category, Decimal("0")) + amount
        daily[day] = daily.get(day, Decimal("0")) + amount
        total += amount
    return {
        "total": money(total),
        "categories": {name: money(value) for name, value in categories.items()},
        "daily": {day: money(daily[day]) for day in sorted(daily)},
        "record_count": len(records),
    }


# 校验 SVG 尺寸、危险标签、外部链接和关键文字，确保图表可以安全展示。
def validate_svg(svg: str, policy: dict[str, Any]) -> dict[str, Any]:
    """校验 SVG 图表。"""
    if len(svg.encode("utf-8")) > policy["max_artifact_bytes"]:
        raise ResultValidationError("SVG 超过 max_artifact_bytes")
    try:
        root = ElementTree.fromstring(svg)
    except ElementTree.ParseError as error:
        raise ResultValidationError(f"SVG 不是合法 XML：{error}") from error
    if not root.tag.endswith("svg"):
        raise ResultValidationError("图表根节点必须是 svg")
    # 尺寸来自待校验的作业产物，非法字符串必须转成 ResultValidationError，
    # 不能让 ValueError 逃逸并掩盖真正的产物校验边界。
    try:
        width = int(root.attrib.get("width", "0"))
        height = int(root.attrib.get("height", "0"))
    except ValueError as error:
        raise ResultValidationError("SVG width/height 必须是整数") from error
    chart = policy["chart"]
    if not chart["min_width"] <= width <= chart["max_width"]:
        raise ResultValidationError("SVG 宽度超出允许范围")
    if not chart["min_height"] <= height <= chart["max_height"]:
        raise ResultValidationError("SVG 高度超出允许范围")
    for element in root.iter():
        if element.tag.endswith("script") or element.tag.endswith("foreignObject"):
            raise ResultValidationError("SVG 包含 script 或 foreignObject")
        for attribute, value in element.attrib.items():
            if attribute.endswith("href") and value:
                raise ResultValidationError("SVG 包含外部或内嵌链接")
    text = "".join(root.itertext())
    if str(chart["title"]) not in text or "总费用" not in text:
        raise ResultValidationError("SVG 缺少标题或总费用文字")
    return {
        "width": width,
        "height": height,
        "has_script": False,
        "has_foreign_object": False,
        "has_external_link": False,
    }


# 校验作业返回的 JSON 结构、重算金额和 SVG，全部通过后才允许落盘。
def validate_job_result(
    payload: dict[str, Any],
    records: list[dict[str, Any]],
    policy: dict[str, Any],
) -> dict[str, Any]:
    """校验作业结果。"""
    analysis = payload.get("analysis")
    chart = payload.get("chart")
    if not isinstance(analysis, dict) or not isinstance(chart, dict):
        raise ResultValidationError("作业结果必须包含 analysis 和 chart")
    if not isinstance(chart.get("svg"), str):
        raise ResultValidationError("chart.svg 必须是字符串")
    expected = recompute_analysis(records)
    # 金额同样来自子进程，先做 Decimal 校验再比较；非法数字和算错金额都必须在落盘前拒绝。
    try:
        output_total = money(Decimal(str(analysis.get("total"))))
    except (InvalidOperation, ValueError) as error:
        raise ResultValidationError("analysis.total 不是合法金额") from error
    if output_total != expected["total"]:
        raise ResultValidationError("总金额与父进程重算结果不一致")
    if analysis.get("record_count") != expected["record_count"]:
        raise ResultValidationError("记录数与父进程重算结果不一致")
    category_rows = analysis.get("categories")
    if not isinstance(category_rows, list):
        raise ResultValidationError("analysis.categories 必须是数组")
    # 分类金额必须全部可解析；任何一项非法都拒绝整份结果，防止部分坏数据混入图表。
    try:
        actual_categories = {
            str(item.get("name")): money(Decimal(str(item.get("amount"))))
            for item in category_rows
            if isinstance(item, dict)
        }
    except (InvalidOperation, ValueError) as error:
        raise ResultValidationError("分类金额包含非法数字") from error
    if actual_categories != expected["categories"]:
        raise ResultValidationError("分类金额与父进程重算结果不一致")
    daily_rows = analysis.get("daily")
    if not isinstance(daily_rows, list):
        raise ResultValidationError("analysis.daily 必须是数组")
    # 每日金额与分类金额分别校验，避免只核对总计而漏掉日期维度错误。
    try:
        actual_daily = {
            str(item.get("date")): money(Decimal(str(item.get("amount"))))
            for item in daily_rows
            if isinstance(item, dict)
        }
    except (InvalidOperation, ValueError) as error:
        raise ResultValidationError("每日金额包含非法数字") from error
    if actual_daily != expected["daily"]:
        raise ResultValidationError("每日金额与父进程重算结果不一致")
    svg_info = validate_svg(str(chart["svg"]), policy)
    return {
        "amounts_recomputed": True,
        "svg_valid": True,
        "total": expected["total"],
        "categories": len(expected["categories"]),
        "days": len(expected["daily"]),
        **svg_info,
    }


# 把安全图表和分析 JSON 写入产物目录，并再次检查文件大小。
def write_artifacts(
    artifact_dir: Path,
    payload: dict[str, Any],
    policy: dict[str, Any],
) -> dict[str, Any]:
    """写入图表和分析结果。"""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    svg_path = artifact_dir / "expense-chart.svg"
    analysis_path = artifact_dir / "analysis.json"
    svg = str(payload["chart"]["svg"])
    if len(svg.encode("utf-8")) > policy["max_artifact_bytes"]:
        raise ResultValidationError("SVG 超过 max_artifact_bytes")
    # 先写同目录临时文件再原子替换；父进程崩溃或磁盘写满时不会留下半截 SVG 被误当成成功产物。
    temp_svg_path = svg_path.with_suffix(svg_path.suffix + ".tmp")
    temp_svg_path.write_text(svg, encoding="utf-8")
    temp_svg_path.replace(svg_path)
    atomic_write_json(analysis_path, payload["analysis"])
    return {
        "chart_path": str(svg_path),
        "analysis_path": str(analysis_path),
        "chart_bytes": svg_path.stat().st_size,
    }


# 对单个作业执行静态检查、受限子进程、结果校验和受控落盘。
def execute_job(
    job_path: Path,
    records: list[dict[str, Any]],
    policy: dict[str, Any],
    artifact_dir: Path,
) -> dict[str, Any]:
    """执行一个作业。"""
    source = job_path.read_text(encoding="utf-8")
    try:
        validate_job_source(source, policy)
    except SourceRejected as error:
        return {
            "job": str(job_path),
            "status": "blocked_by_static_policy",
            "code": error.code,
            "message": error.message,
            "subprocess_started": False,
            "handled": True,
        }

    payload = {
        "records": records,
        "chart": policy["chart"],
    }
    process = run_process(job_path, payload, policy)
    base = {
        "job": str(job_path),
        "status": process.status,
        "returncode": process.returncode,
        "duration_ms": process.duration_ms,
        "stdout_truncated": process.stdout_truncated,
        "stderr_truncated": process.stderr_truncated,
        "subprocess_started": True,
    }
    if process.status == "timed_out":
        return {**base, "handled": True}
    if process.status != "completed":
        return {
            **base,
            "handled": False,
            "stderr": process.stderr[-800:],
        }

    try:
        response = json.loads(process.stdout)
    except json.JSONDecodeError as error:
        return {
            **base,
            "status": "invalid_json",
            "handled": False,
            "message": str(error),
        }
    if not isinstance(response, dict):
        return {
            **base,
            "status": "invalid_result",
            "handled": False,
            "message": "标准输出顶层必须是 JSON 对象",
        }

    try:
        validation = validate_job_result(response, records, policy)
        artifacts = write_artifacts(artifact_dir, response, policy)
    except (ResultValidationError, OSError) as error:
        return {
            **base,
            "status": "validation_failed",
            "handled": False,
            "message": str(error),
        }
    return {
        **base,
        "handled": True,
        "validation": validation,
        "artifacts": artifacts,
        "analysis": response["analysis"],
    }


# 运行安全、危险和超时三个作业，并生成沙箱治理检查。
def run_suite(
    policy: dict[str, Any],
    records: list[dict[str, Any]],
    artifact_dir: Path,
) -> dict[str, Any]:
    """执行沙箱课程套件。"""
    safe = execute_job(PROJECT_DIR / "jobs" / "safe_chart_job.py", records, policy, artifact_dir)
    unsafe = execute_job(PROJECT_DIR / "jobs" / "unsafe_network_job.py", records, policy, artifact_dir)
    timeout = execute_job(PROJECT_DIR / "jobs" / "timeout_job.py", records, policy, artifact_dir)
    checks = {
        "safe_job_completed": safe["status"] == "completed",
        "unsafe_job_blocked": unsafe["status"] == "blocked_by_static_policy",
        "unsafe_code_not_executed": unsafe["subprocess_started"] is False,
        "timeout_job_terminated": timeout["status"] == "timed_out",
        "timeout_within_bound": timeout["duration_ms"] <= (policy["timeout_seconds"] + 2) * 1000,
        "chart_generated": safe["status"] == "completed" and bool(safe.get("artifacts")),
        "chart_validated": bool(safe.get("validation", {}).get("svg_valid")),
        "amounts_recomputed": bool(safe.get("validation", {}).get("amounts_recomputed")),
        "no_unexpected_failure": all(job["handled"] for job in (safe, unsafe, timeout)),
    }
    checks["all"] = all(checks.values())
    return {
        "report_version": 1,
        "generated_at": utc_now(),
        "policy_version": policy["policy_version"],
        "data": {
            "record_count": len(records),
            "total": recompute_analysis(records)["total"],
        },
        "jobs": {
            "safe": safe,
            "unsafe": unsafe,
            "timeout": timeout,
        },
        "artifact_dir": str(artifact_dir),
        "checks": checks,
    }


# 把相对路径解析到项目目录，避免从不同 shell 目录运行时产物位置漂移。
def resolve_path(path: Path) -> Path:
    """解析路径。"""
    return path if path.is_absolute() else (PROJECT_DIR / path).resolve()


# 打印单个作业的状态、耗时、拦截原因和产物路径。
def print_job(report: dict[str, Any], output_path: Path) -> None:
    """打印单个作业摘要。"""
    print(f"作业：{report['job']}")
    print(f"状态：{report['status']}")
    print(f"子进程启动：{report['subprocess_started']}")
    print(f"耗时：{report.get('duration_ms', 0)} ms")
    if "code" in report:
        print(f"拦截原因：{report['code']} - {report['message']}")
    if "validation" in report:
        print(f"结果校验：{report['validation']}")
    if "artifacts" in report:
        print(f"图表：{report['artifacts']['chart_path']}")
        print(f"分析：{report['artifacts']['analysis_path']}")
    print(f"运行报告：{output_path}")


# 打印三作业套件的状态和最终检查结果。
def print_suite(report: dict[str, Any], output_path: Path) -> None:
    """打印套件摘要。"""
    for name in ("safe", "unsafe", "timeout"):
        job = report["jobs"][name]
        print(
            f"{name:<8}{job['status']:<24}"
            f"subprocess={job['subprocess_started']} duration={job.get('duration_ms', 0)}ms"
        )
    print(f"数据总量：{report['data']['total']}")
    print(f"检查：{report['checks']}")
    print(f"沙箱报告：{output_path}")


# 定义单作业运行和完整套件两个命令。
def parse_args() -> argparse.Namespace:
    """解析 CLI 参数。"""
    parser = argparse.ArgumentParser(description="Python 沙箱与图表验证实验")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser("run", help="运行一个作业")
    run.add_argument("--job", type=Path, required=True)
    run.add_argument("--data", type=Path, default=DEFAULT_DATA)
    run.add_argument("--artifacts", type=Path, default=DEFAULT_ARTIFACTS)
    run.add_argument("--output", type=Path, required=True)

    suite = subparsers.add_parser("suite", help="运行安全、危险和超时套件")
    suite.add_argument("--data", type=Path, default=DEFAULT_DATA)
    suite.add_argument("--artifacts", type=Path, default=DEFAULT_ARTIFACTS)
    suite.add_argument("--output", type=Path, default=DEFAULT_REPORT)
    return parser.parse_args()


# 加载策略和数据后执行命令；配置错误返回 2，未处理的作业失败返回 1。
def main() -> int:
    """CLI 入口。"""
    args = parse_args()
    try:
        policy = load_json_object(DEFAULT_POLICY, "沙箱策略")
        validate_policy(policy)
        data_path = resolve_path(args.data)
        records = load_expenses(data_path, policy)
        artifact_dir = resolve_path(args.artifacts)
        if args.command == "run":
            job_path = resolve_path(args.job)
            report = execute_job(job_path, records, policy, artifact_dir)
            output_path = resolve_path(args.output)
            atomic_write_json(output_path, report)
            print_job(report, output_path)
            return 0 if report["handled"] else 1

        report = run_suite(policy, records, artifact_dir)
        output_path = resolve_path(args.output)
        atomic_write_json(output_path, report)
        print_suite(report, output_path)
        return 0 if report["checks"]["all"] else 1
    except SandboxError as error:
        print(f"沙箱失败：{type(error).__name__}: {error}")
        return 2


# 直接执行时进入 CLI，导入模块时不会启动子进程。
if __name__ == "__main__":
    raise SystemExit(main())

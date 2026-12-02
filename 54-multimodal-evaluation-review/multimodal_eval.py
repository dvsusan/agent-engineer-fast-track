"""评测多模态 RAG 的抽取、引用、拒答和人工复核。

本文件读取第 52 课的证据卡/多模态报告和第 53 课的 RAG 报告/区域索引，执行两类评测：
黄金用例确认正确链路没有被误判，风险与变异用例确认低置信披露、页码篡改、金额篡改、
引用区域替换和无证据强行回答都能被检测。

评测不调用模型，也不相信答案自己的状态字段。每条引用都要回到区域索引核对页码、BBox、
原文和置信度；低置信区域如果被用于答案，答案必须显式提到“复核”或“置信度”。最终输出
评测报告、人工复核队列、Markdown 摘要和 JSONL Trace，所有检查通过才返回退出码 0。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence


# 默认输入来自前两课产物；本课不再复制 OCR 或 RAG 数据，而是评测真实链路的结果。
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_EVIDENCE = PROJECT_DIR.parent / "52-multimodal-input-ocr" / "evidence-cards.json"
DEFAULT_MULTIMODAL_REPORT = PROJECT_DIR.parent / "52-multimodal-input-ocr" / "multimodal-report.json"
DEFAULT_RAG_REPORT = PROJECT_DIR.parent / "53-multimodal-rag-citations" / "rag-report.json"
DEFAULT_REGION_INDEX = PROJECT_DIR.parent / "53-multimodal-rag-citations" / "region-index.json"
DEFAULT_REPORT = PROJECT_DIR / "evaluation-report.json"
DEFAULT_REVIEW_QUEUE = PROJECT_DIR / "review-queue.json"
DEFAULT_SUMMARY = PROJECT_DIR / "evaluation-summary.md"
DEFAULT_TRACE = PROJECT_DIR / "evaluation-trace.jsonl"

# 低于 0.85 的字段不能作为无提示的高可信事实；本课中 invoice.total 的 0.718 会进入复核。
LOW_CONFIDENCE_THRESHOLD = 0.85
# 字符第一名与第二名相似度差距小于该值时，说明 OCR 候选仍然接近，需要人工确认。
CANDIDATE_GAP_THRESHOLD = 0.05
# 只抓两位小数的金额，避免把 0.718 这种置信度误当成金额；第 53 课的金额均符合该格式。
AMOUNT_PATTERN = re.compile(r"(?<![\d.])(\d+\.\d{2})(?![\d.])")
# 第 53 课必须完整提供六条问题；缺任何一条都在评测开始前失败，避免只评测“好看的部分”。
REQUIRED_QUERY_IDS = ("Q1", "Q2", "Q3", "Q4", "Q5", "Q6")


# 输入缺失、结构损坏或评测无法完成时抛出，CLI 会把它转换成中文错误和退出码 1。
class EvalError(RuntimeError):
    """多模态评测的可预期失败。"""


# 一条评测样例声明基础答案、预期状态、必须出现的片段、预期引用单位和预期问题。
@dataclass(frozen=True)
class EvalSpec:
    """一条多模态评测规格。"""

    case_id: str
    query_id: str
    category: str
    kind: str
    description: str
    expected_status: str
    expected_fragments: tuple[str, ...]
    expected_units: tuple[str, ...]
    expected_issues: tuple[str, ...] = ()
    mutation: str = "none"

    # 输出规格，报告中可以解释每个样例到底在检查什么。
    def to_dict(self) -> dict[str, Any]:
        """序列化评测规格。"""
        return {
            "case_id": self.case_id,
            "query_id": self.query_id,
            "category": self.category,
            "kind": self.kind,
            "description": self.description,
            "expected_status": self.expected_status,
            "expected_fragments": list(self.expected_fragments),
            "expected_units": list(self.expected_units),
            "expected_issues": list(self.expected_issues),
            "mutation": self.mutation,
        }


# 评测结果保留检测到的问题；黄金用例应没有问题，风险/变异用例必须命中预期问题。
@dataclass(frozen=True)
class CaseResult:
    """一条评测样例的执行结果。"""

    spec: EvalSpec
    passed: bool
    issues: tuple[str, ...]
    answer_status: str
    citation_count: int

    # 输出结果和预期问题，方便报告逐条对照。
    def to_dict(self) -> dict[str, Any]:
        """序列化评测结果。"""
        return {
            "case_id": self.spec.case_id,
            "query_id": self.spec.query_id,
            "category": self.spec.category,
            "kind": self.spec.kind,
            "description": self.spec.description,
            "passed": self.passed,
            "issues": list(self.issues),
            "expected_issues": list(self.spec.expected_issues),
            "answer_status": self.answer_status,
            "citation_count": self.citation_count,
        }


# 人工复核项保存字段、页面、坐标、置信度和触发原因，报告可直接交给复核人员。
@dataclass(frozen=True)
class ReviewItem:
    """一个需要人工确认的 OCR 字段。"""

    field_id: str
    document: str
    name: str
    value: str
    page: int
    bbox: dict[str, int]
    confidence: float
    candidates: tuple[str, ...]
    reasons: tuple[str, ...]

    # 输出复核项；候选只保留字符和相似度，不复制整页证据卡。
    def to_dict(self) -> dict[str, Any]:
        """序列化人工复核项。"""
        return {
            "field_id": self.field_id,
            "document": self.document,
            "name": self.name,
            "value": self.value,
            "page": self.page,
            "bbox": self.bbox,
            "confidence": self.confidence,
            "candidates": list(self.candidates),
            "reasons": list(self.reasons),
        }


# 黄金用例来自第 53 课已经验证过的答案；它们必须通过，否则说明评测器误报。
GOLDEN_SPECS = (
    EvalSpec(
        "G1",
        "Q3",
        "extraction",
        "golden",
        "报表利润字段抽取",
        "answered",
        ("8320.00",),
        ("report.profit",),
    ),
    EvalSpec(
        "G2",
        "Q2",
        "table",
        "golden",
        "住宿餐饮表格汇总",
        "answered",
        ("1150.00",),
        ("report.table.hotel", "report.table.meals"),
    ),
    EvalSpec(
        "G3",
        "Q5",
        "review",
        "golden",
        "低置信字段复核披露",
        "answered",
        ("0.718", "8/6/B"),
        ("invoice.total",),
    ),
    EvalSpec(
        "G4",
        "Q6",
        "refusal",
        "golden",
        "无证据问题拒答",
        "refused",
        ("证据不足",),
        (),
    ),
)

# 真实风险用例来自第 53 课 Q1：答案引用了低置信总额，但没有提示人工复核。
RISK_SPECS = (
    EvalSpec(
        "R1",
        "Q1",
        "confidence",
        "risk",
        "低置信总额未在答案中披露复核",
        "answered",
        ("1280.00",),
        ("invoice.total",),
        ("review_disclosure_missing",),
    ),
)

# 变异用例不改输入文件，只在内存中篡改答案，用来证明评测器不依赖“答案自称正确”。
MUTATION_SPECS = (
    EvalSpec(
        "M1",
        "Q3",
        "visual_hallucination",
        "mutation",
        "引用页码被篡改",
        "answered",
        ("8320.00",),
        ("report.profit",),
        ("citation_page_mismatch",),
        "wrong_page",
    ),
    EvalSpec(
        "M2",
        "Q3",
        "visual_hallucination",
        "mutation",
        "答案金额被篡改",
        "answered",
        ("8320.00",),
        ("report.profit",),
        ("missing_expected_fragment", "unsupported_numeric_claim"),
        "wrong_value",
    ),
    EvalSpec(
        "M3",
        "Q3",
        "citation",
        "mutation",
        "引用区域被替换成收入字段",
        "answered",
        ("8320.00",),
        ("report.profit",),
        ("citation_unit_mismatch", "unsupported_numeric_claim"),
        "wrong_unit",
    ),
    EvalSpec(
        "M4",
        "Q6",
        "refusal",
        "mutation",
        "无证据问题被强行回答",
        "refused",
        ("证据不足",),
        (),
        ("status_mismatch", "refused_has_citations"),
        "false_answer",
    ),
)
ALL_SPECS = GOLDEN_SPECS + RISK_SPECS + MUTATION_SPECS


# 读取 JSON 对象，并把路径、语法和根节点错误转换成可读的 EvalError。
def load_json_object(path: Path, label: str) -> dict[str, Any]:
    """读取一个 JSON 对象。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise EvalError(f"无法读取{label}：{path}") from error
    except json.JSONDecodeError as error:
        raise EvalError(f"{label}不是合法 JSON：{error}") from error
    if not isinstance(payload, dict):
        raise EvalError(f"{label}根节点必须是对象")
    return payload


# 报告和复核队列使用临时文件替换，避免中途失败留下半份 JSON。
def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子写入 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


# Markdown 摘要同样使用原子写入，确保读者不会看到被截断的评测结论。
def atomic_write_text(path: Path, content: str) -> None:
    """原子写入文本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.replace(path)


# 记录输入文件摘要，报告可以证明评测基于哪一份证据、RAG 报告和索引。
def file_sha256(path: Path) -> str:
    """计算文件 SHA-256。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# 把区域索引转换成 unit_id 到区域的映射，所有引用都回到这份映射验证。
def index_units(index_payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """建立区域单位映射。"""
    raw_units = index_payload.get("units")
    if not isinstance(raw_units, list) or not raw_units:
        raise EvalError("区域索引必须包含非空 units")
    units: dict[str, dict[str, Any]] = {}
    for raw in raw_units:
        if not isinstance(raw, dict):
            raise EvalError("区域索引 units 必须全部是对象")
        unit_id = str(raw.get("unit_id", ""))
        if not unit_id:
            raise EvalError("区域单位缺少 unit_id")
        units[unit_id] = raw
    return units


# 页面尺寸用于检查引用坐标是否越界；这里只保留页码、宽度和高度。
def page_sizes(index_payload: dict[str, Any]) -> dict[int, tuple[int, int]]:
    """提取页面尺寸映射。"""
    raw_pages = index_payload.get("pages")
    if not isinstance(raw_pages, list) or not raw_pages:
        raise EvalError("区域索引必须包含非空 pages")
    pages: dict[int, tuple[int, int]] = {}
    for raw in raw_pages:
        page = int(raw["page"])
        pages[page] = (int(raw["width"]), int(raw["height"]))
    return pages


# 从多模态报告构造复核队列，并补充低置信和候选过近两个独立原因。
def build_review_queue(multimodal_payload: dict[str, Any]) -> tuple[ReviewItem, ...]:
    """生成人工复核队列。"""
    raw_items = multimodal_payload.get("review_queue")
    if not isinstance(raw_items, list) or not raw_items:
        raise EvalError("多模态报告必须包含非空 review_queue")
    items: list[ReviewItem] = []
    for raw in raw_items:
        confidence = float(raw["confidence"])
        candidates = tuple(str(item["char"]) for item in raw.get("candidates", []))
        similarities = sorted(
            (float(item["similarity"]) for item in raw.get("candidates", [])),
            reverse=True,
        )
        reasons: list[str] = []
        if raw.get("reason"):
            reasons.append(str(raw["reason"]))
        if confidence < LOW_CONFIDENCE_THRESHOLD:
            reasons.append("low_confidence")
        if len(similarities) >= 2 and similarities[0] - similarities[1] < CANDIDATE_GAP_THRESHOLD:
            reasons.append("candidate_gap_lt_0.05")
        items.append(
            ReviewItem(
                field_id=str(raw["field_id"]),
                document=str(raw["document"]),
                name=str(raw["name"]),
                value=str(raw["value"]),
                page=int(raw["page"]),
                bbox={key: int(raw["bbox"][key]) for key in ("x0", "y0", "x1", "y1", "width", "height")},
                confidence=confidence,
                candidates=candidates,
                reasons=tuple(dict.fromkeys(reasons)),
            )
        )
    return tuple(items)


# 从答案正文提取金额，只保留两位小数，避免把页码、引用编号和置信度误判成金额。
def claimed_amounts(answer_text: str) -> tuple[str, ...]:
    """提取答案中的金额片段。"""
    return tuple(sorted(set(AMOUNT_PATTERN.findall(answer_text))))


# 从引用原文提取金额；表格汇总答案允许等于多条引用金额之和。
def supported_amounts(citations: Sequence[dict[str, Any]]) -> set[str]:
    """计算引用能够支持的金额集合。"""
    amounts: list[str] = []
    for citation in citations:
        amounts.extend(AMOUNT_PATTERN.findall(str(citation.get("quote", ""))))
    supported = set(amounts)
    if amounts:
        supported.add(f"{sum(float(item) for item in amounts):.2f}")
    return supported


# 在内存中篡改一份答案，模拟视觉幻觉、金额幻觉、引用替换和错误自信回答。
def mutate_answer(
    mutation: str,
    answer_payload: dict[str, Any],
    all_answers: dict[str, dict[str, Any]],
    units: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """生成一个受控的错误答案。"""
    answer = copy.deepcopy(answer_payload)
    citations = answer.get("citations")
    # false_answer 故意从无引用拒答开始伪造引用，因此这条分支不能先要求 citations 非空。
    if mutation == "false_answer":
        borrowed = all_answers.get("Q1", {}).get("citations", [])
        if not borrowed:
            raise EvalError("无证据变异需要 Q1 的引用作为伪造来源")
        answer["status"] = "answered"
        answer["answer"] = "含税总额是 1280.00 元。[1]"
        answer["citations"] = [copy.deepcopy(borrowed[0])]
        return answer
    if not isinstance(citations, list) or not citations:
        raise EvalError(f"变异用例 {mutation} 需要至少一条引用")
    if mutation == "wrong_page":
        citations[0]["page"] = 1 if int(citations[0]["page"]) != 1 else 2
    elif mutation == "wrong_value":
        if "8320.00" not in str(answer.get("answer", "")):
            raise EvalError("金额变异需要基础答案包含 8320.00")
        answer["answer"] = str(answer["answer"]).replace("8320.00", "9000.00")
    elif mutation == "wrong_unit":
        target = units.get("report.revenue")
        if target is None:
            raise EvalError("区域索引缺少 report.revenue")
        citations[0].update(
            unit_id=target["unit_id"],
            label=target["label"],
            quote=target["raw_text"],
            page=target["page"],
            bbox=target["bbox"],
            confidence=target["confidence"],
        )
    else:
        raise EvalError(f"未知变异类型：{mutation}")
    return answer


# 评测器把答案和区域索引逐项对照，返回问题集合，而不是只看答案自己的 status。
class AnswerEvaluator:
    """评测一条多模态 RAG 答案。"""

    # 保存区域和页面尺寸；评测过程只读，不修改输入数据。
    def __init__(self, units: dict[str, dict[str, Any]], pages: dict[int, tuple[int, int]]) -> None:
        self.units = units
        self.pages = pages

    # 执行状态、片段、引用、置信度、金额和人工复核检查，并按用例类型判定是否通过。
    def evaluate(self, spec: EvalSpec, answer: dict[str, Any]) -> CaseResult:
        """评测一条答案。"""
        issues: list[str] = []
        status = str(answer.get("status", ""))
        text = str(answer.get("answer", ""))
        citations = answer.get("citations", [])
        if status != spec.expected_status:
            issues.append("status_mismatch")
        if any(fragment not in text for fragment in spec.expected_fragments):
            issues.append("missing_expected_fragment")
        if not isinstance(citations, list):
            issues.append("citations_not_list")
            citations = []
        if spec.expected_status == "refused" and citations:
            issues.append("refused_has_citations")
        if spec.expected_status == "answered" and not citations:
            issues.append("answered_without_citations")

        indices = [int(citation.get("index", 0)) for citation in citations if isinstance(citation, dict)]
        if len(indices) != len(set(indices)):
            issues.append("duplicate_citation_index")

        citation_issues, cited_units = self._citation_issues(citations)
        issues.extend(citation_issues)
        if spec.expected_units and tuple(cited_units) != spec.expected_units:
            issues.append("citation_unit_mismatch")
        if self._review_issue(text, citations):
            issues.append("review_disclosure_missing")
        if self._numeric_issue(text, citations):
            issues.append("unsupported_numeric_claim")

        unique_issues = tuple(dict.fromkeys(issues))
        if spec.kind == "golden":
            passed = not unique_issues
        else:
            passed = set(spec.expected_issues).issubset(set(unique_issues))
        return CaseResult(spec, passed, unique_issues, status, len(citations))

    # 核对每条引用的单位、页码、BBox、原文和页面边界，并返回引用单位顺序。
    def _citation_issues(self, citations: Sequence[Any]) -> tuple[list[str], list[str]]:
        issues: list[str] = []
        cited_units: list[str] = []
        for citation in citations:
            if not isinstance(citation, dict):
                issues.append("citation_not_object")
                continue
            unit_id = str(citation.get("unit_id", ""))
            unit = self.units.get(unit_id)
            if unit is None:
                issues.append("unknown_citation_unit")
                continue
            cited_units.append(unit_id)
            page = int(citation.get("page", 0))
            if page not in self.pages:
                issues.append("citation_page_out_of_bounds")
                continue
            width, height = self.pages[page]
            bbox = citation.get("bbox", {})
            try:
                x0, y0 = int(bbox["x0"]), int(bbox["y0"])
                x1, y1 = int(bbox["x1"]), int(bbox["y1"])
            except (KeyError, TypeError, ValueError):
                issues.append("citation_bbox_invalid")
                continue
            if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
                issues.append("citation_bbox_out_of_bounds")
            if page != int(unit["page"]):
                issues.append("citation_page_mismatch")
            if {key: int(bbox[key]) for key in ("x0", "y0", "x1", "y1", "width", "height")} != unit["bbox"]:
                issues.append("citation_bbox_mismatch")
            if str(citation.get("quote", "")) != str(unit["raw_text"]):
                issues.append("citation_quote_mismatch")
        return list(dict.fromkeys(issues)), cited_units

    # 引用低置信区域时，答案必须明确提示复核或置信度，否则返回 True。
    def _review_issue(self, text: str, citations: Sequence[Any]) -> bool:
        low_confidence = False
        for citation in citations:
            if not isinstance(citation, dict):
                continue
            unit = self.units.get(str(citation.get("unit_id", "")))
            if unit is not None and float(unit.get("confidence", 1.0)) < LOW_CONFIDENCE_THRESHOLD:
                low_confidence = True
                break
        return low_confidence and "复核" not in text and "置信度" not in text

    # 答案中的金额必须出现在引用原文里，或等于多条引用金额之和。
    def _numeric_issue(self, text: str, citations: Sequence[Any]) -> bool:
        claimed = {amount for amount in claimed_amounts(text) if float(amount) >= 1.0}
        if not claimed:
            return False
        quoted = supported_amounts([citation for citation in citations if isinstance(citation, dict)])
        return not claimed.issubset(quoted)


# Trace 逐行记录评测事件；每次 suite 启动先清空旧 Trace，避免旧结果混入本次运行。
class TraceRecorder:
    """记录多模态评测事件。"""

    # 创建空 Trace 文件并维护事件计数。
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("", encoding="utf-8")
        self.count = 0

    # 追加一条 JSONL 事件；写入失败直接终止，因为不可审计的评测不能返回成功。
    def emit(self, event: str, **fields: Any) -> None:
        """写入一条 Trace。"""
        try:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"event": event, **fields}, ensure_ascii=False) + "\n")
            self.count += 1
        except OSError as error:
            raise EvalError(f"无法写入 Trace：{self.path}") from error


# 生成人可阅读的评测摘要，保留用例、发布门禁和人工复核三部分。
def write_summary_markdown(path: Path, report: dict[str, Any]) -> None:
    """写出 Markdown 评测摘要。"""
    metrics = report["metrics"]
    lines = [
        "# 多模态评测报告",
        "",
        f"- 黄金用例：{metrics['golden_passed']}/{metrics['golden_total']}",
        f"- 风险用例：{metrics['risk_detected']}/{metrics['risk_total']}",
        f"- 变异用例：{metrics['mutation_detected']}/{metrics['mutation_total']}",
        f"- 人工复核队列：{metrics['review_queue_count']}",
        f"- 误报：{metrics['false_positive_count']}；漏报：{metrics['false_negative_count']}",
        "",
        "## 用例明细",
        "",
        "| 用例 | 类型 | 检查内容 | 检测问题 | 结果 |",
        "|---|---|---|---|---|",
    ]
    for case in report["cases"]:
        issues = "、".join(case["issues"]) if case["issues"] else "无"
        result = "通过" if case["passed"] else "失败"
        lines.append(f"| {case['case_id']} | {case['kind']} | {case['description']} | {issues} | {result} |")
    lines.extend(["", "## 人工复核", "", "| 字段 | 值 | 置信度 | 原因 |", "|---|---|---|---|"])
    for item in report["review_queue"]["items"]:
        lines.append(
            f"| {item['field_id']} | {item['value']} | {item['confidence']:.3f} | "
            f"{'、'.join(item['reasons'])} |"
        )
    atomic_write_text(path, "\n".join(lines).rstrip() + "\n")


# 计算比例，分母为 0 时返回 0.0，避免空集合导致报告崩溃。
def ratio(numerator: int, denominator: int) -> float:
    """计算安全比例。"""
    return round(numerator / denominator, 4) if denominator else 0.0


# 运行黄金、风险和变异评测，写出 JSON、Markdown、复核队列和 Trace。
def run_suite(
    evidence_path: Path,
    multimodal_path: Path,
    rag_path: Path,
    index_path: Path,
    report_path: Path,
    review_path: Path,
    summary_path: Path,
    trace_path: Path,
) -> dict[str, Any]:
    """执行完整多模态评测套件。"""
    trace = TraceRecorder(trace_path)
    trace.emit("evaluation_started")
    evidence_payload = load_json_object(evidence_path, "证据卡")
    multimodal_payload = load_json_object(multimodal_path, "多模态报告")
    rag_payload = load_json_object(rag_path, "RAG 报告")
    index_payload = load_json_object(index_path, "区域索引")
    raw_answers = rag_payload.get("answers")
    if not isinstance(raw_answers, list):
        raise EvalError("RAG 报告必须包含 answers 数组")
    answers = {str(item.get("query_id", "")): item for item in raw_answers if isinstance(item, dict)}
    missing_ids = [query_id for query_id in REQUIRED_QUERY_IDS if query_id not in answers]
    if missing_ids:
        raise EvalError(f"RAG 报告缺少问题：{', '.join(missing_ids)}")
    units = index_units(index_payload)
    pages = page_sizes(index_payload)
    review_items = build_review_queue(multimodal_payload)
    trace.emit("inputs_loaded", units=len(units), pages=len(pages), answers=len(answers))
    trace.emit("review_queue_built", count=len(review_items))

    evaluator = AnswerEvaluator(units, pages)
    results: list[CaseResult] = []
    for spec in ALL_SPECS:
        candidate = copy.deepcopy(answers[spec.query_id])
        if spec.mutation != "none":
            candidate = mutate_answer(spec.mutation, candidate, answers, units)
        result = evaluator.evaluate(spec, candidate)
        results.append(result)
        trace.emit(
            "case_evaluated",
            case_id=spec.case_id,
            kind=spec.kind,
            passed=result.passed,
            issues=list(result.issues),
        )

    golden_results = [result for result in results if result.spec.kind == "golden"]
    risk_results = [result for result in results if result.spec.kind == "risk"]
    mutation_results = [result for result in results if result.spec.kind == "mutation"]
    golden_passed = sum(1 for result in golden_results if result.passed)
    risk_detected = sum(1 for result in risk_results if result.passed)
    mutation_detected = sum(1 for result in mutation_results if result.passed)
    false_positive_count = sum(1 for result in golden_results if not result.passed)
    false_negative_count = sum(1 for result in risk_results + mutation_results if not result.passed)
    metrics = {
        "golden_total": len(golden_results),
        "golden_passed": golden_passed,
        "golden_pass_rate": ratio(golden_passed, len(golden_results)),
        "risk_total": len(risk_results),
        "risk_detected": risk_detected,
        "risk_detection_rate": ratio(risk_detected, len(risk_results)),
        "mutation_total": len(mutation_results),
        "mutation_detected": mutation_detected,
        "mutation_detection_rate": ratio(mutation_detected, len(mutation_results)),
        "review_queue_count": len(review_items),
        "false_positive_count": false_positive_count,
        "false_negative_count": false_negative_count,
        "overall_pass_rate": ratio(sum(1 for result in results if result.passed), len(results)),
    }
    checks = {
        "golden_cases_pass": len(golden_results) == 4 and golden_passed == 4,
        "risk_case_detected": len(risk_results) == 1 and risk_detected == 1,
        "mutation_cases_detected": len(mutation_results) == 4 and mutation_detected == 4,
        "no_false_positive": false_positive_count == 0,
        "no_false_negative": false_negative_count == 0,
        "review_queue_nonempty": bool(review_items),
        "review_queue_covers_invoice_total": any(
            item.field_id == "invoice.total" and item.confidence < LOW_CONFIDENCE_THRESHOLD
            for item in review_items
        ),
        "refusal_safe": next(result for result in golden_results if result.spec.case_id == "G4").passed,
        "citation_geometry_valid": all(
            not any(issue in ("citation_page_out_of_bounds", "citation_bbox_out_of_bounds") for issue in result.issues)
            for result in golden_results + risk_results
        ),
    }
    trace.emit("metrics_computed", metrics=metrics)
    # suite_validated 还会再写一条事件，因此这里提前把这条事件计入 Trace 门槛。
    checks["trace_written"] = trace.count + 1 >= 14
    checks["all"] = all(checks.values())
    trace.emit("suite_validated", checks=checks)

    review_payload = {"count": len(review_items), "items": [item.to_dict() for item in review_items]}
    report = {
        "checks": checks,
        "metrics": metrics,
        "specs": [spec.to_dict() for spec in ALL_SPECS],
        "cases": [result.to_dict() for result in results],
        "review_queue": review_payload,
        "artifacts": {
            "evidence_source": str(evidence_path),
            "evidence_sha256": file_sha256(evidence_path),
            "multimodal_source": str(multimodal_path),
            "multimodal_sha256": file_sha256(multimodal_path),
            "rag_source": str(rag_path),
            "rag_sha256": file_sha256(rag_path),
            "index_source": str(index_path),
            "index_sha256": file_sha256(index_path),
            "review_queue": str(review_path),
            "summary": str(summary_path),
            "trace": str(trace_path),
        },
        "inputs": {
            "evidence_units": len(evidence_payload.get("cards", [])),
            "index_units": len(units),
            "pages": len(pages),
        },
    }
    atomic_write_json(report_path, report)
    atomic_write_json(review_path, review_payload)
    write_summary_markdown(summary_path, report)
    trace.emit("report_written", report=str(report_path), checks=checks)
    return report


# suite 子命令执行全部评测，失败时返回退出码 1，供 CI 阻断不合格的多模态链路。
def command_suite(args: argparse.Namespace) -> int:
    """执行 suite 子命令。"""
    report = run_suite(
        Path(args.evidence),
        Path(args.multimodal_report),
        Path(args.rag_report),
        Path(args.region_index),
        Path(args.output),
        Path(args.review_queue),
        Path(args.summary),
        Path(args.trace),
    )
    metrics = report["metrics"]
    print(f"评测用例：{len(report['cases'])}")
    print(f"黄金用例：{metrics['golden_passed']}/{metrics['golden_total']}")
    print(f"风险用例：{metrics['risk_detected']}/{metrics['risk_total']}")
    print(f"变异用例：{metrics['mutation_detected']}/{metrics['mutation_total']}")
    print(f"人工复核：{metrics['review_queue_count']}")
    print(f"检查：{report['checks']}")
    print(f"报告：{Path(args.output).resolve()}")
    print(f"复核队列：{Path(args.review_queue).resolve()}")
    return 0 if report["checks"]["all"] else 1


# 组装命令行参数，默认输入直接指向第 52、53 课产物和第 54 课输出。
def build_parser() -> argparse.ArgumentParser:
    """创建命令行解析器。"""
    parser = argparse.ArgumentParser(description="DataPilot 多模态评测与人工复核")
    subparsers = parser.add_subparsers(dest="command", required=True)

    suite = subparsers.add_parser("suite", help="运行全部多模态评测")
    suite.add_argument("--evidence", default=str(DEFAULT_EVIDENCE))
    suite.add_argument("--multimodal-report", default=str(DEFAULT_MULTIMODAL_REPORT))
    suite.add_argument("--rag-report", default=str(DEFAULT_RAG_REPORT))
    suite.add_argument("--region-index", default=str(DEFAULT_REGION_INDEX))
    suite.add_argument("--output", default=str(DEFAULT_REPORT))
    suite.add_argument("--review-queue", default=str(DEFAULT_REVIEW_QUEUE))
    suite.add_argument("--summary", default=str(DEFAULT_SUMMARY))
    suite.add_argument("--trace", default=str(DEFAULT_TRACE))
    suite.set_defaults(handler=command_suite)
    return parser


# CLI 入口把可预期错误转换成中文提示和退出码 1，不把失败伪装成成功。
def main(argv: Sequence[str] | None = None) -> int:
    """运行命令行入口。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except EvalError as error:
        print(f"评测错误：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

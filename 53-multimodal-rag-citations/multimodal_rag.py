"""在图片、PDF 与表格证据上执行可引用的多模态 RAG。

本文件读取第 52 课生成的证据卡和页面元数据，把字段、表格行、页码、边界框、
置信度和页面图片组合成版面区域单位。查询时先做中文双字/英文词元切分，再用
BM25 计算文本相关性，并根据“金额、汇总、区域定位、人工复核”等意图加权。

答案生成只使用检索到的证据：金额查询返回字段值，汇总查询按表格行重新求和，
区域查询返回页码和 BBox，复核查询披露置信度，没有足够证据时明确拒答。所有
非拒答答案都必须带 [1]、[2] 这样的引用，引用再映射回页面与区域。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Sequence


# 默认读取上一课产物，保证第 53 课不是复制数据，而是真正消费第 52 课的证据链。
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_EVIDENCE = PROJECT_DIR.parent / "52-multimodal-input-ocr" / "evidence-cards.json"
DEFAULT_MULTIMODAL_REPORT = PROJECT_DIR.parent / "52-multimodal-input-ocr" / "multimodal-report.json"
DEFAULT_INDEX = PROJECT_DIR / "region-index.json"
DEFAULT_RAG_REPORT = PROJECT_DIR / "rag-report.json"
DEFAULT_ANSWERS = PROJECT_DIR / "answers.md"
DEFAULT_TRACE = PROJECT_DIR / "rag-trace.jsonl"

# 阈值用来阻止“关键词只沾一点边”就生成答案；低于阈值必须拒答。
MIN_RETRIEVAL_SCORE = 0.80
STOPWORDS = {
    "的",
    "了",
    "是",
    "在",
    "有",
    "和",
    "与",
    "上",
    "多少",
    "哪个",
    "哪些",
    "什么",
    "怎么",
    "如何",
    "需要",
}

# 这些词只描述“怎么问”，不能证明当前区域就是用户问的对象。例如“多少钱”可以匹配
# 发票总额，但当问题问的是“去年未报销的机票”时，通用词命中不能作为回答依据。
GENERIC_QUERY_TERMS = frozenset(
    {
        "这个",
        "那个",
        "这些",
        "那些",
        "多少",
        "少钱",
        "金额",
        "价值",
        "一共",
        "合计",
        "总共",
        "加总",
        "哪个",
        "哪里",
        "哪些",
        "区域",
        "位置",
        "图片",
        "字段",
        "需要",
    }
)

# 字段别名补足 OCR 原文与用户口语之间的词汇差异，例如“住宿”对应表格的 HOTEL。
FIELD_ALIASES = {
    "invoice.invoice_no": ("发票", "编号", "invoice", "number"),
    "invoice.vendor": ("发票", "供应商", "酒店", "vendor"),
    "invoice.issue_date": ("发票", "日期", "date"),
    "invoice.item_id": ("发票", "项目", "费用编号", "item"),
    "invoice.subtotal": ("发票", "小计", "subtotal", "金额"),
    "invoice.tax": ("发票", "税额", "tax", "金额"),
    "invoice.total": ("发票", "总额", "含税总额", "total", "金额", "多少钱"),
    "report.report_no": ("报表", "编号", "report"),
    "report.period": ("报表", "期间", "月份", "period"),
    "report.revenue": ("报表", "收入", "revenue", "金额"),
    "report.expense": ("报表", "费用", "支出", "expense", "金额"),
    "report.profit": ("报表", "利润", "profit", "金额"),
}

# 费用表分类的中文口语别名和答案展示名称。
CATEGORY_ALIASES = {
    "HOTEL": ("住宿", "酒店", "hotel"),
    "MEALS": ("餐饮", "餐费", "meals"),
    "TRANSPORT": ("交通", "出行", "transport"),
}
CATEGORY_LABELS = {"HOTEL": "住宿", "MEALS": "餐饮", "TRANSPORT": "交通"}

# 六条回归问题覆盖字段查询、表格求和、区域定位、复核披露和证据不足拒答。
QUERY_SPECS = (
    ("Q1", "发票上的含税总额是多少？", "answered", ("1280.00",)),
    ("Q2", "住宿和餐饮一共多少钱？", "answered", ("1150.00",)),
    ("Q3", "报表利润是多少？", "answered", ("8320.00",)),
    ("Q4", "含税总额在图片的哪个区域？", "answered", ("第 1 页", "x0=252", "y0=353")),
    ("Q5", "哪些字段需要人工复核？", "answered", ("0.718", "8/6/B")),
    ("Q6", "去年未报销的机票多少钱？", "refused", ("证据不足",)),
)


# 输入缺失、页面几何错误、检索索引损坏或报告写入失败时抛出。
class RagError(RuntimeError):
    """多模态 RAG 的可预期失败。"""


# 一条回归查询声明问题、预期状态和答案必须包含的片段。
@dataclass(frozen=True)
class QuerySpec:
    """课程回归查询。"""

    query_id: str
    question: str
    expected_status: str
    expected_contains: tuple[str, ...]

    # 把查询规格转换成报告可读对象。
    def to_dict(self) -> dict[str, Any]:
        """序列化查询规格。"""
        return {
            "query_id": self.query_id,
            "question": self.question,
            "expected_status": self.expected_status,
            "expected_contains": list(self.expected_contains),
        }


# 页面元数据保存宽高和回渲染图片路径，引用可视化时不需要重新猜文件位置。
@dataclass(frozen=True)
class PageInfo:
    """一个 PDF 页面的几何信息。"""

    page: int
    width: int
    height: int
    image_path: str

    # 输出页面编号、尺寸和可选图片路径。
    def to_dict(self) -> dict[str, Any]:
        """序列化页面信息。"""
        return {
            "page": self.page,
            "width": self.width,
            "height": self.height,
            "image_path": self.image_path,
        }


# 一个可检索证据单位同时包含文本、页码、区域类型、置信度和位置。
@dataclass(frozen=True)
class EvidenceUnit:
    """可被 BM25 检索的版面区域。"""

    unit_id: str
    document: str
    label: str
    value: str
    raw_text: str
    page: int
    bbox: dict[str, int]
    confidence: float
    review_required: bool
    region_type: str
    aliases: tuple[str, ...]
    candidates: tuple[str, ...]
    image_path: str
    terms: tuple[str, ...]
    term_counts: dict[str, int] = field(repr=False)
    length: int = field(repr=False)

    # 输出检索单位和位置；term_counts 只供检索器使用，不写入外部报告。
    def to_dict(self) -> dict[str, Any]:
        """序列化证据单位。"""
        return {
            "unit_id": self.unit_id,
            "document": self.document,
            "label": self.label,
            "value": self.value,
            "raw_text": self.raw_text,
            "page": self.page,
            "bbox": self.bbox,
            "confidence": self.confidence,
            "review_required": self.review_required,
            "region_type": self.region_type,
            "aliases": list(self.aliases),
            "candidates": list(self.candidates),
            "image_path": self.image_path,
            "terms": list(self.terms),
        }


# 检索结果保留分数，报告可以解释为什么某个区域被选中或被排除。
@dataclass(frozen=True)
class ScoredUnit:
    """带相关分数的证据单位。"""

    unit: EvidenceUnit
    score: float

    # 输出单位编号、标签和分数，不重复整份证据卡。
    def to_dict(self) -> dict[str, Any]:
        """序列化检索结果。"""
        return {
            "unit_id": self.unit.unit_id,
            "label": self.unit.label,
            "score": round(self.score, 4),
            "page": self.unit.page,
            "region_type": self.unit.region_type,
        }


# 引用对象是答案和页面坐标之间的稳定连接，编号在单个答案内必须唯一。
@dataclass(frozen=True)
class Citation:
    """答案中的一条可定位引用。"""

    index: int
    unit_id: str
    document: str
    label: str
    quote: str
    page: int
    bbox: dict[str, int]
    confidence: float
    image_path: str

    # 输出引用详情，包含页码、BBox、原文和页面图片。
    def to_dict(self) -> dict[str, Any]:
        """序列化引用。"""
        return {
            "index": self.index,
            "unit_id": self.unit_id,
            "document": self.document,
            "label": self.label,
            "quote": self.quote,
            "page": self.page,
            "bbox": self.bbox,
            "confidence": self.confidence,
            "image_path": self.image_path,
        }


# 回答对象同时保留状态、意图、引用、检索痕迹和诊断信息。
@dataclass(frozen=True)
class Answer:
    """一条多模态 RAG 答案。"""

    query_id: str
    question: str
    status: str
    intent: str
    answer: str
    citations: tuple[Citation, ...]
    retrieved: tuple[ScoredUnit, ...]
    diagnostics: dict[str, Any]

    # 输出完整答案，引用和诊断不能省略。
    def to_dict(self) -> dict[str, Any]:
        """序列化答案。"""
        return {
            "query_id": self.query_id,
            "question": self.question,
            "status": self.status,
            "intent": self.intent,
            "answer": self.answer,
            "citations": [citation.to_dict() for citation in self.citations],
            "retrieved": [item.to_dict() for item in self.retrieved],
            "diagnostics": self.diagnostics,
        }


# 检索索引封装证据单位、页面、词频逆文档频率和平均文档长度。
@dataclass(frozen=True)
class RetrievalIndex:
    """可供 BM25 检索的区域索引。"""

    units: tuple[EvidenceUnit, ...]
    pages: dict[int, PageInfo]
    document_frequencies: dict[str, int]
    inverse_document_frequencies: dict[str, float]
    average_length: float

    # 输出索引摘要和全部单位，便于检查哪些区域进入了检索范围。
    def to_dict(self) -> dict[str, Any]:
        """序列化区域索引。"""
        return {
            "unit_count": len(self.units),
            "page_count": len(self.pages),
            "average_length": round(self.average_length, 4),
            "pages": [page.to_dict() for _, page in sorted(self.pages.items())],
            "units": [unit.to_dict() for unit in self.units],
        }


# 读取 JSON 对象并拒绝数组、字符串等错误根节点。
def load_json_object(path: Path, label: str) -> dict[str, Any]:
    """读取 JSON 对象。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise RagError(f"无法读取{label}：{path}") from error
    except json.JSONDecodeError as error:
        raise RagError(f"{label}不是合法 JSON：{error}") from error
    if not isinstance(payload, dict):
        raise RagError(f"{label}根节点必须是对象")
    return payload


# 报告和索引采用临时文件替换，避免 Ctrl+C 或异常留下半截 JSON。
def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子写入 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


# 答案文档同样使用原子写入，保证读者不会看到只写了一半的引用列表。
def atomic_write_text(path: Path, content: str) -> None:
    """原子写入文本文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.replace(path)


# 计算输入证据和页面报告的摘要，报告可以证明本次检索基于哪两个文件。
def file_sha256(path: Path) -> str:
    """计算文件 SHA-256。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# 中文不按空格分词，因此同时提取英文/数字词元和中文双字词元。
def tokenize(text: str) -> tuple[str, ...]:
    """生成中英文混合检索词元。"""
    normalized = text.lower()
    terms = set(re.findall(r"[a-z0-9_]+(?:\.[a-z0-9_]+)*", normalized))
    for sequence in re.findall(r"[\u4e00-\u9fff]+", normalized):
        if len(sequence) == 1:
            terms.add(sequence)
            continue
        for index in range(len(sequence) - 1):
            terms.add(sequence[index : index + 2])
        if len(sequence) <= 6:
            terms.add(sequence)
    return tuple(sorted(term for term in terms if term not in STOPWORDS))


# 去掉通用问法后保留“机票、报销、住宿、利润”等业务词，供证据覆盖门禁检查。
def specific_query_terms(question: str) -> tuple[str, ...]:
    """提取能指向具体证据的查询词元。"""
    return tuple(term for term in tokenize(question) if term not in GENERIC_QUERY_TERMS)


# 统计一个证据单位内的词元次数，BM25 会使用词频和长度归一化。
def count_terms(terms: Sequence[str]) -> dict[str, int]:
    """统计词元频率。"""
    counts: dict[str, int] = {}
    for term in terms:
        counts[term] = counts.get(term, 0) + 1
    return counts


# 用关键词规则识别查询意图，避免所有问题都走同一种答案模板。
def classify_intent(question: str) -> str:
    """判断查询意图。"""
    if any(term in question for term in ("复核", "置信", "不确定", "review")):
        return "review"
    if any(term in question for term in ("哪里", "区域", "位置", "第几页", "坐标", "图片")):
        return "locate"
    if any(term in question for term in ("一共", "合计", "总共", "加总")):
        return "sum"
    if any(term in question for term in ("多少", "金额", "总额", "利润", "收入", "费用", "价值")):
        return "amount"
    return "lookup"


# 查询中出现“发票”或“报表”时只检索对应文档，减少跨文档同名金额的干扰。
def detect_document_filter(question: str) -> str | None:
    """识别文档过滤条件。"""
    has_invoice = "发票" in question
    has_report = "报表" in question
    if has_invoice and has_report:
        return None
    if has_invoice:
        return "invoice"
    if has_report:
        return "report"
    return None


# 从查询中识别用户点名的费用分类，汇总时只累加这些表格行。
def selected_categories(question: str) -> tuple[str, ...]:
    """识别费用分类条件。"""
    normalized = question.lower()
    selected: list[str] = []
    for category, aliases in CATEGORY_ALIASES.items():
        if any(alias in normalized for alias in aliases):
            selected.append(category)
    return tuple(selected)


# 证据卡到检索单位的转换器负责补别名、区域类型、页面几何和词元统计。
class RegionIndexer:
    """把第 52 课证据卡转换为多模态版面索引。"""

    # 保存两份输入，构建阶段不写文件，方便测试和命令行复用。
    def __init__(self, evidence_payload: dict[str, Any], multimodal_payload: dict[str, Any]) -> None:
        self.evidence_payload = evidence_payload
        self.multimodal_payload = multimodal_payload

    # 执行输入校验、页面映射、证据单位构建和 IDF 计算。
    def build(self) -> RetrievalIndex:
        """构建检索索引。"""
        cards = self.evidence_payload.get("cards")
        if not isinstance(cards, list) or not cards:
            raise RagError("证据卡必须是非空数组")
        pages = self._build_pages()
        units = tuple(self._build_unit(card, pages) for card in cards)
        if len(units) < 15:
            raise RagError(f"证据卡少于 15 条，实际 {len(units)} 条")
        if len(pages) != 2:
            raise RagError(f"页面数量应为 2，实际 {len(pages)}")

        document_frequencies: dict[str, int] = {}
        for unit in units:
            for term in set(unit.terms):
                document_frequencies[term] = document_frequencies.get(term, 0) + 1
        total = len(units)
        inverse_document_frequencies = {
            term: math.log(1 + (total - frequency + 0.5) / (frequency + 0.5))
            for term, frequency in document_frequencies.items()
        }
        average_length = sum(unit.length for unit in units) / total
        return RetrievalIndex(
            units=units,
            pages=pages,
            document_frequencies=document_frequencies,
            inverse_document_frequencies=inverse_document_frequencies,
            average_length=average_length,
        )

    # 从第 52 课报告读取页面尺寸与回渲染图片，拒绝缺页或尺寸错误。
    def _build_pages(self) -> dict[int, PageInfo]:
        raw_pages = self.multimodal_payload.get("pages")
        if not isinstance(raw_pages, list) or len(raw_pages) != 2:
            raise RagError("多模态报告必须包含两页")
        rendered = self.multimodal_payload.get("artifacts", {}).get("rendered_pages", [])
        pages: dict[int, PageInfo] = {}
        for index, raw in enumerate(raw_pages):
            page_number = int(raw["page"])
            width = int(raw["width"])
            height = int(raw["height"])
            image_path = str(rendered[index]) if index < len(rendered) else ""
            pages[page_number] = PageInfo(page_number, width, height, image_path)
        return pages

    # 把一张证据卡转换为带有业务别名、区域类型和搜索文本的检索单位。
    def _build_unit(self, card: dict[str, Any], pages: dict[int, PageInfo]) -> EvidenceUnit:
        unit_id = str(card["field_id"])
        page = int(card["page"])
        if page not in pages:
            raise RagError(f"证据卡 {unit_id} 引用了不存在的第 {page} 页")
        bbox = card["bbox"]
        page_info = pages[page]
        if int(bbox["x1"]) > page_info.width or int(bbox["y1"]) > page_info.height:
            raise RagError(f"证据卡 {unit_id} 的 BBox 超出第 {page} 页范围")
        aliases = self._aliases(unit_id, card)
        region_type = self._region_type(unit_id)
        candidates = tuple(str(item["char"]) for item in card.get("candidates", []))
        search_text = " ".join(
            (
                unit_id,
                str(card["document"]),
                str(card["name"]),
                str(card["value"]),
                str(card["raw_text"]),
                *aliases,
                *candidates,
            )
        )
        terms = tokenize(search_text)
        return EvidenceUnit(
            unit_id=unit_id,
            document=str(card["document"]),
            label=str(card["name"]),
            value=str(card["value"]),
            raw_text=str(card["raw_text"]),
            page=page,
            bbox={key: int(bbox[key]) for key in ("x0", "y0", "x1", "y1", "width", "height")},
            confidence=float(card["confidence"]),
            review_required=bool(card["review_required"]),
            region_type=region_type,
            aliases=aliases,
            candidates=candidates,
            image_path=page_info.image_path,
            terms=terms,
            term_counts=count_terms(terms),
            length=len(terms),
        )

    # 为字段和表格行补充中文口语别名，低置信字段额外加入复核相关词。
    def _aliases(self, unit_id: str, card: dict[str, Any]) -> tuple[str, ...]:
        aliases: list[str] = []
        aliases.extend(FIELD_ALIASES.get(unit_id, ()))
        if unit_id.startswith("report.table."):
            category = unit_id.rsplit(".", 1)[-1].upper()
            aliases.extend(("报表", "费用表", "table", "金额"))
            aliases.extend(CATEGORY_ALIASES.get(category, ()))
        if bool(card["review_required"]):
            aliases.extend(("人工复核", "低置信", "不确定", "复核", "review"))
        return tuple(dict.fromkeys(aliases))

    # 根据字段 ID 标记区域类型，检索时可以按金额、表格、身份或日期加权。
    def _region_type(self, unit_id: str) -> str:
        if unit_id.startswith("report.table."):
            return "table_region"
        if unit_id.endswith(("total", "subtotal", "tax", "revenue", "expense", "profit")):
            return "amount_region"
        if unit_id.endswith(("date", "period")):
            return "date_region"
        return "identity_region"


# BM25 检索器把词频、逆文档频率、文档长度和查询意图组合成排序分数。
class BM25Retriever:
    """在版面区域上执行 BM25 检索。"""

    # 保存索引和 BM25 的常用平滑参数，k1 控制词频饱和，b 控制长度归一化。
    def __init__(self, index: RetrievalIndex, k1: float = 1.5, b: float = 0.75) -> None:
        self.index = index
        self.k1 = k1
        self.b = b

    # 对查询执行文档过滤、BM25 打分和意图加权，返回排序后的候选区域。
    def search(self, question: str, limit: int = 6) -> tuple[tuple[ScoredUnit, ...], dict[str, Any]]:
        """检索与问题最相关的区域。"""
        query_terms = tokenize(question)
        intent = classify_intent(question)
        document_filter = detect_document_filter(question)
        scored: list[ScoredUnit] = []
        for unit in self.index.units:
            if document_filter is not None and unit.document != document_filter:
                continue
            score = self._score(unit, query_terms) + self._boost(unit, intent, document_filter)
            scored.append(ScoredUnit(unit, score))
        scored.sort(key=lambda item: (-item.score, item.unit.unit_id))
        diagnostics = {
            "query_terms": list(query_terms),
            "intent": intent,
            "document_filter": document_filter,
            "minimum_score": MIN_RETRIEVAL_SCORE,
        }
        return tuple(scored[:limit]), diagnostics

    # 按 BM25 公式计算一个单位与查询词元的文本相关性。
    def _score(self, unit: EvidenceUnit, query_terms: Sequence[str]) -> float:
        score = 0.0
        for term in query_terms:
            frequency = unit.term_counts.get(term, 0)
            if frequency == 0:
                continue
            inverse_frequency = self.index.inverse_document_frequencies.get(term, 0.0)
            denominator = frequency + self.k1 * (
                1 - self.b + self.b * unit.length / self.index.average_length
            )
            score += inverse_frequency * frequency * (self.k1 + 1) / denominator
        return score

    # 意图只做小幅加权，最终仍然要求存在真实词元匹配，不能凭规则凭空回答。
    def _boost(self, unit: EvidenceUnit, intent: str, document_filter: str | None) -> float:
        boost = 0.0
        if intent == "amount" and unit.region_type == "amount_region":
            boost += 0.7
        if intent == "sum" and unit.region_type == "table_region":
            boost += 0.8
        if intent == "locate":
            boost += 0.2
        if intent == "review" and unit.review_required:
            boost += 2.0
        if document_filter is not None and unit.document == document_filter:
            boost += 0.3
        return boost


# 答案生成器负责选择证据、组合业务答案并给每个来源分配稳定的引用编号。
class AnswerComposer:
    """根据检索结果生成带引用的答案或拒答。"""

    # 保存索引、检索器和 Trace 记录器，答案生成过程不访问网络或模型。
    def __init__(self, index: RetrievalIndex, retriever: BM25Retriever, trace: "TraceRecorder") -> None:
        self.index = index
        self.retriever = retriever
        self.trace = trace

    # 执行一次完整问答：分类、检索、答案分支、引用和 Trace。
    def answer(self, query_id: str, question: str) -> Answer:
        """回答单个问题。"""
        self.trace.emit("query_started", query_id=query_id, question=question)
        retrieved, diagnostics = self.retriever.search(question, limit=8)
        intent = str(diagnostics["intent"])
        specific_terms = specific_query_terms(question)
        top_terms = set(retrieved[0].unit.terms) if retrieved else set()
        matched_specific = tuple(term for term in specific_terms if term in top_terms)
        diagnostics = {
            **diagnostics,
            "specific_terms": list(specific_terms),
            "matched_specific_terms": list(matched_specific),
        }
        self.trace.emit(
            "retrieval_completed",
            query_id=query_id,
            intent=intent,
            top=[item.to_dict() for item in retrieved[:3]],
            matched_specific_terms=list(matched_specific),
        )

        if not retrieved or retrieved[0].score < MIN_RETRIEVAL_SCORE:
            answer = self._refuse(query_id, question, intent, retrieved, diagnostics, "insufficient_evidence")
        elif not matched_specific:
            # 分数高但没有具体词命中，说明命中的只是“多少钱”这类问法，必须拒答。
            self.trace.emit("evidence_gate_rejected", query_id=query_id, specific_terms=list(specific_terms))
            answer = self._refuse(query_id, question, intent, retrieved, diagnostics, "no_specific_evidence")
        elif intent == "sum":
            answer = self._compose_sum(query_id, question, retrieved, diagnostics)
        elif intent == "review":
            answer = self._compose_review(query_id, question, retrieved, diagnostics)
        elif intent == "locate":
            answer = self._compose_locate(query_id, question, retrieved, diagnostics)
        else:
            answer = self._compose_lookup(query_id, question, retrieved, diagnostics)

        self.trace.emit(
            "answer_composed",
            query_id=query_id,
            status=answer.status,
            citation_count=len(answer.citations),
        )
        return answer

    # 生成标准拒答，引用列表必须为空，避免无证据时伪造页码。
    def _refuse(
        self,
        query_id: str,
        question: str,
        intent: str,
        retrieved: Sequence[ScoredUnit],
        diagnostics: dict[str, Any],
        reason: str,
    ) -> Answer:
        self.trace.emit("answer_refused", query_id=query_id, top_score=retrieved[0].score if retrieved else 0.0)
        return Answer(
            query_id=query_id,
            question=question,
            status="refused",
            intent=intent,
            answer="现有证据不足，无法可靠回答该问题。",
            citations=(),
            retrieved=tuple(retrieved),
            diagnostics={**diagnostics, "reason": reason},
        )

    # 普通字段查询返回排在第一位的证据值，并把该区域作为唯一引用。
    def _compose_lookup(
        self,
        query_id: str,
        question: str,
        retrieved: Sequence[ScoredUnit],
        diagnostics: dict[str, Any],
    ) -> Answer:
        unit = retrieved[0].unit
        citations = self._citations((unit,))
        return Answer(
            query_id=query_id,
            question=question,
            status="answered",
            intent="amount",
            answer=f"{unit.label}是 {unit.value} 元。[1]",
            citations=citations,
            retrieved=tuple(retrieved),
            diagnostics=diagnostics,
        )

    # 汇总查询按查询中的分类筛选费用表行，再用 Decimal 重新求和。
    def _compose_sum(
        self,
        query_id: str,
        question: str,
        retrieved: Sequence[ScoredUnit],
        diagnostics: dict[str, Any],
    ) -> Answer:
        categories = selected_categories(question)
        units = [
            unit
            for unit in self.index.units
            if unit.region_type == "table_region"
            and (not categories or unit.unit_id.rsplit(".", 1)[-1].upper() in categories)
        ]
        if not units:
            return self._refuse(query_id, question, "sum", retrieved, diagnostics, "no_matching_category")
        units.sort(key=lambda unit: (unit.page, unit.bbox["y0"], unit.bbox["x0"]))
        total = sum((Decimal(unit.value) for unit in units), Decimal("0.00"))
        citations = self._citations(units)
        label = "、".join(CATEGORY_LABELS.get(unit.unit_id.rsplit(".", 1)[-1].upper(), unit.label) for unit in units)
        markers = "".join(f"[{citation.index}]" for citation in citations)
        return Answer(
            query_id=query_id,
            question=question,
            status="answered",
            intent="sum",
            answer=f"{label}合计 {total:.2f} 元。{markers}",
            citations=citations,
            retrieved=tuple(retrieved),
            diagnostics={**diagnostics, "selected_categories": list(categories)},
        )

    # 复核查询必须选出 review_required=true 的字段，并披露置信度和候选字符。
    def _compose_review(
        self,
        query_id: str,
        question: str,
        retrieved: Sequence[ScoredUnit],
        diagnostics: dict[str, Any],
    ) -> Answer:
        candidates = [item for item in retrieved if item.unit.review_required]
        if not candidates:
            return self._refuse(query_id, question, "review", retrieved, diagnostics, "no_review_evidence")
        unit = candidates[0].unit
        candidate_text = "/".join(unit.candidates) if unit.candidates else "无"
        citations = self._citations((unit,))
        return Answer(
            query_id=query_id,
            question=question,
            status="answered",
            intent="review",
            answer=(
                f"{unit.label}需要人工复核：置信度 {unit.confidence:.3f}，"
                f"候选为 {candidate_text}，位于第 {unit.page} 页。[1]"
            ),
            citations=citations,
            retrieved=tuple(retrieved),
            diagnostics=diagnostics,
        )

    # 区域定位查询返回页码、BBox 和原文，证明答案可以落到图片位置。
    def _compose_locate(
        self,
        query_id: str,
        question: str,
        retrieved: Sequence[ScoredUnit],
        diagnostics: dict[str, Any],
    ) -> Answer:
        unit = retrieved[0].unit
        citations = self._citations((unit,))
        bbox = unit.bbox
        return Answer(
            query_id=query_id,
            question=question,
            status="answered",
            intent="locate",
            answer=(
                f"{unit.label}位于第 {unit.page} 页，区域 "
                f"x0={bbox['x0']}, y0={bbox['y0']}, x1={bbox['x1']}, y1={bbox['y1']}；"
                f"原文为“{unit.raw_text}”。[1]"
            ),
            citations=citations,
            retrieved=tuple(retrieved),
            diagnostics=diagnostics,
        )

    # 按选择顺序生成 [1]、[2] 引用，同一答案内编号不重复。
    def _citations(self, units: Iterable[EvidenceUnit]) -> tuple[Citation, ...]:
        citations: list[Citation] = []
        for index, unit in enumerate(units, start=1):
            citations.append(
                Citation(
                    index=index,
                    unit_id=unit.unit_id,
                    document=unit.document,
                    label=unit.label,
                    quote=unit.raw_text,
                    page=unit.page,
                    bbox=unit.bbox,
                    confidence=unit.confidence,
                    image_path=unit.image_path,
                )
            )
        return tuple(citations)


# Trace 记录索引、检索、答案和拒答事件，每次套件运行前清空旧文件。
class TraceRecorder:
    """记录多模态 RAG 运行事件。"""

    # 创建并清空 Trace 文件，count 用于报告检查是否真的写入了事件。
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("", encoding="utf-8")
        self.count = 0

    # 追加一条 JSONL 事件；写入失败必须终止，因为不可审计的答案不能算成功。
    def emit(self, event: str, **fields: Any) -> None:
        """写入一个 Trace 事件。"""
        try:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"event": event, **fields}, ensure_ascii=False) + "\n")
            self.count += 1
        except OSError as error:
            raise RagError(f"无法写入 Trace：{self.path}") from error


# 检查答案是否包含预期片段，避免只看状态而忽略答案内容。
def matches_expectation(answer: Answer, spec: tuple[str, str, str, tuple[str, ...]]) -> bool:
    """判断答案是否符合回归规格。"""
    _, _, expected_status, expected_contains = spec
    return answer.status == expected_status and all(
        fragment in answer.answer for fragment in expected_contains
    )


# 检查引用 BBox 是否位于对应页面内，防止答案引用坐标超出页面。
def citation_geometry_valid(answer: Answer, pages: dict[int, PageInfo]) -> bool:
    """校验答案中所有引用的页面和 BBox。"""
    for citation in answer.citations:
        page = pages.get(citation.page)
        if page is None:
            return False
        bbox = citation.bbox
        if not (0 <= bbox["x0"] < bbox["x1"] <= page.width):
            return False
        if not (0 <= bbox["y0"] < bbox["y1"] <= page.height):
            return False
    return True


# 把答案和引用写成便于人工阅读的 Markdown，引用编号与正文保持一致。
def write_answers_markdown(path: Path, queries: Sequence[tuple[str, str, str, tuple[str, ...]]], answers: Sequence[Answer]) -> None:
    """生成带引用的答案文档。"""
    lines = ["# 多模态 RAG 问答记录", ""]
    for spec, answer in zip(queries, answers):
        query_id, question, _, _ = spec
        lines.append(f"## {query_id}：{question}")
        lines.append("")
        lines.append(f"- 状态：`{answer.status}`")
        lines.append(f"- 意图：`{answer.intent}`")
        lines.append(f"- 回答：{answer.answer}")
        lines.append("- 引用：")
        if not answer.citations:
            lines.append("  - 无（证据不足，已拒答）")
        for citation in answer.citations:
            bbox = citation.bbox
            lines.append(
                f"  - [{citation.index}] 第 {citation.page} 页，"
                f"`{citation.unit_id}`，BBox ({bbox['x0']}, {bbox['y0']}) → "
                f"({bbox['x1']}, {bbox['y1']})，原文：{citation.quote}"
            )
        lines.append("")
    atomic_write_text(path, "\n".join(lines).rstrip() + "\n")


# 运行六条固定查询，生成索引、答案、引用报告和检查结果。
def run_suite(
    evidence_path: Path,
    multimodal_path: Path,
    index_path: Path,
    report_path: Path,
    answers_path: Path,
    trace_path: Path,
) -> dict[str, Any]:
    """执行多模态 RAG 回归套件。"""
    evidence_payload = load_json_object(evidence_path, "证据卡")
    multimodal_payload = load_json_object(multimodal_path, "多模态报告")
    trace = TraceRecorder(trace_path)
    index = RegionIndexer(evidence_payload, multimodal_payload).build()
    atomic_write_json(index_path, index.to_dict())
    trace.emit(
        "index_built",
        unit_count=len(index.units),
        page_count=len(index.pages),
        average_length=round(index.average_length, 4),
    )

    retriever = BM25Retriever(index)
    composer = AnswerComposer(index, retriever, trace)
    answers = [composer.answer(query_id, question) for query_id, question, _, _ in QUERY_SPECS]
    answer_by_id = {answer.query_id: answer for answer in answers}
    checks = {
        "evidence_cards_indexed": len(index.units) == 15,
        "two_pages_indexed": len(index.pages) == 2,
        "q1_invoice_total": matches_expectation(answer_by_id["Q1"], QUERY_SPECS[0]),
        "q2_table_sum": matches_expectation(answer_by_id["Q2"], QUERY_SPECS[1]),
        "q3_report_profit": matches_expectation(answer_by_id["Q3"], QUERY_SPECS[2]),
        "q4_visual_region": matches_expectation(answer_by_id["Q4"], QUERY_SPECS[3]),
        "q5_review_disclosure": matches_expectation(answer_by_id["Q5"], QUERY_SPECS[4]),
        "q6_refusal": matches_expectation(answer_by_id["Q6"], QUERY_SPECS[5]),
        "answered_answers_have_citations": all(
            answer.citations for answer in answers if answer.status == "answered"
        ),
        "refused_answers_have_no_citations": all(
            not answer.citations for answer in answers if answer.status == "refused"
        ),
        "citation_ids_unique": all(
            len({citation.index for citation in answer.citations}) == len(answer.citations)
            for answer in answers
        ),
        "citation_geometry_valid": all(citation_geometry_valid(answer, index.pages) for answer in answers),
        "trace_written": trace.count >= 20,
    }
    checks["all"] = all(checks.values())

    write_answers_markdown(answers_path, QUERY_SPECS, answers)
    report = {
        "checks": checks,
        "index": {
            "unit_count": len(index.units),
            "page_count": len(index.pages),
            "region_types": {
                region_type: sum(1 for unit in index.units if unit.region_type == region_type)
                for region_type in sorted({unit.region_type for unit in index.units})
            },
        },
        "queries": [spec.to_dict() for spec in (QuerySpec(*spec) for spec in QUERY_SPECS)],
        "answers": [answer.to_dict() for answer in answers],
        "artifacts": {
            "index": str(index_path),
            "answers": str(answers_path),
            "trace": str(trace_path),
            "evidence_source": str(evidence_path),
            "evidence_sha256": file_sha256(evidence_path),
            "multimodal_source": str(multimodal_path),
            "multimodal_sha256": file_sha256(multimodal_path),
        },
    }
    atomic_write_json(report_path, report)
    trace.emit("report_written", report=str(report_path), checks=checks)
    return report


# build 子命令只构建区域索引，方便读者先检查 15 条证据是否都被收录。
def command_build(args: argparse.Namespace) -> int:
    """执行 build 子命令。"""
    evidence_payload = load_json_object(Path(args.evidence), "证据卡")
    multimodal_payload = load_json_object(Path(args.multimodal_report), "多模态报告")
    index = RegionIndexer(evidence_payload, multimodal_payload).build()
    atomic_write_json(Path(args.index), index.to_dict())
    print(f"索引单位：{len(index.units)}")
    print(f"页面数量：{len(index.pages)}")
    print(f"索引文件：{Path(args.index).resolve()}")
    return 0


# ask 子命令复用同一套索引和答案生成器，便于读者临时验证一个自然语言问题。
def command_ask(args: argparse.Namespace) -> int:
    """执行 ask 子命令。"""
    evidence_payload = load_json_object(Path(args.evidence), "证据卡")
    multimodal_payload = load_json_object(Path(args.multimodal_report), "多模态报告")
    index = RegionIndexer(evidence_payload, multimodal_payload).build()
    trace = TraceRecorder(Path(args.trace))
    composer = AnswerComposer(index, BM25Retriever(index), trace)
    answer = composer.answer("Q-custom", args.question)
    print(json.dumps(answer.to_dict(), ensure_ascii=False, indent=2))
    return 0 if answer.status == "answered" else 2


# suite 子命令执行全部回归、写出报告，并用退出码告诉 CI 是否通过。
def command_suite(args: argparse.Namespace) -> int:
    """执行 suite 子命令。"""
    report = run_suite(
        Path(args.evidence),
        Path(args.multimodal_report),
        Path(args.index),
        Path(args.output),
        Path(args.answers),
        Path(args.trace),
    )
    print(f"索引单位：{report['index']['unit_count']}")
    print(f"页面数量：{report['index']['page_count']}")
    print(f"检查：{report['checks']}")
    print(f"报告：{Path(args.output).resolve()}")
    print(f"答案：{Path(args.answers).resolve()}")
    return 0 if report["checks"]["all"] else 1


# 组装命令行参数，默认路径直接指向第 52 课产物和第 53 课报告。
def build_parser() -> argparse.ArgumentParser:
    """创建命令行解析器。"""
    parser = argparse.ArgumentParser(description="DataPilot 多模态 RAG 页码与区域引用")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="构建版面区域索引")
    build.add_argument("--evidence", default=str(DEFAULT_EVIDENCE))
    build.add_argument("--multimodal-report", default=str(DEFAULT_MULTIMODAL_REPORT))
    build.add_argument("--index", default=str(DEFAULT_INDEX))
    build.set_defaults(handler=command_build)

    ask = subparsers.add_parser("ask", help="回答一个自然语言问题")
    ask.add_argument("question")
    ask.add_argument("--evidence", default=str(DEFAULT_EVIDENCE))
    ask.add_argument("--multimodal-report", default=str(DEFAULT_MULTIMODAL_REPORT))
    ask.add_argument("--trace", default=str(PROJECT_DIR / "ask-trace.jsonl"))
    ask.set_defaults(handler=command_ask)

    suite = subparsers.add_parser("suite", help="运行全部回归问题")
    suite.add_argument("--evidence", default=str(DEFAULT_EVIDENCE))
    suite.add_argument("--multimodal-report", default=str(DEFAULT_MULTIMODAL_REPORT))
    suite.add_argument("--index", default=str(DEFAULT_INDEX))
    suite.add_argument("--output", default=str(DEFAULT_RAG_REPORT))
    suite.add_argument("--answers", default=str(DEFAULT_ANSWERS))
    suite.add_argument("--trace", default=str(DEFAULT_TRACE))
    suite.set_defaults(handler=command_suite)
    return parser


# CLI 入口把可预期错误转换为中文提示和非零退出码。
def main(argv: Sequence[str] | None = None) -> int:
    """运行命令行入口。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except RagError as error:
        print(f"流程错误：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

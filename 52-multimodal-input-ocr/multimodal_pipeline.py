"""从票据截图和 PDF 中抽取可追溯的结构化字段。

本文件先合成两张确定性的发票/报表截图，再把它们封装成两页 PDF。运行时调用 Poppler
的 pdftoppm 把 PDF 页面重新渲染成 PPM 图像，然后经过二值化、行检测、字距相位对齐、
模板 OCR、字段解析、表格重建和跨字段校验，最终输出结构化报告、证据卡和 Trace。

这里使用的是教学用 5×7 点阵字体识别器，不是通用 OCR 引擎。它的价值是把“像素如何
变成带页码、边界框和置信度的证据”完整跑通；生产环境可以把 OCRBackend 换成
PaddleOCR、Tesseract、云 OCR 或视觉模型，但页码、坐标、置信度和校验边界仍应保留。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zlib
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Sequence


# 所有默认产物落在当前课程目录内，读者删除目录即可回到干净状态。
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_FIXTURE_DIR = PROJECT_DIR / "fixtures"
DEFAULT_PDF = DEFAULT_FIXTURE_DIR / "statement.pdf"
DEFAULT_REPORT = PROJECT_DIR / "multimodal-report.json"
DEFAULT_EVIDENCE = PROJECT_DIR / "evidence-cards.json"
DEFAULT_TRACE = PROJECT_DIR / "ocr-trace.jsonl"

# 页面尺寸与点阵渲染参数固定，确保每次运行得到相同像素和相同 OCR 结果。
PAGE_WIDTH = 960
PAGE_HEIGHT = 540
GLYPH_WIDTH = 5
GLYPH_HEIGHT = 7
GLYPH_SCALE = 3
CELL_WIDTH = GLYPH_WIDTH * GLYPH_SCALE
CELL_HEIGHT = GLYPH_HEIGHT * GLYPH_SCALE
CELL_ADVANCE = CELL_WIDTH + GLYPH_SCALE
# PDF 重新栅格化会在黑字边缘产生浅灰抗锯齿；阈值过高会把灰边当成墨迹并撑宽字形。
INK_THRESHOLD = 150
LOW_CONFIDENCE_THRESHOLD = 0.85

# 发票 TOTAL 行第 13 个字符（从 0 开始数）是数字 8；故意补一个像素，制造低置信度。
INVOICE_DAMAGE = {(6, 12): {(3, 0)}}

# 5×7 点阵字体只覆盖本课票据所需的 ASCII 字符，避免依赖系统字体和外部 OCR 服务。
BITMAP_FONT: dict[str, tuple[str, ...]] = {
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "10000", "11110", "00001", "00001", "11110"),
    "6": ("01110", "10000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00001", "01110"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "00010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "10101", "01010"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    " ": ("00000",) * 7,
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    ".": ("00000", "00000", "00000", "00000", "00000", "00110", "00110"),
}


# 输入格式、外部命令、PDF 渲染或 OCR 结构不符合预期时抛出，CLI 统一转为失败退出码。
class MultimodalError(RuntimeError):
    """多模态输入流水线的可预期失败。"""


# 保存像素矩形，JSON 统一使用左上角和右下角坐标，便于后续在页面中高亮证据。
@dataclass(frozen=True)
class BBox:
    """页面中的像素边界框。"""

    x0: int
    y0: int
    x1: int
    y1: int

    # 把边界框转换为可序列化对象，并保留宽高供断言检查空框。
    def to_dict(self) -> dict[str, int]:
        """输出 JSON 边界框。"""
        return {
            "x0": self.x0,
            "y0": self.y0,
            "x1": self.x1,
            "y1": self.y1,
            "width": self.x1 - self.x0,
            "height": self.y1 - self.y0,
        }


# 合并多个边界框；字段和整行证据经常由多个字符单元格组成。
def union_bboxes(boxes: Iterable[BBox]) -> BBox:
    """计算一组边界框的最小外接矩形。"""
    items = list(boxes)
    if not items:
        raise MultimodalError("不能合并空边界框集合")
    return BBox(
        min(box.x0 for box in items),
        min(box.y0 for box in items),
        max(box.x1 for box in items),
        max(box.y1 for box in items),
    )


# 一条 OCR 候选字符，similarity 越接近 1 表示与模板越相似。
@dataclass(frozen=True)
class GlyphCandidate:
    """单个字符模板的匹配候选。"""

    char: str
    similarity: float

    # 输出候选字符和相似度，报告会保留第二名以解释低置信度来源。
    def to_dict(self) -> dict[str, Any]:
        """序列化字符候选。"""
        return {"char": self.char, "similarity": self.similarity}


# 一个字符单元格的识别结果，包含字符、置信度、坐标和候选列表。
@dataclass(frozen=True)
class GlyphEvidence:
    """可回溯到页面坐标的字符证据。"""

    char: str
    confidence: float
    bbox: BBox
    candidates: tuple[GlyphCandidate, ...]

    # 低置信度字符必须保留候选，否则复核人员只能看到一个没有解释的错误字符。
    def to_dict(self) -> dict[str, Any]:
        """序列化字符证据。"""
        return {
            "char": self.char,
            "confidence": self.confidence,
            "bbox": self.bbox.to_dict(),
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }


# OCR 词元保存连续非空格字符的范围，表格列定位会用到它的横向位置。
@dataclass(frozen=True)
class OcrToken:
    """一行文字中的连续词元。"""

    text: str
    bbox: BBox
    confidence: float

    # 输出词元文本、坐标和最低字符置信度。
    def to_dict(self) -> dict[str, Any]:
        """序列化 OCR 词元。"""
        return {
            "text": self.text,
            "bbox": self.bbox.to_dict(),
            "confidence": self.confidence,
        }


# 一行 OCR 结果同时保留整行文本、字符证据和词元，字段抽取无需重新访问图片。
@dataclass(frozen=True)
class OcrLine:
    """一个文本行的完整识别结果。"""

    page: int
    text: str
    bbox: BBox
    confidence: float
    glyphs: tuple[GlyphEvidence, ...]
    tokens: tuple[OcrToken, ...]

    # 摘要输出行文本与边界框，完整字符细节留在证据卡中。
    def to_dict(self) -> dict[str, Any]:
        """序列化行摘要。"""
        return {
            "page": self.page,
            "text": self.text,
            "bbox": self.bbox.to_dict(),
            "confidence": self.confidence,
            "tokens": [token.to_dict() for token in self.tokens],
        }


# 一页 OCR 结果用于确认 PDF 页数和文字行数，并作为字段抽取的输入。
@dataclass(frozen=True)
class PageOCR:
    """单个 PDF 页面的 OCR 输出。"""

    page: int
    width: int
    height: int
    lines: tuple[OcrLine, ...]

    # 输出页面尺寸、行数和高层文字，避免报告过大。
    def to_dict(self) -> dict[str, Any]:
        """序列化页面摘要。"""
        return {
            "page": self.page,
            "width": self.width,
            "height": self.height,
            "line_count": len(self.lines),
            "lines": [line.to_dict() for line in self.lines],
        }


# 字段证据把一个业务值绑定到页码、原文、坐标和置信度，是后续 RAG 引用的最小单元。
@dataclass(frozen=True)
class FieldEvidence:
    """一个业务字段的抽取证据。"""

    field_id: str
    document: str
    name: str
    value: str
    page: int
    bbox: BBox
    raw_text: str
    confidence: float
    review_required: bool
    candidates: tuple[GlyphCandidate, ...] = field(default_factory=tuple)

    # 证据卡禁止只保留 value，必须同时输出页码、原文和坐标。
    def to_card(self) -> dict[str, Any]:
        """输出可交给复核页面或 RAG 的证据卡。"""
        return {
            "field_id": self.field_id,
            "document": self.document,
            "name": self.name,
            "value": self.value,
            "page": self.page,
            "bbox": self.bbox.to_dict(),
            "raw_text": self.raw_text,
            "confidence": self.confidence,
            "review_required": self.review_required,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }


# 表格行保留分类、金额、坐标和置信度，便于重建列结构与复核单行金额。
@dataclass(frozen=True)
class TableRow:
    """报表费用表的一行。"""

    category: str
    amount: str
    category_bbox: BBox
    amount_bbox: BBox
    bbox: BBox
    confidence: float

    # 输出表格行及证据位置。
    def to_dict(self) -> dict[str, Any]:
        """序列化表格行。"""
        return {
            "category": self.category,
            "amount": self.amount,
            "category_bbox": self.category_bbox.to_dict(),
            "amount_bbox": self.amount_bbox.to_dict(),
            "bbox": self.bbox.to_dict(),
            "confidence": self.confidence,
        }


# 表格结果包含列名、行列表和合计，后续校验不依赖截图中的印刷合计。
@dataclass(frozen=True)
class TableEvidence:
    """从截图重建出的费用表。"""

    columns: tuple[str, str]
    rows: tuple[TableRow, ...]
    page: int
    total: str

    # 输出列、行、合计和页码。
    def to_dict(self) -> dict[str, Any]:
        """序列化表格结构。"""
        return {
            "columns": list(self.columns),
            "rows": [row.to_dict() for row in self.rows],
            "page": self.page,
            "total": self.total,
        }


# 校验结果记录每条业务恒等式的左右值，失败时可以定位是 OCR 错误还是业务不一致。
@dataclass(frozen=True)
class ValidationResult:
    """跨字段业务校验结果。"""

    checks: tuple[dict[str, Any], ...]
    passed: bool

    # 输出所有校验项和总体结果。
    def to_dict(self) -> dict[str, Any]:
        """序列化校验结果。"""
        return {"checks": list(self.checks), "passed": self.passed}


# 点阵文档渲染器负责生成确定性的票据截图，不参与 OCR 解析。
class DocumentRenderer:
    """把文本行绘制成 RGB 像素图。"""

    # 初始化白底画布，后续文字和面板都绘制在内存像素缓冲区中。
    def __init__(self, width: int, height: int) -> None:
        self.width = width
        self.height = height
        self.pixels = bytearray((248, 250, 252) * (width * height))

    # 写入一个 RGB 像素；越界坐标直接忽略，避免裁剪逻辑散落在各绘图函数中。
    def set_pixel(self, x: int, y: int, color: tuple[int, int, int]) -> None:
        """设置单个像素颜色。"""
        if not (0 <= x < self.width and 0 <= y < self.height):
            return
        offset = (y * self.width + x) * 3
        self.pixels[offset : offset + 3] = bytes(color)

    # 填充矩形用于绘制白色内容面板，不画深色边框，避免干扰 OCR 行检测。
    def fill_rect(self, x: int, y: int, width: int, height: int, color: tuple[int, int, int]) -> None:
        """填充一个实心矩形。"""
        row = bytes(color) * width
        for current_y in range(y, y + height):
            if not 0 <= current_y < self.height:
                continue
            start = (current_y * self.width + x) * 3
            self.pixels[start : start + len(row)] = row

    # 把一个 5×7 字形放大成 3×3 像素块；damage 只修改当前字形的临时候选。
    def draw_glyph(
        self,
        char: str,
        x: int,
        y: int,
        damage: set[tuple[int, int]],
    ) -> None:
        """绘制一个字符单元格。"""
        pattern = [list(row) for row in BITMAP_FONT[char]]
        for row, column in damage:
            pattern[row][column] = "1"
        for row_index, row in enumerate(pattern):
            for column_index, bit in enumerate(row):
                if bit != "1":
                    continue
                left = x + column_index * GLYPH_SCALE
                top = y + row_index * GLYPH_SCALE
                self.fill_rect(left, top, GLYPH_SCALE, GLYPH_SCALE, (15, 23, 42))

    # 按固定字距绘制多行文本，并在指定行和字符位置注入像素损伤。
    def draw_text(
        self,
        lines: Sequence[str],
        start_x: int,
        start_y: int,
        line_gap: int,
        damage_specs: dict[tuple[int, int], set[tuple[int, int]]] | None = None,
    ) -> None:
        """绘制多行等宽点阵文本。"""
        specs = damage_specs or {}
        for line_index, line in enumerate(lines):
            y = start_y + line_index * (CELL_HEIGHT + line_gap)
            for char_index, char in enumerate(line):
                x = start_x + char_index * CELL_ADVANCE
                damage = specs.get((line_index, char_index), set())
                self.draw_glyph(char, x, y, damage)

    # 以二进制 PPM 格式保存 RGB 画布，标准库即可读取且没有压缩依赖。
    def save_ppm(self, path: Path) -> None:
        """把画布写入 P6 PPM 文件。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        header = f"P6\n{self.width} {self.height}\n255\n".encode("ascii")
        path.write_bytes(header + bytes(self.pixels))


# PPM 读入后的内存图像，channels 固定为 3，后续统一转成二值图。
@dataclass(frozen=True)
class RasterImage:
    """从 PPM 读取的 RGB 图像。"""

    width: int
    height: int
    pixels: bytes

    # 读取指定像素的 RGB；坐标越界属于程序错误，直接抛出便于发现。
    def rgb(self, x: int, y: int) -> tuple[int, int, int]:
        """返回像素颜色。"""
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise MultimodalError(f"像素坐标越界：({x}, {y})")
        offset = (y * self.width + x) * 3
        return self.pixels[offset], self.pixels[offset + 1], self.pixels[offset + 2]

    # 用亮度阈值把彩色页面变成墨迹/背景两种状态，避免后续算法反复读取 RGB。
    def to_binary(self, threshold: int = INK_THRESHOLD) -> "BinaryImage":
        """把 RGB 图像转成二值墨迹图。"""
        values = bytearray(self.width * self.height)
        for index in range(self.width * self.height):
            offset = index * 3
            red, green, blue = self.pixels[offset], self.pixels[offset + 1], self.pixels[offset + 2]
            luminance = (red * 299 + green * 587 + blue * 114) // 1000
            values[index] = 1 if luminance < threshold else 0
        return BinaryImage(self.width, self.height, bytes(values))


# 二值图保存 0/1 墨迹，所有 OCR 投影和字符匹配都从这里读取。
@dataclass(frozen=True)
class BinaryImage:
    """二值化后的页面。"""

    width: int
    height: int
    pixels: bytes

    # 返回一个位置是否为墨迹；越界按背景处理，允许边界单元格被安全裁剪。
    def ink(self, x: int, y: int) -> bool:
        """查询墨迹状态。"""
        if not (0 <= x < self.width and 0 <= y < self.height):
            return False
        return self.pixels[y * self.width + x] == 1

    # 统计每一行的墨迹数量，用于把文本行从页面中切出来。
    def row_counts(self) -> list[int]:
        """计算水平投影。"""
        return [
            sum(self.pixels[y * self.width : (y + 1) * self.width])
            for y in range(self.height)
        ]

    # 统计每一列的墨迹数量，用于估算行内左右边界。
    def column_counts(self) -> list[int]:
        """计算垂直投影。"""
        counts = [0] * self.width
        for y in range(self.height):
            offset = y * self.width
            for x in range(self.width):
                counts[x] += self.pixels[offset + x]
        return counts


# 文本行在页面纵轴上的范围及该行墨迹的左右边界。
@dataclass(frozen=True)
class LineBand:
    """一个候选文本行。"""

    y0: int
    y1: int
    left: int
    right: int


# 版面分析把页面切成文本行，减少后续 OCR 的搜索范围。
class LayoutAnalyzer:
    """从二值图中检测文本行。"""

    # 保存最小行高和行间允许的空隙，过滤孤立噪点并避免把一条文字拆成多行。
    def __init__(self, minimum_ink_per_row: int = 6, maximum_blank_gap: int = 1) -> None:
        self.minimum_ink_per_row = minimum_ink_per_row
        self.maximum_blank_gap = maximum_blank_gap

    # 根据水平投影合并连续墨迹行，并计算每个行带的左右边界。
    def analyze(self, image: BinaryImage) -> tuple[LineBand, ...]:
        """检测页面中的所有文本行。"""
        counts = image.row_counts()
        active_rows = [index for index, count in enumerate(counts) if count >= self.minimum_ink_per_row]
        if not active_rows:
            return ()

        groups: list[list[int]] = [[active_rows[0]]]
        for row in active_rows[1:]:
            if row - groups[-1][-1] <= self.maximum_blank_gap + 1:
                groups[-1].append(row)
            else:
                groups.append([row])

        bands: list[LineBand] = []
        for group in groups:
            # 文本行从第一行真实墨迹开始；向外扩一行会把后续 3×3 采样整体错位。
            y0 = max(0, group[0])
            y1 = min(image.height, group[-1] + 1)
            if y1 - y0 < GLYPH_HEIGHT:
                continue
            left = image.width
            right = -1
            for y in range(y0, y1):
                for x in range(image.width):
                    if image.ink(x, y):
                        left = min(left, x)
                        right = max(right, x)
            if right >= left:
                bands.append(LineBand(y0, y1, left, right))
        return tuple(bands)


# 点阵 OCR 通过固定字距的相位搜索和 5×7 模板匹配，把行图像解码成字符证据。
class BitmapOCR:
    """教学用的等宽点阵 OCR。"""

    # 预先计算每个字符展开后的 35 位模板，匹配时无需重复解析字符串。
    def __init__(self) -> None:
        self.templates = {
            char: tuple(int(bit) for row in rows for bit in row)
            for char, rows in BITMAP_FONT.items()
        }
        self.layout = LayoutAnalyzer()

    # 对一页执行行检测、相位选择、字符识别和词元构建，输出完整页面证据。
    def recognize_page(self, image: BinaryImage, page_number: int) -> PageOCR:
        """识别一页二值图。"""
        lines: list[OcrLine] = []
        for band in self.layout.analyze(image):
            start_x = self._choose_phase(image, band)
            line = self._decode_line(image, page_number, band, start_x)
            if line.text.strip():
                lines.append(line)
        return PageOCR(page_number, image.width, image.height, tuple(lines))

    # 尝试第一个字符单元格的不同起点，选择平均模板距离最低的相位。
    def _choose_phase(self, image: BinaryImage, band: LineBand) -> int:
        # 5×7 字形最左侧最多留一个缩放像素，搜索过宽会制造无意义的行首空格。
        best_start = max(0, band.left - GLYPH_SCALE * 2)
        best_score = float("inf")
        for start_x in range(max(0, band.left - GLYPH_SCALE * 2), band.left + 1):
            total_distance = 0
            non_blank_cells = 0
            x = start_x
            while x <= band.right + CELL_ADVANCE:
                pattern = self._sample_cell(image, x, band.y0)
                if any(pattern):
                    distance, _, _ = self._match_pattern(pattern)
                    total_distance += distance
                    non_blank_cells += 1
                x += CELL_ADVANCE
            if non_blank_cells == 0:
                continue
            score = total_distance / non_blank_cells
            if score < best_score:
                best_score = score
                best_start = start_x
        return best_start

    # 从字符单元格中按 3×3 块多数投票恢复 5×7 位图，抵消渲染边缘的抗锯齿。
    def _sample_cell(self, image: BinaryImage, x: int, y: int) -> tuple[int, ...]:
        bits: list[int] = []
        for row in range(GLYPH_HEIGHT):
            for column in range(GLYPH_WIDTH):
                ink_count = 0
                for offset_y in range(GLYPH_SCALE):
                    for offset_x in range(GLYPH_SCALE):
                        if image.ink(x + column * GLYPH_SCALE + offset_x, y + row * GLYPH_SCALE + offset_y):
                            ink_count += 1
                bits.append(1 if ink_count >= 4 else 0)
        return tuple(bits)

    # 计算当前字符与所有模板的汉明距离，并用“绝对相似度 + 与第二名的间隔”生成置信度。
    def _match_pattern(self, pattern: tuple[int, ...]) -> tuple[int, GlyphCandidate, tuple[GlyphCandidate, ...]]:
        if not any(pattern):
            space = GlyphCandidate(" ", 1.0)
            return 0, space, (space,)

        candidates: list[GlyphCandidate] = []
        for char, template in self.templates.items():
            distance = sum(left != right for left, right in zip(pattern, template))
            similarity = 1.0 - distance / 35.0
            candidates.append(GlyphCandidate(char, round(similarity, 3)))
        candidates.sort(key=lambda item: (-item.similarity, item.char))
        top = candidates[0]
        second = candidates[1]
        distance = round((1.0 - top.similarity) * 35)

        # 只靠第一名相似度会把“勉强正确”误判为可信；与第二名太接近时必须降低置信度。
        separation = top.similarity - second.similarity
        confidence = min(top.similarity, 0.55 + separation * 6.0)
        top = GlyphCandidate(top.char, top.similarity)
        return distance, top, tuple(candidates[:3]) if confidence < LOW_CONFIDENCE_THRESHOLD else (top,)

    # 按选定相位逐格解码，空格也保留坐标；最后去掉行尾空格以恢复自然文本。
    def _decode_line(self, image: BinaryImage, page: int, band: LineBand, start_x: int) -> OcrLine:
        glyphs: list[GlyphEvidence] = []
        x = start_x
        while x <= band.right + CELL_ADVANCE:
            pattern = self._sample_cell(image, x, band.y0)
            _, top, candidates = self._match_pattern(pattern)
            confidence = min(
                top.similarity,
                0.55 + (top.similarity - candidates[1].similarity) * 6.0
                if len(candidates) > 1
                else 1.0,
            )
            bbox = BBox(x, band.y0, x + CELL_WIDTH, band.y0 + CELL_HEIGHT)
            glyphs.append(
                GlyphEvidence(
                    char=top.char,
                    confidence=round(confidence, 3),
                    bbox=bbox,
                    candidates=candidates,
                )
            )
            x += CELL_ADVANCE

        while glyphs and glyphs[-1].char == " ":
            glyphs.pop()
        text = "".join(glyph.char for glyph in glyphs)
        if not text:
            raise MultimodalError("检测到空文本行")
        non_space = [glyph for glyph in glyphs if glyph.char != " "]
        line_bbox = union_bboxes(glyph.bbox for glyph in non_space)
        line_confidence = min(glyph.confidence for glyph in non_space)
        tokens = self._build_tokens(glyphs)
        return OcrLine(
            page=page,
            text=text,
            bbox=line_bbox,
            confidence=round(line_confidence, 3),
            glyphs=tuple(glyphs),
            tokens=tokens,
        )

    # 把连续非空格字符合并为词元，为表格列和字段跨度提供横向坐标。
    def _build_tokens(self, glyphs: Sequence[GlyphEvidence]) -> tuple[OcrToken, ...]:
        tokens: list[OcrToken] = []
        current: list[GlyphEvidence] = []
        for glyph in glyphs + [GlyphEvidence(" ", 1.0, BBox(0, 0, 0, 0), ())]:
            if glyph.char == " ":
                if current:
                    tokens.append(
                        OcrToken(
                            text="".join(item.char for item in current),
                            bbox=union_bboxes(item.bbox for item in current),
                            confidence=min(item.confidence for item in current),
                        )
                    )
                    current = []
            else:
                current.append(glyph)
        return tuple(tokens)


# 读取 PPM 文件时同时处理空白、注释和二进制像素段。
def read_ppm(path: Path) -> RasterImage:
    """读取 P6 二进制 PPM。"""
    data = path.read_bytes()
    index = 0
    fields: list[bytes] = []
    while len(fields) < 4:
        while index < len(data) and data[index] in b" \t\r\n":
            index += 1
        if index < len(data) and data[index : index + 1] == b"#":
            while index < len(data) and data[index] not in b"\r\n":
                index += 1
            continue
        start = index
        while index < len(data) and data[index] not in b" \t\r\n":
            index += 1
        if start == index:
            raise MultimodalError(f"PPM 头部不完整：{path}")
        fields.append(data[start:index])
    while index < len(data) and data[index] in b" \t\r\n":
        index += 1
    if fields[0] != b"P6":
        raise MultimodalError(f"只支持 P6 PPM：{path}")
    width = int(fields[1])
    height = int(fields[2])
    maximum = int(fields[3])
    if maximum != 255:
        raise MultimodalError(f"PPM 最大值必须为 255：{path}")
    expected = width * height * 3
    pixels = data[index:]
    if len(pixels) != expected:
        raise MultimodalError(f"PPM 像素长度错误：期望 {expected}，实际 {len(pixels)}")
    return RasterImage(width, height, pixels)


# 最小 PDF 写入器把两张 RGB 截图封装成两页 PDF，供真实渲染器重新栅格化。
class PdfBuilder:
    """生成包含页面图像 XObject 的最小 PDF。"""

    # 保存每页的宽高和原始 RGB 数据，真正对象编号在 build() 中按页生成。
    def __init__(self, pages: Sequence[tuple[int, int, bytes]]) -> None:
        if not pages:
            raise MultimodalError("PDF 至少需要一页")
        self.pages = pages

    # 组装 Catalog、Pages、Page、Content 和 Image 对象，并写入正确的 xref 偏移。
    def build(self, path: Path) -> None:
        """构建并保存 PDF。"""
        objects: list[bytes] = []
        page_object_ids: list[int] = []
        next_id = 3
        page_entries: list[tuple[int, tuple[int, int, bytes]]] = []
        for page in self.pages:
            page_entries.append((next_id, page))
            page_object_ids.append(next_id)
            next_id += 3

        objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
        kids = " ".join(f"{object_id} 0 R" for object_id in page_object_ids)
        objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_object_ids)} >>".encode("ascii"))

        for index, (page_object_id, (width, height, pixels)) in enumerate(page_entries, start=1):
            content_object_id = page_object_id + 1
            image_object_id = page_object_id + 2
            content = f"q {width} 0 0 {height} 0 0 cm /Im{index} Do Q\n".encode("ascii")
            page_object = (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
                f"/Resources << /XObject << /Im{index} {image_object_id} 0 R >> >> "
                f"/Contents {content_object_id} 0 R >>"
            ).encode("ascii")
            objects.append(page_object)
            objects.append(
                b"<< /Length " + str(len(content)).encode("ascii") + b" >>\nstream\n"
                + content
                + b"endstream"
            )
            compressed = zlib.compress(pixels, level=9)
            image_object = (
                f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} "
                f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode "
                f"/Length {len(compressed)} >>\nstream\n"
            ).encode("ascii")
            objects.append(image_object + compressed + b"\nendstream")

        output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0]
        for object_id, payload in enumerate(objects, start=1):
            offsets.append(len(output))
            output.extend(f"{object_id} 0 obj\n".encode("ascii"))
            output.extend(payload)
            output.extend(b"\nendobj\n")
        xref_offset = len(output)
        output.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
        output.extend(b"0000000000 65535 f \n")
        for offset in offsets[1:]:
            output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
        output.extend(
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes(output))


# 生成两张受控票据截图和对应 PDF；这是输入样本，不是从网络下载的第三方文件。
def generate_fixtures(fixture_dir: Path) -> dict[str, Path]:
    """生成截图和两页 PDF。"""
    fixture_dir.mkdir(parents=True, exist_ok=True)
    invoice_path = fixture_dir / "invoice.ppm"
    report_path = fixture_dir / "report.ppm"
    pdf_path = fixture_dir / "statement.pdf"

    invoice_lines = (
        "INVOICE INV-2026-11",
        "VENDOR WEST LAKE HOTEL",
        "DATE 2026-11-18",
        "ITEM EXP-1001",
        "SUBTOTAL 1203.20",
        "TAX 76.80",
        "TOTAL CNY 1280.00",
    )
    report_lines = (
        "REPORT RPT-2026-11",
        "PERIOD 2026-11",
        "REVENUE 9600.00",
        "EXPENSE 1280.00",
        "PROFIT 8320.00",
        "TABLE EXPENSES",
        "CATEGORY AMOUNT",
        "HOTEL 900.00",
        "MEALS 250.00",
        "TRANSPORT 130.00",
    )

    invoice = DocumentRenderer(PAGE_WIDTH, PAGE_HEIGHT)
    invoice.fill_rect(40, 40, PAGE_WIDTH - 80, PAGE_HEIGHT - 80, (255, 255, 255))
    invoice.draw_text(invoice_lines, 72, 82, 24, INVOICE_DAMAGE)
    invoice.save_ppm(invoice_path)

    report = DocumentRenderer(PAGE_WIDTH, PAGE_HEIGHT)
    report.fill_rect(40, 40, PAGE_WIDTH - 80, PAGE_HEIGHT - 80, (255, 255, 255))
    report.draw_text(report_lines, 72, 64, 18)
    report.save_ppm(report_path)

    PdfBuilder(
        (
            (PAGE_WIDTH, PAGE_HEIGHT, bytes(invoice.pixels)),
            (PAGE_WIDTH, PAGE_HEIGHT, bytes(report.pixels)),
        )
    ).build(pdf_path)
    return {"invoice": invoice_path, "report": report_path, "pdf": pdf_path}


# 计算文件摘要，用来证明报告对应的是哪一份截图、PDF 或代码产物。
def file_sha256(path: Path) -> str:
    """计算文件 SHA-256。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# JSON 报告和证据卡都采用临时文件替换，避免异常中断留下半截文件。
def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子写入 JSON 文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


# Trace 每次运行先清空旧文件，再逐行追加结构化事件，便于复盘每一步输入与判断。
class TraceRecorder:
    """记录多模态流水线事件。"""

    # 创建 trace 文件并清空旧内容，防止两次运行的页数和置信度混在一起。
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("", encoding="utf-8")
        self.count = 0

    # 追加一条 JSONL 事件；写入失败必须立即终止，否则报告会缺少审计证据。
    def emit(self, event: str, **fields: Any) -> None:
        """记录一个流水线事件。"""
        payload = {"event": event, **fields}
        try:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self.count += 1
        except OSError as error:
            raise MultimodalError(f"无法写入 Trace：{self.path}") from error


# 调用外部 pdftoppm 把 PDF 栅格化，并强制 30 秒超时防止坏文件卡住进程。
def render_pdf_pages(pdf_path: Path, output_dir: Path, trace: TraceRecorder) -> tuple[Path, ...]:
    """把 PDF 页面渲染成 PPM 图像。"""
    executable = shutil.which("pdftoppm")
    if executable is None:
        raise MultimodalError(
            "找不到 pdftoppm。macOS 可执行 brew install poppler；"
            "Ubuntu/Debian 可执行 sudo apt install poppler-utils。"
        )
    output_dir.mkdir(parents=True, exist_ok=True)
    for old_page in output_dir.glob("page-*.ppm"):
        old_page.unlink()
    prefix = output_dir / "page"
    # pdftoppm 在不指定 -png/-jpeg 时默认输出 PPM；不要臆造 -ppm 参数。
    command = [executable, "-r", "72", "-f", "1", "-l", "2", str(pdf_path), str(prefix)]
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired as error:
        raise MultimodalError("pdftoppm 渲染超过 30 秒，已终止") from error
    except OSError as error:
        raise MultimodalError(f"无法启动 pdftoppm：{error}") from error
    if completed.returncode != 0:
        message = completed.stderr.strip() or completed.stdout.strip() or "未知错误"
        raise MultimodalError(f"pdftoppm 渲染失败：{message}")
    pages = tuple(sorted(output_dir.glob("page-*.ppm"), key=lambda path: int(path.stem.split("-")[-1])))
    if len(pages) != 2:
        raise MultimodalError(f"期望渲染 2 页，实际得到 {len(pages)} 页")
    trace.emit("pdf_rendered", page_count=len(pages), files=[path.name for path in pages])
    return pages


# 在目标行中查找正则表达式，并返回匹配对象供字段值、坐标和原文复用。
def find_match(lines: Sequence[OcrLine], pattern: str) -> tuple[OcrLine, re.Match[str]]:
    """查找第一条匹配的 OCR 行。"""
    compiled = re.compile(pattern)
    for line in lines:
        match = compiled.search(line.text)
        if match:
            return line, match
    raise MultimodalError(f"未找到字段模式：{pattern}")


# 根据字符跨度合并边界框，字段证据因此能精确落到页面坐标。
def bbox_for_span(line: OcrLine, start: int, end: int) -> BBox:
    """计算一段文本的边界框。"""
    boxes = [glyph.bbox for glyph in line.glyphs[start:end] if glyph.char != " "]
    if not boxes:
        raise MultimodalError(f"文本跨度没有可定位字符：{line.text[start:end]!r}")
    return union_bboxes(boxes)


# 字段置信度取跨度内非空格字符的最低值，任何一个模糊字符都会拉低整个字段。
def confidence_for_span(line: OcrLine, start: int, end: int) -> float:
    """计算一段文本的最低字符置信度。"""
    values = [glyph.confidence for glyph in line.glyphs[start:end] if glyph.char != " "]
    return round(min(values), 3) if values else 0.0


# 收集低置信字符的所有候选，证据卡可直接告诉复核人员 OCR 曾考虑过哪些字符。
def candidates_for_span(line: OcrLine, start: int, end: int) -> tuple[GlyphCandidate, ...]:
    """提取低置信字符的候选集合。"""
    candidates: list[GlyphCandidate] = []
    for glyph in line.glyphs[start:end]:
        if glyph.char == " " or glyph.confidence >= LOW_CONFIDENCE_THRESHOLD:
            continue
        for candidate in glyph.candidates:
            if candidate not in candidates:
                candidates.append(candidate)
    return tuple(sorted(candidates, key=lambda item: (-item.similarity, item.char)))


# 从 OCR 行中抽取一个字段，自动保留值跨度、整行原文和低置信候选。
def extract_field(
    document: str,
    field_id: str,
    name: str,
    lines: Sequence[OcrLine],
    pattern: str,
    value_group: int = 1,
) -> FieldEvidence:
    """抽取单个文本字段。"""
    line, match = find_match(lines, pattern)
    start, end = match.span(value_group)
    value = match.group(value_group)
    confidence = confidence_for_span(line, start, end)
    return FieldEvidence(
        field_id=field_id,
        document=document,
        name=name,
        value=value,
        page=line.page,
        bbox=bbox_for_span(line, start, end),
        raw_text=line.text,
        confidence=confidence,
        review_required=confidence < LOW_CONFIDENCE_THRESHOLD,
        candidates=candidates_for_span(line, start, end),
    )


# 发票字段集合固定为编号、供应商、日期、项目号、小计、税额和总额。
def extract_invoice(page: PageOCR) -> tuple[FieldEvidence, ...]:
    """抽取发票字段。"""
    lines = page.lines
    return (
        extract_field("invoice", "invoice.invoice_no", "发票编号", lines, r"INVOICE\s+([A-Z]{3}-\d{4}-\d{2})"),
        extract_field("invoice", "invoice.vendor", "供应商", lines, r"VENDOR\s+(.+)$"),
        extract_field("invoice", "invoice.issue_date", "开票日期", lines, r"DATE\s+(\d{4}-\d{2}-\d{2})"),
        extract_field("invoice", "invoice.item_id", "费用项目号", lines, r"ITEM\s+(EXP-\d{4})"),
        extract_field("invoice", "invoice.subtotal", "小计", lines, r"SUBTOTAL\s+(\d+\.\d{2})"),
        extract_field("invoice", "invoice.tax", "税额", lines, r"TAX\s+(\d+\.\d{2})"),
        extract_field("invoice", "invoice.total", "含税总额", lines, r"TOTAL\s+[A-Z]{3}\s+(\d+\.\d{2})"),
    )


# 报表摘要字段用于与发票和费用表做三方核对。
def extract_report_fields(page: PageOCR) -> tuple[FieldEvidence, ...]:
    """抽取报表摘要字段。"""
    lines = page.lines
    return (
        extract_field("report", "report.report_no", "报表编号", lines, r"REPORT\s+([A-Z]{3}-\d{4}-\d{2})"),
        extract_field("report", "report.period", "报表期间", lines, r"PERIOD\s+(\d{4}-\d{2})"),
        extract_field("report", "report.revenue", "收入", lines, r"REVENUE\s+(\d+\.\d{2})"),
        extract_field("report", "report.expense", "费用", lines, r"EXPENSE\s+(\d+\.\d{2})"),
        extract_field("report", "report.profit", "利润", lines, r"PROFIT\s+(\d+\.\d{2})"),
    )


# 表格抽取从 TABLE EXPENSES 后逐行匹配分类和金额，并独立计算合计。
def extract_expense_table(page: PageOCR) -> TableEvidence:
    """重建报表费用表。"""
    start_index: int | None = None
    columns: tuple[str, str] | None = None
    rows: list[TableRow] = []
    pattern = re.compile(r"^([A-Z]+)\s+(\d+\.\d{2})$")
    for index, line in enumerate(page.lines):
        if line.text == "TABLE EXPENSES":
            start_index = index
            continue
        if start_index is None:
            continue
        if line.text == "CATEGORY AMOUNT":
            columns = ("CATEGORY", "AMOUNT")
            continue
        match = pattern.match(line.text)
        if match:
            category_start, category_end = match.span(1)
            amount_start, amount_end = match.span(2)
            category_confidence = confidence_for_span(line, category_start, category_end)
            amount_confidence = confidence_for_span(line, amount_start, amount_end)
            rows.append(
                TableRow(
                    category=match.group(1),
                    amount=match.group(2),
                    category_bbox=bbox_for_span(line, category_start, category_end),
                    amount_bbox=bbox_for_span(line, amount_start, amount_end),
                    bbox=line.bbox,
                    confidence=round(min(category_confidence, amount_confidence), 3),
                )
            )
    if columns is None or not rows:
        raise MultimodalError("未找到完整的费用表")
    total = sum((Decimal(row.amount) for row in rows), Decimal("0.00"))
    return TableEvidence(columns=columns, rows=tuple(rows), page=page.page, total=f"{total:.2f}")


# 金额字符串统一转 Decimal，避免二进制浮点让 1203.20 + 76.80 出现尾数误差。
def decimal_amount(value: str) -> Decimal:
    """把金额文本转换为精确十进制数。"""
    try:
        return Decimal(value)
    except InvalidOperation as error:
        raise MultimodalError(f"非法金额：{value}") from error


# 建立发票、报表和费用表之间的四条业务恒等式，并记录每条恒等式的左右值。
def validate_documents(
    invoice: Sequence[FieldEvidence],
    report: Sequence[FieldEvidence],
    table: TableEvidence,
) -> ValidationResult:
    """校验跨文档金额一致性。"""
    invoice_values = {field.field_id: field.value for field in invoice}
    report_values = {field.field_id: field.value for field in report}
    subtotal = decimal_amount(invoice_values["invoice.subtotal"])
    tax = decimal_amount(invoice_values["invoice.tax"])
    total = decimal_amount(invoice_values["invoice.total"])
    revenue = decimal_amount(report_values["report.revenue"])
    expense = decimal_amount(report_values["report.expense"])
    profit = decimal_amount(report_values["report.profit"])
    table_total = decimal_amount(table.total)

    checks = (
        {
            "name": "invoice_subtotal_plus_tax",
            "passed": subtotal + tax == total,
            "left": f"{subtotal + tax:.2f}",
            "right": f"{total:.2f}",
        },
        {
            "name": "invoice_total_matches_report_expense",
            "passed": total == expense,
            "left": f"{total:.2f}",
            "right": f"{expense:.2f}",
        },
        {
            "name": "table_total_matches_report_expense",
            "passed": table_total == expense,
            "left": f"{table_total:.2f}",
            "right": f"{expense:.2f}",
        },
        {
            "name": "report_revenue_minus_expense",
            "passed": revenue - expense == profit,
            "left": f"{revenue - expense:.2f}",
            "right": f"{profit:.2f}",
        },
    )
    return ValidationResult(checks=checks, passed=all(check["passed"] for check in checks))


# 负向探针把发票总额改成 1210.00，业务恒等式必须失败；否则说明校验只是写死返回 true。
def negative_validation_probe(
    invoice: Sequence[FieldEvidence],
    report: Sequence[FieldEvidence],
    table: TableEvidence,
) -> bool:
    """验证错误总额会被业务校验拒绝。"""
    tampered = tuple(
        replace(item, value="1210.00") if item.field_id == "invoice.total" else item
        for item in invoice
    )
    result = validate_documents(tampered, report, table)
    return not result.passed


# 把所有低置信字段转成复核队列；即使业务校验通过，也不能偷偷把模糊字符标成高可信。
def build_review_queue(fields: Sequence[FieldEvidence]) -> list[dict[str, Any]]:
    """生成人工复核任务。"""
    queue: list[dict[str, Any]] = []
    for item in fields:
        if not item.review_required:
            continue
        queue.append(
            {
                "field_id": item.field_id,
                "document": item.document,
                "name": item.name,
                "value": item.value,
                "page": item.page,
                "bbox": item.bbox.to_dict(),
                "confidence": item.confidence,
                "reason": "low_confidence_ocr",
                "candidates": [candidate.to_dict() for candidate in item.candidates],
            }
        )
    return queue


# 证据卡列表包含所有字段和表格行，下一课可以直接把它们作为跨模态引用来源。
def build_evidence_cards(
    invoice: Sequence[FieldEvidence],
    report: Sequence[FieldEvidence],
    table: TableEvidence,
) -> dict[str, Any]:
    """构建字段和表格证据卡。"""
    cards = [field.to_card() for field in invoice]
    cards.extend(field.to_card() for field in report)
    for row in table.rows:
        cards.append(
            {
                "field_id": f"report.table.{row.category.lower()}",
                "document": "report",
                "name": f"费用表-{row.category}",
                "value": row.amount,
                "page": table.page,
                "bbox": row.bbox.to_dict(),
                "raw_text": f"{row.category} {row.amount}",
                "confidence": row.confidence,
                "review_required": row.confidence < LOW_CONFIDENCE_THRESHOLD,
                "candidates": [],
            }
        )
    return {"card_count": len(cards), "cards": cards}


# 根据首行文本判断页面属于发票还是报表，避免按固定页序硬编码。
def detect_document_type(page: PageOCR) -> str:
    """识别页面文档类型。"""
    if not page.lines:
        raise MultimodalError(f"第 {page.page} 页没有文字")
    first = page.lines[0].text
    if first.startswith("INVOICE "):
        return "invoice"
    if first.startswith("REPORT "):
        return "report"
    raise MultimodalError(f"无法识别第 {page.page} 页文档类型：{first}")


# 把字段序列转成便于直接读取的有序字典，同时保留完整证据卡引用。
def fields_to_values(fields: Sequence[FieldEvidence]) -> dict[str, str]:
    """把字段证据转换为业务值映射。"""
    return {item.field_id.split(".", 1)[1]: item.value for item in fields}


# 运行 PDF 到结构化报告的主流程，组合渲染、OCR、字段、表格、校验和证据输出。
def extract_documents(
    pdf_path: Path,
    report_path: Path,
    evidence_path: Path,
    trace_path: Path,
    rendered_dir: Path,
) -> dict[str, Any]:
    """执行完整多模态抽取。"""
    trace = TraceRecorder(trace_path)
    trace.emit("pipeline_started", pdf=str(pdf_path), pdf_sha256=file_sha256(pdf_path))
    page_paths = render_pdf_pages(pdf_path, rendered_dir, trace)
    ocr = BitmapOCR()
    pages: list[PageOCR] = []
    for page_number, page_path in enumerate(page_paths, start=1):
        raster = read_ppm(page_path)
        if (raster.width, raster.height) != (PAGE_WIDTH, PAGE_HEIGHT):
            raise MultimodalError(
                f"第 {page_number} 页尺寸为 {raster.width}×{raster.height}，"
                f"预期 {PAGE_WIDTH}×{PAGE_HEIGHT}"
            )
        page = ocr.recognize_page(raster.to_binary(), page_number)
        pages.append(page)
        trace.emit(
            "page_recognized",
            page=page_number,
            width=page.width,
            height=page.height,
            line_count=len(page.lines),
            texts=[line.text for line in page.lines],
        )

    invoice_page = next((page for page in pages if detect_document_type(page) == "invoice"), None)
    report_page = next((page for page in pages if detect_document_type(page) == "report"), None)
    if invoice_page is None or report_page is None:
        raise MultimodalError("PDF 必须同时包含发票页和报表页")

    invoice_fields = extract_invoice(invoice_page)
    report_fields = extract_report_fields(report_page)
    table = extract_expense_table(report_page)
    for item in (*invoice_fields, *report_fields):
        trace.emit(
            "field_extracted",
            field_id=item.field_id,
            value=item.value,
            page=item.page,
            confidence=item.confidence,
            review_required=item.review_required,
        )
    trace.emit("table_extracted", page=table.page, rows=len(table.rows), total=table.total)

    validation = validate_documents(invoice_fields, report_fields, table)
    trace.emit("validation_completed", passed=validation.passed, checks=list(validation.checks))
    negative_probe_passed = negative_validation_probe(invoice_fields, report_fields, table)
    trace.emit("negative_validation_completed", rejected_invalid_total=negative_probe_passed)
    review_queue = build_review_queue((*invoice_fields, *report_fields))
    for item in review_queue:
        trace.emit("review_enqueued", field_id=item["field_id"], confidence=item["confidence"])

    evidence_payload = build_evidence_cards(invoice_fields, report_fields, table)
    checks = {
        "two_pages_rendered": len(page_paths) == 2,
        "invoice_fields_complete": all(item.value != "" for item in invoice_fields),
        "report_fields_complete": all(item.value != "" for item in report_fields),
        "table_rows_complete": len(table.rows) == 3,
        "low_confidence_detected": any(item["field_id"] == "invoice.total" for item in review_queue),
        "validation_passed": validation.passed,
        "invalid_amount_rejected": negative_probe_passed,
        "all_bboxes_non_empty": all(
            card["bbox"]["width"] > 0 and card["bbox"]["height"] > 0
            for card in evidence_payload["cards"]
        ),
        "trace_has_events": trace.count >= 10,
    }
    checks["all"] = all(checks.values())

    document_payload = {
        "checks": checks,
        "pages": [page.to_dict() for page in pages],
        "documents": {
            "invoice": {
                "fields": fields_to_values(invoice_fields),
                "evidence": [item.to_card() for item in invoice_fields],
            },
            "report": {
                "fields": fields_to_values(report_fields),
                "table": table.to_dict(),
                "evidence": [item.to_card() for item in report_fields],
            },
        },
        "validation": validation.to_dict(),
        "review_queue": review_queue,
        "evidence_card_count": evidence_payload["card_count"],
        "artifacts": {
            "pdf": str(pdf_path),
            "pdf_sha256": file_sha256(pdf_path),
            "rendered_pages": [str(path) for path in page_paths],
            "evidence_cards": str(evidence_path),
            "trace": str(trace_path),
        },
    }
    atomic_write_json(evidence_path, evidence_payload)
    atomic_write_json(report_path, document_payload)
    trace.emit("report_written", report=str(report_path), evidence=str(evidence_path), checks=checks)
    return document_payload


# 命令行生成阶段只负责创建截图与 PDF，便于读者单独检查输入样本。
def command_generate(args: argparse.Namespace) -> int:
    """执行 generate 子命令。"""
    outputs = generate_fixtures(Path(args.fixture_dir))
    for name, path in outputs.items():
        print(f"{name}: {path} sha256={file_sha256(path)}")
    return 0


# 命令行运行阶段复用现有 PDF，输出报告、证据卡和 Trace，便于反复调试 OCR。
def command_run(args: argparse.Namespace) -> int:
    """执行 run 子命令。"""
    report = extract_documents(
        Path(args.pdf),
        Path(args.output),
        Path(args.evidence),
        Path(args.trace),
        Path(args.rendered_dir),
    )
    print(f"检查：{report['checks']}")
    print(f"报告：{Path(args.output).resolve()}")
    print(f"证据卡：{Path(args.evidence).resolve()}")
    print(f"Trace：{Path(args.trace).resolve()}")
    return 0 if report["checks"]["all"] else 1


# 套件命令先重建输入，再执行完整抽取，适合作为课程最终的端到端验证。
def command_suite(args: argparse.Namespace) -> int:
    """执行 suite 子命令。"""
    outputs = generate_fixtures(Path(args.fixture_dir))
    report = extract_documents(
        outputs["pdf"],
        Path(args.output),
        Path(args.evidence),
        Path(args.trace),
        Path(args.rendered_dir),
    )
    print(f"PDF：{outputs['pdf']}")
    print(f"页面数：{len(report['pages'])}")
    print(f"发票总额：{report['documents']['invoice']['fields']['total']}")
    print(f"费用表合计：{report['documents']['report']['table']['total']}")
    print(f"复核项：{len(report['review_queue'])}")
    print(f"检查：{report['checks']}")
    print(f"报告：{Path(args.output).resolve()}")
    return 0 if report["checks"]["all"] else 1


# 组装 CLI 参数；默认路径全部指向第 52 课目录，读者无需手工替换。
def build_parser() -> argparse.ArgumentParser:
    """创建命令行解析器。"""
    parser = argparse.ArgumentParser(description="DataPilot 多模态输入与 OCR 证据链")
    subparsers = parser.add_subparsers(dest="command", required=True)

    generate = subparsers.add_parser("generate", help="生成发票截图、报表截图和两页 PDF")
    generate.add_argument("--fixture-dir", default=str(DEFAULT_FIXTURE_DIR))
    generate.set_defaults(handler=command_generate)

    run = subparsers.add_parser("run", help="从现有 PDF 抽取结构化数据")
    run.add_argument("--pdf", default=str(DEFAULT_PDF))
    run.add_argument("--output", default=str(DEFAULT_REPORT))
    run.add_argument("--evidence", default=str(DEFAULT_EVIDENCE))
    run.add_argument("--trace", default=str(DEFAULT_TRACE))
    run.add_argument("--rendered-dir", default=str(PROJECT_DIR / "rendered-pages"))
    run.set_defaults(handler=command_run)

    suite = subparsers.add_parser("suite", help="生成输入并执行全部检查")
    suite.add_argument("--fixture-dir", default=str(DEFAULT_FIXTURE_DIR))
    suite.add_argument("--output", default=str(DEFAULT_REPORT))
    suite.add_argument("--evidence", default=str(DEFAULT_EVIDENCE))
    suite.add_argument("--trace", default=str(DEFAULT_TRACE))
    suite.add_argument("--rendered-dir", default=str(PROJECT_DIR / "rendered-pages"))
    suite.set_defaults(handler=command_suite)
    return parser


# CLI 入口把可预期错误转成一行可执行提示，并返回非零退出码供 CI 判断失败。
def main(argv: Sequence[str] | None = None) -> int:
    """运行命令行入口。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except MultimodalError as error:
        print(f"流程错误：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

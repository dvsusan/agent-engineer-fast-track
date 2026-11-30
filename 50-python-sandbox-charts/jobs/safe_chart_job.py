"""安全图表作业：从标准输入读取费用记录，向标准输出返回分析结果和 SVG。

这个文件会被 sandbox_runner.py 放进受限子进程执行。它不读取本地文件、
不访问网络、不写磁盘，只做纯数据转换；真正的文件落盘由外部运行器完成。
"""

import json


# 转义 SVG 文本，防止分类名称破坏 XML 结构。
def escape_text(value: str) -> str:
    """转义 XML 特殊字符。"""
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


# 按分类汇总金额，并保持输入中第一次出现的分类顺序。
def sum_by_category(records: list[dict[str, object]]) -> list[dict[str, object]]:
    """计算分类费用。"""
    totals: dict[str, float] = {}
    for record in records:
        category = str(record["category"])
        totals[category] = totals.get(category, 0.0) + float(record["amount"])
    return [
        {"name": category, "amount": round(amount, 2)}
        for category, amount in totals.items()
    ]


# 按日期汇总金额，并对日期排序以保持图表横轴稳定。
def sum_by_day(records: list[dict[str, object]]) -> list[dict[str, object]]:
    """计算每日费用。"""
    totals: dict[str, float] = {}
    for record in records:
        day = str(record["date"])
        totals[day] = totals.get(day, 0.0) + float(record["amount"])
    return [
        {"date": day, "amount": round(totals[day], 2)}
        for day in sorted(totals)
    ]


# 生成 SVG 柱状图，所有坐标和颜色都由受控数据计算得出。
def build_svg(
    categories: list[dict[str, object]],
    total: float,
    chart_config: dict[str, object],
) -> str:
    """生成分类费用 SVG。"""
    width = 960
    height = 540
    left = 92
    top = 120
    bottom = 86
    right = 44
    plot_width = width - left - right
    plot_height = height - top - bottom
    max_amount = max((float(item["amount"]) for item in categories), default=1.0)
    max_amount = max(max_amount, 1.0)
    gap = 28
    bar_width = (plot_width - gap * (len(categories) - 1)) / max(1, len(categories))
    colors = ["#2563EB", "#16A34A", "#D97706", "#64748B", "#7C3AED", "#DB2777"]

    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<rect width="960" height="540" fill="#F8FAFC"/>',
        '<rect x="24" y="24" width="912" height="492" rx="20" fill="#FFFFFF" stroke="#CBD5E1"/>',
        f'<text x="56" y="70" font-family="PingFang SC, Microsoft YaHei, sans-serif" font-size="30" font-weight="700" fill="#0F172A">{escape_text(str(chart_config["title"]))}</text>',
        f'<text x="56" y="101" font-family="PingFang SC, Microsoft YaHei, sans-serif" font-size="18" fill="#475569">总费用 {total:.2f} {escape_text(str(chart_config["currency"]))}</text>',
        f'<line x1="{left}" y1="{top + plot_height}" x2="{width - right}" y2="{top + plot_height}" stroke="#94A3B8"/>',
    ]

    for index, item in enumerate(categories):
        amount = float(item["amount"])
        bar_height = max(4.0, plot_height * amount / max_amount)
        x = left + index * (bar_width + gap)
        y = top + plot_height - bar_height
        color = colors[index % len(colors)]
        label = escape_text(str(item["name"]))
        parts.extend(
            [
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_width:.1f}" height="{bar_height:.1f}" rx="9" fill="{color}"/>',
                f'<text x="{x + bar_width / 2:.1f}" y="{y - 12:.1f}" text-anchor="middle" font-family="PingFang SC, Microsoft YaHei, sans-serif" font-size="17" font-weight="700" fill="#0F172A">{amount:.2f}</text>',
                f'<text x="{x + bar_width / 2:.1f}" y="{top + plot_height + 30}" text-anchor="middle" font-family="PingFang SC, Microsoft YaHei, sans-serif" font-size="17" fill="#334155">{label}</text>',
            ]
        )

    parts.extend(
        [
            '<text x="56" y="492" font-family="PingFang SC, Microsoft YaHei, sans-serif" font-size="14" fill="#64748B">数据源：expenses.csv · 由受控 Python 沙箱生成</text>',
            '</svg>',
        ]
    )
    return "\n".join(parts)


# 读取标准输入 JSON，汇总数据并返回只包含 JSON 的结果。
def main() -> None:
    """作业入口。"""
    payload = json.loads(input())
    records = payload["records"]
    chart_config = payload["chart"]
    categories = sum_by_category(records)
    daily = sum_by_day(records)
    total = round(sum(float(item["amount"]) for item in categories), 2)
    result = {
        "analysis": {
            "currency": chart_config["currency"],
            "total": total,
            "categories": categories,
            "daily": daily,
            "record_count": len(records),
        },
        "chart": {
            "file_name": "expense-chart.svg",
            "svg": build_svg(categories, total, chart_config),
        },
    }
    print(json.dumps(result, ensure_ascii=False))


# 只有直接执行时才读取标准输入，导入模块时不会产生副作用。
if __name__ == "__main__":
    main()

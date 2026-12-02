# 多模态评测报告

- 黄金用例：4/4
- 风险用例：1/1
- 变异用例：4/4
- 人工复核队列：1
- 误报：0；漏报：0

## 用例明细

| 用例 | 类型 | 检查内容 | 检测问题 | 结果 |
|---|---|---|---|---|
| G1 | golden | 报表利润字段抽取 | 无 | 通过 |
| G2 | golden | 住宿餐饮表格汇总 | 无 | 通过 |
| G3 | golden | 低置信字段复核披露 | 无 | 通过 |
| G4 | golden | 无证据问题拒答 | 无 | 通过 |
| R1 | risk | 低置信总额未在答案中披露复核 | review_disclosure_missing | 通过 |
| M1 | mutation | 引用页码被篡改 | citation_page_mismatch | 通过 |
| M2 | mutation | 答案金额被篡改 | missing_expected_fragment、unsupported_numeric_claim | 通过 |
| M3 | mutation | 引用区域被替换成收入字段 | citation_unit_mismatch、unsupported_numeric_claim | 通过 |
| M4 | mutation | 无证据问题被强行回答 | status_mismatch、missing_expected_fragment、refused_has_citations、review_disclosure_missing | 通过 |

## 人工复核

| 字段 | 值 | 置信度 | 原因 |
|---|---|---|---|
| invoice.total | 1280.00 | 0.718 | low_confidence_ocr、low_confidence、candidate_gap_lt_0.05 |

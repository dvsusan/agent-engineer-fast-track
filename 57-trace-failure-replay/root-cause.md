# DataPilot Trace 根因报告

- Trace ID：`aab539fe52f5054b465127bdfe7d28e7`
- 场景：`S04`
- 根状态：`ERROR` / `tool_timeout_cache_fallback`
- 失败组件：`tool`
- 主要根因：`tool_retry_exhausted`
- 模型成功：`True`
- 工具失败：`True`
- 使用缓存：`True`
- 关联日志：`8` 条

## 时间线

| 组件 | Span | 耗时 | 状态 |
|---|---|---:|---|
| agent | agent.request | 1000.0 ms | ERROR |
| security | security.scan | 30.0 ms | UNSET |
| model | model.deepseek.generate | 200.0 ms | OK |
| tool | tool.expense.lookup | 300.0 ms | ERROR |
| tool | tool.expense.lookup | 300.0 ms | ERROR |
| cache | cache.read | 20.0 ms | OK |
| agent | answer.compose | 20.0 ms | OK |

## 处理建议

降低费用工具超时并增加熔断；缓存降级必须标注数据时间和陈旧风险。

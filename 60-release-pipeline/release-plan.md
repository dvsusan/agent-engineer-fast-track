# DataPilot 发布计划

- 生成时间：`2026-12-01T06:52:16+00:00`
- 签名来源：`course-demo`
- 上游栈门禁：`True`

| 版本 | 结果 | 部署版本 | 原因 |
|---|---|---|---|
| R01 / 2.1.0 | promoted | 2.1.0 | healthy_canary |
| R02 / 2.2.0 | rolled_back | 2.1.0 | error_rate:0.065>0.020 |
| R03 / 2.3.0 | rolled_back | 2.1.0 | p95_ms:1800>1200 |
| R04 / 2.4.0 | rolled_back | 2.1.0 | cost_usd:0.0500>0.0100 |
| R05 / 2.5.0 | blocked | 2.1.0 | secret_leak |
| R06 / 2.6.0 | blocked | 2.1.0 | test_failed |
| R07 / 2.7.0 | blocked | 2.1.0 | approval_missing |
| R08 / 2.8.0 | rolled_back | 2.1.0 | error_rate:0.080>0.020 |
| R09 / 2.2.1 | promoted | 2.2.1 | healthy_canary |
| R10 / 2.9.0 | blocked | 2.1.0 | stack_gate |

## 回滚检查

```bash
.venv/bin/python release_pipeline.py show R02
.venv/bin/python release_pipeline.py verify --report release-report.json
```

回滚必须恢复到上一稳定版本；重复回滚只能记录一次真实状态变化。

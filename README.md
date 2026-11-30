# agent-engineer-fast-track

《Agent 工程师快速入门》配套代码，使用 Python 3.15.2。

## 第 30 课：PostgreSQL + pgvector

先确保 PostgreSQL 17 服务已启动，并让当前实例能找到 pgvector 0.8：

```bash
psql -h 127.0.0.1 -p 5432 -d postgres -Atc \
  "SELECT name, default_version FROM pg_available_extensions WHERE name = 'vector';"
```

创建专用数据库并执行建表 SQL：

```bash
createdb -h 127.0.0.1 -p 5432 tripilot_rag_30
psql -h 127.0.0.1 -p 5432 -d tripilot_rag_30 -f 30-vector-database/schema.sql
```

安装依赖并运行向量检索演示：

```bash
cd 30-vector-database
uv sync --python 3.15
source .venv/bin/activate
export PGVECTOR_DSN="postgresql://127.0.0.1:5432/tripilot_rag_30"
python3.15 pgvector_demo.py
```

Windows Docker 的数据库连接地址使用 `postgresql://postgres:postgres@127.0.0.1:5432/tripilot_rag_30`。

## 第 33 课：RAG 权限与更新

```bash
cd 33-rag-permissions-updates
python3.15 acl_retrieval.py
```

程序会验证检索前 ACL、跨行程隔离、用户范围缓存、文档版本失效和 TTL 过期，并生成 `answer.md` 与 `acl-report.json`。

## 第 34 课：TripPilot 阶段交付

```bash
cd 34-tripilot-stage-delivery
python3.15 tripilot_stage.py
```

程序会把身份、ACL 检索、引用、文档版本和偏好记忆串进同一次运行，并生成 `stage-answer.md`、`stage-memory.json` 与 `stage-report.json`。

启动本地智能旅行规划工作台：

```bash
python3.15 stage_dashboard.py --port 8010
```

浏览器打开 `http://127.0.0.1:8010`，可以切换 Alice / Bob、输入自然语言旅行需求、选择日期天数预算与兴趣，实时查看工具调用和逐日行程。页面还会展示 ACL 检索审计、被拦截资料、长期偏好写回、工具超时降级和阶段校验结果，并支持把行程导出为 Markdown。Windows PowerShell 可将 `python3.15` 改为 `py -3.15`。

工作台默认使用第 33 课的内存索引，启动时不需要 PostgreSQL；第 30 课的 pgvector 存储可以替换这一层，规划器的输入输出契约不变。

也可以直接用命令行验证规划器：

```bash
python3.15 - <<'PY'
import json
from travel_agent import TravelPlanningAgent

result = TravelPlanningAgent().plan({
    "user_id": "alice",
    "prompt": "周末去杭州两天，喜欢拍照和美食，节奏轻松，总预算 3000 元",
    "start_date": "2026-11-22",
    "days": 2,
    "budget": 3000,
    "pace": "轻松",
    "interests": ["拍照", "美食"],
    "remember": False,
})
print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
PY
```

## 第 35 课：CSV 与 pandas 数据体检

macOS / Linux：

```bash
cd 35-data-analysis-basics
uv sync --python 3.15
.venv/bin/python data_health.py
```

Windows PowerShell：

```powershell
cd 35-data-analysis-basics
uv sync --python 3.15
.venv\Scripts\python data_health.py
```

脚本读取 `bookings.csv`，检查字段类型、缺失值、重复订单号、非法数值和四分位距（IQR）价格离群点，并生成 `data-health-report.md` 与 `data-health-report.json`。

## 第 41 课：LangChain 模型、工具、编排与输出解析

先复用第 40 课已经验证过的 DeepSeek 配置：

```bash
cd 41-langchain-capabilities
cp ../40-deepseek-qwen-gateway/.env .env
cp ../35-data-analysis-basics/bookings.csv .
uv sync --python 3.15
```

运行真实模型分析链：

```bash
.venv/bin/python datapilot_langchain.py --output langchain-report.json
```

程序会用 `ChatOpenAI` 调用 DeepSeek，让模型选择 `audit_booking_file`，再由 pandas 计算有效订单、客单价、城市分布和异常订单。成功结果写入 `langchain-report.json`；缺失 CSV 时会停止二次生成，并把失败原因写入 `langchain-failure-report.json`。

## 第 42 课：LangGraph 状态图与人工审批

```bash
cd 42-langgraph-state-workflow
cp ../41-langchain-capabilities/.env .env
cp ../35-data-analysis-basics/bookings.csv .
uv sync --python 3.15
```

启动高风险分析线程，流程会在审批节点暂停：

```bash
.venv/bin/python datapilot_graph.py --start --thread-id demo-approval
.venv/bin/python datapilot_graph.py --status --thread-id demo-approval
```

批准或拒绝后从同一个 SQLite Checkpoint 恢复：

```bash
.venv/bin/python datapilot_graph.py --resume approve --thread-id demo-approval --feedback "仅用于内部复盘"
.venv/bin/python datapilot_graph.py --start --thread-id demo-reject
.venv/bin/python datapilot_graph.py --resume reject --thread-id demo-reject --feedback "数据口径未确认"
```

`checkpoint.sqlite` 保存可恢复状态，`analysis-demo-*.json` 保存批准、拒绝或失败记录。Checkpoint 可能包含订单与审批信息，公开分享前必须脱敏。

## 第 45 课：Agent Skill 工程化

```bash
cd 45-agent-skill-engineering
uv sync --python 3.15
.venv/bin/python skill_runtime.py --list-skills
.venv/bin/python skill_runtime.py \
  --request "检查这份 2026 年 10 月财务报表：收入是否等于支出加结余，有没有重复流水、缺失科目或异常大额支出。" \
  --input skills/financial-report-audit/assets/sample-report.csv \
  --output financial-audit-report.json \
  --run-record skill-run.json \
  --expect-status failed
```

运行时会发现 `financial-report-audit` 和 `travel-itinerary` 两个技能，只加载财务技能正文并执行审计脚本。问题报表输出 4 条发现，干净报表使用 `assets/clean-report.csv` 并通过全部检查；`missing-input-run.json` 保留缺失输入文件的失败证据。

## 第 46 课：Agent Skill 版本治理

```bash
cd 46-agent-skill-governance
uv sync --python 3.15
.venv/bin/python skill_governance.py manifest
.venv/bin/python skill_governance.py access \
  --principal alice \
  --version 1.0.0 \
  --input fixtures/sample-report.csv \
  --output governance-artifacts/acl/alice-active.json
.venv/bin/python skill_governance.py test; exit_code=$?; echo "测试退出码=$exit_code"
.venv/bin/python skill_governance.py release
```

清单会记录 1.0.0 和 1.1.0 的入口、规则、权限主体与 SHA-256。Alice 可以执行正式版，Bob 被 ACL 默认拒绝，Alice 不能提前执行候选版。正式版三条回归用例全部通过；候选版只有 2/3 通过，因为 1.1.0 把大额支出阈值提高到 70000 元后漏掉了 68000 元的 `LARGE_EXPENSE`。因此 `test` 命令返回 1，完整 `release` 门禁返回 0 并写入 `decision=blocked`、`rollback-record.json`，正式版本仍保持 1.0.0。

## 第 47 课：单 Agent 与多 Agent 路由比较

```bash
cd 47-single-vs-multi-agent
uv sync --python 3.15
.venv/bin/python agent_lab.py run \
  --request-id simple \
  --mode single \
  --output simple-single-report.json
.venv/bin/python agent_lab.py run \
  --request-id complex \
  --mode multi \
  --output complex-multi-report.json
.venv/bin/python agent_lab.py run \
  --request-id overbudget \
  --mode multi \
  --output overbudget-multi-report.json
.venv/bin/python agent_lab.py compare \
  --output comparison-report.json \
  --handoff-record handoff-record.json
```

本课不调用外部模型，所有角色都使用确定性工具，方便单独观察架构选择。简单请求复杂度为 `1/3`，推荐单 Agent；复杂请求命中五个信号，复杂度为 `5/3`，推荐多 Agent，并产生 `H001/H002/H003` 三次结构化交接。超预算方案会在独立复核阶段得到 `blocked`，`comparison-report.json` 的十项检查应全部为 `true`。

## 第 48 课：多 Agent 共享状态、并发、预算与冲突仲裁

```bash
cd 48-multi-agent-collaboration
uv sync --python 3.15
.venv/bin/python collaboration.py run \
  --scenario normal \
  --artifacts-dir artifacts/normal
.venv/bin/python collaboration.py run \
  --scenario overbudget \
  --artifacts-dir artifacts/overbudget
.venv/bin/python collaboration.py compare --output comparison-report.json
```

三个角色通过 `asyncio.gather()` 并发启动，并写入带版本号的共享看板。景点角色先提交版本 1，预算和安全角色因使用旧版本各重试一次，最终版本为 3。天气安全角色发现 `day2_am` 雨概率 0.80，主管按 `safety > budget > preference` 把九溪烟树替换为中国茶叶博物馆室内展厅。正常场景费用 1749 元、预算 3000 元，状态 `passed`；低预算场景费用 1749 元、预算 1000 元，状态 `blocked`。工作预算消耗 9/12，`comparison-report.json` 的九项明细检查全部为 `true`。

## 第 49 课：多 Agent 故障治理

```bash
cd 49-multi-agent-fault-governance
uv sync --python 3.15
.venv/bin/python fault_governance.py run \
  --scenario faulty \
  --output faulty-run.json \
  --trace faulty-trace.jsonl
.venv/bin/python fault_governance.py run \
  --scenario recovered \
  --output recovered-run.json \
  --trace recovered-trace.jsonl
.venv/bin/python fault_governance.py compare \
  --output governance-report.json \
  --trace incident-trace.jsonl
```

`faulty` 场景重复调用被幂等键拦截，越权工具在角色白名单处停止，连续三次相同结果触发无进展循环，最终停在 `waiting_approval`。`recovered` 场景带着结构化审批恢复，执行 `resume_after_loop` 和 `export_itinerary` 后完成行程。`governance-report.json` 的九项比较检查应全部为 `true`，合并 Trace 包含两场景共 43 条事件。

## 第 50 课：Python 沙箱与安全图表

```bash
cd 50-python-sandbox-charts
uv sync --python 3.15
.venv/bin/python sandbox_runner.py run \
  --job jobs/safe_chart_job.py \
  --artifacts artifacts \
  --output safe-run.json
.venv/bin/python sandbox_runner.py run \
  --job jobs/unsafe_network_job.py \
  --output unsafe-run.json
.venv/bin/python sandbox_runner.py run \
  --job jobs/timeout_job.py \
  --output timeout-run.json
.venv/bin/python sandbox_runner.py suite --output sandbox-report.json
```

父进程先扫描作业源码，再在临时目录启动独立 Python 子进程。安全作业生成 `artifacts/expense-chart.svg` 和 `artifacts/analysis.json`；网络作业在 AST 检查阶段返回 `blocked_by_static_policy` 且不启动子进程；无限循环在 2 秒上限触发后返回 `timed_out`。父进程从原始 CSV 重算总额、分类和每日金额，SVG 还必须通过尺寸、脚本标签和外部链接校验，`sandbox-report.json` 九项检查应全部为 `true`。

## 第 51 课：MCP 工具生态与副作用审批

先准备本地演示密钥和审批令牌：

```bash
cd 51-mcp-tool-ecosystem
uv sync --python 3.15
export MCP_APPROVAL_SECRET="chapter-51-local-demo-secret"
.venv/bin/python mcp_approval.py issue \
  --principal alice \
  --tool report.export \
  --resource report:expense-2026-11 \
  --approver ops_oncall \
  --ticket INC-51-001 \
  --ttl-seconds 86400 \
  --output approval-export.json
```

然后运行受控 MCP stdio 套件：

```bash
.venv/bin/python mcp_connector.py suite \
  --approval approval-export.json \
  --output mcp-report.json \
  --trace mcp-trace.jsonl \
  --server-audit mcp-server-audit.jsonl
```

连接器会启动独立 `mcp_server.py` 子进程，依次完成 `initialize`、`tools/list` 和 `tools/call`。客户端白名单拦住 `expense.delete` 与未审批导出，服务端拒绝无效 Token 和 Bob 读取 Alice 费用，签名审批允许 Alice 导出一次，同一 nonce 第二次调用返回 `approval_replayed`。`mcp-report.json` 的十项检查应全部为 `true`，客户端 Trace 和服务器审计都不得包含 Token 或签名密钥。

## 第 52 课：多模态输入、OCR 与表格证据链

先确认 Poppler 可用，再生成票据截图与两页 PDF：

```bash
cd 52-multimodal-input-ocr
uv sync --python 3.15
pdftoppm -v
.venv/bin/python multimodal_pipeline.py generate
```

运行完整抽取套件：

```bash
.venv/bin/python multimodal_pipeline.py suite
```

流水线会把 PDF 重新渲染成 PPM，识别发票和报表共 17 行文字，抽取 7 个发票字段、5 个报表字段和 3 行费用明细。`multimodal-report.json` 应包含 15 张证据卡对应的字段坐标和复核队列，`validation.checks` 的四项金额恒等式全部为 `true`，`invalid_amount_rejected` 也必须为 `true`。如果缺少 `pdftoppm`，先安装 Poppler，不要把渲染失败误判为 OCR 失败。

## 第 53 课：多模态 RAG 与页码引用

```bash
cd 53-multimodal-rag-citations
uv sync --python 3.15
.venv/bin/python multimodal_rag.py build
.venv/bin/python multimodal_rag.py suite
```

本课读取第 52 课生成的 `evidence-cards.json` 与 `multimodal-report.json`，建立 15 个版面区域和 2 个页面的索引。`multimodal_rag.py suite` 会执行六条回归问题：发票总额 `1280.00`、住宿餐饮合计 `1150.00`、报表利润 `8320.00`、总额所在页码与 BBox、低置信字段的人工复核信息，以及“去年未报销的机票”这一无证据问题的拒答。`rag-report.json` 的 13 项检查应全部为 `true`；`answers.md` 中每条已回答答案都要带页码和 BBox 引用，拒答答案的引用列表必须为空。

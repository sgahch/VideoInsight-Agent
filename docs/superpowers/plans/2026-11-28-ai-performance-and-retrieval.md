# AI performance and retrieval implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** 实现可复用逐字稿的重生成、带来源的单视频检索问答，以及可复现的评测。

**Architecture:** 复用现有 SQLite 任务队列。重生成任务保存独立文本快照及幂等标识；检索模块按文本版本缓存可重建的词法索引。通过现有问答接口和 SSE 增量返回来源与诊断。

**Tech Stack:** Python、FastAPI、SQLite、原生 JS、pytest、node:test；无新增运行依赖。

**Spec:** `docs/superpowers/specs/2026-11-28-ai-performance-and-retrieval-design.md`

## Global Constraints

- 第一批不添加新的模型服务、向量数据库或付费 embedding，不下载新模型，不做生产部署，不改变既有 ASR 付费授权。
- 保留现有分析、评论、上传接口和 SSE delta／done／error。
- 每次来源读取先校验归属，快照不包含媒体路径、临时模型密钥。
- 评测区分合成数据和真实推理；字符数不能冒充 token 或费用。
- 连续执行；用户已确认本轮实施第一批，实施细节按现有惯例处理。

## Review Focus

- 来源删除与重生成提交并发：已接受的任务依赖自己的快照。
- 同一幂等键携带不同选项：必须拒绝冲突，不能错误复用另一请求。
- SSE 中模型伪造引用：只为服务器返回的证据创建链接。
- 中文短问题及“那它呢”追问：检索补充受限，证据不足不能伪造覆盖。
- 模型超时或重启：逐字稿完成与部分生成输出必须保持可区分。

### Task 1: 阶段重生成

**Files:** 新建 `app/regeneration.py`、`tests/test_regeneration.py`；修改 `app/main.py`、`app/workflow.py`、`app/task_queue.py`。

**Interfaces:** `RegenerateRequest(mode, idempotency_key, llm_* optional)`；`RegenerationStore(settings)` 存储私有快照与幂等关系；`run_regeneration_task(task_id, request, store)` 从快照生成结果。新任务用内部 `regenerate://` URL 路由，恢复时优先匹配此类任务，不能交给下载器。

- [ ] 先写真实 API 测试：跨账号 404、相同请求幂等、冲突 409、队列满清理、无完整逐字稿拒绝、生成失败后恢复、来源删除后新任务仍能完成、重启后 queued 恢复、重生成无下载／ASR。
- [ ] 执行 `python -m pytest tests/test_regeneration.py -q --tb=short`，观察接口缺失的失败。
- [ ] 实现私有 SQLite 快照，凭据仅保存在执行时内存，不写入快照／新任务；缺少个人凭据的重启恢复明确失败。
- [ ] 在工作流生成前持久化 `transcript_complete`，记录阶段耗时；旧 succeeded 任务允许复用，旧 failed 不推断完整性。
- [ ] 集成归属检查、队列准入及重启恢复，运行专项与队列／工作流回归，记录结果并提交。

### Task 2: 检索与引用问答

**Files:** 新建 `app/retrieval.py`、`tests/test_retrieval.py`、`tests/test_retrieval_api.py`；修改 `app/main.py`、`app/schemas.py`、`app/prompts.py`。

**Interfaces:** `prepare_evidence(task_id, result, question, history, index_dir, budget_chars=...) -> dict`，返回 `transcript`、`sources`、`diagnostics`、可选 `direct_answer`；`sources` 包含稳定 ID、任务 ID、text、可空 start/end。检索版本化缓存位于数据库旁私有 `retrieval-index/`。删除任务清理缓存。

- [ ] 先写单元测试，覆盖中文 BM25、尾部召回、预算包含历史和问题、时间戳来源、文本版本更新、无答案、短稿全文、长稿全局问答、无时间戳；执行失败测试。
- [ ] 实现分块、BM25、有限邻接块、原子版本缓存和删除；只在已授权任务上调用。
- [ ] 写 API 回归，验证普通回答兼容、sources SSE、无模型调用的无答案、来源归属、独立索引目录和删除失效；执行失败测试。
- [ ] 接入 `_prepare_task_chat`，保留未启用检索的现有接口契约，给生成模型明确的引用规则；增加 sources／diagnostics 元数据。
- [ ] 执行检索、提示词、流式和账号回归并提交。

### Task 3: 页面入口及评测

**Files:** 新建 `web/evidence.js`、`tests/evidence.test.cjs`、`scripts/evaluate_retrieval.py`、`tests/test_retrieval_evaluation.py`、`tests/fixtures/retrieval_cases.json`；修改 `web/app.js`、`web/index.html`、`web/styles.css`、`README.md`；新增 `docs/performance-retrieval.md`。

**Interfaces:** `window.VideoEvidence` 负责安全来源渲染及文本中合法引用链接；新来源区域独立于 Markdown 渲染器；问答 sources 事件更新本轮来源。重生成按钮使用当前任务和模型配置提交显式操作，不改变普通失败重试。

- [ ] 先写 Node 行为测试，验证引用 ID 白名单、HTML 转义／纯文本、无时间戳、账户切换清理、跳转时间；执行失败测试。
- [ ] 实现来源面板、合法引用链接与重新生成入口，补充对应 Python API 回归。
- [ ] 先写评测测试，固定语料至少 30 问，包含无答案和同义表达，断言报告区分输入字符、实际 usage 和模拟延迟；执行失败测试。
- [ ] 实现可复现 JSON／Markdown 报告，分别测检索质量、上下文、阶段重生成调用计数；不执行付费真实推理。
- [ ] 运行完整 Python、Node 回归，语法／差异检查，以及隔离页面验证；写入测得结果和限制。
- [ ] 独立代码审查，修复影响使用的问题并复测；完成文档及提交。

## 执行记录

本轮使用原项目 `.venv` 解释器，在工作树内 `.pytest_tmp` 隔离测试数据；避免之前系统临时目录不能供 SQLite 写入的问题。实施细节裁决和每项结果记录在本计划专属 `.superpowers/sdd/` 目录。

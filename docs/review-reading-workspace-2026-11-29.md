# 阅读工作台分支审查报告

审查范围：`codex/reading-workspace`（15dc3f2..bdfd23f，11 个提交，45 文件，+4661 行）。
审查依据：`docs/superpowers/plans/2026-11-29-reading-workspace.md`、`docs/superpowers/specs/2026-11-29-reading-workspace-design.md`、计划 Review Focus RF1–RF5。
审查日期：2026-11-29。

## Strengths

- 文档/引用/笔记/位置共用同一 `document_version + block_ids` 契约，跨层一致（T3 契约设计到位）。
- 并发与幂等用真实 sqlite 双连接 + barrier 测试覆盖（note_store、reading_store），不是单测摆拍。
- 归属检查在所有权敏感路径全部先于业务逻辑（409/404 均在模型调用与写库之前）。
- 前端窗口渲染、搜索、定位有 10000 块级 Node 测试与真实浏览器基准互相印证（p95 8.4ms/4.4ms）。
- 新增存储全部参数化 SQL；前端用户内容（笔记、快照、搜索词）全部经 textContent，未发现注入面。

## Issues

### Critical

无。

### Important

以下 4 项在审查中发现，均已修复并经 RED→GREEN 验证：

1. **非对象分页游标导致 500**（app/note_store.py `_decode_cursor`）
   - 问题：`base64('123')` 解码出数字后 `.get()` 抛 AttributeError，API 500，违反「非法 cursor 为 422」契约。
   - 修复：非 dict 显式抛 NoteValidationError；测试 `test_non_object_cursor_is_rejected_not_crashed`。
2. **旧库/损坏 result_json 使笔记列表整体 500**（app/note_store.py `_row_to_note`）
   - 问题：任一任务文稿无法解析时，`GET /api/notes` 列表/单条全部 500，一条脏记录毒化整个列表。
   - 修复：解析失败按 `source_state='changed'` 降级；测试 `test_corrupt_legacy_task_result_does_not_break_note_list`。
3. **旧库/损坏 result_json 使笔记创建与位置保存 500**（note_store.create / reading_store.put）
   - 修复：解析失败映射 422 明确拒绝；测试 `test_corrupt_legacy_task_result_does_not_break_note_create`、`test_corrupt_legacy_task_result_is_rejected_not_crashed`。
4. **reader 切换文档时未重置前缀缓存**（web/reader.js `load`）
   - 问题：隐藏状态下加载新文档会用上一文档的高度前缀计算窗口，可能渲染出跳过首块的错误窗口。
   - 修复：`load()` 重置 `prefix=[0]` 与 `totalHeight`；测试 `loading a new document starts from the first block with a stale height cache`。

### Minor（记录，不修）

1. reading_store.put / note 列表为校验版本每次重建规范块并重哈希全文；万块级文档上每 ~5 秒一次的位置写会做一次全量规范化（服务端 CPU，有节流，个人工具可接受）。
2. 基准首屏窗口顶到 100 块上限（MAX_RENDERED 钳制），仍满足 ≤100 目标。
3. 笔记库删除使用原生 confirm（一步），编辑器为两步放弃——交互不完全一致。
4. `GET /tasks/{id}` 的 union response_model 依赖 FastAPI 解析行为，测试已钉住观察到的输出。
5. 既有 task_store `_row_to_task` 对损坏 result_json 无容错（分支之前已存在，属既有行为，不在本分支范围）。

## Review Focus（计划 RF1–RF5 核查）

- RF1 异步隔离：chat 流 epoch+task 守卫（VM 测试：切任务后迟到 delta 不渲染）；位置写入按 task+epoch 守卫（fake clock 测试）。
- RF2 笔记与任务删除并发：BEGIN IMMEDIATE + 双连接 barrier 测试，要么原子保存要么 404。
- RF3 文档一致：canonical_blocks 与检索索引同源，中文/emoji/换行/边界切片测试。
- RF4 幂等与冲突：同键重放、同键异文 409、删除后重放 409、双连接同版本只一次成功。
- RF5 长稿/响应式/导出：10000 块窗口、尾块定位、缺媒体/无时间戳降级、四档宽度无溢出、41 条全量导出。

## Assessment

**Ready to merge: Yes**（4 项 Important 已修复并验证）

推理：架构与契约设计扎实，测试真实覆盖并发与边界；审查发现的问题集中在「坏输入不该 500」的健壮性面，均已按 TDD 修复，专项回归绿色。

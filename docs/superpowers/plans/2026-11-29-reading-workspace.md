# Reading Workspace Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把统一导入、单视频阅读、带出处问答与持久笔记串成稳定可用的学习流程。

**Architecture:** 沿用 FastAPI、SQLite 和原生前端，保留已有上传与任务协议。原文、引用、附原文追问和笔记共用版本化文档块；新阅读客户端消费轻量任务状态，完整原文按版本加载一次。笔记独立保存来源快照，阅读位置随任务清理。

**Tech Stack:** 现有 Python/FastAPI/Pydantic、sqlite3、HTML/CSS/JavaScript、pytest、node:test、Ego 浏览器；不新增运行依赖，不迁移框架。

**Spec:** `docs/superpowers/specs/2026-11-29-reading-workspace-design.md`，用户已批准。

## Global Constraints

- A「深读学习」为主体，结合 C「快速处理」的导入体验。B「专题研究」及跨视频 Agent 留到后续。
- 沿用原生 HTML、CSS、JavaScript，不引入 React 或构建系统迁移。
- 首页为 `/`，详情为 `/view/{task_id}`，新增 `/notes`；浏览器前进、后退和直接访问需继续可用。
- 不改变已有上传协议；保留完整评论页、账号／密码恢复、模型与 ASR 配置、平台登录和重生成。
- 首批不为生成章节或导航增加模型调用；不加入自动收费重试、深色主题、任意跨段文字选区或跨设备聊天历史同步。
- 首批最多 4 块且总原文不超过 3000 Unicode 字符；所附文本、问题、历史、规则和证据一起受现有 12000 字符预算约束。
- 每条用户正文不超过 8000 字符、标题不超过 200 字符，引用快照合计不超过 2000 字符；超限明确拒绝，不静默截断。
- 笔记列表默认每页 20 条；修改和删除携带 `revision`，冲突返回 409，跨身份不可见返回 404。
- 位置正常写入最多约 5 秒一次；页面隐藏／离开时尽力补交。恢复需用户明确操作，保持暂停，不自动播放。
- 正文默认 15px、行高约 1.8；辅助信息通常不小于 12px；普通文本对比度目标至少 4.5:1。
- ≥1280px 三栏，1024–1279px 收起左侧文字导航，768–1023px 单区切换，<768px 手机单区「阅读／问答／笔记」。
- 固定长稿夹具约 10000 块；首屏原文 DOM ≤100 块、交互延迟 p95 <200ms 是待测工程目标。
- 本轮不做生产部署、下载模型或执行真实付费推理。历史 907 项 Python／49 项 Node 通过不能写成本轮验证结果。

## Review Focus

- RF1：切换任务、账号或页面后到达的旧 HTTP/SSE 响应，不得更新新任务、保存错位位置或暴露前一个身份的草稿。测试归 Task 5、6、8。
- RF2：创建笔记与任务删除／保留期清理并发，要么先成功保存独立快照，要么拒绝创建；不能留下半条笔记或通过快照读出已删除媒体。测试归 Task 7。
- RF3：中文、emoji、换行、无时间戳、损坏缓存和旧来源，都应保持原文一致；无法验证的来源只展示快照。测试归 Task 3、4。
- RF4：保存响应丢失后重试、同键不同请求、删除后重放旧键和另一设备编辑冲突，不得重复、复活或静默覆盖笔记。测试归 Task 7、8。
- RF5：长短混合文本块、屏幕旋转、屏外搜索命中与引用定位，必须可达且不被播放跟随拉走；完整导出不能只取已渲染／第一页内容。测试归 Task 4、8、9、10。

---

## 交付与运行约定

本计划按同一条产品流程分三段交付：M1（Task 1–2）入口与布局，M2（Task 3–6）阅读与定位，M3（Task 7–10）笔记与完整验收。各段结束时已有功能必须可用。未接入的笔记入口在 M1/M2 隐藏，不放空按钮；M3 接入后启用。

执行从设计提交 `4a0a075` 的后续计划提交开始。执行时读取 using-git-worktrees，在 `codex/reading-workspace` 隔离分支工作；现在不创建工作树。任何已有用户改动都需保留。

命令均在执行工作树根目录运行，PowerShell 首先设置现有解释器：

```powershell
$projectPython = 'C:\Users\Ynchen\Desktop\VideoInsight Agent\.venv\Scripts\python.exe'
```

各任务先加行为测试并观察相关断言失败，再实现、通过专项测试、提交。仅 CSS 的间距、颜色和可逆样式调整用实际页面截图验收，不为样式常量写镜像测试。文中的测试片段列出必须成立的断言，夹具按文件中的 Interfaces 建立。

Task 1 建立隔离浏览器夹具及检查入口，后续任务扩充同一套检查。`tests/reading_browser_server.py --port 8008` 在 `output/reading-fixture/<run_id>/` 下建库、生成 12 秒静音 WAV、种入合成任务和文稿；可播放样本的片段时间全部位于 0–12 秒内，长稿基准不依赖媒体。禁用 dotenv、登录要求、平台采集与在线推理，不能触及真实数据库。启动命令为 `& $projectPython tests/reading_browser_server.py --port 8008`，通过工具的后台会话保留服务。输出 `output/reading-fixture/active.json`，只含 base_url、合成任务 ID、运行目录。8008 被占用时选择空闲端口，不停止用户进程。模块导入不得设置环境、建库或启动服务；这些操作只在 main 入口执行，供测试复用的构造函数保持纯函数。

`tests/reading_browser_checks.mjs` 导出 `checks: Record<string,(page, fixture)=>Promise<void>>`；`scripts/check_reading.mjs` 在 Ego 运行时读取上述 JSON，按已登记检查顺序运行，失败抛错并记录原因，成功输出 `READING_CHECKS_OK` 与通过检查名。每次真实浏览器工作先按 ego-browser 当前指南恢复同一 TaskSpace；最后遵守其 finish／接管规则。运行入口：

```powershell
$readingCheckUri = ([System.Uri](Join-Path (Get-Location) 'scripts/check_reading.mjs')).AbsoluteUri
ego-browser nodejs -e "await import('$readingCheckUri')"
```

## 文件职责

| 文件 | 责任与首次引入任务 |
| --- | --- |
| `web/index.html`, `web/workspace.css`, `web/workspace.js` | 页面骨架、响应式样式和设置容器／区域切换；T1 |
| `web/import-controller.js`, `web/queue.js` | 导入草稿／状态与已有资料列表；T2 |
| `app/document.py`, `app/schemas.py`, `app/retrieval.py` | 纯文档分块、版本、DTO 和检索映射；T3 |
| `web/reader.js` | 文档缓存、搜索、高度窗口、媒体与原文定位；T4 |
| `web/evidence.js` | 每轮来源验证、展开、原文／媒体定位回调；T4 |
| `app/reading_store.py`, `app/reading_api.py`, `web/reading-position.js` | 阅读位置的存储、路由与同步；T6 |
| `app/note_schemas.py`, `app/note_store.py`, `app/notes_api.py` | 笔记 DTO、事务／归属与路由；T7 |
| `web/notes.js`, `web/notes.css` | 笔记编辑、列表、冲突和导出；T8 |
| `app/main.py`, `web/app.js` | 现有组装入口；只增加适配和调用，不继续塞完整新子系统 |
| `tests/conftest.py` | 非 autouse 的 `reading_env`，只供新后端测试使用；T3 |
| `tests/reading_browser_server.py`, `tests/reading_browser_checks.mjs`, `scripts/check_reading.mjs` | 隔离浏览器夹具及已实现检查；T1 |
| `scripts/benchmark_reading.mjs`, `docs/reading-workspace.md` | 实测入口、产品说明和结果边界；T10 |

前端新模块沿用 UMD／全局对象形式，浏览器挂 `window.Video*`，Node 中可 `require`。不把外部脚本生成的草图复制为产品代码。`styles.css` 和 `queue.css` 保留评论等页面仍在使用的规则；新工作台样式最后加载并以工作台根类限定。

## 公共接口约定

这是实施者可决定部分的本轮技术裁决；执行中需要改变语义时先更新本计划。

### 文档与阅读状态

`DocumentBlock = {id:string, text:string, start:number|null, end:number|null}`；`TaskDocument = {task_id:string, document_version:string, blocks:DocumentBlock[]}`。ID 为现有分块顺序的 `S1`、`S2`；版本保留当前 `lexical-v1` 摘要算法和 Python JSON 编码，查询不同不改变文档。无效时间及 `asr_timestamps=false` 时 start/end 都为 null。

`DocumentAnchor = {document_version:string, block_ids:string[]}`。匹配始终包含 task_id 与身份；不靠跨语言字符偏移重建来源。各块文本拼接以 `\n` 连接，校验长度按 Python Unicode 字符数；客户端用 `Array.from(text).length` 对应。

`GET /tasks/{id}/document` 在 succeeded，或显式 `transcript_complete=true`（包括生成中和生成失败），且文稿非空时返回清单；其他状态 422，归属不符 404。这样保留转写完成后先读原文的现有行为。完整文稿可以读和记笔记；聊天保留现有仅 succeeded 的条件，生成中提示等待，失败时提示先重新生成分析。

增加可选 `view=reading` 到任务 GET 和任务 events。`ReadingTaskState` 保留现有任务字段及 result 中的 mode/output/media/title/artifacts/diagnostics/comments，移除 result 的 transcript/segments；增加 `view:'reading'` 和 `document:{available:boolean, complete:boolean, version:string|null}`。默认 full 的返回与事件保持不变。新前端的状态 GET、SSE snapshot/complete 与回退轮询都用 reading；文稿按版本请求清单一次。JSON／完整原稿导出由用户明确操作时再取 full。

`prepare_evidence(..., *, budget_chars=12000, metadata=None, focus:DocumentAnchor|None=None)` 兼容旧调用。来源保留既有 `id/task_id/text/start/end/version/segment_start/segment_end`，新增 `document_version` 与 `block_ids`；当前每个来源对应一个规范块，数组协议保留多块能力。

### 数据接口组装

`create_reading_router(*, get_store, resolve_owner)` 和 `create_notes_router(*, get_store, resolve_owner)` 返回 APIRouter。main 传入 `get_store=lambda: task_store`、`resolve_owner=_client_id_from_header`。路由从当前 store.db_path 构造状态存储，不能把测试或热重载前的配置捕获成另一个数据库；API 模块不反向 import main。启动时在清理之前幂等初始化新表和触发器。

两种存储的 owner 参数类型均为 `str|None`，落库 `owner_scope=json.dumps(owner)`，避免 NULL 唯一键失效。所有归属都由现有账号解析和中间件决定；旧账号标识的 409、伪造 account 前缀的 403 继续生效。

### 阅读位置

`ReadingPosition = {task_id, document_version, block_id, seconds:number|null, tab:'transcript'|'summary'|'comments', updated_at}`。GET 没有记录为 204；PUT 返回 200 的服务端记录，版本过期 409、非法块／时间 422、跨身份／已删任务 404。秒数须有限、非负；没有对应时间范围时只保存块，不能保存虚假播放秒数。

位置表唯一键 `(owner_scope,task_id)`。新增 `AFTER DELETE ON tasks` 触发器清理位置，覆盖 API 删除和保留期清理；不为笔记建立此触发器。按服务端最后接受的有效写入排序，不引入跨设备锁。

### 笔记

`NoteCreate = {idempotency_key, source_kind:'transcript'|'answer', anchor:DocumentAnchor|null, answer_excerpt:string, title:string, body:string}`。键长 1–128；title/body/引文遵守设计上限；补充裁决：answer_excerpt 上限 8000 Unicode 字符。transcript 必须有 1–32 个不重复的块；answer 允许没有 anchor，显示无可验证引用。块按文档顺序存快照，原文从服务端读取。

`Note = {note_id,source_task_id,document_version,source_title,source_url,source_kind,source_blocks_snapshot:DocumentBlock[],answer_excerpt,title,body,revision,created_at,updated_at,source_state:'available'|'changed'|'unavailable'}`。响应不含 owner_scope、路径或凭据。source_url 只接受当前任务的合适公开来源；upload://、regenerate:// 不渲染为外链。

`POST /tasks/{id}/notes` 首次 201，幂等重放 200；同 owner/key 不同规范请求为 409。独立操作表唯一键 `(owner_scope,idempotency_key)`，指纹包含任务、版本、文档顺序的块 ID、摘录、标题和正文。先检查已有操作再取任务；已成功的同请求即使来源后来删除仍返回原笔记。笔记删除后保留操作记录，重放返回 409，不复活笔记。

`GET /api/notes?task_id=&q=&cursor=&limit=20` 返回 `{items:Note[],next_cursor:string|null}`，limit 1–100；按 updated_at DESC,note_id DESC 做键集分页。cursor 绑定 owner_scope 和筛选摘要，只作定位信息，每次仍检查归属；非法或不匹配 cursor 为 422。q 为标题、正文和引用的字面包含搜索，`%`、`_` 不作通配符。同页相同时间靠 note_id 稳定排序；修改后列表重载第一页，不承诺动态列表的全局快照。

`GET /api/notes/{id}` 返回单条；`PATCH` 只收 `{revision,title,body}`，初始 revision=1，每次成功修改 +1；`DELETE ...?revision=N` 成功 204。过期 revision 为 409；读取、修改、删除他人笔记均为 404。出处和 AI 摘录创建后只读，修改理解不改写引用。

## M1：统一入口与工作台

### Task 1: 页面骨架、导航与设置迁移

**Files:** Create `web/workspace.css`, `web/workspace.js`, `tests/workspace.test.cjs`, `tests/reading_browser_server.py`, `tests/reading_browser_checks.mjs`, `scripts/check_reading.mjs`; Modify `web/index.html`, `web/app.js`, `web/styles.css`, `web/queue.js`, `web/queue.css`。

**Interfaces:** Consumes `VideoQueue.create(options)` 与现有配置表单，给 options 增加可选 `onViewChange(view,taskId)` 回调，由 showHome/showDetail 发出，旧调用不传也可用。Produces `VideoWorkspace.create({onPaneChange}) -> {setView('queue'|'detail'|'notes'),setPane('read'|'chat'|'notes'),openSettings(section):boolean,closeSettings(),dispose()}`；设置 section 为 model/asr/platform/account，成功打开返回 true。app 在 onViewChange 中组装控制器生命周期。保留 `queueHomeLink/backToQueue/taskId/videoUrl/linkSubmit/chatInput/summaryOutput/transcriptOutput/commentsOutput` 及登录助手所需 DOM ID。

- [x] **Step 1: 建立执行基线。** 按工作树 skill 建分支，记录 Python、Node、Git 版本并按 Task 10 的全套 Python／Node 命令跑原有回归，保存通过数、跳过项和已有失败；不把历史记录代作基线。
- [x] **Step 2: 写行为失败测试及其隔离夹具。** 夹具种入有时间戳、无时间戳、失败但完整、失败且不完整、缺媒体任务。`tests/workspace.test.cjs` 验证设置开关保留原表单节点与焦点；检查注册名 `shell` 验证从首页到 `/view/{id}`、刷新、后退仍打开正确任务，模型／ASR／平台／账号入口可达，首次没有未接入的笔记按钮。夹具只用 Mock，不意外调用付费服务。

```javascript
assert.equal(document.querySelectorAll('#chatInput').length, 1);
assert.equal(workspace.openSettings('platform'), true);
assert.equal(document.querySelector('#cookieText'), originalCookieTextNode);
assert.equal(document.activeElement, settingsTriggerAfterClose);
```

- [x] **Step 3: 运行失败检查。** `node --test tests/workspace.test.cjs`；启动夹具并运行公共 Ego 检查入口。预期新 workspace 模块／布局断言失败；确认不是解释器或夹具失败。
- [x] **Step 4: 实现骨架和适配。** 按设计暖白／灰绿与三栏骨架移动已有节点；主区域只留原文、要点、评论，raw JSON／线程池／诊断移入次级入口，设置用可聚焦的 dialog。窄屏使用同区域切换。默认新界面浅色，保留旧主题偏好数据但不启用旧深色规则；独立评论／账号页不被新样式影响。app.js 仅组装 workspace，不重写登录和模型配置逻辑。
- [x] **Step 5: 验证。** `node --test tests/workspace.test.cjs tests/asr-settings.test.cjs tests/local-login.test.cjs tests/browser-identity.test.cjs` 通过，Ego `shell` 通过，1440/390px 主视图截图检查。workspace 脚本在 app.js 前加载，新工作台 CSS 最后加载。
- [x] **Step 6: 提交。** `feat: add reading workspace shell and settings navigation`。

### Task 2: 统一导入、紧凑任务与失败恢复入口

**Files:** Create `web/import-controller.js`, `tests/import-controller.test.cjs`; Modify `web/index.html`, `web/app.js`, `web/queue.js`, `web/queue.css`, `tests/queue-search.test.cjs`, `tests/reading_browser_checks.mjs`。

**Interfaces:** Consumes Task 1 workspace、现有 `submitUpload/startLinkAnalysis/getUploadClient/VideoQueue`。Produces `VideoImport.create({submitLink,submitFile,onNeedSettings}) -> {getDraft(),setKind('link'|'file'),setMode(mode),setBusy(bool),dispose()}`；draft 为 `{kind,url,file:File|null,mode:'transcript'|'summary'|'interview',withComments:boolean}`。两个 submit 回调均为 `(draft:ImportDraft)->Promise<AnalyzeResponse>`，app 适配器补上现有 ASR 配置、付费同意与模型配置。file 只在当前页面内存中保留，非敏感文本草稿按身份保存到 sessionStorage；模式偏好可按身份保存，不存密钥。

- [x] **Step 1: 写失败测试。** 模式／类型切换不丢 URL 与 File 对象；重复点击只提交一次；文件模式不采集评论；重选同一文件按现有会话恢复；损坏的模式偏好回落 summary，浏览器存储拒绝访问时保持内存内可用并提示草稿不能跨刷新恢复；登录／Cookies 完成只显示可提交提示、不调用 startLinkAnalysis。注册 `import` 检查：提交留首页、完成不抢正在阅读的任务／焦点、完整失败提供两种恢复，不完整失败不提供复用按钮。

```javascript
assert.equal(importer.getDraft().file, selectedFile);
assert.equal(importer.getDraft().url, 'https://example.com/video');
assert.equal(submitCountAfterCookieSuccess, 0);
assert.deepEqual(afterTaskCompletes, {path:before.path, focus:before.focus});
```

- [x] **Step 2: 运行失败检查。** `node --test tests/import-controller.test.cjs tests/queue-search.test.cjs tests/resumable-upload.test.cjs`，公共 Ego 入口；新行为应先失败。
- [x] **Step 3: 实现统一表单。** 两种输入类型各自保留草稿，共用模式与开始按钮；以服务端 uploads/config 决定限额。改造 submitUpload/submitLink 适配 draft，保留 ASR 付费同意信息。移除 `retryPendingCookieTask` 在登录成功回调中的自动执行，改显式按钮。队列沿用搜索、分页和最近使用排序；进度未知不造百分比。重生成响应仍生成独立任务，取消当前自动跳入新详情的行为，改显示新任务链接。
- [x] **Step 4: 验证。** 上述 Node 与 Ego `shell/import` 通过；运行 `& $projectPython -m pytest tests/test_resumable_upload.py tests/test_upload_api.py tests/test_regeneration.py tests/test_queue_dashboard.py -q --tb=short --basetemp .pytest_tmp/reading-t2`。响应丢失复用既有幂等键，普通链接接口不擅自新增全局去重语义。
- [x] **Step 5: 提交。** `feat: unify video import and compact task recovery`。M1 可使用现有阅读／问答，笔记入口仍不显示。

## M2：文档、定位与恢复

### Task 3: 共用文档清单与轻量任务状态

**Files:** Create `app/document.py`, `tests/conftest.py`, `tests/test_document.py`, `tests/test_document_api.py`; Modify `app/schemas.py`, `app/retrieval.py`, `app/main.py`, `web/app.js`, `tests/test_retrieval.py`, `tests/test_retrieval_api.py`, `tests/test_streaming.py`, `tests/reading_browser_checks.mjs`。

**Interfaces:** Produces `document_version(result:AnalysisResult)->str`, `canonical_blocks(result:AnalysisResult)->list[dict]`（现有字段但不含 tokens）, `build_document(task_id:str,result:AnalysisResult)->TaskDocument`, `resolve_anchor(document:TaskDocument,anchor:DocumentAnchor,*,max_blocks:int,max_chars:int)->list[DocumentBlock]`；版本不符抛 `DocumentVersionConflict`，非法块／长度抛 `ValueError`。提供公共 DTO、reading 投影与文档 GET。`reading_env` 返回 `{client,store,config,make_task(owner,status,result)->str}`，覆盖所需模块 settings，禁止真实推理。

- [x] **Step 1: 写失败测试 [RF3]。** 比较同一稿在文档、检索及旧索引中的 ID/文本/时间/版本完全一致；中文、emoji 跨 600 字符边界、换行和整段 >700 字符不丢字；false/NaN/倒置时间全部变 null；缓存为 JSON 数组时重建。版本变更 409，非法块 422。API 外人访问 404 且不产生索引文件；生成中／失败但转写完整可读，部分失败 422；默认 GET/events 不变，reading 的 snapshot/complete 都不带原文。

```python
doc = build_document(task_id, result)
assert {s['id'] for s in evidence['sources']} <= {b.id for b in doc.blocks}
assert all(s['block_ids'] == [s['id']] for s in evidence['sources'])
assert all(s['document_version'] == doc.document_version for s in evidence['sources'])
assert 'transcript' not in reading_response.json()['result']
assert 'segments' not in reading_response.json()['result']
assert full_response.json()['result']['transcript'] == result.transcript
```

- [x] **Step 2: 运行失败测试。** `& $projectPython -m pytest tests/test_document.py tests/test_document_api.py tests/test_retrieval.py tests/test_retrieval_api.py tests/test_streaming.py -q --tb=short --basetemp .pytest_tmp/reading-t3`。文档／新 view 尚缺时必须失败。
- [x] **Step 3: 实现纯文档核心。** 从 `_chunks` 提取分块，保持 lexical-v1 的摘要输入、600 字符切片、700 字符合并及顺序；retrieval 在规范块上计算 tokens，旧缓存按结构校验后复用。所有块选择在服务端解析；版本／块 ID 不从客户端原文推导。main 新文档端点先归属检查，纯 builder 不接触媒体和密钥。
- [x] **Step 4: 实现轻量协议与前端过渡。** get_task 的 view 参数加在现有参数后，内部直接调用默认仍取 TaskRecord；task_events 内部仍比较完整任务，仅在发 snapshot/complete 时投影，delta/progress/error 不变。新前端所有状态路径用 reading，按版本缓存 document；summary/comments/media 正常显示，copyTranscript/updateAgentContext/重生成资格改读文档状态，不把缺少 transcript 当空稿清除。完整 JSON 仅用户请求时取 full。网络检查 `document-transport` 断言同版本文档只加载一次、轮询／SSE 不重复携带全文。
- [x] **Step 5: 验证。** 专项 Python（54 passed）、`node --test tests/evidence.test.cjs tests/chat-cache.test.cjs tests/queue-search.test.cjs`（11 passed）、Ego 已登记检查通过（shell,import,document-transport）；固定长稿（夹具三句稿）reading 与 full 响应字节实测 full=1441、reading=1289。
- [x] **Step 6: 提交。** `feat: share versioned documents across reading and retrieval`。

### Task 4: 长稿阅读、搜索、媒体和引用定位

**Files:** Create `web/reader.js`, `tests/reader.test.cjs`; Modify `web/evidence.js`, `web/app.js`, `web/workspace.css`, `tests/evidence.test.cjs`, `tests/reading_browser_checks.mjs`。

**Interfaces:** Consumes TaskDocument、Task 1 workspace。Produces `VideoReader.create({root,scrollRoot,media,onSelection,onActiveBlock}) -> {load(document),getText(),search(query),nextMatch(delta),locate(anchor,{seekMedia:false}),setFollowing(bool),setScrollRoot(Window|HTMLElement),dispose()}`。`onSelection` 返回当前块 DocumentAnchor，`onActiveBlock` 返回 `{block_id,seconds}`。`VideoEvidence.decorate` 增加 `onLocate(anchor)`，保留旧 `onSeek(seconds)`；legacy 源无可验证锚点时不触发定位。

- [x] **Step 1: 写失败测试 [RF3/RF5]。** 全文搜索安全处理 `<img>`、`[.*]`、emoji 和跨窗口命中，空查询清除；10000 块首屏 ≤100，定位尾块后目标可见；原文拼接不受窗口影响。没有播放时间时只定位文本；定位保留播放／暂停状态；手动滚动或搜索停止跟随。严格完整方括号引用，旧源无版本只展开快照，刷新历史重算无效引用提示。

```javascript
assert.equal(reader.getText(), document.blocks.map(b=>b.text).join('\n'));
assert.equal(initialRenderedBlocks <= 100, true);
assert.equal(reader.search('[.*]').matches.length, 1);
assert.equal(media.playCalls, 0);
assert.equal(legacySourceLocateCalls, 0);
```

- [x] **Step 2: 运行失败测试。** `node --test tests/reader.test.cjs tests/evidence.test.cjs`；浏览器登记 `reader` 检查，尾块和真实 WAV seek/paused 检查应先失败。
- [x] **Step 3: 实现 reader。** 内存持完整文档，搜索结果索引用完整字符串和块 ID，安全 mark 节点高亮。高度缓存加前／后占位实现 ≤100 块窗口，以 ResizeObserver 修正变高并保留当前视觉锚点；搜索／引用把目标加入窗口后滚动。桌面监听内容滚动区，窄屏使用 window；不在手机上额外创建全文固定高度滚动框。整块操作用真实按钮，不把正文点击绑定为播放动作。
- [x] **Step 4: 集成媒体和每轮引用。** 取消 `seekTranscript` 里的自动 play；播放器可折叠，音频替代和缺媒体状态沿现有能力。引用先展开，再分别定位原文／播放；匹配 task/version/block 才可定位。更新 normalize 使当前源保留元数据，旧缓存不猜锚点；旧 onSeek 仍可兼容调用。切换任务销毁监听器和观察器。
- [x] **Step 5: 验证。** Node 专项（16 passed）、Ego `reader` 和此前检查通过（shell,import,document-transport,reader），覆盖高度变化、尾部、缺媒体和无时间戳；Python 专项 47 passed。
- [x] **Step 6: 提交。** `feat: add bounded transcript reader and source navigation`。

### Task 5: 附原文追问与异步隔离

**Files:** Modify `app/schemas.py`, `app/retrieval.py`, `app/main.py`, `web/app.js`, `web/reader.js`, `tests/test_retrieval.py`, `tests/test_retrieval_api.py`, `tests/chat-cache.test.cjs`, `tests/reading_browser_checks.mjs`; Create `tests/chat-focus.test.cjs`。

**Interfaces:** Consumes resolve_anchor、reader onSelection。ChatRequest 增加可选 focus；调用 prepare_evidence 的 keyword focus。前端 `sendChat(rawQuestion)` 把当前 `{task_id,accountStateEpoch,focus}` 固定到该次请求；输入框的附原文卡可移除，选择本身不发送。恢复历史继续以身份和任务分区，不保存模型密钥。

- [x] **Step 1: 写失败测试 [RF1]。** 4 块／3000 字符允许，5 块或 3001 拒绝；focus+retrieval=false 为 422；过期版本 409、外人 404，均在模型调用之前。全局问题附 focus 也必须包含所附块，不能绕到 existing_analysis；预算包含所附块，过预算不静默丢弃。迟到的旧任务 SSE delta、账号切换和取消都不能污染新任务；中断回答标记未完成，问题和 focus 可手动重试。

```python
assert accepted.json()['diagnostics']['input_chars'] <= 12000
assert selected_ids <= {s['id'] for s in accepted.json()['sources']}
assert stale.status_code == 409
assert invalid.status_code == 422
assert model_calls_after_rejected_requests == 0
```

- [x] **Step 2: 运行失败测试。** `& $projectPython -m pytest tests/test_retrieval.py tests/test_retrieval_api.py tests/test_streaming.py -q --tb=short --basetemp .pytest_tmp/reading-t5` 和 `node --test tests/chat-focus.test.cjs tests/chat-cache.test.cjs`。
- [x] **Step 3: 实现有界 focus。** 先验证并固定所附块，将其作为必选证据，再用问题／片段检索上下文，去重后以文稿顺序提供引用。优先缩减历史与可选邻居，必选内容和固定提示仍超预算则 422；没有 focus 的现有短稿／长稿分支不变。409 单独映射，不被通用 ValueError 转成 422。
- [x] **Step 4: 集成输入与流状态。** 选段附卡、聚焦且不发请求；切区域、展开设置不丢问题。离开页面或切任务中断前端流，只接受当前 epoch+task 的响应；已收到正文保留并标 incomplete，取消不显示成连接超时。按来源完整性显示保存／引用能力，聊天历史显示「保存在本机」说明。
- [x] **Step 5: 验证。** 注册 `chat-focus`（选段附卡、引用 [S1]、移除后继续提问）；专项（pytest 60 passed、node 70 pass）与全部已登记检查（shell,import,document-transport,reader,chat-focus）通过。
- [x] **Step 6: 提交。** `feat: support bounded source-focused video questions`。

### Task 6: 阅读位置持久化与恢复

**Files:** Create `app/reading_store.py`, `app/reading_api.py`, `web/reading-position.js`, `tests/test_reading_position.py`, `tests/reading-position.test.cjs`; Modify `app/schemas.py`, `app/main.py`, `web/index.html`, `web/app.js`, `tests/test_cleanup.py`, `tests/reading_browser_checks.mjs`。

**Interfaces:** app/schemas.py 定义 `ReadingPosition` 和 `ReadingPositionWrite(document_version,block_id,seconds,tab)`。`ReadingPositionStore(db_path:Path).get(task_id,owner)->ReadingPosition|None`、`.put(task_id,owner,document_version,block_id,seconds,tab)->ReadingPosition`；读取任务、校验和写入在同一数据库事务内，GET 只需任务归属与位置，不构建全文。前端 `VideoReadingPosition.create({fetchJson,reader,onStatus}) -> {activate({taskId,epoch,document}),restore(),record(position),flush(),deactivate(),dispose()}`；暴露 `restore()` 给继续阅读按钮，不在 activate 时自动执行。

- [x] **Step 1: 写失败测试 [RF1]。** 重建 store 后可读，同账号另一会话可读，其他身份 404；无记录 204，过期 409、非法块／NaN／不合法 tab 422。API 删除与保留期清理都清位置且保留其他任务。Fake clock 测试持续交互 5 秒内合并写、隐藏只补脏数据；初始化不写、后台不周期写、旧响应不更新新任务；恢复不自动播放。

```javascript
assert.equal(writesBeforeUserInteraction, 0);
assert.equal(writesInFirstFiveSeconds <= 1, true);
assert.equal(media.playCallsAfterRestore, 0);
assert.equal(newTaskPositionChangedByOldResponse, false);
```

- [x] **Step 2: 运行失败测试。** `& $projectPython -m pytest tests/test_reading_position.py tests/test_cleanup.py -q --tb=short --basetemp .pytest_tmp/reading-t6`；`node --test tests/reading-position.test.cjs`。
- [x] **Step 3: 实现表与路由。** Store 初始化新表、唯一索引及仅位置表的删除触发器；API 使用公共 router factory，PUT 在 BEGIN IMMEDIATE 内检查归属／文稿版本／块。统一服务端 UTC 时间，GET/PUT 不动 tasks.result 和 used_at。
- [x] **Step 4: 接入读取与同步。** 页面活跃且实际交互后记录，节流约 5000ms 并合并最新值；隐藏／pagehide 用现有鉴权 fetch 的 keepalive 尽力提交，不用缺自定义身份头的 sendBeacon。失败只提示不同步，不阻止离开；版本变化不恢复旧锚点。首页「继续阅读」点击可视为明确恢复操作，普通打开先展示恢复提示。
- [x] **Step 5: 验证。** 注册 `reading-position`：刷新后恢复到尾块、保持暂停、切任务不串位；专项（node 75 pass、pytest 49 passed）和前序检查全部通过（shell,import,document-transport,reader,chat-focus,reading-position）。
- [x] **Step 6: 提交。** `feat: persist scoped reading position with explicit restore`。M2 可交付完整阅读流程。

## M3：笔记与验收

### Task 7: 带快照的笔记存储与 API

**Files:** Create `app/note_schemas.py`, `app/note_store.py`, `app/notes_api.py`, `tests/test_note_store.py`, `tests/test_notes_api.py`; Modify `app/main.py`, `tests/test_cleanup.py`, `tests/test_account_auth.py`。

**Interfaces:** app/note_schemas.py 定义 NoteCreate/Note/NotePage。`NoteStore(db_path:Path).create(source_task_id,owner,request:NoteCreate)->tuple[Note,bool]`（bool 为首次创建）、`.list(owner,*,task_id=None,q='',cursor=None,limit=20)->NotePage`、`.get(note_id,owner)->Note`、`.update(note_id,owner,revision,title,body)->Note`、`.delete(note_id,owner,revision)->None`。app/note_store.py 中 `NoteNotFound/NoteValidationError/NoteConflict` 分别映射 404/422/409。public Note 按公共契约投影。

- [x] **Step 1: 写失败测试 [RF2/RF4]。** 独立 SQLite 连接并发：相同键仅一条、同键不同正文 409；创建和删除用 barrier 控制先后，要么原子保存要么 404，没有悬空引用。删除来源／保留期清理后仍可读改导出，来源媒体 404；删除笔记后重放键 409。初始 revision=1，两连接持同版本修改只有一次成功；20 条分页／相同更新时间／字面 `%_`／cursor 换身份或过滤无越权。8000/8001 正文、200/201 标题、2000/2001 引文和 emoji 上限都有断言。

```python
assert created.revision == 1
assert first_id == replay_id
assert note_count_after_concurrent_same_key == 1
assert conflicting_patch.status_code == 409
assert foreign_get.status_code == foreign_patch.status_code == foreign_delete.status_code == 404
assert orphan_note.source_blocks_snapshot == original_snapshot
assert replay_after_note_deleted.status_code == 409
```

- [x] **Step 2: 运行失败测试。** `& $projectPython -m pytest tests/test_note_store.py tests/test_notes_api.py tests/test_cleanup.py tests/test_account_auth.py -q --tb=short --basetemp .pytest_tmp/reading-t7`。
- [x] **Step 3: 实现原子存储。** notes 与 note_create_operations 同库但不级联任务。创建先在 BEGIN IMMEDIATE 内查幂等操作，再读当前任务、归属和完整性，用纯 build_document/resolve_anchor 校验，保存最多 2000 字符的真实快照。事务内不调用网络、索引写入或另一连接；删除不能插入两步中间。旧任务库幂等加表，不改任务记录。修改／删除使用带 owner 和 revision 的条件 SQL，检查受影响行数。
- [x] **Step 4: 实现路由与投影。** 注册 router factory。NoteCreate 不接受 owner、source URL、引用正文或可信模型标记；AI 摘录按不可信文本保存。list 用稳定键集分页，cursor 有长度上限且参数化查询；页面内同源任务信息复用，来源不存在／归属变更为 unavailable、文稿版本变更为 changed。错误不暴露别人任务存在性，响应和日志不含本地路径／凭据。
- [x] **Step 5: 验证。** 专项通过（53 passed），并使用现有本地账号登录夹具验证账号优先于 X-Client-Id、伪造账号拒绝（auth 关闭场景 403）、过期身份 409；不使用用户真实账号凭据。
- [x] **Step 6: 提交。** `feat: add owned versioned notes with durable source snapshots`。

### Task 8: 笔记编辑、全局列表与完整导出

**Files:** Create `web/notes.js`, `web/notes.css`, `tests/notes.test.cjs`; Modify `web/index.html`, `web/app.js`, `web/queue.js`, `web/workspace.js`, `app/main.py`, `app/security.py`, `tests/test_account_auth.py`, `tests/reading_browser_checks.mjs`。

**Interfaces:** `VideoNotes.create({fetchJson,getEpoch,onLocate,onNavigate}) -> {openEditor({taskId,anchor,answerExcerpt}),loadTask(taskId),showLibrary({taskId?,q?}),exportNote(note),exportTask(taskId),deactivate(),dispose()}`；纯函数 `VideoNotes.toMarkdown(notes:Note[])->string` 负责导出文本，导出方法负责生成下载 Blob。router 新 `showNotes()` 处理 `/notes` 并发出 onViewChange('notes',null)，不当成 queue fallback。`GET /notes` 返回 index.html；登录重定向和 token 模式的页面访问策略与 `/` 一致，API 不加 public 豁免。

- [x] **Step 1: 写失败测试 [RF1/RF4/RF5]。** 原文／AI 摘录与「我的理解」分开，失败保留草稿、同一次保存重试沿用键，修改正文后换键；保存中禁止重复点击，409 保留草稿并可查看最新版本，未保存关闭提示。切账号清草稿并丢弃旧响应。超过 20 条的本片 Markdown 导出逐页取全；导出包含正文、快照、真实时间／无时间戳与来源不可用状态，HTML/Markdown 特殊输入安全输出。

```javascript
assert.equal(editorDraft.body, bodyBeforeFailedSave);
assert.equal(retryPayload.idempotency_key, firstPayload.idempotency_key);
assert.equal(updatedNote.revision, previousRevision + 1);
assert.equal(exportedNoteCount, 41);
assert.equal(locateCalledForUnavailableSource, false);
```

- [x] **Step 2: 运行失败测试。** `node --test tests/notes.test.cjs tests/browser-identity.test.cjs tests/queue-search.test.cjs`；`& $projectPython -m pytest tests/test_notes_api.py tests/test_account_auth.py -q --tb=short --basetemp .pytest_tmp/reading-t8`。登记 `notes` 浏览器检查。
- [x] **Step 3: 实现编辑与列表。** dialog 只读引用区、可编辑 title/body，按 Unicode 字符而非 HTML maxlength 的 UTF-16 单元计算上限；保存成功后再显示计数。answer 未验证时有明确标签，无引用也能保存但不造锚点。全局／本片列表按 API 分页与筛选，修改后重载第一页；删除二次确认并带 revision，冲突不静默覆盖或删除。
- [x] **Step 4: 接入导航和导出。** 启用全局／本片笔记入口，保持 `/notes` 刷新／后退；app.security 把 `/notes` 加到与主页相同的页面认证分支。任务删除确认说明独立笔记保留并给管理入口。单条导出和本片全量导出生成 UTF-8 Markdown Blob，filename 只用清理后的短标题；全文来自快照／分页接口，不取可见 DOM。changed/unavailable 仍可编辑导出，但不跳错原文。
- [x] **Step 5: 验证。** Node（82 pass）、Python 专项（45 passed）和 Ego `notes` 通过（真实浏览器保存 → 列表 → 刷新仍在）；另一会话读取与来源删除由 T7 的 API 测试覆盖。
- [x] **Step 6: 提交。** `feat: add source-backed note editing library and markdown export`。

### Task 9: 全流程响应式、键盘与原有能力验收

**Files:** Modify `web/workspace.css`, `web/notes.css`, `web/workspace.js`, `web/index.html`, `web/app.js`, `web/evidence.js`, `tests/workspace.test.cjs`, `tests/reading_browser_checks.mjs`；核对 `tests/browser_queue_smoke.js`, `tests/browser_model_settings_smoke.js`, `tests/browser_cookie_access_smoke.js`, `tests/browser_comments_smoke.js`, `tests/browser_usage_smoke.js`, `tests/browser_performance_smoke.js`，仅更新因已批准布局改变而失效的定位器，保留业务断言。

**Interfaces:** Consumes 全部前端控制器。使用 Task 1 返回的 `workspace.setPane` 和 Task 4 返回的 `reader.setScrollRoot`，不重建另一份聊天或笔记 DOM；窗口变化只重排并重新测量可见块，复用现有 task/document/epoch。

- [x] **Step 1: 写／补行为检查 [RF5]。** 注册 `responsive-a11y`：1440、1280、820、390px，无横向溢出；手机问答显示时原文隐藏，定位后回到阅读；旋转后输入／选段和当前锚点保留。Tab 到所有关键操作、设置和笔记弹层焦点往返、Escape 的脏草稿保护、reduced-motion、软键盘或 visualViewport 缩小后输入框可见。大段正文按原文自然选取，不误触播放。
- [x] **Step 2: 运行检查确认缺口。** 公共 Ego 入口，在真实运行页保存各宽度主状态截图（output/reading-workspace-screens/t9-{1440,1280,820,390}.png）。布局目测问题记在当前任务记录，不为像素值生成无意义单测。
- [x] **Step 3: 修正响应式和可访问交互。** 统一 15px 正文和 ≥12px 辅助信息、4.5:1 对比度、可见焦点及少量间距变量。小屏以自然页面滚动，处理 safe-area/visualViewport；聊天只在整轮状态切换做简短 aria-live，不逐 token 播读。减少动画时关闭平滑滚动和非必要过渡。
- [x] **Step 4: 验证原有能力。** 本地夹具／Mock 下检查平台输入校验、分片中断续传、手动阶段重生成、字幕时间资格、媒体下载菜单、复制、完整 JSON、完整评论页、模型／ASR 测试入口及账号页面。no timestamps 不提供虚假 SRT/VTT；真实外部扫码／付费服务未执行时明确标未验证，不用 Mock 冒充。核对 6 个 smoke 文件：所用定位器（copyPanelBtn/copyTranscriptBtn/transcriptOutput/data-target 标签/backToQueue/queue-task-link 等）在新布局下全部保留，无需更新。
- [x] **Step 5: 提交。** 通过 Node workspace 专项和全部已登记 Ego 检查；提交 `fix: finish responsive reading and accessible workspace flows`。

### Task 10: 可复现性能报告、回归与交付文档

**Files:** Create `scripts/benchmark_reading.mjs`, `tests/test_reading_fixture.py`, `docs/reading-workspace.md`; Modify `tests/reading_browser_server.py`, `tests/reading_browser_checks.mjs`, `README.md`, `docs/project-status.md`。测得报告写 `output/reading-workspace/<run_id>/`，可公开的固定合成结果再挑选提交到 `docs/benchmarks/`。

**Interfaces:** 基准消费夹具 URL、合成长短混合 10000 块文档与真实 reader。报告 schema 为 `{environment,fixture,network_bytes,dom_counts,initial_interactive_ms,search_ms,locate_ms,samples,p95,targets,limitations}`；输出 report.json/report.md。baseline 仅在测试页把同一稿完整渲染，不修改正式产品默认行为。

- [ ] **Step 1: 写夹具和报告失败断言。** 在 tests/reading_browser_server.py 增加纯函数 `make_benchmark_result(block_count:int=10000)->AnalysisResult`，以 canonical_blocks 的实际输出计数，避免把 10000 个 ASR 段落误当规范块数。`tests/test_reading_fixture.py` 验证长短／多行／emoji 和无时间戳变体、隔离路径及无真实模型。基准每种交互预热 5 次、采样 30 次，以同机器／浏览器／视口比较，p95 用排序后的最近秩定义，保留原始样本。

```python
data = make_benchmark_result(10000)
assert len(canonical_blocks(data)) == 10000
assert any('😀' in block['text'] for block in canonical_blocks(data))
```

基准脚本生成报告时执行以下真实采样检查，Python 夹具单测不依赖浏览器报告已存在：

```javascript
assert.equal(report.samples.search_ms.length, 30);
assert.equal(report.samples.locate_ms.length, 30);
assert.equal(Number.isFinite(report.p95.search_ms), true);
```
- [ ] **Step 2: 运行失败检查。** `& $projectPython -m pytest tests/test_reading_fixture.py -q --tb=short --basetemp .pytest_tmp/reading-t10`；Ego 导入尚未实现的 benchmark 脚本应失败，不能把它当作功能失败以外的问题跳过。
- [ ] **Step 3: 实现基准。** 用 performance.now、Performance API 与 DOM 计数，分别测数据获取、JS 准备与 DOM 更新；搜索／定位结束以目标实际挂载并完成绘制为界。报告完整文稿与 reading 状态响应字节、同版本文稿加载次数、初始／峰值块 DOM；不填 0 冒充未测量，无法判断写 null 与原因。
- [ ] **Step 4: 运行基准。** 生成 baseline 与 reader 报告，检查目标与原始样本；未达目标时定位主要耗时，修正对应实现并重新采样，保留此前真实结果。
- [ ] **Step 5: 完成整体验证。** 运行下列完整回归、所有 Ego 检查、主流程截图与 `git diff --check`，保存新鲜输出。

```powershell
& $projectPython -m pytest -q --tb=short --basetemp .pytest_tmp/reading-full
$nodeTestFiles = Get-ChildItem -Path tests -Filter '*.test.cjs' | ForEach-Object FullName
node --test $nodeTestFiles
$readingCheckUri = ([System.Uri](Join-Path (Get-Location) 'scripts/check_reading.mjs')).AbsoluteUri
ego-browser nodejs -e "await import('$readingCheckUri')"
$readingBenchmarkUri = ([System.Uri](Join-Path (Get-Location) 'scripts/benchmark_reading.mjs')).AbsoluteUri
ego-browser nodejs -e "await import('$readingBenchmarkUri')"
git diff --check
```

- [ ] **Step 6: 整分支审查。** 按 requesting-code-review 做独立代码审查，先修复重要问题，再跑受影响专项；修改涉及全局时才重跑整套。
- [ ] **Step 7: 写交付说明。** 用实测结果更新 README、产品说明和项目状态，区分实现／Mock／真实使用／未验证，说明身份和版本锚点、笔记备份／删除、聊天本地历史与预算。简历仅使用已实现与实测事实。
- [ ] **Step 8: 提交。** `test: document reading workspace behavior and measured performance`。
- [ ] **Step 9: 交付。** 用 verification-before-completion 核对新鲜结果，按 finishing-a-development-branch 交付已验证分支，不自动部署。

## 计划自查与范围追踪

| 设计部分 | 负责的任务 |
| --- | --- |
| §1–4 方向、范围、已有约束 | Global Constraints，T1/T10；B 等候选不加入任务 |
| §5–6 页面、导入、列表 | T1/T2，M1 可独立验收 |
| §7 文档、搜索、跟随和来源定位 | T3/T4 |
| §8 附原文问答、预算与历史 | T5 |
| §9 笔记、幂等、并发与来源删除 | T7/T8 |
| §10 阅读恢复与清理 | T6 |
| §11 失败与降级 | T2/T3/T4/T5/T8/T9 |
| §12 配置、账号、评论和导出 | T1/T2/T8/T9 |
| §13 视觉、响应式和无障碍 | T1/T4/T9 |
| §14 性能、质量和作品证据 | T10 |
| §15–16 顺序与草图边界 | 三段交付；预览不进入产品运行时 |

自查完成：上述 10 个任务覆盖设计范围；后端与前端使用同一 task_id/document_version/block_ids 契约；五个 Review Focus 已写入责任任务的测试；没有新增依赖、跨视频功能或付费执行步骤。所有任务 checkbox 保持未完成，当前仅完成计划编写。

## 执行交接

用户本轮要求写计划，尚未选择这份计划的执行方式。建议 Native：同一会话按 T1→T10 顺序实施、每段验收、最后独立审查；这些任务共享 app.js、任务路由和文档契约，顺序实施便于保持接口一致。也可选择逐任务使用独立实施代理和审查者，增加每项独立审查成本。

用户审阅计划并选择执行方式后，按 writing-plans 约定进入 executing-plans 或 subagent-driven-development。执行过程填写任务完成状态、提交和验收记录；计划编写本身不代表产品实现或验收通过。

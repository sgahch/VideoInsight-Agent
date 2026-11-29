# VideoInsight Agent：B站专用评论采集引擎接入实施方案

## 0. Codex 执行任务与边界
目标项目：C:\Users\Ynchen\Desktop\VideoInsight Agent
参考项目（只读）：C:\Users\Ynchen\Documents\Codex\2026-11-21\new-chat-2\outputs\bilibili_comment_scraper_webui
目标：复用参考项目中 bilibili-api 的登录校验、视频信息解析、评论与楼中楼获取能力，将其接入现有独立评论服务，提供可切换、可验证、可恢复的 B站专用引擎。实际完成代码、测试、文档和本机验证，而非只给建议。
不迁移原项目 Web UI、独立 FastAPI、全局 Cookie、CSV 工作流或浏览器登录目录；不重写现有评论中心，不改变其他平台、视频下载、ASR、LLM、账号权限或任务分析流程。
不直接上线、不提交远端、不覆盖真实账号凭据或生产数据库；不读取或打印 .env 密钥、Cookie 内容、浏览器会话、用户评论正文到日志。不复制 .runtime、.venv、真实 CSV 等私有数据。遵守平台访问限制和授权范围：禁止规避验证码、限流、封禁、分页硬上限，禁止账号/IP轮换或自动切换引擎绕过拦截；收到限制应停止、保留数据并提示用户。
实施前检查 git status、现有 AGENTS.md（如有）、项目约束和实际环境，保留用户未提交的修改；禁止 reset --hard、clean、擅自 stash 或覆盖无关代码。若现有代码与本文不一致，以实际代码为准并记录差异。每个阶段输出简短进度，完成后汇报测试证据和残留风险。

## 1. 已核实的现状（基于本地源码）
- 原爬虫 app/scraper.py：parse_cookie_str、Credential.check_valid、video.Video.get_info、comment.get_comments_lazy、Comment.get_sub_comments；最后批量导出 CSV；支持时间与热度排序。app/auth.py 为登录辅助；其持久浏览器目录和全局 Cookie 不适合多用户服务。
- VideoInsight crawler_service/worker.py：从 cookie_path(state_dir, platform, owner) 读取各用户授权，现通过 MediaCrawler、Pager 采集；四平台共用 worker。
- crawler_service/pagination.py：Pager.save/normalize 将原始评论映射到现有结构；Store.save 去重写库；Store.checkpoint/save_checkpoint 保存各流进度；现有 B站分页使用 MediaCrawler 的数字游标。
- crawler_service/store.py：SQLite WAL，jobs、comments、checkpoints、capture_reports；评论主键 (job_id,id)，支持分页、排序、楼层回复及 JSONL 导出。
- crawler_service/api.py：独立服务 Bearer token、账号 owner 校验、单进程队列、retry/cancel、重启恢复；主应用 app/comments_api.py 代理、web/comments.* 既有评论中心；本机浏览器采集及导入模块 bilibili_browser.py/browser_import.py 保留。
- crawler_service/runtime.py、manage.py、requirements.txt、Dockerfile、deploy/comments.md 负责运行环境；主应用 Python 3.13+，独立评论环境按文档为 Python 3.12，原爬虫为 3.11。实际解释器、库版本和接口返回结构需要验证，不假定兼容。
- README 与部署文档记录过本机浏览器导入成功，但不证明云服务器直接采集可用；B站登录态与网络限制是外部依赖。

## 2. 架构与灰度策略
保留主应用 → 评论代理 → 独立评论 API → 队列/worker → Store → 评论中心。
仅在 worker 内按 job.platform 和持久化的 job.engine 分派：
- 其他平台继续原 MediaCrawler 路径。
- B站 legacy 路径仍用 MediaCrawler；新增 bilibili_api 路径使用独立适配器，不启动 MediaCrawler 浏览器。
- 本机浏览器 snapshot 导入路径及现有 source=local-browser 语义完全保留。
新增评论服务配置 COMMENT_CRAWLER_BILI_ENGINE=mediacrawler|bilibili_api，缺省 mediacrawler。无效配置明确报错，不静默回退。新 B站任务在创建时选择并持久化引擎；历史任务、retry/cancel 均沿用原引擎，不能因配置变化误读旧游标。其他平台固定 mediacrawler；旧记录迁移默认 mediacrawler；本机导入仍以 source 区分、不得被 worker 重跑。
复用同一 owner+url 的现有活动任务，不因开关改变重复创建。关闭开关只影响之后新建的 B站任务；已有新引擎任务继续原引擎，或由用户主动新建任务，禁止暗中切换。无自动兜底跨引擎请求，尤其是平台拒绝时。UI 不增加复杂开关；可在已有任务详情/列表中增加只读引擎标识和清晰状态，保持旧响应兼容。

## 3. 代码改造清单
1. 新增 crawler_service/bilibili_api.py（具体命名可按项目约定调整）：独立 B站客户端适配器和采集器。负责认证、视频标识解析、主评论/回复分页、状态和检查点；注入依赖以便离线测试。引入 bilibili-api-python 使用惰性 import，其他平台及默认配置无需加载它。
2. crawler_service/store.py：添加 jobs.engine 字段的幂等、向后兼容迁移与创建参数/返回字段；不要破坏已有数据或导出格式。必要时加小型事务或条件状态更新接口，防止取消后 worker 覆盖状态。复用 Store.save、checkpoint、save_checkpoint；新增内部流命名空间。
3. crawler_service/api.py、worker.py：新建任务固定引擎，分派前检查对应运行环境；复用账号凭据、队列、任务状态和超时；新增引擎不可受 MediaCrawler 安装检查误阻断。注意现有 execute/retry/cancel 并发及进程结束状态语义。保持已有路由、HTTP 状态和 owner 校验。
4. crawler_service/runtime.py/manage.py、requirements.txt、Dockerfile：验证实际依赖兼容性，固定通过验证的 bilibili-api-python 版本及必要网络依赖，检查冲突和供应链/许可证。确认本机 .venv-comments 与容器安装路径、健康检查、配置传递；不要污染主应用 .venv。健康接口新增引擎可用状态，区分离线依赖检查与真实平台可达性，不影响旧字段。
5. app/comments_api.py、web/comments.js（仅必要）：保留原代理、分页、热评前10、回复、导出、重试、取消等交互，展示引擎与真实状态；不得改变主视频任务等待策略。
6. tests/test_bilibili_api_crawler.py（建议新增），扩展现有 test_comment_service.py、test_comment_pagination.py、test_comments_proxy.py、test_comment_runtime.py 等；参考项目 tests/test_auth.py、test_scraper.py 只读借鉴。
7. README.md、deploy/comments.md、配置示例：说明引擎开关、依赖安装、适用范围、真实限制、回滚方法和测试报告。检查现有 .env.example、manage.py 及容器 env 文件实际传递路径，不直接改写真实 .env。

## 4. 认证、链接和数据适配
- 只从当前 job.owner、platform=bili 对应的 cookie_path 读取授权；使用现有导入/删除机制。参考 parse_cookie_str，以 partition('=') 安全解析保留含等号值；构造 Credential 时只传已核实支持的字段；不可写全局登录 Cookie、不可暴露给客户端。登录缺失/已失效 => needs_login（若已有数据，保留并说明）；校验超时/服务异常不能误判为未登录。
- 沿用现有 platform_for_url 和 URL 安全校验，支持正规 BV/av 视频链接和受控 b23.tv 短链；确认视频类型、BV/aid，避免任意 URL 请求、开放重定向和 SSRF。必要时复用 app/link_parser.py 或已有规范化逻辑，避免循环依赖；短链解析需限制跳转域名及超时，不使用未验证目的地址。
- 用 video.Video(...).get_info() 获取 aid、标题及平台宣称总数，仅用于展示及核对；视频统计与实际评论数可能变化，不作为停止条件或全量保证。
- 复用或扩展 normalize('bili', raw, root)，保持现有 schema：rpid/rpid_str→comment_id；parent→parent_comment_id；所属一级评论→root_comment_id；一级评论两者为 null；content.message→content；member.uname→author_nickname；like→like_count；ctime→create_time；pictures 按现有格式安全处理。父 ID 缺失可按已知根评论回退，但不凭空推断；ID 始终按字符串保存，避免大整数精度丢失。缺 ID、畸形结构必须报出并保留已保存数据。原 CSV 的 IP 属地不必新增入库字段（最小化收集）；若未来确需新增，另行迁移和评估隐私。
- Store.save 逐页 upsert；重复置顶评论、预览回复、分页重叠、重试均以 job_id+comment_id 幂等去重，不能错误地把子评论覆盖为根评论。不要把全部评论积累在内存后再写文件。

## 5. 分页、完整性和断点设计
第一版仅实现按时间排序的可访问评论遍历。原爬虫热度二次采集逻辑不直接移植；热度排序仍可由现有已采集评论的点赞排序实现。若未来需要平台热榜，应作为单独、明确标记的样本模式，只使用平台允许的接口与范围，不把排序切换用于突破分页上限。
主评论：使用已安装库真实支持的 get_comments_lazy 接口；确认 cursor.is_end、pagination_reply.next_offset 类型与字段；置顶评论仅在起始页处理。不得凭空合成游标；检查游标环路、缺失结束字段、空页与 has-more 矛盾、重复页无进展。主评论 stream='bili_api:v1:roots:time'；新旧引擎检查点隔离。
回复：对每个根评论保存已有预览回复；依据 rcount、page.num/size/count 等实际返回结构验证，并使用 Comment.get_sub_comments 分页，不能只因空列表就认为全部完成。缺字段或计数冲突时保留数据并标记未核对完整。每个根 stream='bili_api:v1:reply:<rpid>'，记录下一页与完成标记；回复失败不跨过对应主评论页检查点；断点重跑对已完成回复流也从头复核（平台可能发生同 rcount 的删+增替换，仅靠数量会漏掉新回复却按完成收尾）；计数矛盾时保留数据标记未核对完整。
持久化顺序：先提交评论数据，再提交相应流的下一游标；在两步之间崩溃时允许重放，不能跳页。若可复用事务则实现原子提交；无论如何用测试验证中断恢复。当前主评论页的所有子流成功后才推进其主流游标。
仅当主流显式到末页、所有应处理的回复流均有可信终止证据、无未解决错误时标记 completed，含义为本轮接口遍历完毕而非平台所有评论绝对完整。记录可访问范围、一级/回复入库数、未完成流和显示计数差异（不伪造原因）。如果平台明确达到分页上限，标记 partial/blocked，禁止尝试绕过上限。动态变化的评论区不是冻结快照，计数矛盾未解释前不得声称全量。
将进度通过现有 jobs.pages、total、roots、replies、message 提供给页面；不新增 SSE/WebSocket 服务。记录阶段/引擎/页数/错误类型/耗时，不打印 Cookie、原始响应、评论全文或请求敏感参数。

## 6. 失败、安全和资源控制
- 单任务继续沿用独立进程、单 worker 队列；采用保守、明确的请求间隔和超时，尊重平台要求、Retry-After；初版顺序处理楼中楼，性能优化必须以验证和平台许可为前提。临时网络错误有限重试（例如最多 3 次），退避并设置总时限。
- 认证无效：needs_login；权限/412/429/验证码/平台明确拒绝或分页硬上限：立即停止，不自动重试或切换引擎；有数据 partial、无数据 blocked，明确原因。解析异常、重复游标、回复流失败：有数据 partial，无数据 failed/blocked（按现有状态约定）；不误报 completed。错误信息脱敏。
- 取消：API 现有进程终止与 cancelled 状态保留；逐页入库保证已提交数据可浏览；worker 完成状态不得覆盖用户取消。重启标 interrupted；继续使用相同 job_id、engine、checkpoint，不重复入库。增加超时和中断回归测试。
- 服务仍在私有网络/本地，主应用代理继续进行会话与 owner 校验，token 不泄漏；不引入跨用户数据复用或无授权导出。既有本机浏览器采集/导入作为用户明确选择的独立流程保留，不用于自动规避平台拒绝。

## 7. 实施阶段
A. 预检：读取参考源代码、实际版本/依赖清单和目标运行时，检查 git 状态；找出原有 B站路径、测试和约束，做现有相关测试基线。使用离线/mock 验证接口签名，避免读取实际凭据；记录预检结论。
B. 先完成存储迁移、引擎路由、配置与回归测试（默认旧引擎不变）；验证旧数据库可读、旧任务继续和活动任务复用。
C. 实现 bilibili-api 客户端和逐页采集/回复/检查点，完善错误分类、取消与数据核对；采用测试驱动或先写测试。
D. 集成依赖、health、管理脚本、容器配置及 UI 最小必要改动。先验证独立评论环境和主应用测试；默认保持旧引擎。
E. 本机验收：使用测试数据库和合成响应跑完整流程；真实平台验证需有用户已授权登录态且明确允许，使用单个公开小评论视频、有限请求范围，在平台限制时停止。不能把 Mock 成功、导入历史 CSV 或健康检查当成真实抓取成功。若真实环境不可用，准确标注未验证，不得伪造结果。
F. 输出实施报告、测试清单、变更文件、运行方式、开启/回滚方式及未解决问题。默认不部署、不 push、不改生产配置。评估双引擎后再由用户决定是否切默认。

## 8. 测试与验收（必须）
离线自动化：覆盖有效/过期/缺失 Cookie（含等号值）；引擎持久化、旧 schema 迁移、活动任务复用、开关切换后旧任务继续；其他三平台不变；BV/av/受控短链及非法 URL；一级多页、置顶重叠、大整数 ID、楼中楼多页、父子关联、预览去重；零评论与零回复；重复游标、缺字段、空页矛盾、计数变更；限流/验证码不重试或切引擎；临时网络错误有限重试；子流失败后续抓、写入后断电/取消、重启恢复、取消状态竞态；账号 A/B 隔离、无 Cookie/令牌日志；现有评论筛选、回复展开、热评前10、JSONL 导出、浏览器导入、视频总结不等待评论。验证无真实网络的 fixture/mock 使用。
运行目标项目相关 Python 测试，例如 test_comment_service.py、test_comment_pagination.py、test_comment_runtime.py、test_comment_browsing.py、test_comments_proxy.py、test_browser_capture.py 及新增测试；再跑可运行的完整 pytest 与相关 JS 测试。根据实际解释器选择命令；不能用不同环境的成功结果掩盖目标环境缺依赖。运行 pip check 与独立服务离线自检；如容器不可构建明确标注。
真实 A/B（仅在用户授权、网络与平台规则允许时）：同一视频、同一授权范围、相近时间、独立 job_id，顺序执行，不同时压接口。记录一级/回复/总入库数、去重数、未完成流、首批数据耗时、总耗时、请求失败与最终状态、平台显示数量（注明时点）；对比集合交集/差集（以 ID），不得以更多条数作为唯一成功标准。不得预设新引擎更快或更全，不进行超限压力测试。
验收门槛：默认行为无回归；新引擎 mock 流程端到端成功；恢复与隔离通过；现有 UI/JSONL 接口兼容；不误报完整、不绕过限制；新引擎依赖在目标环境通过验证；真实结果如实标记。只有真实小规模验证和评审通过才建议手动启用。
回滚：把 COMMENT_CRAWLER_BILI_ENGINE 改回 mediacrawler 并重启独立服务，之后的新任务使用旧链路；历史及新引擎已有任务数据保留，不删除字段/数据库。新引擎故障任务可以在修复后继续；如需改引擎由用户主动创建新任务。禁止破坏性迁移。

## 9. 最终交付格式
报告必须包含：实际改动文件及理由、架构和引擎路由、实际使用的库版本、逐页恢复证明、测试命令及真实通过/失败/跳过数量、环境及真实平台验证状态、安全和许可证核查、启用与回滚步骤、尚未解决的问题及建议。不要仅输出方案或承诺后续完成；按上述边界实施并提供证据。若需安装依赖、使用真实账号、改变线上配置或超出工作区权限，按 Codex 正常审批流程请求确认，不绕过权限。

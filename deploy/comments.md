# 评论服务部署与验证

入口 `/comments`，与视频分析共用账号登录。支持抖音、快手、B站、小红书的一级评论和回复，后台分页抓取、逐页写入 SQLite，页面可选每页 20/50/100 条。本服务不设固定条数上限，仍受平台分页、权限及请求限制。导出支持 Excel（xlsx，页面默认）、CSV、TXT、JSON、JSONL，包含评论 ID、父级与根评论关系、正文、昵称、点赞、时间、回复数和图片链接。

浏览支持一级/全部/仅子评论、最热（点赞数）/最新（发布时间）/采集顺序/热评前 10，主评论可独立分页展开所属回复。前 10 在整个任务的当前范围内选取，不是只排当前页；它是采集数据的点赞排名，不是平台推荐热榜。未完成任务会标明排名仍可能变化。先选择“导出格式”，再点击“导出全部”或“导出当前筛选”；前者始终导出全量，后者复用当前排序、范围和前十过滤，两者均不受浏览页码限制。

评论查询及导出接口接受 `sort=collected|likes|newest`、`scope=all|roots|replies`、`root_id`、`top=1..1000`；查询另外支持 `offset` 和 `limit`（最多 200）。`total` 是应用 top 后的当前结果数，`matched_total` 是未应用 top 的范围总数，`job_total` 是任务入库总数。旧库启动时自动补建时间排序列及索引，兼容秒、毫秒和 ISO 时间，未知时间排在最新排序末尾。并列点赞按时间、评论 ID 稳定排序。

导出接口增加 `format=xlsx|csv|txt|json|jsonl`，省略时仍返回原有 JSONL，字段保持不变。Excel 使用中文表头和文本 ID，正文不会被解释为公式；超长单元格完整内容分段保存在“长文本”附表，超过单表行数时自动续表。CSV 带 UTF-8 BOM，并为可能被表格软件当作公式的文本添加单引号；JSON/TXT 保留原文。Excel、CSV、TXT 的显示时间为北京时间；JSON/JSONL 保留原始时间字段。新格式需要同时更新主应用和评论服务，主代理发现旧服务返回 JSONL 时会提示重启，避免错误改扩展名。

平台适配基于 [MediaCrawler](https://github.com/NanmiCoder/MediaCrawler)，固定源码版本 `8f583999006d5b692272c608440e193ca282e73b`。镜像保留其源码及 LICENSE；其许可为 NON-COMMERCIAL LEARNING LICENSE 1.1。上游负责平台请求、签名与浏览器登录，本项目负责完整分页、持久化、去重、状态和续抓。B站按时间获取评论，避免将热门列表作为完整评论区。

完整指当前账号可见、接口仍提供的评论；删除、隐藏或权限限制的评论无法恢复。仅当所有一级评论和回复流均到末页时显示“已遍历完成”。缺分页字段、游标重复、请求失败均不判完成。评论区持续变化时，本轮抓取不是冻结快照，需要新建任务重新抓取新增内容。

视频分析默认创建独立评论任务，不等待评论抓完。首次视频总结不会自动包含后台评论结果，结果的“观众评论”页链接到评论中心。完整评论不塞入一次分析响应或浏览器内存。

## 配置

### 本机运行（无需 Docker）

从项目根目录使用主应用的 Python 执行一次安装：

```powershell
.\.venv\Scripts\python.exe -m crawler_service.manage install
.\.venv\Scripts\python.exe -m crawler_service.manage check
.\.venv\Scripts\python.exe -m crawler_service.manage start
```

Chromium 下载受限时，可复用已安装的 Chrome：
`.\.venv\Scripts\python.exe -m crawler_service.manage install --browser chrome`。
Edge 使用 `--browser msedge`。仅复用浏览器程序，启动独立无头实例，不读取日常浏览器的个人资料或标签页。

需要 Git、uv 和 Node.js。安装器检出本文固定的源码版本到 `.vendor/MediaCrawler`，
建立独立 Python 3.12 环境 `.venv-comments` 并安装 Chromium，不修改主应用环境。
离线自检会导入四平台采集器、检查分页接口并实际启动一次 Chromium；不会访问平台或验证登录。

安装成功后，自动在 `.env` 写入本机服务地址、随机私密令牌及绝对状态路径，保留其他配置。
已有非本机服务地址时拒绝覆盖，可使用 `install --no-config` 只安装依赖。
上游源码及 LICENSE 保留，不纳入本项目 Git；不得将其视为商业授权。

`start` 后台启动并检查健康状态和令牌，重复执行不会重复启动；不会停止占用端口的其他程序。
服务绑定 `127.0.0.1:8090`。自定义端口使用 `install --port 8091`，之后 `start` 自动读取。
`serve` 为前台运行，Ctrl+C 停止；后台日志为 `data/logs/comments-service.log`。
Windows 的 `restart.bat` 在已安装独立环境时自动拉起评论服务。
配置后需重启主应用，再打开 `/comments`，导入各平台 Cookies 并创建任务。
`/comment-api/health` 可检查主应用代理与采集环境状态，但健康检查成功不代表平台登录有效。

### 容器运行

- 主应用 `COMMENT_CRAWLER_URL=http://videoinsight-comments:8090`，`COMMENT_CRAWLER_TOKEN` 为随机私密令牌。
- 评论容器同样设置 `COMMENT_CRAWLER_TOKEN`，`COMMENT_CRAWLER_STATE=/state`。
- 评论服务只加入私有 Docker 网络，不发布公网端口。仅主应用代理访问，评论 API 使用账号会话保护，任务按浏览器身份隔离。
- `/state` 为持久目录，包含 comments.db 与 cookies/*.txt。Cookies 通过评论中心导入，权限 0600，不提供读取接口；导入成功只表示已保存，实际登录有效性在抓取时验证。
- 单个抓取进程串行执行，请求间隔 2 秒；临时错误重试 3 次。任务运行上限 24 小时，到时保留断点，可继续。
- 服务重启将未完成任务标为“待继续”，不会悄悄丢失已保存评论。

## 构建

在临时构建目录放置本项目的 crawler_service/，另将固定版本的 MediaCrawler 源码放入 mediacrawler/（包含 LICENSE），然后：

```sh
docker build -f crawler_service/Dockerfile -t videoinsight-comments:VERSION .
docker network create videoinsight-network
docker run -d --name videoinsight-comments --restart unless-stopped \
  --network videoinsight-network --env-file /opt/videoinsight/comments.env \
  -v /opt/videoinsight/comments-state:/state \
  --memory=2g --shm-size=256m --pids-limit=256 \
  --cap-drop ALL --security-opt no-new-privileges:true \
  --log-opt max-size=10m --log-opt max-file=3 videoinsight-comments:VERSION
```

主应用运行时也添加 `--network videoinsight-network`。

构建目录还需保留 `app/__init__.py`、`app/url_safety.py`、`app/media_urls.py` 和 `app/cookies.py`，用于短链解析、公共 DNS 校验及 Netscape Cookie 的域名和路径过滤。构建时排除 `.env`、数据库、Cookies、浏览器目录和虚拟环境。Dockerfile 安装固定依赖后执行 `pip check` 和新引擎离线接口检查，并提供 `/health` 容器健康检查。平台登录和网络连通性由实际验证和抓取确认。

本次目标服务器内核 4.4、Docker 20.10.7 的 seccomp 会阻断较新的 glibc 调用，因此仅评论容器额外使用 `--security-opt seccomp=unconfined`。依赖安装在受此参数控制的临时构建容器完成后提交为镜像，源码和运行配置与 Dockerfile 一致。主应用仍保留原有 seccomp 配置。现代 Docker 可直接使用上述 Dockerfile 构建。

## 实际运行限制

需要导入四个平台各自有效的 Cookies。登录失效、验证码或平台限制服务器 IP 时，任务会显示需要处理或部分完成，保留评论和断点；更新登录状态或解决网络限制后点击“继续抓取”。同一账号在本机浏览器能访问，不代表数据中心 IP 可以访问。2026-10-23 测试时，该服务器匿名访问 B站视频信息接口得到 HTTP 412，不能据此声称四个平台均已完成线上全量实测。

本地自动化测试覆盖四平台多页一级评论及回复、超过 10 条的完整数据、去重、回复失败后续抓、畸形分页、权限隔离、三种 Cookies 格式、分页导出与重启恢复。真实视频验证须另外提供实际平台登录状态。

## 本次实测结果

2026-10-23 使用用户提供的 B站视频 `BV1zcJf6LEPe`，通过本机已登录浏览器遍历一级评论与回复接口至末页，去重后保存 **2407 条：一级评论 362 条、子评论 2045 条**。全部回复均有已保存的所属一级评论。结果已导入线上评论中心，JSONL 同时保存在本项目 `data/results/BV1zcJf6LEPe-comments.jsonl`。

抓取开始时平台显示 2418 条，结束后显示 2413 条；与实际返回数量的差额原因尚不能确认，因此不声称已与平台标数完全对齐。线上服务器匿名访问 B站返回 HTTP 412，本次数据由本机浏览器采集，不能作为服务器已成功直接抓取的证明。四个平台的服务器持续抓取均仍需有效 Cookies 和可访问对应平台的网络。

全部 249 项 Python 测试通过；线上桌面 1440px 和手机 390px 页面已检查，登录保护、建任务、等待登录提示、继续按钮及页面宽度均正常，浏览器无脚本错误。

## B站可选 API 引擎

2026-11-29 接入的 `bilibili_api` 引擎使用 `bilibili-api-python==17.4.2`、`httpx==0.28.1`，固定选择 HTTPX。默认引擎仍为 `mediacrawler`，其他三个平台仍走原路径。本机浏览器导入保留 `source=local-browser`，不会由 worker 重跑。评论中心显示任务保存的引擎，只读展示。

仅安装新引擎所需依赖并做离线接口检查，不要求 MediaCrawler、Node 或浏览器：

```powershell
.\.venv\Scripts\python.exe -m crawler_service.manage install --engine bilibili_api --no-config
.\.venv\Scripts\python.exe -m crawler_service.manage check --engine bilibili_api
uv pip check --python .venv-comments/Scripts/python.exe
```

`--no-config` 保留现有 `.env`。安装器只写 `.venv-comments`，不向主应用 `.venv` 安装新库。完整四平台安装仍用原来的 `manage install`。独立评论 Python 版本为 3.12；测试工具 pytest 不属于服务运行依赖。

本机启用时，将 `COMMENT_CRAWLER_BILI_ENGINE=bilibili_api` 传给独立评论服务进程，再重启该服务。`manage start/serve` 从项目 `.env` 加载配置并把环境传给 worker；已有环境变量优先。`--engine` 是安装/检查对象，不会替代此服务配置。配置非法时明确报错，不静默回退。

容器启用时，在评论容器实际使用的 `/opt/videoinsight/comments.env` 中配置该值，再按既有运维流程重建容器。主应用的 env 文件与评论容器的 env 文件不同；只修改主应用环境无法切换独立服务。`docker restart` 不重新加载 `--env-file`。本次接入没有修改线上配置或部署。

健康响应保留原有 `runtime.engine=MediaCrawler` 和安装状态字段，新增 `runtime.bili_engine`、`runtime.engines.mediacrawler`、`runtime.engines.bilibili_api`。`check=offline_dependency`、`platform_access=not_checked` 明确表示离线依赖状态；`manage check --engine bilibili_api` 另外核对真实库的认证、视频、主评论、回复接口签名。

引擎在创建任务时写入 `jobs.engine`。旧库自动添加该列并默认 `mediacrawler`，已有数据和旧游标保留。同一 owner、同一 URL 的活动任务会复用，即便此时切了配置。继续、取消和重启恢复始终沿用原引擎；切换默认配置后如需另一引擎，应主动新建任务，不能让旧任务读取另一种游标。

新引擎只按时间遍历，主流断点为 `bili_api:v1:roots:time`，回复流为 `bili_api:v1:reply:<rpid>`。根评论与其待核对回复数量在同一事务保存；先写评论，再保存下一游标，当前页的回复全部核对成功才推进主游标。两次提交之间中断会重放该页，通过 `(job_id,id)` 去重。即便重启后主评论页发生变化，持久化的待处理回复清单仍会继续核对。重访已完成的回复流时从第一页重新核对，以识别计数相同但内容发生替换的情况。跨根身份冲突及自指关系会被拒绝，原数据保留。

若仅因平台显示数量与入库数不同而部分完成，页面的“重新核对”会从时间排序起点重放，保留已有数据、原引擎和回复断点。取消后立即点击继续会登记请求，待旧进程退出后入队；尚未运行的排队任务则复用原队列位置。不会在旧进程尚存活时并行启动同一任务。

主流必须明确返回末页，回复必须提供可信页码、页大小及计数。缺字段、重复游标、空页矛盾或计数差异均保留数据并标记未核对完整。视频显示数量只用于核对，不用于停止采集；与入库数量不一致时为 `partial`，差额原因不作推断。`completed` 表示本轮当前账号可访问接口遍历结束，不能保证平台所有历史评论绝对完整。任务详情的 `crawl_report` 包含范围、计数差额及时间、未完成流、耗时和脱敏错误类型；JSONL 评论字段保持不变。

实际请求串行执行，间隔至少 2 秒，单次调用超时 20 秒，本轮总上限 24 小时。临时网络或服务错误最多尝试 3 次，按退避及 `Retry-After` 等待。失效登录为 `needs_login`；权限拒绝、HTTP 412/429、验证码或平台分页上限立即停止，有数据为 `partial`，无数据为 `blocked`。不会自动切换账号、排序、IP 或引擎。库内 WBI 尝试数设为 1，自动生成设备标识和票据关闭，不刷新登录授权。

回滚时将独立服务的 `COMMENT_CRAWLER_BILI_ENGINE` 改回 `mediacrawler` 并重启/重建该服务。之后的新 B站任务使用旧路径，已有新引擎任务及数据继续保留。不要删列、删库、清断点或给历史任务改引擎。

参考 scraper 的 MIT 声明保留在 `crawler_service/licenses/bilibili-scraper-MIT.txt`；安装库的许可证为 GPL-3.0-or-later，MediaCrawler 的非商业学习许可仍适用。来源、版本核查、测试命令、环境限制及真实验证状态见[实施报告](../docs/bilibili-api-integration-report.md)。仅在真实小规模验证和评审通过后考虑手动启用。

## 2026-12-01 本机多格式导出验收

相关 Python 回归 85 项通过，JavaScript 全套 79 项通过；独立浏览器测试实际下载五种格式，逐份读取均为 25 条，当前热评筛选 CSV 为正确的 10 条，390px 宽度无横向溢出。Excel 下载中断会立即关闭临时文件，特殊控制字符转为可见转义文本，长文本分段保留。主应用 Docker 文件清单的独立导入测试通过，未执行镜像构建或部署。

本机任务 `1b0132583f86400da2d60145966449cf` 的已保存评论实际导出到 `output/comment-exports/1b0132583f86400da2d60145966449cf/`。Excel、CSV、TXT、JSON、JSONL 均核对为 1088 条，未重新抓取平台。等待已有任务结束后更新本机服务，健康检查通过；测试浏览器和临时验收服务已关闭，未推送或提交代码。

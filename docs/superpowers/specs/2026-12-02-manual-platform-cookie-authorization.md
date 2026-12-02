# 平台 Cookie 授权改造：手动粘贴、验证、数据库同步

## 目标与范围
停止继续投入远程扫码、远程截图、短信验证转发。统一主页 Cookies 授权及评论中心授权入口，仅保留成熟 Cookie-Editor 插件导出 + 手动粘贴 + 验证保存。旧扫码、本地浏览器、Windows 助手代码可保留作历史/回滚，但不再展示或从业务页面触发；不要立即删除旧凭据或破坏其他业务。此次授权页面只展示快手（ks）、抖音（dy）、B站（bili）、YouTube（youtube）四个平台的独立粘贴框。不新增自研插件或远程浏览器。先安全结束正在进行的线上扫码部署，确认服务健康与回滚状态；本需求优先本地实现及测试，未验收不部署。

## 用户界面与说明
1. 页面顶部标题“平台 Cookies 授权”，提供 Cookie-Editor 官方网站 https://cookie-editor.com/ 的安装入口，说明在 Edge 或 Chrome 中安装。
2. 指导：使用电脑浏览器打开对应平台官方网站并登录本人账号；确认当前页面属于对应平台；点击工具栏 Cookie-Editor → Export → Netscape；复制导出文本；回本网站对应平台粘贴框，点击“验证并保存”。四个官方页面链接：https://www.kuaishou.com/ 、https://www.douyin.com/ 、https://www.bilibili.com/ 、https://www.youtube.com/ 。
3. 强提示：手机用户请在电脑端安装插件、登录相同 VideoInsight 账号并完成授权，再回手机刷新；同账号多端同步，不需要再次复制。Cookie 是敏感登录凭据，仅授权本人账户，不要发给他人、提交 Git 或贴到聊天中。
4. 四个平台卡片分别有名称、状态灯、独立多行粘贴框、“验证并保存”按钮、简明反馈及清除/重新授权操作。初始红灯（未授权），验证中显示忙碌状态；真实验证通过且保存完成后绿灯（已授权）；过期/撤销为红灯。校验失败、网络异常、平台风控分别说明，不把网络失败误判为已过期；替换失败不能覆盖原有有效凭据。已保存后清空输入框，不回显凭据。可显示最近验证时间、到期时间和服务同步状态。手机端响应式纵向布局。
5. 移除前端所有扫码、上传文件、Windows 助手及打开浏览器按钮；评论中心、任务缺少登录态等位置链接到统一授权页 #cookies，而不是另建授权表单。保留其他已有平台业务，不删除其历史任务或授权数据；小红书不出现在此次四平台授权页。

## 后端与数据
复用 crawler_service/credentials.py 中 CredentialStore、Fernet 加密和现有账号身份边界，扩展为四平台统一授权。主应用 SQLite 的 platform_credentials 表，以 (owner,platform) 为唯一键；密文内容包含 owner、platform、规范化 Netscape Cookie 文本，状态、到期、更新时间、revision 等元数据。现有 comment_login_api.identity/guard 与 account_auth 负责身份与同源检查；绝不接受前端指定 owner。使用 HTTPS、Cache-Control: private, no-store，不记录、回显、上传至第三方或持久化明文 Cookie。不要读取用户真实凭据做调试。
- 新增统一状态接口（如 GET /cookies/platforms）及每平台验证保存/清除接口（如 POST /cookies/platforms/{platform}/verify、DELETE /cookies/platforms/{platform}）；仅返回状态与时间等元数据。前端只推荐 Netscape；兼容旧格式由现有接口承担。
- 先严格解析格式、匹配准确域名、保留 HttpOnly 行与原始有效期限、过滤无关域名；再调用现有平台适配器或经核实的只读登录状态验证逻辑，限时、限流，不自动处理验证码。格式正确、有 Cookie 名、HTTP 200 或公开资源可访问均不等同登录有效。必须收到平台确认的登录态才允许绿灯。未验证、验证异常、平台限制应明确提示，不能伪造成功。四平台各有独立验证器；如果当前代码没有可靠的验证能力，先核实官方/已有维护客户端的登录校验并验证，不造接口。
- 先验证候选，再加密入库；原有有效凭据在新候选失败时保留。状态按账号和平台独立，不跨账号、不回退到管理员凭据。旧有效记录/文件如需迁移，保留原始数据直到迁移及真实验证成功；不得让旧文件悄悄覆盖新 DB 记录。已撤销/过期记录不得重新自动恢复。
- 主应用 DB 为授权事实来源，评论服务的 ks/dy/bili 需要复用现有内部鉴权同步为其 SQLite 加密副本，保持 pending_sync/active/revoked/revision 一致、失败可重试；不要继续以明文 Cookie 文件作为持久存储。YouTube 仅接入当前已有下载业务，不借本次改造新增 YouTube 评论采集。业务按平台加载对应当前账号 DB 凭据；yt-dlp 如确需 Netscape 文件，仅在任务私有临时目录创建且 finally 清理。快手/抖音/B站下载和评论服务按现有实现接入；不得把四个平台凭据混合或交给不相关域名。授权成功不保证任何视频/评论都可访问，平台额外验证/风控仍可导致业务失败。

## 现有代码入口（2026-12-02 本机 89f529c）
web/index.html #cookies、web/app.js refreshCookieStatus、web/comments.html / comments.js、web/comment-login.js、web/task-comments.js；
app/main.py /cookies 系列、app/comment_login_api.py identity/guard/sync_callback、app/comments_api.py prepare_account_cookies 和平台导入接口、app/cookies.py、app/adapters/downloader.py、crawler_service/credentials.py、crawler_service/api.py、crawler_service/worker.py。
注意：目前主程序 Cookie JSON 转换域名过滤偏向抖音；评论服务现有数据库存储主要覆盖 dy，ks/bili 仍有文件路径；主程序下载仍存在旧文件读取逻辑。不能只换 UI 或直接把“保存成功”当“验证成功”。先复用并通用化这些模块，不重写整套系统。

## 验收（先本地）
- 桌面与手机只看到四个粘贴框、插件链接、详细指南；没有扫码/助手/上传文件入口；所有业务缺授权提示统一跳转。
- 每个平台：空/格式错误/错平台/过期/匿名登录失败保持红灯；平台明确验证成功且加密入库后绿灯；失败替换不破坏旧凭据；刷新后仍正确；注销/清除/重新验证行为正确。
- 两个独立网站账号、同一账号不同浏览器及手机：状态与权限正确，数据库无明文、状态接口不返回 Cookie；日志、页面、Git 无凭据；验证外部请求使用受控平台地址，禁止任意 URL 和不相关域名。
- 测试评论同步失败和恢复、任务正确使用平台凭据、旧授权迁移、并发更新/撤销、网络超时、平台风控、临时文件清理。使用合成 Cookie 和 mock 测试；真实登录态由本人在界面手动完成验收，不读取或输出其值。真实验证未完成的平台明确标注，不用模拟测试冒充真实线上验收。
- 运行相关 Python/JS 回归及桌面/移动 UI 检查；提交实际修改清单、通过/失败测试、尚未确认事项。确认本地验收后再考虑部署，停止旧远程扫码服务前检查有无依赖与活跃会话。不要为了旧扫码功能继续消耗 Token。

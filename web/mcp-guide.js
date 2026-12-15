/* MCP / Agent integration & personal API key management panel. */
(function (root) {
  "use strict";

  const PLACEHOLDER_KEY = "vi_live_替换为你的API_Key";

  const SAMPLE_PROMPTS = [
    {
      tag: "单视频深度报告",
      text: "请用 videoinsight 读取这个视频并输出结构化深度笔记（核心结论、分节拆解、对比表格、关键时间戳）：https://www.bilibili.com/video/BVxxxxxxxxxx",
    },
    {
      tag: "多视频横向对比",
      text: "帮我用 videoinsight 读取下面两个视频的逐字稿，对比它们的技术方案差异，再结合当前仓库代码给出改造建议。",
    },
    {
      tag: "长视频精准检索",
      text: "先用 videoinsight_transcribe_video 转写这个 1 小时视频，再用 videoinsight_search_transcript 搜「向量数据库」，只整理相关片段和原文时间戳。",
    },
  ];

  const TOOL_SPECS = [
    {
      name: "videoinsight_transcribe_video",
      role: "提交链接/分享文案提取逐字稿与元数据",
      notes: "强制仅转写模式（不消耗服务端总结 LLM，不抓评论）；命中本账号历史缓存时毫秒级直接返回；长视频不超时，自动返回 task_id。",
    },
    {
      name: "videoinsight_get_task",
      role: "轮询任务进度 / 分页读取 / 按时间段切片",
      notes: "支持 text / segments / srt / vtt 四种格式与不透明游标分页；无真实时间戳时明确返回 TIMESTAMPS_UNAVAILABLE，绝不伪造时间轴。",
    },
    {
      name: "videoinsight_search_transcript",
      role: "在长视频逐字稿中检索关键词与时间戳证据",
      notes: "无需把 5 万字全文塞进宿主 Agent 上下文，直接按关键词返回带上下文窗口与时间戳的原文片段。",
    },
    {
      name: "videoinsight_list_tasks",
      role: "查看当前账号最近的视频任务列表",
      notes: "仅返回当前 API Key 所属账号自己的任务，方便宿主 Agent 直接复用已有任务 ID。",
    },
  ];

  function formatIsoTime(iso) {
    if (!iso) return "未使用";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  }

  function isIpHttpsHost() {
    if (location.protocol !== "https:") return false;
    return /^(\d{1,3}\.){3}\d{1,3}$/.test(location.hostname);
  }

  async function copyText(text, label) {
    try {
      await navigator.clipboard.writeText(text);
      window.VideoDialog?.toast(`已复制${label || "内容"}`, { tone: "success" });
    } catch {
      const area = document.createElement("textarea");
      area.value = text;
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.append(area);
      area.select();
      document.execCommand("copy");
      area.remove();
      window.VideoDialog?.toast(`已复制${label || "内容"}`, { tone: "success" });
    }
  }

  function buildSnippets(endpoint, token) {
    const key = token || PLACEHOLDER_KEY;
    const origin = endpoint.replace(/\/mcp$/, "");

    return {
      codexHttp: `# 添加到 ~/.codex/config.toml\n[mcp_servers.videoinsight]\nurl = "${endpoint}"\nhttp_headers = { Authorization = "Bearer ${key}" }\nstartup_timeout_sec = 20\ntool_timeout_sec = 90`,
      codexStdio: `# 1. 下载零依赖本地 stdio 桥接脚本（仅需 Python 3）\nmkdir -p ~/.videoinsight\ncurl -fsSL "${origin}/integrations/mcp/stdio.py" \\\n  -H "Authorization: Bearer ${key}" \\\n  -o ~/.videoinsight/videoinsight_mcp_stdio.py\n\n# 2. 添加到 ~/.codex/config.toml\n[mcp_servers.videoinsight]\ncommand = "python3"\nargs = ["/你的家目录/.videoinsight/videoinsight_mcp_stdio.py"]\n\n[mcp_servers.videoinsight.env]\nVIDEOINSIGHT_MCP_URL = "${endpoint}"\nVIDEOINSIGHT_API_KEY = "${key}"`,
      claudeCode: `claude mcp add --transport http videoinsight "${endpoint}" \\\n  --header "Authorization: Bearer ${key}"`,
      claudeDesktop: JSON.stringify(
        {
          mcpServers: {
            videoinsight: {
              command: "python3",
              args: ["/path/to/videoinsight_mcp_stdio.py"],
              env: {
                VIDEOINSIGHT_MCP_URL: endpoint,
                VIDEOINSIGHT_API_KEY: key,
              },
            },
          },
        },
        null,
        2
      ),
      cursorJson: JSON.stringify(
        {
          mcpServers: {
            videoinsight: {
              url: endpoint,
              headers: {
                Authorization: `Bearer ${key}`,
              },
            },
          },
        },
        null,
        2
      ),
      cursorStdio: JSON.stringify(
        {
          mcpServers: {
            videoinsight: {
              command: "python3",
              args: ["/path/to/videoinsight_mcp_stdio.py"],
              env: {
                VIDEOINSIGHT_MCP_URL: endpoint,
                VIDEOINSIGHT_API_KEY: key,
              },
            },
          },
        },
        null,
        2
      ),
      skillInstall: `# 1. 安装跨 Agent Skill（适用于 Codex CLI / Claude Code / Cursor / Antigravity）\nmkdir -p ~/.agents/skills/videoinsight\ncurl -fsSL "${origin}/integrations/mcp/skill.md" \\\n  -H "Authorization: Bearer ${key}" \\\n  -o ~/.agents/skills/videoinsight/SKILL.md\n\n# 2. 下载零依赖长视频 CLI（自动轮询 + 全量分页落盘，不撑爆上下文）\ncurl -fsSL "${origin}/integrations/mcp/cli.py" \\\n  -H "Authorization: Bearer ${key}" \\\n  -o ~/.agents/skills/videoinsight/videoinsight_cli.py`,
      cliUsage: `# 设置环境变量（PowerShell 可用 $env:VIDEOINSIGHT_API_KEY="..."）\nexport VIDEOINSIGHT_MCP_URL="${endpoint}"\nexport VIDEOINSIGHT_API_KEY="${key}"\n\n# 验证连通性与可用工具\npython3 ~/.agents/skills/videoinsight/videoinsight_cli.py check\n\n# 提取长视频全量逐字稿并直接保存为 Markdown\npython3 ~/.agents/skills/videoinsight/videoinsight_cli.py transcribe \\\n  "https://www.bilibili.com/video/BVxxxxxxxxxx" --out ./transcript.md\n\n# 导出带真实时间轴的 SRT 字幕\npython3 ~/.agents/skills/videoinsight/videoinsight_cli.py transcribe \\\n  "https://www.bilibili.com/video/BVxxxxxxxxxx" --format srt --out ./subtitles.srt`,
    };
  }

  function mount({ fetchJson }) {
    const section = document.getElementById("mcp");
    if (!section) return null;

    let endpoint = `${location.origin}/mcp`;
    let activeToken = "";
    let activeTab = "codex";
    let keys = [];
    let loaded = false;

    const el = (tag, cls, text) => {
      const n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text !== undefined) n.textContent = text;
      return n;
    };

    function makeCodeBlock(title, codeText, copyLabel) {
      const box = el("div", "mcp-code-block");
      const head = el("div", "mcp-code-head");
      head.append(el("span", null, title));
      const copyBtn = el("button", "mini-btn", "复制");
      copyBtn.type = "button";
      copyBtn.addEventListener("click", () => { void copyText(codeText, copyLabel || title); });
      head.append(copyBtn);
      const pre = el("pre", "mcp-code-pre", codeText);
      box.append(head, pre);
      return box;
    }

    function renderSkeleton() {
      section.replaceChildren();

      const hero = el("header", "mcp-hero");
      const heroLeft = el("div");
      heroLeft.append(
        el("p", "queue-eyebrow", "工作台 / 外部 AGENT 接入"),
        el("h1", null, "MCP 与 Agent 接入配置"),
        el(
          "p",
          "mcp-hero-desc",
          "把 VideoInsight 的多平台视频转写（B站 / 抖音 / 小红书 / 快手 / YouTube）、同视频缓存复用与离线 Whisper 兜底直接接入 Codex CLI、Claude Code、Cursor 或 Antigravity。当前向所有用户开放，按账号严格隔离。"
        )
      );
      const heroActions = el("div", "mcp-hero-actions");
      const testBtn = el("button", "btn btn-secondary", "一键测试 MCP 连通性");
      testBtn.type = "button";
      testBtn.id = "mcpTestConnectivityBtn";
      testBtn.addEventListener("click", () => { void testConnectivity(); });
      heroActions.append(testBtn);
      hero.append(heroLeft, heroActions);

      const endpointBar = el("div", "mcp-endpoint-bar");
      endpointBar.append(el("span", "mcp-endpoint-label", "MCP Streamable HTTP 地址"));
      const endpointCode = el("code", "mcp-endpoint-url", endpoint);
      endpointCode.id = "mcpEndpointText";
      const copyEndpointBtn = el("button", "mini-btn", "复制地址");
      copyEndpointBtn.type = "button";
      copyEndpointBtn.addEventListener("click", () => { void copyText(endpoint, "MCP 地址"); });
      const checkResult = el("p", "mcp-check-result", "");
      checkResult.id = "mcpCheckResult";
      checkResult.setAttribute("role", "status");
      checkResult.setAttribute("aria-live", "polite");
      endpointBar.append(endpointCode, copyEndpointBtn, checkResult);

      // Card 1: API Keys
      const keyCard = el("div", "card-panel");
      const keyHead = el("div", "card-header");
      const keyTitle = el("div", "card-title");
      keyTitle.innerHTML = '<svg class="ui-icon" aria-hidden="true"><use href="#icon-key"/></svg> 专属 API Key 管理';
      const keyCountBadge = el("span", "badge badge-accent", "加载中");
      keyCountBadge.id = "mcpKeyCountBadge";
      keyHead.append(keyTitle, keyCountBadge);

      const createForm = el("form", "mcp-key-create");
      createForm.id = "mcpCreateKeyForm";
      const nameInput = el("input", "form-input");
      nameInput.id = "mcpKeyNameInput";
      nameInput.type = "text";
      nameInput.maxLength = 64;
      nameInput.autocomplete = "off";
      nameInput.placeholder = "给密钥起个名字（例如：Codex CLI、家里电脑）";
      const createBtn = el("button", "btn", "生成新 API Key");
      createBtn.id = "mcpCreateKeyBtn";
      createBtn.type = "submit";
      createForm.append(nameInput, createBtn);
      createForm.addEventListener("submit", (e) => {
        e.preventDefault();
        void createKey();
      });

      const tokenBanner = el("div", "mcp-new-token-banner");
      tokenBanner.id = "mcpNewTokenBanner";
      tokenBanner.hidden = true;
      const bannerHead = el("div", "mcp-new-token-head");
      bannerHead.append(el("span", null, "已生成新 API Key（已自动填入下方所有配置模板）"));
      const dismissBanner = el("button", "mini-btn", "隐藏明文");
      dismissBanner.type = "button";
      dismissBanner.addEventListener("click", () => {
        tokenBanner.hidden = true;
      });
      bannerHead.append(dismissBanner);
      const tokenRow = el("div", "mcp-new-token-row");
      const tokenCode = el("code", "mcp-new-token-code", "");
      tokenCode.id = "mcpNewTokenValue";
      const copyTokenBtn = el("button", "btn", "复制 API Key");
      copyTokenBtn.type = "button";
      copyTokenBtn.addEventListener("click", () => {
        if (activeToken) void copyText(activeToken, "API Key");
      });
      tokenRow.append(tokenCode, copyTokenBtn);
      const tokenHint = el(
        "p",
        "mcp-new-token-hint",
        "安全提示：服务端仅保存哈希值，此明文密钥仅在本次生成时显示一次，刷新页面后无法再次查看；如遗失请直接生成新 Key 并吊销旧 Key。"
      );
      tokenBanner.append(bannerHead, tokenRow, tokenHint);

      const keyList = el("div", "mcp-key-list");
      keyList.id = "mcpKeyList";

      keyCard.append(keyHead, createForm, tokenBanner, keyList);

      // Card 2: Setup Tutorials
      const guideCard = el("div", "card-panel");
      const guideHead = el("div", "card-header");
      const guideTitle = el("div", "card-title");
      guideTitle.innerHTML = '<svg class="ui-icon" aria-hidden="true"><use href="#icon-plug"/></svg> 客户端配置教程（一键复制）';
      const guideBadge = el("span", "badge badge-muted", "Streamable HTTP + stdio + Skill");
      guideHead.append(guideTitle, guideBadge);

      const tabsBar = el("div", "mcp-client-tabs");
      tabsBar.setAttribute("role", "tablist");
      const tabDefs = [
        { id: "codex", label: "Codex CLI" },
        { id: "claude", label: "Claude Code / Desktop" },
        { id: "cursor", label: "Cursor / Antigravity" },
        { id: "skill", label: "CLI + Skill（长视频推荐）" },
      ];
      for (const tab of tabDefs) {
        const btn = el("button", "mcp-client-tab" + (tab.id === activeTab ? " is-active" : ""), tab.label);
        btn.type = "button";
        btn.setAttribute("role", "tab");
        btn.dataset.mcpTab = tab.id;
        btn.setAttribute("aria-selected", String(tab.id === activeTab));
        btn.addEventListener("click", () => {
          activeTab = tab.id;
          renderGuideBody();
        });
        tabsBar.append(btn);
      }

      const guideBody = el("div");
      guideBody.id = "mcpGuideBody";
      guideCard.append(guideHead, tabsBar, guideBody);

      // Card 3: Tools & Prompts Reference
      const refCard = el("div", "card-panel");
      const refHead = el("div", "card-header");
      const refTitle = el("div", "card-title");
      refTitle.innerHTML = '<svg class="ui-icon" aria-hidden="true"><use href="#icon-spark"/></svg> 可用工具清单与对话示例';
      refHead.append(refTitle, el("span", "badge badge-muted", "4 个核心工具"));

      const tableWrap = el("div", "mcp-tools-table-wrap");
      const table = el("table", "mcp-tools-table");
      table.innerHTML = "<thead><tr><th>工具名称</th><th>核心职责</th><th>工程保障</th></tr></thead>";
      const tbody = document.createElement("tbody");
      for (const spec of TOOL_SPECS) {
        const tr = document.createElement("tr");
        const td1 = document.createElement("td");
        td1.append(el("code", null, spec.name));
        tr.append(td1, el("td", null, spec.role), el("td", null, spec.notes));
        tbody.append(tr);
      }
      table.append(tbody);
      tableWrap.append(table);

      const promptGrid = el("div", "mcp-prompt-grid");
      for (const sample of SAMPLE_PROMPTS) {
        const card = el("div", "mcp-prompt-card");
        card.append(el("p", null, sample.text));
        const foot = el("div", "mcp-prompt-card-foot");
        foot.append(el("span", null, sample.tag));
        const btn = el("button", "mini-btn", "复制提示词");
        btn.type = "button";
        btn.addEventListener("click", () => { void copyText(sample.text, "示例提示词"); });
        foot.append(btn);
        card.append(foot);
        promptGrid.append(card);
      }

      refCard.append(refHead, tableWrap, promptGrid);

      section.append(hero, endpointBar, keyCard, guideCard, refCard);
      renderGuideBody();
    }

    function renderGuideBody() {
      const tabsBar = section.querySelector(".mcp-client-tabs");
      if (tabsBar) {
        tabsBar.querySelectorAll(".mcp-client-tab").forEach((btn) => {
          const on = btn.dataset.mcpTab === activeTab;
          btn.classList.toggle("is-active", on);
          btn.setAttribute("aria-selected", String(on));
        });
      }
      const guideBody = document.getElementById("mcpGuideBody");
      if (!guideBody) return;
      guideBody.replaceChildren();

      const snippets = buildSnippets(endpoint, activeToken);
      const pane = el("div", "mcp-guide-pane");

      if (isIpHttpsHost()) {
        const callout = el("div", "mcp-tls-callout");
        callout.innerHTML =
          "<strong>HTTPS 说明：</strong>线上站点（<code>" +
          location.host +
          "</code>）已配置正式受信任 HTTPS 证书，可直接复制下方配置使用；若是私有自签部署，可通过 <code>--cacert</code> 与 <code>VIDEOINSIGHT_CA_BUNDLE</code> 指定自定义 CA 证书路径。";
        pane.append(callout);
      }

      if (activeTab === "codex") {
        const note = el("p", "mcp-step-note");
        note.innerHTML =
          "在 Codex CLI 中配置完成后重启会话，直接粘贴 B 站 / 抖音 / 小红书 / 快手 / YouTube 链接即可让 Codex 调用 <code>videoinsight_transcribe_video</code> 获取逐字稿并输出分析报告。";
        pane.append(
          note,
          makeCodeBlock("方式 A：远程 Streamable HTTP（推荐，~/.codex/config.toml）", snippets.codexHttp, "Codex HTTP 配置"),
          makeCodeBlock("方式 B：本地 stdio 桥接（兼容自签证书 / 仅支持 stdio 的版本）", snippets.codexStdio, "Codex stdio 配置")
        );
      } else if (activeTab === "claude") {
        const note = el("p", "mcp-step-note");
        note.innerHTML =
          "Claude Code 原生支持远程 Streamable HTTP MCP；Claude Desktop 桌面端推荐使用零依赖 <code>videoinsight_mcp_stdio.py</code> 桥接脚本接入。";
        pane.append(
          note,
          makeCodeBlock("Claude Code 一行命令接入", snippets.claudeCode, "Claude Code 命令"),
          makeCodeBlock("Claude Desktop (claude_desktop_config.json)", snippets.claudeDesktop, "Claude Desktop 配置")
        );
      } else if (activeTab === "cursor") {
        const note = el("p", "mcp-step-note");
        note.innerHTML =
          "适用于 Cursor（<code>.cursor/mcp.json</code>）、Antigravity、Cherry Studio 等支持标准 <code>mcpServers</code> 格式的客户端。";
        pane.append(
          note,
          makeCodeBlock("远程 Streamable HTTP JSON 配置", snippets.cursorJson, "MCP JSON 配置"),
          makeCodeBlock("本地 stdio 桥接 JSON 配置（自签证书兼容）", snippets.cursorStdio, "stdio JSON 配置")
        );
      } else {
        const note = el("p", "mcp-step-note");
        note.innerHTML =
          "处理 <strong>1–2 小时超长视频</strong>时，推荐搭配 <code>SKILL.md</code> 与 <code>videoinsight_cli.py</code>：CLI 自动后台轮询并把完整逐字稿落盘到 <code>transcript.md</code>，宿主 Agent 按需检索，不会触发工具超时或撑爆上下文。";
        const dlRow = el("div", "mcp-downloads-row");
        const mkDl = (href, label) => {
          const a = el("a", "mini-btn", label);
          a.href = href;
          a.setAttribute("download", "");
          return a;
        };
        dlRow.append(
          mkDl("/integrations/mcp/skill.md", "下载 SKILL.md"),
          mkDl("/integrations/mcp/cli.py", "下载 videoinsight_cli.py"),
          mkDl("/integrations/mcp/stdio.py", "下载 videoinsight_mcp_stdio.py")
        );
        pane.append(
          note,
          dlRow,
          makeCodeBlock("安装 Skill 与 CLI 脚本", snippets.skillInstall, "Skill 安装命令"),
          makeCodeBlock("命令行常用示例", snippets.cliUsage, "CLI 使用示例")
        );
      }
      guideBody.append(pane);
    }

    function renderKeys() {
      const list = document.getElementById("mcpKeyList");
      const badge = document.getElementById("mcpKeyCountBadge");
      if (!list) return;
      list.replaceChildren();
      const activeCount = keys.filter((k) => k.active).length;
      if (badge) badge.textContent = `${activeCount} 个有效`;

      if (!keys.length) {
        list.append(el("div", "mcp-key-empty", "尚未创建 API Key。点击上方「生成新 API Key」即可获取专属密钥并自动填充配置模板。"));
        return;
      }

      for (const item of keys) {
        const row = el("div", "mcp-key-item" + (item.active ? "" : " is-revoked"));
        const main = el("div", "mcp-key-main");
        const titleRow = el("div", "mcp-key-title-row");
        titleRow.append(
          el("span", "mcp-key-name", item.name),
          el("code", "mcp-key-prefix", `${item.key_prefix}…`),
          el("span", item.active ? "badge badge-accent" : "badge badge-muted", item.active ? "有效" : "已吊销")
        );
        const meta = el("div", "mcp-key-meta");
        meta.append(
          el("span", null, `创建：${formatIsoTime(item.created_at)}`),
          el("span", null, `最近使用：${formatIsoTime(item.last_used_at)}`)
        );
        if (item.revoked_at) {
          meta.append(el("span", null, `吊销：${formatIsoTime(item.revoked_at)}`));
        }
        main.append(titleRow, meta);
        row.append(main);

        if (item.active) {
          const revokeBtn = el("button", "mini-btn", "吊销");
          revokeBtn.type = "button";
          revokeBtn.addEventListener("click", () => { void revokeKey(item); });
          row.append(revokeBtn);
        }
        list.append(row);
      }
    }

    async function loadKeys() {
      try {
        const data = await fetchJson("/api-keys");
        keys = Array.isArray(data?.items) ? data.items : [];
        if (data?.mcp_endpoint) {
          endpoint = data.mcp_endpoint;
          const ep = document.getElementById("mcpEndpointText");
          if (ep) ep.textContent = endpoint;
        }
        loaded = true;
        renderKeys();
        renderGuideBody();
      } catch (error) {
        const list = document.getElementById("mcpKeyList");
        if (list) {
          list.replaceChildren(el("div", "mcp-key-empty", error.message || "无法加载 API Key 列表。"));
        }
      }
    }

    async function createKey() {
      const input = document.getElementById("mcpKeyNameInput");
      const btn = document.getElementById("mcpCreateKeyBtn");
      const name = (input?.value || "").trim() || "MCP / Agent Key";
      if (btn) btn.disabled = true;
      try {
        const created = await fetchJson("/api-keys", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name }),
        });
        activeToken = created.token || "";
        if (created.mcp_endpoint) {
          endpoint = created.mcp_endpoint;
          const ep = document.getElementById("mcpEndpointText");
          if (ep) ep.textContent = endpoint;
        }
        if (input) input.value = "";
        const banner = document.getElementById("mcpNewTokenBanner");
        const val = document.getElementById("mcpNewTokenValue");
        if (banner && val && activeToken) {
          val.textContent = activeToken;
          banner.hidden = false;
        }
        window.VideoDialog?.toast("API Key 已生成并填入下方模板", { tone: "success" });
        await loadKeys();
      } catch (error) {
        window.VideoDialog?.toast(error.message || "生成 API Key 失败", { tone: "error" });
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function revokeKey(item) {
      const ok = await window.VideoDialog.confirm({
        title: "吊销 API Key",
        message: `确认吊销密钥「${item.name}」（${item.key_prefix}…）？吊销后使用该密钥的外部 Agent 将立即无法连接。`,
        confirmText: "确认吊销",
        danger: true,
      });
      if (!ok) return;
      try {
        await fetchJson(`/api-keys/${encodeURIComponent(item.key_id)}`, { method: "DELETE" });
        if (activeToken && activeToken.startsWith(item.key_prefix)) {
          activeToken = "";
          const banner = document.getElementById("mcpNewTokenBanner");
          if (banner) banner.hidden = true;
        }
        window.VideoDialog?.toast("API Key 已吊销", { tone: "success" });
        await loadKeys();
      } catch (error) {
        window.VideoDialog?.toast(error.message || "吊销失败", { tone: "error" });
      }
    }

    async function testConnectivity() {
      const btn = document.getElementById("mcpTestConnectivityBtn");
      const out = document.getElementById("mcpCheckResult");
      if (btn) btn.disabled = true;
      if (out) {
        out.dataset.tone = "";
        out.textContent = "正在发送 MCP initialize 与 tools/list 探测…";
      }
      try {
        const headers = { "Content-Type": "application/json", Accept: "application/json, text/event-stream" };
        if (activeToken) headers.Authorization = `Bearer ${activeToken}`;
        const initResp = await fetch("/mcp", {
          method: "POST",
          headers,
          body: JSON.stringify({
            jsonrpc: "2.0",
            id: 1,
            method: "initialize",
            params: {
              protocolVersion: "2025-03-26",
              capabilities: {},
              clientInfo: { name: "videoinsight-web-tester", version: "1.0.0" },
            },
          }),
        });
        if (!initResp.ok) {
          throw new Error(`HTTP ${initResp.status}`);
        }
        const initData = await initResp.json();
        if (initData.error) throw new Error(initData.error.message || "initialize 失败");

        await fetch("/mcp", {
          method: "POST",
          headers,
          body: JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }),
        });

        const listResp = await fetch("/mcp", {
          method: "POST",
          headers,
          body: JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/list", params: {} }),
        });
        if (!listResp.ok) throw new Error(`tools/list HTTP ${listResp.status}`);
        const listData = await listResp.json();
        const toolNames = (listData?.result?.tools || []).map((t) => t.name);
        const ver = initData?.result?.protocolVersion || "2025-03-26";
        const authLabel = activeToken ? "（已验证新生成的 API Key）" : "（当前使用网页登录会话验证）";
        if (out) {
          out.dataset.tone = "success";
          out.textContent = `连接成功 · MCP 协议 ${ver} · 已就绪 ${toolNames.length} 个工具：${toolNames.join("、")}${authLabel}`;
        }
      } catch (error) {
        if (out) {
          out.dataset.tone = "error";
          out.textContent = `连通性检测失败：${error.message || error}`;
        }
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    renderSkeleton();

    return {
      onActivate() {
        if (!loaded) void loadKeys();
        else {
          renderKeys();
          renderGuideBody();
        }
      },
      refresh: loadKeys,
    };
  }

  root.VideoMcpGuide = { mount };
})(typeof window !== "undefined" ? window : globalThis);

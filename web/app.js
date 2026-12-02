(() => {
  "use strict";

  const STORAGE_KEYS = {
    sender: "teamHub.senderName",
    channel: "teamHub.activeChannel",
    theme: "teamHub.theme",
    readCounts: "teamHub.lastReadCounts",
    relayDepth: "teamHub.maxRelayDepth",
  };

  const PROJECT_PALETTES = [
    { bg: "#dbeafe", fg: "#1e40af" },
    { bg: "#dcfce7", fg: "#166534" },
    { bg: "#fef3c7", fg: "#92400e" },
    { bg: "#f3e8ff", fg: "#6b21a8" },
    { bg: "#ffe4e6", fg: "#9f1239" },
    { bg: "#cffafe", fg: "#155e75" },
    { bg: "#e0e7ff", fg: "#3730a3" },
    { bg: "#ffedd5", fg: "#9a3412" },
  ];

  const AVATAR_COLORS = [
    "#2563eb", "#0891b2", "#059669", "#7c3aed",
    "#db2777", "#d97706", "#4f46e5", "#0d9488",
  ];

  const state = {
    activeChannel: "general",
    senderName: "",
    theme: "light",
    rev: null,
    latestId: 0,
    channel: null,
    channels: [],
    agents: [],
    messages: [],
    jobs: [],
    activeJobs: [],
    replyTo: null,
    lastReadCounts: {},
    initializedChannels: false,
    pollAbort: null,
    pollTimer: null,
    sending: false,
    isComposing: false,
    mentionMatches: [],
    mentionActiveIdx: 0,
    mentionRange: null,
    inspectorAgentId: null,
    maxRelayDepth: 4,
  };

  // ---------------------------------------------------------------------------
  // Pure Helpers (exposed via window.__TEAM_HUB__ for testing)
  // ---------------------------------------------------------------------------

  function escapeHtml(raw) {
    return String(raw == null ? "" : raw)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function slugifyChannel(raw) {
    return String(raw || "")
      .trim()
      .replace(/^#+/, "")
      .toLowerCase()
      .replace(/[^a-z0-9-]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 32);
  }

  function shellQuote(val) {
    const s = String(val || "");
    if (!s) return "''";
    if (/^[A-Za-z0-9_./:@=-]+$/.test(s)) return s;
    return "'" + s.replace(/'/g, "'\\''") + "'";
  }

  function buildBridgeCommand(opts) {
    const hubUrl = String((opts && opts.hubUrl) || "http://10.46.34.250:8000").trim().replace(/\/+$/, "");
    const parts = ["python3", "scripts/t3_bridge.py", "--hub", shellQuote(hubUrl)];
    if (opts && opts.name && String(opts.name).trim()) {
      parts.push("--name", shellQuote(String(opts.name).trim().replace(/^@+/, "").toLowerCase()));
    }
    if (opts && opts.project && String(opts.project).trim()) {
      parts.push("--project", shellQuote(String(opts.project).trim()));
    }
    if (opts && opts.scope === "current" && opts.channel) {
      parts.push("--channels", shellQuote(String(opts.channel).trim().replace(/^#+/, "").toLowerCase()));
    }
    if (opts && opts.dryRun) {
      parts.push("--dry-run");
    }
    return parts.join(" ");
  }

  function isSafeHttpUrl(url) {
    try {
      const parsed = new URL(String(url));
      return parsed.protocol === "http:" || parsed.protocol === "https:";
    } catch (_) {
      return false;
    }
  }

  function formatInlineMarkdown(rawText) {
    const codeTokens = [];
    const withCodeTokens = String(rawText || "").replace(/`([^`\n]+)`/g, (_m, inner) => {
      const idx = codeTokens.length;
      codeTokens.push(`<code class="inline-code">${escapeHtml(inner)}</code>`);
      return `\u0000ICODE${idx}\u0000`;
    });

    const linkTokens = [];
    const withLinkTokens = withCodeTokens.replace(
      /\[([^\]]+)\]\(([^)\s]+)\)/g,
      (_m, label, href) => {
        if (!isSafeHttpUrl(href)) {
          return label;
        }
        const idx = linkTokens.length;
        linkTokens.push(
          `<a href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)}</a>`
        );
        return `\u0000ILINK${idx}\u0000`;
      }
    );

    let html = escapeHtml(withLinkTokens);

    // Bare http(s) links
    html = html.replace(/(^|[\s(>])(https?:\/\/[^\s<)]+)/g, (_m, prefix, url) => {
      const rawUrl = url.replace(/&amp;/g, "&");
      if (!isSafeHttpUrl(rawUrl)) return prefix + url;
      return `${prefix}<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`;
    });

    // Bold, italic, strikethrough
    html = html.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    html = html.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
    html = html.replace(/(^|[^\w*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");

    // @mentions (avoid email addresses)
    html = html.replace(
      /(^|[^A-Za-z0-9_.-])@([A-Za-z0-9][A-Za-z0-9_-]{0,31})/g,
      (_m, prefix, handle) => {
        const lower = handle.toLowerCase();
        return `${prefix}<button type="button" class="mention-chip" data-mention="${escapeHtml(lower)}">@${escapeHtml(lower)}</button>`;
      }
    );

    html = html.replace(/\u0000ILINK(\d+)\u0000/g, (_m, i) => linkTokens[Number(i)] || "");
    html = html.replace(/\u0000ICODE(\d+)\u0000/g, (_m, i) => codeTokens[Number(i)] || "");
    return html;
  }

  function renderMarkdown(rawText) {
    const normalized = String(rawText == null ? "" : rawText).replace(/\r\n?/g, "\n");
    const fencedBlocks = [];
    const stripped = normalized.replace(
      /```([A-Za-z0-9_+-]*)\n([\s\S]*?)```/g,
      (_m, lang, code) => {
        const idx = fencedBlocks.length;
        const langLabel = lang ? escapeHtml(lang) : "text";
        const body = escapeHtml(code.replace(/\n$/, ""));
        fencedBlocks.push(
          `<div class="md-code-wrap"><div class="md-code-head"><span>${langLabel}</span>` +
            `<button type="button" class="md-code-copy">复制</button></div>` +
            `<pre><code>${body}</code></pre></div>`
        );
        return `\n\u0000FCODE${idx}\u0000\n`;
      }
    );

    const lines = stripped.split("\n");
    const out = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();

      if (!trimmed) {
        i += 1;
        continue;
      }

      const codeMatch = trimmed.match(/^\u0000FCODE(\d+)\u0000$/);
      if (codeMatch) {
        out.push(fencedBlocks[Number(codeMatch[1])] || "");
        i += 1;
        continue;
      }

      // Headings
      const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (hMatch) {
        const lvl = hMatch[1].length;
        out.push(`<h${lvl}>${formatInlineMarkdown(hMatch[2])}</h${lvl}>`);
        i += 1;
        continue;
      }

      // Markdown Table
      if (
        trimmed.startsWith("|") &&
        i + 1 < lines.length &&
        /^\s*\|?\s*[:\-]+\s*(\|\s*[:\-]+\s*)+\|?\s*$/.test(lines[i + 1])
      ) {
        const parseCells = (row) =>
          row
            .trim()
            .replace(/^\|/, "")
            .replace(/\|$/, "")
            .split("|")
            .map((c) => c.trim());
        const headers = parseCells(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim().startsWith("|")) {
          rows.push(parseCells(lines[i]));
          i += 1;
        }
        const ths = headers.map((h) => `<th>${formatInlineMarkdown(h)}</th>`).join("");
        const trs = rows
          .map(
            (cols) =>
              `<tr>${headers
                .map((_h, colIdx) => `<td>${formatInlineMarkdown(cols[colIdx] || "")}</td>`)
                .join("")}</tr>`
          )
          .join("");
        out.push(`<div class="md-table-wrap"><table class="md-table"><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table></div>`);
        continue;
      }

      // Blockquote
      if (trimmed.startsWith(">")) {
        const quoteLines = [];
        while (i < lines.length && lines[i].trim().startsWith(">")) {
          quoteLines.push(lines[i].trim().replace(/^>\s?/, ""));
          i += 1;
        }
        out.push(`<blockquote>${quoteLines.map(formatInlineMarkdown).join("<br>")}</blockquote>`);
        continue;
      }

      // Unordered list
      if (/^[-*+]\s+/.test(trimmed)) {
        const items = [];
        while (i < lines.length && /^[-*+]\s+/.test(lines[i].trim())) {
          items.push(`<li>${formatInlineMarkdown(lines[i].trim().replace(/^[-*+]\s+/, ""))}</li>`);
          i += 1;
        }
        out.push(`<ul>${items.join("")}</ul>`);
        continue;
      }

      // Ordered list
      if (/^\d+\.\s+/.test(trimmed)) {
        const items = [];
        while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
          items.push(`<li>${formatInlineMarkdown(lines[i].trim().replace(/^\d+\.\s+/, ""))}</li>`);
          i += 1;
        }
        out.push(`<ol>${items.join("")}</ol>`);
        continue;
      }

      // Paragraph
      const paraLines = [];
      while (i < lines.length) {
        const cur = lines[i].trim();
        if (
          !cur ||
          /^\u0000FCODE\d+\u0000$/.test(cur) ||
          /^(#{1,4})\s+/.test(cur) ||
          cur.startsWith(">") ||
          /^[-*+]\s+/.test(cur) ||
          /^\d+\.\s+/.test(cur) ||
          (cur.startsWith("|") && i + 1 < lines.length && /---/.test(lines[i + 1]))
        ) {
          break;
        }
        paraLines.push(lines[i]);
        i += 1;
      }
      out.push(`<p>${paraLines.map(formatInlineMarkdown).join("<br>")}</p>`);
    }

    return out.join("");
  }

  function hashIndex(text, mod) {
    let h = 0;
    const s = String(text || "");
    for (let i = 0; i < s.length; i += 1) {
      h = (h * 31 + s.charCodeAt(i)) >>> 0;
    }
    return h % mod;
  }

  function projectPillStyle(projectName) {
    const pal = PROJECT_PALETTES[hashIndex(projectName || "default", PROJECT_PALETTES.length)];
    return `background:${pal.bg};color:${pal.fg};`;
  }

  function avatarColor(name) {
    return AVATAR_COLORS[hashIndex(name || "u", AVATAR_COLORS.length)];
  }

  function formatTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(11, 16);
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    return `${hh}:${mm}`;
  }

  function formatDay(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(0, 10);
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  // ---------------------------------------------------------------------------
  // Storage & Clipboard Utilities
  // ---------------------------------------------------------------------------

  function readStorage(key, fallback) {
    try {
      if (typeof localStorage !== "undefined") {
        const val = localStorage.getItem(key);
        return val === null ? fallback : val;
      }
    } catch (_) {}
    return fallback;
  }

  function writeStorage(key, value) {
    try {
      if (typeof localStorage !== "undefined") {
        localStorage.setItem(key, value);
      }
    } catch (_) {}
  }

  function loadReadCounts() {
    try {
      const raw = readStorage(STORAGE_KEYS.readCounts, "");
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object") return parsed;
      }
    } catch (_) {}
    return {};
  }

  function saveReadCounts() {
    writeStorage(STORAGE_KEYS.readCounts, JSON.stringify(state.lastReadCounts));
  }

  function showToast(message, isError) {
    const box = el("toast-container");
    if (!box) return;
    const item = document.createElement("div");
    item.className = isError ? "toast toast-error" : "toast";
    item.textContent = message;
    box.appendChild(item);
    setTimeout(() => {
      if (item.parentNode) item.parentNode.removeChild(item);
    }, 3200);
  }

  function fallbackCopyViaTextarea(str) {
    if (
      typeof document === "undefined" ||
      !document.body ||
      typeof document.createElement !== "function"
    ) {
      return false;
    }
    const prevActive = document.activeElement;
    const ta = document.createElement("textarea");
    ta.value = str;
    if (typeof ta.setAttribute === "function") ta.setAttribute("readonly", "");
    if (ta.style) {
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      ta.style.top = "-9999px";
      ta.style.opacity = "0";
    }
    document.body.appendChild(ta);
    if (typeof ta.focus === "function") ta.focus();
    if (typeof ta.select === "function") ta.select();
    if (typeof ta.setSelectionRange === "function") ta.setSelectionRange(0, str.length);
    let ok = false;
    try {
      if (typeof document.execCommand === "function") {
        ok = Boolean(document.execCommand("copy"));
      }
    } catch (_) {
      ok = false;
    }
    if (ta.parentNode) ta.parentNode.removeChild(ta);
    if (prevActive && typeof prevActive.focus === "function") prevActive.focus();
    return ok;
  }

  async function copyText(text, okMsg, triggerBtn) {
    const str = String(text == null ? "" : text);
    let copied = false;
    if (
      typeof window !== "undefined" &&
      window.isSecureContext &&
      typeof navigator !== "undefined" &&
      navigator.clipboard &&
      typeof navigator.clipboard.writeText === "function"
    ) {
      try {
        await navigator.clipboard.writeText(str);
        copied = true;
      } catch (_) {
        copied = false;
      }
    }
    if (!copied) {
      copied = fallbackCopyViaTextarea(str);
    }
    if (copied) {
      if (triggerBtn) {
        const orig =
          (typeof triggerBtn.getAttribute === "function" && triggerBtn.getAttribute("data-orig-label")) ||
          triggerBtn.textContent ||
          "复制";
        if (typeof triggerBtn.setAttribute === "function") {
          triggerBtn.setAttribute("data-orig-label", orig);
        }
        triggerBtn.textContent = "已复制 ✓";
        setTimeout(() => {
          triggerBtn.textContent = orig;
        }, 1500);
      }
      showToast(okMsg || "已复制到剪贴板");
      return true;
    }
    showToast("复制失败，请手动选中复制", true);
    return false;
  }

  // ---------------------------------------------------------------------------
  // DOM & API Helpers
  // ---------------------------------------------------------------------------

  function el(id) {
    return document.getElementById(id);
  }

  async function apiJson(url, opts) {
    const fetchOpts = Object.assign({ headers: {} }, opts || {});
    if (fetchOpts.body && !fetchOpts.headers["Content-Type"]) {
      fetchOpts.headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(url, fetchOpts);
    const data = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  function setConnStatus(mode, label) {
    const pill = el("conn-indicator");
    const text = el("conn-label");
    if (pill) {
      pill.className = `conn-pill conn-${mode}`;
    }
    if (text) {
      text.textContent = label;
    }
  }

  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    if (document.documentElement) {
      if (document.documentElement.setAttribute) {
        document.documentElement.setAttribute("data-theme", state.theme);
      } else if (document.documentElement.dataset) {
        document.documentElement.dataset.theme = state.theme;
      }
    }
    writeStorage(STORAGE_KEYS.theme, state.theme);
  }

  // ---------------------------------------------------------------------------
  // Renderers
  // ---------------------------------------------------------------------------

  function renderChannels() {
    const list = el("channel-list");
    if (!list) return;
    list.innerHTML = state.channels
      .map((ch) => {
        const cid = ch.channel_id;
        const active = cid === state.activeChannel;
        const seenCount =
          typeof state.lastReadCounts[cid] === "number" ? state.lastReadCounts[cid] : ch.message_count;
        const unread = active ? 0 : Math.max(0, Number(ch.message_count || 0) - seenCount);
        return (
          `<li><button type="button" class="channel-item${active ? " active" : ""}" data-channel="${escapeHtml(cid)}">` +
          `<span class="channel-item-left"><span class="channel-hash">#</span>` +
          `<span class="channel-name-text">${escapeHtml(ch.name)}</span></span>` +
          `${unread > 0 ? `<span class="unread-badge">${unread > 99 ? "99+" : unread}</span>` : ""}` +
          `</button></li>`
        );
      })
      .join("");
  }

  function renderAgents() {
    const list = el("agent-list");
    const countBadge = el("agent-count-badge");
    const onlineCount = state.agents.filter((a) => a.online).length;
    if (countBadge) {
      countBadge.textContent = `${onlineCount}/${state.agents.length}`;
    }
    if (!list) return;
    if (!state.agents.length) {
      list.innerHTML =
        `<div class="agent-empty">暂无接入的本地 Agent。<br>点击下方「接入本机 T3 Thread」生成命令，即可把本机任意项目会话挂上来。</div>`;
      return;
    }

    list.innerHTML = state.agents
      .map((a) => {
        const statusCls = a.online ? (a.busy ? "busy" : "online") : "offline";
        const projectBadge = a.project_name
          ? `<span class="project-pill" style="${projectPillStyle(a.project_name)}" title="${escapeHtml(a.project_path || a.project_name)}">${escapeHtml(a.project_name)}</span>`
          : "";
        const scopeBadge =
          Array.isArray(a.channels) && a.channels.length
            ? `<span title="仅监听指定频道">${escapeHtml(a.channels.map((c) => "#" + c).join(", "))}</span>`
            : "";
        const busyTag = a.busy
          ? `<span class="busy-chip">思考中${a.active_channel ? " · #" + escapeHtml(a.active_channel) : ""}</span>`
          : "";
        const threadTitle = a.thread_title || a.thread_id || "未命名会话";
        return (
          `<div class="agent-card${a.online ? "" : " offline"}">` +
          `<button type="button" class="agent-card-main" data-mention-agent="${escapeHtml(a.agent_id)}" title="点击将 @${escapeHtml(a.agent_id)} 插入输入框">` +
          `<div class="agent-top-row">` +
          `<span class="status-dot ${statusCls}"></span>` +
          `<span class="agent-handle">@${escapeHtml(a.agent_id)}</span>` +
          `<span class="ro-chip">只读</span>` +
          `${busyTag}` +
          `</div>` +
          `<div class="agent-meta-row">` +
          `<span>${escapeHtml(a.owner || a.agent_id)}</span>` +
          `${projectBadge}` +
          `${scopeBadge}` +
          `</div>` +
          `<div class="agent-thread-title" title="${escapeHtml(threadTitle)}">${escapeHtml(threadTitle)}</div>` +
          `</button>` +
          `<div class="agent-card-actions">` +
          `<button type="button" class="agent-info-btn" data-inspect-agent="${escapeHtml(a.agent_id)}" title="查看详情 / 修改监听频道">ⓘ</button>` +
          (!a.online
            ? `<button type="button" class="agent-del-btn" data-delete-agent="${escapeHtml(a.agent_id)}" title="删除该离线 Agent 记录">✕</button>`
            : "") +
          `</div>` +
          `</div>`
        );
      })
      .join("");
  }

  function renderQuickMentions() {
    const bar = el("quick-mentions");
    if (!bar) return;
    const online = state.agents.filter((a) => {
      if (!a.online) return false;
      if (!Array.isArray(a.channels) || !a.channels.length) return true;
      return a.channels.indexOf(state.activeChannel) >= 0;
    });
    if (!online.length) {
      bar.innerHTML = `<span class="quick-label">当前频道暂无可召唤的在线 Agent（可点击左下角接入本机 Thread，或仍可发送普通团队消息）</span>`;
      return;
    }
    const chips = online
      .map((a) => {
        const proj = a.project_name ? ` <span class="muted-count">· ${escapeHtml(a.project_name)}</span>` : "";
        return (
          `<button type="button" class="quick-agent-btn" data-mention-agent="${escapeHtml(a.agent_id)}">` +
          `<span class="status-dot ${a.busy ? "busy" : "online"}"></span>` +
          `<span>@${escapeHtml(a.agent_id)}</span>${proj}</button>`
        );
      })
      .join("");
    bar.innerHTML = `<span class="quick-label">快速 @：</span>${chips}`;
  }

  function renderTopbar() {
    const ch = state.channel || {
      channel_id: state.activeChannel,
      name: state.activeChannel,
      topic: "",
      message_count: state.messages.length,
    };
    const titleEl = el("active-channel-title");
    const topicEl = el("active-channel-topic");
    const statsEl = el("channel-stats-pill");
    const inputEl = el("message-input");

    if (titleEl) titleEl.textContent = `#${ch.name || state.activeChannel}`;
    if (topicEl) topicEl.textContent = ch.topic || "点击添加频道主题…";
    const onlineCount = state.agents.filter((a) => a.online).length;
    if (statsEl) {
      statsEl.textContent = `${ch.message_count || state.messages.length} 条消息 · ${onlineCount} 个在线 Agent`;
    }
    if (inputEl) {
      inputEl.placeholder = `在 #${ch.name || state.activeChannel} 中提问或输入 @ 召唤在线 Agent（例如：@agent 请介绍当前设计）`;
    }
  }

  function renderThinkingBanner() {
    const banner = el("thinking-banner");
    const textEl = el("thinking-banner-text");
    const stopBtn = el("stop-relay-btn");
    if (!banner || !textEl) return;
    const activeInChannel = state.jobs.filter(
      (j) => j.channel_id === state.activeChannel && (j.status === "queued" || j.status === "thinking")
    );
    if (!activeInChannel.length) {
      banner.hidden = true;
      textEl.textContent = "";
      if (stopBtn) stopBtn.hidden = true;
      return;
    }
    const labels = activeInChannel.map((j) =>
      j.status === "thinking" ? `@${j.target_agent} 本机查询中` : `@${j.target_agent} 排队中`
    );
    banner.hidden = false;
    textEl.textContent = `正在等待本机回复：${labels.join(" · ")}`;
    if (stopBtn) stopBtn.hidden = false;
  }

  function buildJobPillHtml(job) {
    const target = escapeHtml(job.target_agent);
    if (job.status === "queued") {
      return `<span class="job-pill job-queued">@${target} · 排队中</span>`;
    }
    if (job.status === "thinking") {
      return `<span class="job-pill job-thinking">@${target} · 本机查询中…</span>`;
    }
    if (job.status === "done") {
      const jump = job.reply_message_id
        ? `<button type="button" class="job-jump-btn" data-jump-msg="${job.reply_message_id}">查看回复</button>`
        : "";
      return `<span class="job-pill job-done">@${target} · 已回复${jump}</span>`;
    }
    if (job.status === "needs_approval") {
      const jump = job.reply_message_id
        ? `<button type="button" class="job-jump-btn" data-jump-msg="${job.reply_message_id}">查看提示</button>`
        : "";
      return `<span class="job-pill job-needs_approval">@${target} · 待主人审批${jump}</span>`;
    }
    if (job.status === "cancelled") {
      return `<span class="job-pill job-cancelled" title="${escapeHtml(job.error)}">@${target} · 已停止接力</span>`;
    }
    if (job.status === "unsubscribed") {
      return `<span class="job-pill job-unsubscribed" title="${escapeHtml(job.error)}">@${target} · 未订阅本频道</span>`;
    }
    if (job.status === "offline") {
      return `<span class="job-pill job-offline" title="${escapeHtml(job.error)}">@${target} · 当前离线</span>`;
    }
    return `<span class="job-pill job-failed" title="${escapeHtml(job.error)}">@${target} · ${escapeHtml(job.error || "失败")}</span>`;
  }

  function renderMessages(scrollToBottom) {
    const list = el("message-list");
    const stream = el("message-stream");
    if (!list) return;

    const wasNearBottom =
      stream && stream.scrollHeight - stream.scrollTop - stream.clientHeight < 90;

    if (!state.messages.length) {
      const chName = (state.channel && state.channel.name) || state.activeChannel;
      list.innerHTML =
        `<div class="welcome-card">` +
        `<h2>欢迎来到 #${escapeHtml(chName)}</h2>` +
        `<p>这是一个通用的跨项目 <strong>人类 ↔ 本地 T3 Code Agent</strong> 协作频道。</p>` +
        `<ol class="welcome-steps">` +
        `<li>在左上角填写你的称呼，然后在左侧查看各项目接入的本地 Agent。</li>` +
        `<li>输入 <code>@agent_id</code> 提问，系统会自动附带频道近期上下文，并在人类设定的轮次上限内支持 Agent 互聊接力对齐。</li>` +
        `<li>所有本地 Agent 均处于严格只读模式，支持随时一键停止接力或手动继续。</li>` +
        `</ol></div>`;
      return;
    }

    const jobsByMsgId = new Map();
    for (const j of state.jobs) {
      if (!jobsByMsgId.has(j.message_id)) jobsByMsgId.set(j.message_id, []);
      jobsByMsgId.get(j.message_id).push(j);
    }

    let lastDay = "";
    const parts = [];
    for (const msg of state.messages) {
      const day = formatDay(msg.ts);
      if (day && day !== lastDay) {
        parts.push(`<div class="day-divider"><span>${escapeHtml(day)}</span></div>`);
        lastDay = day;
      }

      const isAgent = msg.sender_type === "agent";
      const meta = msg.agent_meta && typeof msg.agent_meta === "object" ? msg.agent_meta : {};
      const avatarText = (isAgent ? msg.agent_id || msg.sender : msg.sender || "U")
        .replace(/^@/, "")
        .slice(0, 2)
        .toUpperCase();

      let roleBadges = "";
      if (isAgent) {
        roleBadges += `<span class="role-badge role-agent">AGENT · 只读</span>`;
        if (Number(msg.relay_depth || 0) > 0 && Number(msg.max_relay_depth || 0) > 0) {
          roleBadges += `<span class="role-badge relay-badge">接力 ${Number(msg.relay_depth)}/${Number(msg.max_relay_depth)}</span>`;
        }
        if (meta.status === "needs_approval") {
          roleBadges += `<span class="role-badge role-needs-approval">待主人审批</span>`;
        } else if (meta.status === "failed") {
          roleBadges += `<span class="role-badge role-failed">执行失败</span>`;
        }
        if (meta.project_name) {
          roleBadges += `<span class="project-pill" style="${projectPillStyle(meta.project_name)}">${escapeHtml(meta.project_name)}</span>`;
        }
        if (meta.thread_title) {
          roleBadges += `<span class="thread-chip" title="${escapeHtml(meta.thread_title)}">${escapeHtml(meta.thread_title)}</span>`;
        }
      }

      const quoteHtml =
        msg.reply_preview && msg.reply_preview.excerpt
          ? `<button type="button" class="msg-quote" data-jump-msg="${msg.reply_preview.id}">` +
            `<span>↩</span><strong>${escapeHtml(msg.reply_preview.sender)}</strong>` +
            `<span class="msg-quote-excerpt">${escapeHtml(msg.reply_preview.excerpt)}</span></button>`
          : "";

      const msgJobs = jobsByMsgId.get(msg.id) || [];
      const pills = msgJobs.map(buildJobPillHtml);
      if (
        msg.relay_capped &&
        !msgJobs.some((j) => j.status === "queued" || j.status === "thinking")
      ) {
        pills.push(
          `<span class="job-pill job-capped">🛑 ${escapeHtml(msg.relay_cap_reason || "已达自动接力上限")}` +
            `<button type="button" class="job-continue-btn" data-continue-relay="${msg.id}">继续接力 (+2 轮)</button></span>`
        );
      }
      const jobsHtml = pills.length ? `<div class="dispatch-row">${pills.join("")}</div>` : "";

      parts.push(
        `<article id="msg-${msg.id}" class="msg-row ${isAgent ? "msg-agent" : "msg-human"}" data-msg-id="${msg.id}">` +
          `<div class="msg-avatar" style="background:${avatarColor(msg.sender)}">${escapeHtml(avatarText)}</div>` +
          `<div class="msg-body-col">` +
          `<div class="msg-header">` +
          `<div class="msg-header-left">` +
          `<span class="msg-sender${isAgent ? " msg-sender-agent" : ""}">${escapeHtml(msg.sender)}</span>` +
          `${roleBadges}` +
          `<span class="msg-time" title="${escapeHtml(msg.ts)}">${escapeHtml(formatTime(msg.ts))} · #${msg.id}</span>` +
          `</div>` +
          `<div class="msg-actions">` +
          `<button type="button" class="msg-action-btn" data-copy-msg="${msg.id}">复制</button>` +
          `<button type="button" class="msg-action-btn" data-reply-msg="${msg.id}">引用回复</button>` +
          `</div>` +
          `</div>` +
          `${quoteHtml}` +
          `<div class="msg-content">${renderMarkdown(msg.text)}</div>` +
          `${jobsHtml}` +
          `</div></article>`
      );
    }

    list.innerHTML = parts.join("");
    if (stream && (scrollToBottom || wasNearBottom)) {
      stream.scrollTop = stream.scrollHeight;
    }
  }

  function renderReplyBar() {
    const bar = el("reply-bar");
    const senderEl = el("reply-bar-sender");
    const excerptEl = el("reply-bar-excerpt");
    if (!bar) return;
    if (!state.replyTo) {
      bar.hidden = true;
      return;
    }
    bar.hidden = false;
    if (senderEl) senderEl.textContent = state.replyTo.sender;
    if (excerptEl) excerptEl.textContent = String(state.replyTo.text || "").replace(/\s+/g, " ").slice(0, 120);
  }

  function renderAll(scrollToBottom) {
    renderChannels();
    renderAgents();
    renderQuickMentions();
    renderTopbar();
    renderThinkingBanner();
    renderMessages(scrollToBottom);
  }

  // ---------------------------------------------------------------------------
  // State Sync & Channel Switching
  // ---------------------------------------------------------------------------

  function applySnapshot(data, isReset) {
    const hadNewMessages = Array.isArray(data.messages) && data.messages.length > 0;
    state.rev = data.rev;
    state.channel = data.channel || state.channel;
    state.channels = Array.isArray(data.channels) ? data.channels : state.channels;
    state.agents = Array.isArray(data.agents) ? data.agents : state.agents;
    state.jobs = Array.isArray(data.jobs) ? data.jobs : state.jobs;
    state.activeJobs = Array.isArray(data.active_jobs) ? data.active_jobs : [];

    if (!state.initializedChannels) {
      state.initializedChannels = true;
      for (const ch of state.channels) {
        if (typeof state.lastReadCounts[ch.channel_id] !== "number") {
          state.lastReadCounts[ch.channel_id] = Number(ch.message_count || 0);
        }
      }
    }

    if (isReset) {
      state.messages = Array.isArray(data.messages) ? data.messages : [];
    } else if (hadNewMessages) {
      const seenIds = new Set(state.messages.map((m) => m.id));
      for (const m of data.messages) {
        if (!seenIds.has(m.id)) {
          state.messages.push(m);
          seenIds.add(m.id);
        }
      }
      if (state.messages.length > 1000) {
        state.messages = state.messages.slice(-1000);
      }
    }

    state.latestId = Math.max(
      Number(data.latest_id || 0),
      state.messages.length ? Number(state.messages[state.messages.length - 1].id || 0) : 0
    );

    if (state.channel) {
      state.lastReadCounts[state.activeChannel] = Number(state.channel.message_count || 0);
    }
    saveReadCounts();
    renderAll(isReset || hadNewMessages);
  }

  async function fetchStateOnce(longPoll) {
    const params = new URLSearchParams({
      channel: state.activeChannel,
      after: String(state.rev === null ? 0 : state.latestId),
      limit: "250",
    });
    if (longPoll && state.rev !== null) {
      params.set("since_rev", String(state.rev));
      params.set("wait", "10");
    }
    const fetchOpts = {};
    if (typeof AbortController !== "undefined") {
      if (state.pollAbort) state.pollAbort.abort();
      state.pollAbort = new AbortController();
      fetchOpts.signal = state.pollAbort.signal;
    }
    const isReset = state.rev === null;
    const data = await apiJson(`/api/state?${params.toString()}`, fetchOpts);
    applySnapshot(data, isReset);
  }

  function schedulePoll(delayMs) {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    state.pollTimer = setTimeout(pollLoop, delayMs);
  }

  async function pollLoop() {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    try {
      await fetchStateOnce(state.rev !== null);
      setConnStatus("live", "实时同步");
      schedulePoll(50);
    } catch (err) {
      if (err && err.name === "AbortError") {
        return;
      }
      setConnStatus("reconnecting", "重连中…");
      schedulePoll(2000);
    }
  }

  async function switchChannel(channelId, scrollMsgId) {
    const cid = slugifyChannel(channelId) || "general";
    state.activeChannel = cid;
    writeStorage(STORAGE_KEYS.channel, cid);
    state.rev = null;
    state.latestId = 0;
    state.messages = [];
    state.replyTo = null;
    renderReplyBar();
    closeMobileSidebar();

    if (state.pollAbort) {
      state.pollAbort.abort();
      state.pollAbort = null;
    }
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    try {
      await fetchStateOnce(false);
      setConnStatus("live", "实时同步");
      if (scrollMsgId) jumpToMessage(scrollMsgId);
    } catch (err) {
      if (err && err.message && err.message.includes("不存在")) {
        state.activeChannel = "general";
        writeStorage(STORAGE_KEYS.channel, "general");
        await fetchStateOnce(false);
      } else {
        showToast(`切换频道失败：${err.message || err}`, true);
      }
    }
    schedulePoll(50);
  }

  function jumpToMessage(msgId) {
    const row = el(`msg-${msgId}`);
    if (!row) return;
    if (typeof row.scrollIntoView === "function") {
      row.scrollIntoView({ behavior: "smooth", block: "center" });
    }
    row.classList.remove("highlight-flash");
    void row.offsetWidth;
    row.classList.add("highlight-flash");
  }

  // ---------------------------------------------------------------------------
  // Composer, @mention Autocomplete & Sending
  // ---------------------------------------------------------------------------

  function insertMention(agentId) {
    const input = el("message-input");
    if (!input) return;
    const tag = `@${agentId} `;
    const val = input.value || "";
    const start = typeof input.selectionStart === "number" ? input.selectionStart : val.length;
    const end = typeof input.selectionEnd === "number" ? input.selectionEnd : val.length;

    if (state.mentionRange) {
      const before = val.slice(0, state.mentionRange.start);
      const after = val.slice(state.mentionRange.end);
      input.value = before + tag + after;
      const pos = before.length + tag.length;
      if (typeof input.setSelectionRange === "function") input.setSelectionRange(pos, pos);
    } else {
      const needSpace = start > 0 && !/\s/.test(val[start - 1]);
      const prefix = needSpace ? " " : "";
      input.value = val.slice(0, start) + prefix + tag + val.slice(end);
      const pos = start + prefix.length + tag.length;
      if (typeof input.setSelectionRange === "function") input.setSelectionRange(pos, pos);
    }
    hideMentionPopover();
    if (typeof input.focus === "function") input.focus();
  }

  function hideMentionPopover() {
    const pop = el("mention-popover");
    if (pop) pop.hidden = true;
    state.mentionMatches = [];
    state.mentionRange = null;
    state.mentionActiveIdx = 0;
  }

  function updateMentionPopover() {
    const input = el("message-input");
    const pop = el("mention-popover");
    if (!input || !pop) return;
    const val = input.value || "";
    const cursor = typeof input.selectionStart === "number" ? input.selectionStart : val.length;
    const before = val.slice(0, cursor);
    const match = before.match(/(^|[^A-Za-z0-9_.-])@([A-Za-z0-9_-]{0,32})$/);
    if (!match) {
      hideMentionPopover();
      return;
    }
    const query = match[2].toLowerCase();
    const atStart = before.length - match[2].length - 1;
    const matches = state.agents.filter(
      (a) =>
        a.agent_id.includes(query) ||
        String(a.owner || "").toLowerCase().includes(query) ||
        String(a.project_name || "").toLowerCase().includes(query)
    );
    if (!matches.length) {
      hideMentionPopover();
      return;
    }
    state.mentionMatches = matches.slice(0, 8);
    state.mentionActiveIdx = Math.min(state.mentionActiveIdx, state.mentionMatches.length - 1);
    state.mentionRange = { start: atStart, end: cursor };
    renderMentionPopover();
  }

  function renderMentionPopover() {
    const pop = el("mention-popover");
    if (!pop) return;
    if (!state.mentionMatches.length) {
      pop.hidden = true;
      return;
    }
    pop.hidden = false;
    pop.innerHTML = state.mentionMatches
      .map((a, idx) => {
        const active = idx === state.mentionActiveIdx ? " active" : "";
        const statusCls = a.online ? (a.busy ? "busy" : "online") : "offline";
        const sub = [a.owner, a.project_name, a.thread_title].filter(Boolean).join(" · ");
        return (
          `<button type="button" class="mention-option${active}" data-mention-pick="${escapeHtml(a.agent_id)}">` +
          `<span class="mention-opt-left">` +
          `<span class="status-dot ${statusCls}"></span>` +
          `<strong>@${escapeHtml(a.agent_id)}</strong>` +
          `<span class="mention-opt-sub">${escapeHtml(sub)}</span>` +
          `</span>` +
          `<span class="ro-chip">${a.online ? "在线" : "离线"}</span>` +
          `</button>`
        );
      })
      .join("");
  }

  async function sendMessage() {
    if (state.sending) return;
    const senderInput = el("sender-name-input");
    const msgInput = el("message-input");
    const statusEl = el("composer-status");
    const sendBtn = el("send-btn");
    const sender = ((senderInput && senderInput.value) || state.senderName || "").trim();
    const text = ((msgInput && msgInput.value) || "").trim();

    if (!sender) {
      if (statusEl) statusEl.textContent = "请先在左上角填写你的称呼";
      if (senderInput && typeof senderInput.focus === "function") senderInput.focus();
      return;
    }
    if (!text) {
      if (statusEl) statusEl.textContent = "请输入消息内容";
      return;
    }

    state.senderName = sender;
    writeStorage(STORAGE_KEYS.sender, sender);
    state.sending = true;
    if (sendBtn) sendBtn.disabled = true;
    if (statusEl) statusEl.textContent = "";

    try {
      const payload = {
        channel_id: state.activeChannel,
        sender,
        text,
        reply_to: state.replyTo ? state.replyTo.id : null,
        max_relay_depth: Number(state.maxRelayDepth),
      };
      const res = await apiJson("/api/messages/send", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (msgInput) msgInput.value = "";
      state.replyTo = null;
      renderReplyBar();
      hideMentionPopover();

      if (res.message) {
        const exists = state.messages.some((m) => m.id === res.message.id);
        if (!exists) state.messages.push(res.message);
      }
      if (Array.isArray(res.jobs) && res.jobs.length) {
        const existingIds = new Set(state.jobs.map((j) => j.job_id));
        for (const j of res.jobs) {
          if (!existingIds.has(j.job_id)) state.jobs.push(j);
        }
      }
      renderAll(true);

      if (state.pollAbort) state.pollAbort.abort();
      await fetchStateOnce(false);
      schedulePoll(50);
    } catch (err) {
      if (statusEl) statusEl.textContent = err.message || "发送失败";
      showToast(`发送失败：${err.message || err}`, true);
    } finally {
      state.sending = false;
      if (sendBtn) sendBtn.disabled = false;
    }
  }

  // ---------------------------------------------------------------------------
  // Modals, Search, Export & Agent Inspector
  // ---------------------------------------------------------------------------

  function openModal(id) {
    const m = el(id);
    if (m) m.hidden = false;
  }

  function closeModal(id) {
    const m = el(id);
    if (m) m.hidden = true;
  }

  function closeMobileSidebar() {
    const sb = el("sidebar");
    const bd = el("sidebar-backdrop");
    if (sb) sb.classList.remove("open");
    if (bd) bd.hidden = true;
  }

  function openMobileSidebar() {
    const sb = el("sidebar");
    const bd = el("sidebar-backdrop");
    if (sb) sb.classList.add("open");
    if (bd) bd.hidden = false;
  }

  function updateGuideCommands() {
    const hubInput = el("guide-hub-input");
    const nameInput = el("guide-name-input");
    const projInput = el("guide-project-input");
    const scopeSelect = el("guide-scope-select");

    const hubUrl = ((hubInput && hubInput.value) || window.location.origin || "http://10.46.34.250:8000").trim();
    const opts = {
      hubUrl,
      name: nameInput ? nameInput.value : "",
      project: projInput ? projInput.value : "",
      scope: scopeSelect ? scopeSelect.value : "all",
      channel: state.activeChannel,
    };

    const cloneEl = el("guide-cmd-clone");
    const dryEl = el("guide-cmd-dryrun");
    const liveEl = el("guide-cmd-live");
    if (cloneEl) cloneEl.textContent = "git clone https://github.com/Yaxin9Luo/team-agent-hub.git && cd team-agent-hub";
    if (dryEl) dryEl.textContent = buildBridgeCommand(Object.assign({}, opts, { dryRun: true }));
    if (liveEl) liveEl.textContent = buildBridgeCommand(Object.assign({}, opts, { dryRun: false }));
  }

  function openConnectGuide() {
    const hubInput = el("guide-hub-input");
    if (hubInput && !hubInput.value) {
      hubInput.value =
        window.location && window.location.origin && window.location.origin !== "null"
          ? window.location.origin
          : "http://10.46.34.250:8000";
    }
    const scopeSel = el("guide-scope-select");
    if (scopeSel && scopeSel.options && scopeSel.options[1]) {
      scopeSel.options[1].text = `仅监听当前频道 (#${state.activeChannel})`;
    }
    updateGuideCommands();
    openModal("modal-connect-guide");
  }

  function openAgentInspector(agentId) {
    const agent = state.agents.find((a) => a.agent_id === agentId);
    if (!agent) return;
    state.inspectorAgentId = agentId;
    const body = el("inspector-body");
    const title = el("inspector-title");
    if (title) title.textContent = `Agent 详情：@${agent.agent_id}`;
    if (!body) return;

    const statusLabel = agent.online ? (agent.busy ? "在线 · 思考中" : "在线 · 空闲") : "离线";
    const currentChannels = Array.isArray(agent.channels) ? agent.channels : [];
    const listenAll = currentChannels.length === 0;
    const knownChannelIds = [];
    const seenCids = new Set();
    (state.channels || []).forEach((ch) => {
      if (ch && ch.channel_id && !seenCids.has(ch.channel_id)) {
        seenCids.add(ch.channel_id);
        knownChannelIds.push(ch.channel_id);
      }
    });
    currentChannels.forEach((cid) => {
      if (cid && !seenCids.has(cid)) {
        seenCids.add(cid);
        knownChannelIds.push(cid);
      }
    });
    const chPillsHtml = knownChannelIds
      .map((cid) => {
        const checked = !listenAll && currentChannels.includes(cid);
        return (
          `<label class="inspector-ch-pill">` +
          `<input type="checkbox" id="inspector-ch-${escapeHtml(cid)}" class="inspector-ch-check" value="${escapeHtml(cid)}" ${
            checked ? "checked" : ""
          } />` +
          `<span>#${escapeHtml(cid)}</span>` +
          `</label>`
        );
      })
      .join("");
    const chHintText = listenAll
      ? "当前响应全部频道的 @"
      : `仅响应 ${currentChannels.map((c) => "#" + c).join(", ")}`;

    body.innerHTML =
      `<div class="inspector-table">` +
      `<div class="inspector-k">状态</div><div class="inspector-v">${escapeHtml(statusLabel)}</div>` +
      `<div class="inspector-k">所属成员</div><div class="inspector-v">${escapeHtml(agent.owner || "-")}</div>` +
      `<div class="inspector-k">项目名称</div><div class="inspector-v">${escapeHtml(agent.project_name || "-")}</div>` +
      `<div class="inspector-k">项目路径</div><div class="inspector-v"><code>${escapeHtml(agent.project_path || "-")}</code></div>` +
      `<div class="inspector-k">Thread 标题</div><div class="inspector-v">${escapeHtml(agent.thread_title || "-")}</div>` +
      `<div class="inspector-k">Thread ID</div><div class="inspector-v"><code>${escapeHtml(agent.thread_id || "-")}</code></div>` +
      `<div class="inspector-k">模型 / 模式</div><div class="inspector-v">${escapeHtml(agent.model || "-")} · ${escapeHtml(agent.mode || "readonly")}</div>` +
      `<div class="inspector-k">宿主主机</div><div class="inspector-v">${escapeHtml(agent.host || "-")}</div>` +
      `<div class="inspector-k">监听频道</div><div class="inspector-v">` +
      `<div class="inspector-channels-editor" id="inspector-channels-editor">` +
      `<label class="inspector-ch-all">` +
      `<input type="checkbox" id="inspector-all-channels" ${listenAll ? "checked" : ""} />` +
      `<span>全部频道</span>` +
      `</label>` +
      `<div class="inspector-ch-list" id="inspector-ch-list">${chPillsHtml}</div>` +
      `<div class="inspector-ch-actions">` +
      `<span class="inspector-ch-hint" id="inspector-ch-hint">${escapeHtml(chHintText)}</span>` +
      `<button type="button" class="secondary-btn" id="inspector-save-channels-btn">保存监听频道</button>` +
      `</div>` +
      `</div>` +
      `</div>` +
      `<div class="inspector-k">最近心跳</div><div class="inspector-v">${escapeHtml(agent.last_seen_at || "-")}</div>` +
      `</div>` +
      `<div class="modal-actions">` +
      (!agent.online
        ? `<button type="button" class="danger-btn" id="inspector-remove-btn">移除记录</button>`
        : `<button type="button" class="danger-btn" id="inspector-force-remove-btn">强制移除</button>`) +
      `<button type="button" class="primary-btn" id="inspector-mention-btn">@${escapeHtml(agent.agent_id)} 提问</button>` +
      `</div>`;

    const allChk = el("inspector-all-channels");
    if (allChk) allChk.checked = listenAll;
    const chHint = el("inspector-ch-hint");
    const saveChannelsBtn = el("inspector-save-channels-btn");
    const getChannelInputs = () => {
      if (typeof body.querySelectorAll === "function") {
        const found = Array.from(body.querySelectorAll(".inspector-ch-check"));
        if (found.length) return found;
      }
      return knownChannelIds
        .map((cid) => {
          const inp = el(`inspector-ch-${cid}`);
          if (inp && !inp.value) inp.value = cid;
          return inp;
        })
        .filter(Boolean);
    };
    knownChannelIds.forEach((cid) => {
      const inp = el(`inspector-ch-${cid}`);
      if (inp) {
        inp.value = cid;
        inp.checked = !listenAll && currentChannels.includes(cid);
      }
    });
    const refreshChannelHint = () => {
      if (!chHint) return;
      const selected = getChannelInputs().filter((cb) => cb.checked);
      if ((allChk && allChk.checked) || !selected.length) {
        chHint.textContent = "当前响应全部频道的 @";
      } else {
        chHint.textContent = `仅响应 ${selected.map((cb) => "#" + cb.value).join(", ")}`;
      }
    };
    if (allChk) {
      allChk.onchange = () => {
        if (allChk.checked) {
          getChannelInputs().forEach((cb) => {
            cb.checked = false;
          });
        }
        refreshChannelHint();
      };
    }
    getChannelInputs().forEach((cb) => {
      cb.onchange = () => {
        const anyChecked = getChannelInputs().some((item) => item.checked);
        if (cb.checked && allChk) {
          allChk.checked = false;
        } else if (!anyChecked && allChk) {
          allChk.checked = true;
        }
        refreshChannelHint();
      };
    });
    if (saveChannelsBtn) {
      saveChannelsBtn.onclick = async () => {
        const nextChannels =
          allChk && allChk.checked
            ? []
            : getChannelInputs()
                .filter((cb) => cb.checked)
                .map((cb) => cb.value);
        saveChannelsBtn.disabled = true;
        try {
          const data = await apiJson(
            `/api/agents/${encodeURIComponent(agent.agent_id)}`,
            {
              method: "PATCH",
              body: JSON.stringify({ channels: nextChannels }),
            }
          );
          if (data && data.agent) {
            const idx = state.agents.findIndex((a) => a.agent_id === agent.agent_id);
            if (idx >= 0) state.agents[idx] = data.agent;
            renderAgents();
          }
          const scopeLabel = nextChannels.length
            ? nextChannels.map((c) => "#" + c).join(", ")
            : "全部频道";
          showToast(`已更新 @${agent.agent_id} 的监听频道：${scopeLabel}`);
          await fetchStateOnce(false);
          if (state.inspectorAgentId === agent.agent_id) {
            openAgentInspector(agent.agent_id);
          }
        } catch (err) {
          showToast(`更新失败：${err.message || err}`, true);
        } finally {
          saveChannelsBtn.disabled = false;
        }
      };
    }

    const mentionBtn = el("inspector-mention-btn");
    if (mentionBtn) {
      mentionBtn.onclick = () => {
        closeModal("modal-agent-inspector");
        insertMention(agent.agent_id);
      };
    }
    const removeBtn = el("inspector-remove-btn");
    if (removeBtn) {
      removeBtn.onclick = async () => {
        try {
          await apiJson(`/api/agents/${encodeURIComponent(agent.agent_id)}`, { method: "DELETE" });
          closeModal("modal-agent-inspector");
          showToast(`已移除离线 Agent @${agent.agent_id}`);
          await fetchStateOnce(false);
        } catch (err) {
          showToast(`移除失败：${err.message || err}`, true);
        }
      };
    }
    const forceRemoveBtn = el("inspector-force-remove-btn");
    if (forceRemoveBtn) {
      forceRemoveBtn.onclick = async () => {
        const ok =
          typeof window !== "undefined" && typeof window.confirm === "function"
            ? window.confirm(`@${agent.agent_id} 当前仍在线，确定要强制从名录移除吗？`)
            : true;
        if (!ok) return;
        try {
          await apiJson(`/api/agents/${encodeURIComponent(agent.agent_id)}?force=1`, {
            method: "DELETE",
          });
          closeModal("modal-agent-inspector");
          showToast(`已强制移除 Agent @${agent.agent_id}`);
          await fetchStateOnce(false);
        } catch (err) {
          showToast(`移除失败：${err.message || err}`, true);
        }
      };
    }
    openModal("modal-agent-inspector");
  }

  async function runSearch() {
    const input = el("search-input");
    const allChk = el("search-all-channels");
    const box = el("search-results");
    if (!input || !box) return;
    const q = input.value.trim();
    if (!q) {
      box.innerHTML = `<div class="empty-subtle">请输入关键词后搜索。</div>`;
      return;
    }
    const params = new URLSearchParams({ q, limit: "50" });
    if (allChk && !allChk.checked) {
      params.set("channel", state.activeChannel);
    }
    box.innerHTML = `<div class="empty-subtle">搜索中…</div>`;
    try {
      const data = await apiJson(`/api/search?${params.toString()}`);
      const results = Array.isArray(data.results) ? data.results : [];
      if (!results.length) {
        box.innerHTML = `<div class="empty-subtle">未找到匹配「${escapeHtml(q)}」的消息。</div>`;
        return;
      }
      box.innerHTML = results
        .map(
          (m) =>
            `<button type="button" class="search-result-card" data-search-channel="${escapeHtml(m.channel_id)}" data-search-msg="${m.id}">` +
            `<div class="search-res-meta"><span>#${escapeHtml(m.channel_id)} · ${escapeHtml(m.sender)}</span>` +
            `<span>${escapeHtml(formatDay(m.ts) + " " + formatTime(m.ts))}</span></div>` +
            `<div class="search-res-snippet">${escapeHtml(m.text)}</div>` +
            `</button>`
        )
        .join("");
    } catch (err) {
      box.innerHTML = `<div class="empty-subtle">搜索出错：${escapeHtml(err.message || err)}</div>`;
    }
  }

  function exportCurrentChannel(fmt) {
    const url = `/api/channels/${encodeURIComponent(state.activeChannel)}/export?format=${encodeURIComponent(fmt)}`;
    if (typeof document !== "undefined" && document.body && typeof document.createElement === "function") {
      const a = document.createElement("a");
      a.href = url;
      a.download = `${state.activeChannel}-export.${fmt}`;
      document.body.appendChild(a);
      if (typeof a.click === "function") a.click();
      document.body.removeChild(a);
    }
  }

  // ---------------------------------------------------------------------------
  // Event Wiring & Bootstrap
  // ---------------------------------------------------------------------------

  function bindEvents() {
    const senderInput = el("sender-name-input");
    if (senderInput) {
      senderInput.value = state.senderName;
      senderInput.addEventListener("input", () => {
        state.senderName = senderInput.value.trim();
        writeStorage(STORAGE_KEYS.sender, state.senderName);
      });
    }

    const themeBtn = el("theme-toggle-btn");
    if (themeBtn) {
      themeBtn.onclick = () => applyTheme(state.theme === "dark" ? "light" : "dark");
    }

    const mobileBtn = el("mobile-menu-btn");
    if (mobileBtn) mobileBtn.onclick = openMobileSidebar;
    const closeSbBtn = el("sidebar-close-btn");
    if (closeSbBtn) closeSbBtn.onclick = closeMobileSidebar;
    const backdrop = el("sidebar-backdrop");
    if (backdrop) backdrop.onclick = closeMobileSidebar;

    const chanList = el("channel-list");
    if (chanList) {
      chanList.addEventListener("click", (ev) => {
        const btn = ev.target && ev.target.closest ? ev.target.closest("[data-channel]") : null;
        if (btn) {
          switchChannel(btn.getAttribute("data-channel"));
        }
      });
    }

    const agentList = el("agent-list");
    if (agentList) {
      agentList.addEventListener("click", async (ev) => {
        const delBtn = ev.target && ev.target.closest ? ev.target.closest("[data-delete-agent]") : null;
        if (delBtn) {
          const aid = delBtn.getAttribute("data-delete-agent");
          try {
            await apiJson(`/api/agents/${encodeURIComponent(aid)}`, { method: "DELETE" });
            showToast(`已删除离线 Agent @${aid}`);
            await fetchStateOnce(false);
          } catch (err) {
            showToast(`删除失败：${err.message || err}`, true);
          }
          return;
        }
        const inspectBtn = ev.target && ev.target.closest ? ev.target.closest("[data-inspect-agent]") : null;
        if (inspectBtn) {
          openAgentInspector(inspectBtn.getAttribute("data-inspect-agent"));
          return;
        }
        const pickBtn = ev.target && ev.target.closest ? ev.target.closest("[data-mention-agent]") : null;
        if (pickBtn) {
          insertMention(pickBtn.getAttribute("data-mention-agent"));
          closeMobileSidebar();
        }
      });
    }

    const quickBar = el("quick-mentions");
    if (quickBar) {
      quickBar.addEventListener("click", (ev) => {
        const btn = ev.target && ev.target.closest ? ev.target.closest("[data-mention-agent]") : null;
        if (btn) insertMention(btn.getAttribute("data-mention-agent"));
      });
    }

    const msgList = el("message-list");
    if (msgList) {
      msgList.addEventListener("click", async (ev) => {
        const t = ev.target;
        if (!t || !t.closest) return;
        const codeCopy = t.closest(".md-code-copy");
        if (codeCopy) {
          const wrap = codeCopy.closest(".md-code-wrap");
          const codeEl = wrap ? wrap.querySelector("code") : null;
          if (codeEl) copyText(codeEl.textContent || "", "代码块已复制", codeCopy);
          return;
        }
        const copyBtn = t.closest("[data-copy-msg]");
        if (copyBtn) {
          const mid = Number(copyBtn.getAttribute("data-copy-msg"));
          const found = state.messages.find((m) => m.id === mid);
          if (found) copyText(found.text || "", "回复内容已复制", copyBtn);
          return;
        }
        const contBtn = t.closest("[data-continue-relay]");
        if (contBtn) {
          const mid = Number(contBtn.getAttribute("data-continue-relay"));
          try {
            await apiJson(`/api/messages/${mid}/continue_relay`, {
              method: "POST",
              body: JSON.stringify({
                extra_hops: 2,
                requester: state.senderName || "human",
              }),
            });
            const found = state.messages.find((m) => m.id === mid);
            if (found) {
              found.relay_capped = false;
              found.relay_cap_reason = "";
            }
            showToast("已继续接力 (+2 轮)");
            await fetchStateOnce(false);
          } catch (err) {
            showToast(`继续接力失败：${err.message || err}`, true);
          }
          return;
        }
        const replyBtn = t.closest("[data-reply-msg]");
        if (replyBtn) {
          const mid = Number(replyBtn.getAttribute("data-reply-msg"));
          const found = state.messages.find((m) => m.id === mid);
          if (found) {
            state.replyTo = found;
            renderReplyBar();
            const inp = el("message-input");
            if (inp && typeof inp.focus === "function") inp.focus();
          }
          return;
        }
        const jumpBtn = t.closest("[data-jump-msg]");
        if (jumpBtn) {
          jumpToMessage(Number(jumpBtn.getAttribute("data-jump-msg")));
          return;
        }
        const mentionBtn = t.closest("[data-mention]");
        if (mentionBtn) {
          insertMention(mentionBtn.getAttribute("data-mention"));
        }
      });
    }

    const relaySelect = el("relay-depth-select");
    if (relaySelect) {
      relaySelect.value = String(state.maxRelayDepth);
      relaySelect.addEventListener("change", () => {
        const val = Number(relaySelect.value);
        state.maxRelayDepth = Number.isFinite(val) ? val : 4;
        writeStorage(STORAGE_KEYS.relayDepth, String(state.maxRelayDepth));
      });
    }

    const stopRelayBtn = el("stop-relay-btn");
    if (stopRelayBtn) {
      stopRelayBtn.onclick = async () => {
        try {
          await apiJson(`/api/channels/${encodeURIComponent(state.activeChannel)}/stop_relays`, {
            method: "POST",
            body: JSON.stringify({ stopped_by: state.senderName || "human" }),
          });
          showToast("已停止当前频道接力");
          await fetchStateOnce(false);
        } catch (err) {
          showToast(`停止接力失败：${err.message || err}`, true);
        }
      };
    }

    const replyCancel = el("reply-cancel-btn");
    if (replyCancel) {
      replyCancel.onclick = () => {
        state.replyTo = null;
        renderReplyBar();
      };
    }

    const msgInput = el("message-input");
    if (msgInput) {
      msgInput.addEventListener("compositionstart", () => { state.isComposing = true; });
      msgInput.addEventListener("compositionend", () => { state.isComposing = false; });
      msgInput.addEventListener("input", updateMentionPopover);
      msgInput.addEventListener("keydown", (ev) => {
        const pop = el("mention-popover");
        const popOpen = pop && !pop.hidden && state.mentionMatches.length > 0;
        if (popOpen) {
          if (ev.key === "ArrowDown") {
            ev.preventDefault();
            state.mentionActiveIdx = (state.mentionActiveIdx + 1) % state.mentionMatches.length;
            renderMentionPopover();
            return;
          }
          if (ev.key === "ArrowUp") {
            ev.preventDefault();
            state.mentionActiveIdx =
              (state.mentionActiveIdx - 1 + state.mentionMatches.length) % state.mentionMatches.length;
            renderMentionPopover();
            return;
          }
          if (ev.key === "Enter" || ev.key === "Tab") {
            ev.preventDefault();
            const chosen = state.mentionMatches[state.mentionActiveIdx];
            if (chosen) insertMention(chosen.agent_id);
            return;
          }
          if (ev.key === "Escape") {
            ev.preventDefault();
            hideMentionPopover();
            return;
          }
        }
        if (ev.key === "Enter" && !ev.shiftKey && !state.isComposing && !ev.isComposing && ev.keyCode !== 229) {
          ev.preventDefault();
          sendMessage();
        }
      });
    }

    const pop = el("mention-popover");
    if (pop) {
      pop.addEventListener("click", (ev) => {
        const btn = ev.target && ev.target.closest ? ev.target.closest("[data-mention-pick]") : null;
        if (btn) insertMention(btn.getAttribute("data-mention-pick"));
      });
    }

    const sendBtn = el("send-btn");
    if (sendBtn) sendBtn.onclick = sendMessage;

    // New channel modal
    const newChBtn = el("new-channel-btn");
    const newChName = el("new-channel-name");
    const newChSlug = el("new-channel-slug-preview");
    const newChForm = el("form-new-channel");
    if (newChBtn) {
      newChBtn.onclick = () => {
        if (newChName) newChName.value = "";
        if (el("new-channel-topic")) el("new-channel-topic").value = "";
        if (newChSlug) newChSlug.textContent = "#...";
        openModal("modal-new-channel");
        if (newChName && typeof newChName.focus === "function") newChName.focus();
      };
    }
    if (newChName && newChSlug) {
      newChName.addEventListener("input", () => {
        const slug = slugifyChannel(newChName.value);
        newChSlug.textContent = slug ? `#${slug}` : "#...";
      });
    }
    if (newChForm) {
      newChForm.onsubmit = async (ev) => {
        if (ev && ev.preventDefault) ev.preventDefault();
        const slug = slugifyChannel(newChName ? newChName.value : "");
        const topic = el("new-channel-topic") ? el("new-channel-topic").value.trim() : "";
        if (!slug) {
          showToast("请输入有效的频道名称（小写字母、数字、-）", true);
          return;
        }
        try {
          await apiJson("/api/channels", {
            method: "POST",
            body: JSON.stringify({
              name: slug,
              topic,
              created_by: state.senderName || "teammate",
            }),
          });
          closeModal("modal-new-channel");
          showToast(`频道 #${slug} 已创建`);
          await switchChannel(slug);
        } catch (err) {
          showToast(`创建频道失败：${err.message || err}`, true);
        }
      };
    }

    // Channel Settings modal (rename / edit topic / delete)
    const editTopicBtn = el("edit-topic-btn");
    const channelSettingsBtn = el("channel-settings-btn");
    const editTopicForm = el("form-edit-topic");
    const deleteChannelBtn = el("delete-channel-btn");

    const openChannelSettings = () => {
      const lbl = el("edit-topic-channel-label");
      const nameInp = el("edit-channel-name-input");
      const topicInp = el("edit-topic-input");
      const ch = state.channel;
      const isDef = state.activeChannel === "general" || Boolean(ch && ch.is_default);
      if (lbl) lbl.textContent = `#${state.activeChannel}`;
      if (nameInp) nameInp.value = (ch && ch.name) || state.activeChannel;
      if (topicInp) topicInp.value = (ch && ch.topic) || "";
      if (deleteChannelBtn) deleteChannelBtn.hidden = isDef;
      openModal("modal-edit-topic");
      if (nameInp && typeof nameInp.focus === "function") nameInp.focus();
    };

    if (editTopicBtn) editTopicBtn.onclick = openChannelSettings;
    if (channelSettingsBtn) channelSettingsBtn.onclick = openChannelSettings;
    if (editTopicForm) {
      editTopicForm.onsubmit = async (ev) => {
        if (ev && ev.preventDefault) ev.preventDefault();
        const nameInp = el("edit-channel-name-input");
        const topicInp = el("edit-topic-input");
        const name = nameInp ? nameInp.value.trim() : "";
        const topic = topicInp ? topicInp.value.trim() : "";
        if (!name) {
          showToast("频道名称不能为空", true);
          return;
        }
        try {
          await apiJson(`/api/channels/${encodeURIComponent(state.activeChannel)}`, {
            method: "PATCH",
            body: JSON.stringify({ name, topic }),
          });
          closeModal("modal-edit-topic");
          showToast("频道设置已更新");
          await fetchStateOnce(false);
        } catch (err) {
          showToast(`更新失败：${err.message || err}`, true);
        }
      };
    }
    if (deleteChannelBtn) {
      deleteChannelBtn.onclick = async () => {
        const cid = state.activeChannel;
        const ok =
          typeof window !== "undefined" && typeof window.confirm === "function"
            ? window.confirm(`确定要永久删除频道 #${cid} 及其全部消息记录吗？`)
            : true;
        if (!ok) return;
        try {
          await apiJson(`/api/channels/${encodeURIComponent(cid)}`, { method: "DELETE" });
          closeModal("modal-edit-topic");
          showToast(`频道 #${cid} 已删除`);
          await switchChannel("general");
        } catch (err) {
          showToast(`删除频道失败：${err.message || err}`, true);
        }
      };
    }

    // Connect guide modal
    const guideBtn = el("open-guide-btn");
    const guideTopBtn = el("open-guide-top-btn");
    if (guideBtn) guideBtn.onclick = openConnectGuide;
    if (guideTopBtn) guideTopBtn.onclick = openConnectGuide;
    for (const id of ["guide-hub-input", "guide-name-input", "guide-project-input", "guide-scope-select"]) {
      const node = el(id);
      if (node) {
        node.addEventListener("input", updateGuideCommands);
        node.addEventListener("change", updateGuideCommands);
      }
    }

    // Search drawer
    const openSearchBtn = el("open-search-btn");
    const closeSearchBtn = el("search-close-btn");
    const searchSubmitBtn = el("search-submit-btn");
    const searchInput = el("search-input");
    const searchResults = el("search-results");
    if (openSearchBtn) {
      openSearchBtn.onclick = () => {
        const d = el("search-drawer");
        if (d) d.hidden = false;
        if (searchInput && typeof searchInput.focus === "function") searchInput.focus();
      };
    }
    if (closeSearchBtn) {
      closeSearchBtn.onclick = () => {
        const d = el("search-drawer");
        if (d) d.hidden = true;
      };
    }
    if (searchSubmitBtn) searchSubmitBtn.onclick = runSearch;
    if (searchInput) {
      searchInput.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          runSearch();
        }
      });
    }
    if (searchResults) {
      searchResults.addEventListener("click", (ev) => {
        const card = ev.target && ev.target.closest ? ev.target.closest("[data-search-msg]") : null;
        if (!card) return;
        const cid = card.getAttribute("data-search-channel");
        const mid = Number(card.getAttribute("data-search-msg"));
        if (cid && cid !== state.activeChannel) {
          switchChannel(cid, mid);
        } else {
          jumpToMessage(mid);
        }
      });
    }

    // Exports
    const exportMdBtn = el("export-md-btn");
    const exportJsonBtn = el("export-json-btn");
    if (exportMdBtn) exportMdBtn.onclick = () => exportCurrentChannel("md");
    if (exportJsonBtn) exportJsonBtn.onclick = () => exportCurrentChannel("json");

    // Global modal close & copy buttons
    document.addEventListener("click", (ev) => {
      const t = ev.target;
      if (!t || !t.closest) return;
      const closeBtn = t.closest("[data-close-modal]");
      if (closeBtn) {
        closeModal(closeBtn.getAttribute("data-close-modal"));
        return;
      }
      const copyCmd = t.closest("[data-copy-target]");
      if (copyCmd) {
        const target = el(copyCmd.getAttribute("data-copy-target"));
        if (target) copyText(target.textContent || "", "命令已复制", copyCmd);
        return;
      }
      if (t.classList && t.classList.contains("modal-overlay") && t.id) {
        t.hidden = true;
      }
    });

    document.addEventListener("keydown", (ev) => {
      if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
        ev.preventDefault();
        const d = el("search-drawer");
        if (d) d.hidden = false;
        if (searchInput && typeof searchInput.focus === "function") searchInput.focus();
      } else if (ev.key === "Escape") {
        for (const id of [
          "modal-new-channel",
          "modal-edit-topic",
          "modal-connect-guide",
          "modal-agent-inspector",
        ]) {
          closeModal(id);
        }
      }
    });
  }

  function init() {
    state.senderName = readStorage(STORAGE_KEYS.sender, "");
    state.activeChannel = slugifyChannel(readStorage(STORAGE_KEYS.channel, "general")) || "general";
    state.lastReadCounts = loadReadCounts();
    const savedDepth = Number(readStorage(STORAGE_KEYS.relayDepth, "4"));
    state.maxRelayDepth = Number.isFinite(savedDepth) && savedDepth >= 0 && savedDepth <= 8 ? savedDepth : 4;
    applyTheme(readStorage(STORAGE_KEYS.theme, "light"));
    bindEvents();
    setConnStatus("connecting", "连接中…");
    pollLoop();
  }

  if (typeof window !== "undefined") {
    window.__TEAM_HUB__ = {
      renderMarkdown,
      buildBridgeCommand,
      escapeHtml,
      slugifyChannel,
      copyText,
      getState: () => state,
      sendMessage,
      switchChannel,
      runSearch,
    };
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init);
    } else {
      init();
    }
  }
})();

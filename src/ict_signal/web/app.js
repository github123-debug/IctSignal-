const appState = {
  config: {},
  tgStatus: null,
  tgMessages: [],
  tgHasMore: false,
  tgTimer: null,
  tradeStatus: null,
  tradeAccount: null,
  tradePositions: [],
  tradeOrders: [],
  tradePriceOrders: [],
  tradeAuto: null,
  tradeLog: [],
  tradeHistory: [],
  tradeHistorySummary: null,
  tradeHistoryStatus: null,
  tradeHistoryPage: 1,
  tradeHistoryPageSize: 20,
  tradeHistoryTotal: 0,
  tradeHistoryKind: "executions",
  tradeHistoryMetric: "pnl",
  tradeHistoryLoading: false,
  tradeRecords: [],
  tradeRecordsPage: 1,
  tradeRecordsPageSize: 20,
  tradeRecordsTotal: 0,
  tradeRecordsSelected: new Set(),
  tradeRecordsLoading: false,
  tradeRecordsDeleting: false,
  tradeRecordsRequest: 0,
  tradeLoading: false,
  tradeTimer: null,
  maintenanceStatus: null,
  maintenanceBusy: false,
  maintenanceAction: null,
  maintenanceDialogBusy: false,
  managedReview: null,
  managedReviewBusy: false,
  dataGeneration: 0,
  refreshing: false,
};

let tgImageObserver = null;

const configLabels = {
  tg_listen_enabled: "群监听开关",
  tg_chat: "监听群组",
  tg_api_configured: "TG API 凭据",
  tg_session_configured: "TG 登录会话",
  tg_proxy_configured: "TG 代理",
  trading_enabled: "交易开关",
  trading_exchange: "交易所",
  trading_env: "交易环境",
  trading_api_configured: "交易 API 凭据",
  trading_proxy_configured: "Gate 交易代理",
  auto_trade_size_mode: "跟单仓位模式",
  auto_trade_fixed_margin_usdt: "固定保证金（fixed_margin）",
  auto_trade_size: "旧版固定保证金（fixed）",
  auto_trade_leverage: "默认跟单杠杆",
  auto_trade_default_margin_usdt: "缺少仓位时默认保证金",
  auto_trade_max_leverage: "最大跟单杠杆",
  auto_trade_max_total_risk_pct: "总止损风险上限",
  auto_trade_max_daily_loss_pct: "当日亏损上限（UTC）",
  llm_configured: "LLM 凭据",
  auto_trade_enabled: "自动跟单",
  auto_trade_real_enabled: "真实环境自动跟单",
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

function escapeHTML(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function initIcons(root = document) {
  if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.8 }, root });
}

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (path.startsWith("/api/trade/") && !path.startsWith("/api/trade/records/") && !path.startsWith("/api/trade/history/") && options.method && options.method !== "GET" && appState.tradeStatus?.env === "real") {
    if (!window.confirm("此操作将修改真实资金账户，确认执行？")) throw new Error("已取消真实交易操作");
    headers["X-Real-Trade-Confirm"] = "I CONFIRM REAL TRADING";
  }
  const response = await fetch(path, {
    ...options,
    headers,
  });
  if (!response.ok) {
    let detail = `请求失败 (${response.status})`;
    try {
      const body = await response.json();
      if (body.detail) detail = body.detail;
    } catch (_) { /* response is not JSON */ }
    throw new Error(detail);
  }
  return response.json();
}

function formatPrice(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "--";
  const digits = number >= 1000 ? 2 : number >= 1 ? 4 : 8;
  return number.toLocaleString("zh-CN", { maximumFractionDigits: digits });
}

function formatTime(value, withDate = false) {
  if (!value) return "--";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "--";
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    month: withDate ? "2-digit" : undefined,
    day: withDate ? "2-digit" : undefined,
    hour: "2-digit",
    minute: "2-digit",
    second: withDate ? undefined : "2-digit",
    hour12: false,
  }).format(date);
}

function configValue(key, value) {
  if (["tg_api_configured", "tg_session_configured", "tg_proxy_configured", "trading_api_configured", "trading_proxy_configured", "llm_configured"].includes(key)) {
    return { text: value ? "已配置" : "未配置", className: value ? "is-ok" : "is-warn" };
  }
  if (["tg_listen_enabled", "trading_enabled", "auto_trade_enabled", "auto_trade_real_enabled"].includes(key)) {
    return { text: value ? "开启" : "关闭", className: value ? "is-ok" : "is-warn" };
  }
  if (key === "trading_env") return { text: value === "real" ? "真实" : "模拟", className: value === "real" ? "is-warn" : "is-ok" };
  if (["auto_trade_default_margin_usdt", "auto_trade_fixed_margin_usdt", "auto_trade_size"].includes(key)) return { text: `${fmtMoney(value)} USDT`, className: "" };
  if (["auto_trade_leverage", "auto_trade_max_leverage"].includes(key)) return { text: `${value}x`, className: "" };
  if (["auto_trade_max_total_risk_pct", "auto_trade_max_daily_loss_pct"].includes(key)) return { text: `${value}%`, className: "" };
  return { text: String(value ?? "--"), className: "" };
}

function renderConfig() {
  $("#configGrid").innerHTML = Object.entries(appState.config).map(([key, value]) => {
    const display = configValue(key, value);
    return `<div class="config-item"><span class="config-key">${escapeHTML(configLabels[key] || key)}</span><strong class="config-value ${display.className}">${escapeHTML(display.text)}</strong></div>`;
  }).join("");
}

const tgStateLabels = {
  disabled: "未启用",
  unconfigured: "配置不完整",
  no_session: "未登录",
  connecting: "连接中",
  connected: "监听中",
  unauthorized: "会话失效",
  error: "连接失败",
  stopped: "已停止",
};

function formatTgTime(value) {
  if (!value) return "--";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "--";
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

function renderTgStatus() {
  const status = appState.tgStatus;
  if (!status) return;
  const dot = $("#tgStatusDot");
  dot.classList.toggle("is-online", Boolean(status.connected));
  dot.classList.toggle("is-offline", !status.connected);
  const stateLabel = tgStateLabels[status.state] || status.state || "--";
  const badge = $("#processBadge");
  badge.className = `process-status ${status.connected ? "is-online" : "is-offline"}`;
  badge.innerHTML = `<span class="status-dot"></span><span>监听${escapeHTML(stateLabel)}</span>`;
  const target = status.chat_title || status.chat || "未指定群组";
  $("#tgStatusTitle").textContent = status.enabled
    ? `${target} · ${stateLabel}`
    : "群监听未启用";
  const bits = [];
  if (status.chat_id) bits.push(`ID ${status.chat_id}`);
  if (!status.enabled) bits.push("在 .env 设置 TG_LISTEN_ENABLED=true 并重启监控台");
  else if (!status.configured) bits.push("缺少 TG_API_ID / TG_API_HASH / TG_LISTEN_CHAT");
  else if (!status.session_present) bits.push("请先在终端运行 python main.py tg-login");
  if (status.proxy_configured) bits.push("已启用代理");
  if (status.last_message_at) bits.push(`最近 ${formatTime(status.last_message_at)}`);
  if (status.last_error) bits.push(status.last_error);
  $("#tgStatusMeta").textContent = bits.join(" · ") || "--";
  $("#tgCounts").textContent = `累计 ${status.message_count} · 今日 ${status.today_count}`;
  $("#tgRestart").disabled = !status.enabled || !status.configured;
}

function tgMessageCard(message) {
  const media = message.media_type
    ? `<span class="tg-media-badge">${escapeHTML(String(message.media_type).toUpperCase())}${message.media_name ? ` · ${escapeHTML(message.media_name)}` : ""}</span>`
    : "";
  const mediaKind = String(message.media_type || "").toLowerCase();
  const imageMedia = new Set(["photo", "sticker", "gif"]);
  const mediaPreview = message.media_url
    ? imageMedia.has(mediaKind)
      ? `<a class="tg-media-preview" href="${escapeHTML(message.media_url)}" target="_blank" rel="noopener"><img data-src="${escapeHTML(message.media_url)}" alt="Telegram ${escapeHTML(mediaKind)}" loading="lazy"></a>`
      : `<a class="tg-media-link" href="${escapeHTML(message.media_url)}" target="_blank" rel="noopener">打开${escapeHTML(mediaKind || "媒体")}文件</a>`
    : "";
  const reply = message.reply_to
    ? `<span class="tg-reply">回复 #${escapeHTML(message.reply_to)}</span>`
    : "";
  const text = message.text
    ? `<p class="tg-text">${escapeHTML(message.text)}</p>`
    : message.media_type
      ? `<p class="tg-text tg-text-muted">（${escapeHTML(mediaKind || "媒体")}消息未提供文字说明，未参与自动识别；请查看附件）</p>`
      : `<p class="tg-text tg-text-muted">（无文本内容）</p>`;
  return `<article class="tg-message${message.is_outgoing ? " is-outgoing" : ""}">
    <div class="tg-message-meta">
      <strong>${escapeHTML(message.sender_name || "匿名")}</strong>
      ${message.sender_username ? `<span class="tg-username">@${escapeHTML(message.sender_username)}</span>` : ""}
      <time>${escapeHTML(formatTgTime(message.sent_at))}</time>
      ${reply}
    </div>
    ${media}
    ${mediaPreview}
    ${text}
  </article>`;
}

function renderTgMessages() {
  const query = $("#tgSearch").value.trim().toLowerCase();
  const items = appState.tgMessages.filter((message) => {
    if (!query) return true;
    const haystack = `${message.sender_name || ""} ${message.sender_username || ""} ${message.text || ""}`;
    return haystack.toLowerCase().includes(query);
  });
  if (tgImageObserver) tgImageObserver.disconnect();
  $("#tgList").innerHTML = items.map(tgMessageCard).join("");
  const images = $$("#tgList img[data-src]");
  const loadImage = (image) => {
    const source = image.dataset.src;
    if (!source) return;
    image.src = source;
    image.removeAttribute("data-src");
  };
  if ("IntersectionObserver" in window) {
    tgImageObserver = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          loadImage(entry.target);
          tgImageObserver.unobserve(entry.target);
        }
      });
    }, { rootMargin: "600px 0px" });
    images.forEach((image) => tgImageObserver.observe(image));
  } else {
    images.forEach(loadImage);
  }
  $("#tgCount").textContent = `${items.length} 条消息`;
  $("#tgList").classList.toggle("is-hidden", items.length === 0);
  $("#tgEmpty").classList.toggle("is-hidden", items.length !== 0);
  $("#tgEmptyText").textContent = appState.tgMessages.length
    ? "没有匹配的消息"
    : "暂无群消息";
  $("#tgMore").classList.toggle("is-hidden", !appState.tgHasMore || Boolean(query));
}

async function loadTg({ older = false } = {}) {
  if (appState.maintenanceBusy) return;
  const generation = appState.dataGeneration;
  const pageSize = 200;
  try {
    const status = await api("/api/tg/status");
    if (generation !== appState.dataGeneration || appState.maintenanceBusy) return;
    appState.tgStatus = status;
    renderTgStatus();
    const last = appState.tgMessages[appState.tgMessages.length - 1];
    const suffix = older && last ? `&before_id=${last.message_id}` : "";
    const messages = await api(`/api/tg/messages?limit=${pageSize}${suffix}`);
    if (generation !== appState.dataGeneration || appState.maintenanceBusy) return;
    const known = new Set(
      appState.tgMessages.map((message) => `${message.chat_id}:${message.message_id}`),
    );
    messages.forEach((message) => {
      const key = `${message.chat_id}:${message.message_id}`;
      if (!known.has(key)) {
        known.add(key);
        appState.tgMessages.push(message);
      }
    });
    appState.tgMessages.sort((a, b) => b.message_id - a.message_id);
    appState.tgHasMore = messages.length === pageSize;
    renderTgMessages();
  } catch (error) {
    toast(error.message, true);
  }
}

function startTgPolling() {
  stopTgPolling();
  appState.tgTimer = setInterval(() => {
    const view = $("#view-tg");
    if (!document.hidden && !appState.maintenanceBusy && view && view.classList.contains("is-active")) {
      loadTg();
    }
  }, 3000);
}

function stopTgPolling() {
  if (appState.tgTimer) {
    clearInterval(appState.tgTimer);
    appState.tgTimer = null;
  }
}

async function restartTgListener() {
  const button = $("#tgRestart");
  button.disabled = true;
  try {
    const status = await api("/api/tg/listener/restart", { method: "POST" });
    appState.tgStatus = status;
    renderTgStatus();
    toast("群监听已重启");
    await loadTg();
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
}

function tradeSide(size) {
  return Number(size) > 0 ? "long" : "short";
}

function fmtMoney(value) {
  if (value == null || value === "") return "--";
  const number = Number(value);
  if (!Number.isFinite(number)) return "--";
  return number.toLocaleString("zh-CN", { maximumFractionDigits: 4 });
}

function tradeRecordTime(value) {
  return value ? formatTime(value, true) : "--";
}

function tradeRecordEntry(record) {
  if (record.entry_min != null || record.entry_max != null) {
    if (record.entry_min != null && record.entry_max != null && Number(record.entry_min) !== Number(record.entry_max)) {
      return `${formatPrice(record.entry_min)} – ${formatPrice(record.entry_max)}`;
    }
    return tradeRecordPrice(record.entry_min ?? record.entry_max);
  }
  return tradeRecordPrice(record.price);
}

function tradeRecordPrice(value) {
  if (value == null || value === "" || !Number.isFinite(Number(value))) return "--";
  return formatPrice(value);
}

function tradeRecordTargets(record) {
  const targets = Array.isArray(record.take_profits) ? record.take_profits : [];
  const values = targets.filter((value) => value != null && Number.isFinite(Number(value)));
  return values.length ? values.map(tradeRecordPrice).join(" · ") : "--";
}

function tradeRecordBadge(value, kind) {
  const labels = {
    recognition: {
      pending_model: "待 Agent 确认", historical_preview: "历史预览", processing: "识别中", identified: "已识别", review: "待人工确认", error: "识别失败",
    },
    execution: {
      not_submitted: "未提交", disabled: "已关闭", pending: "待成交", open: "持仓中",
      closed: "已平仓", cancelled: "入场单已取消", missed: "踏空已撤单", review: "待人工核对", unknown: "结果未知", error: "执行失败",
    },
    fill: {
      not_submitted: "未提交", unfilled: "未成交", partial: "部分成交", filled: "已成交", unknown: "未知",
    },
  };
  const normalized = value || "unknown";
  const label = labels[kind]?.[normalized] || normalized;
  const warning = ["review", "error", "unknown", "pending_model", "historical_preview"].includes(normalized);
  const ok = ["identified", "open", "closed", "filled"].includes(normalized);
  return `<span class="trade-record-status ${warning ? "is-warn" : ok ? "is-ok" : ""}">${escapeHTML(label)}</span>`;
}

function switchTradeTab(name) {
  $$('[data-trade-tab]').forEach((button) => {
    const active = button.dataset.tradeTab === name;
    button.classList.toggle("is-active", active);
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
    button.tabIndex = active ? 0 : -1;
  });
  $$('[data-trade-panel]').forEach((panel) => {
    const active = panel.dataset.tradePanel === name;
    panel.classList.toggle("is-active", active);
    panel.classList.toggle("is-hidden", !active);
  });
  if (name === "history") loadTradeHistory();
}

function historyParams() {
  const params = new URLSearchParams();
  const fields = {
    start_date: $("#tradeHistoryStart").value,
    end_date: $("#tradeHistoryEnd").value,
    contract: $("#tradeHistoryContract").value.trim().toUpperCase(),
    direction: $("#tradeHistoryDirection").value,
    action: $("#tradeHistoryAction").value,
    status: $("#tradeHistoryFilterStatus").value,
  };
  Object.entries(fields).forEach(([key, value]) => { if (value) params.set(key, value); });
  return params;
}

function renderHistoryChart(summary) {
  const host = $("#tradeHistoryChart");
  const points = summary?.curve || [];
  if (appState.tradeHistoryMetric === "return" && !summary?.principal) {
    host.innerHTML = '<div class="history-chart-empty">设置统计本金后显示百分比收益曲线</div>';
    return;
  }
  if (!points.length) {
    host.innerHTML = '<div class="history-chart-empty">当前筛选范围内没有已核实的盈亏流水</div>';
    return;
  }
  const key = appState.tradeHistoryMetric === "return" ? "return_pct" : "pnl";
  const values = points.map((point) => Number(point[key])).filter(Number.isFinite);
  if (!values.length) { host.innerHTML = '<div class="history-chart-empty">暂无可绘制的数据</div>'; return; }
  const min = Math.min(0, ...values), max = Math.max(0, ...values);
  const span = max - min || 1;
  const coords = points.map((point, index) => {
    const value = Number(point[key]);
    return `${(index / Math.max(points.length - 1, 1)) * 980 + 10},${205 - ((value - min) / span) * 180}`;
  });
  const zeroY = 205 - ((0 - min) / span) * 180;
  const unit = key === "pnl" ? "USDT" : "%";
  const last = values.at(-1);
  const marker = coords.length === 1 ? `<circle class="history-chart-dot" cx="${coords[0].split(",")[0]}" cy="${coords[0].split(",")[1]}" r="4"></circle>` : "";
  host.innerHTML = `<div class="history-chart-topline"><span>${fmtMoney(min)} ${unit}</span><strong class="${last >= 0 ? "positive" : "negative"}">${fmtMoney(last)} ${unit}</strong><span>${fmtMoney(max)} ${unit}</span></div><svg viewBox="0 0 1000 225" preserveAspectRatio="none" aria-hidden="true"><line class="history-chart-zero" x1="10" y1="${zeroY}" x2="990" y2="${zeroY}"></line><polyline class="history-chart-line" points="${coords.join(" ")}"></polyline>${marker}</svg>`;
}

function attributableUnrealizedPnl() {
  const managed = (appState.tradeAuto?.open_trades || []).filter((trade) =>
    trade.status === "open" && Number(trade.filled_size ?? trade.size) > 0,
  );
  const positions = (appState.tradePositions || []).filter((position) => Number(position.size) !== 0);
  let total = 0;
  let attributed = 0;
  managed.forEach((trade) => {
    const size = Number(trade.filled_size ?? trade.size);
    const matches = positions.filter((position) =>
      position.contract === trade.contract
      && tradeSide(position.size) === trade.direction
      && Math.abs(Number(position.size)) === size,
    );
    const sameContractManaged = managed.filter((item) => item.contract === trade.contract);
    if (sameContractManaged.length === 1 && matches.length === 1) {
      const pnl = Number(matches[0].unrealised_pnl);
      if (Number.isFinite(pnl)) { total += pnl; attributed += 1; }
    }
  });
  return attributed ? total : null;
}

function historyStatusText(status) {
  const labels = { verified: "已核实", fee_pending: "费用待补齐", pnl_pending: "盈亏待补齐", review: "待核对", live: "官方实时", partial: "官方历史不完整", syncing: "读取中", complete: "官方实时", error: "读取失败", never: "尚未读取", uninitialized: "未配置账户" };
  return labels[status] || status || "未知";
}

function renderTradeHistory(summary, pageData) {
  const metrics = [
    ["交易盈亏", summary?.trade_pnl, "USDT"], ["手续费净额", summary?.fees, "USDT"],
    ["资金费净额", summary?.funding, "USDT"], ["已实现净盈亏", summary?.net_pnl, "USDT"],
    ["未平仓浮动盈亏", attributableUnrealizedPnl(), "USDT"],
    ["区间收益率", summary?.return_pct, "%"], ["待核对成交", summary?.incomplete_count, "笔"],
  ];
  $("#tradeHistoryMetrics").innerHTML = metrics.map(([label, value, unit]) => {
    const numeric = Number(value);
    const color = value != null && value !== "" && Number.isFinite(numeric) ? numeric >= 0 ? "positive" : "negative" : "";
    const formatted = label === "待核对成交" ? (value ?? 0) : value == null ? "--" : `${fmtMoney(value)} ${unit}`;
    return `<div class="history-metric"><span>${label}</span><strong class="${color}">${formatted}</strong></div>`;
  }).join("");
  renderHistoryChart(summary);
  $("#tradeHistoryPrincipal").value = summary?.principal || "";
  const sync = summary?.sync || appState.tradeHistoryStatus?.sync || {};
  const lastSync = sync.synced_at ? ` · 读取时间 ${formatTime(sync.synced_at)}` : "";
  const error = sync.error ? ` · ${escapeHTML(sync.error)}` : "";
  $("#tradeHistoryStatus").textContent = `Gate 官方接口${sync.status === "partial" ? "部分返回" : "实时读取"} · 已核实 ${summary?.verified_count || 0} 笔 · 待补齐 ${summary?.incomplete_count || 0} 笔${lastSync}${error}`;
  const rows = pageData?.items || [];
  const head = $("#tradeHistoryHead");
  if (appState.tradeHistoryKind === "funding") {
    head.innerHTML = "<tr><th>结算时间</th><th>合约</th><th>资金费</th><th>币种</th><th>来源消息</th><th>核对状态</th></tr>";
    $("#tradeHistoryBody").innerHTML = rows.map((row) => `<tr><td>${formatTime(new Date(Number(row.event_ts) * 1000).toISOString(), true)}</td><td>${escapeHTML(row.contract || "--")}</td><td class="${Number(row.amount) >= 0 ? "positive" : "negative"}">${fmtMoney(row.amount)}</td><td>${escapeHTML(row.currency)}</td><td>${row.message_id ? `#${escapeHTML(row.message_id)}` : "--"}</td><td>${historyStatusText(row.status)}</td></tr>`).join("");
  } else {
    head.innerHTML = "<tr><th>成交时间</th><th>来源消息</th><th>合约</th><th>持仓方向</th><th>动作</th><th>张数</th><th>价格</th><th>交易盈亏</th><th>手续费</th><th>核对</th></tr>";
    const actionLabels = { open: "开仓", add: "加仓", reduce: "减仓", close: "平仓", external: "外部/未归属" };
    $("#tradeHistoryBody").innerHTML = rows.map((row) => `<tr data-history-trade="${escapeHTML(row.trade_id)}"><td>${formatTime(new Date(Number(row.event_ts) * 1000).toISOString(), true)}</td><td>${row.message_id ? `#${escapeHTML(row.message_id)}` : "--"}</td><td>${escapeHTML(row.contract)}</td><td>${row.direction === "long" ? "多" : row.direction === "short" ? "空" : "--"}</td><td>${actionLabels[row.action] || escapeHTML(row.action)}</td><td>${escapeHTML(row.signed_size)}</td><td>${fmtMoney(row.price)}</td><td class="${Number(row.realized_pnl) >= 0 ? "positive" : "negative"}">${fmtMoney(row.realized_pnl)}</td><td class="negative">${fmtMoney(row.fee)}</td><td><button class="history-status-button" type="button" data-history-detail="${escapeHTML(row.trade_id)}" data-history-event-ts="${escapeHTML(row.event_ts)}">${historyStatusText(row.status)}</button></td></tr>`).join("");
  }
  const empty = rows.length === 0;
  $("#tradeHistoryEmpty").classList.toggle("is-hidden", !empty);
  $("#tradeHistoryPageSummary").textContent = `${pageData?.total || 0} 条 · 第 ${pageData?.page || 1} / ${Math.max(1, Math.ceil((pageData?.total || 0) / appState.tradeHistoryPageSize))} 页`;
  const pageCount = Math.max(1, Math.ceil((pageData?.total || 0) / appState.tradeHistoryPageSize));
  $("#tradeHistoryPrev").disabled = appState.tradeHistoryPage <= 1;
  $("#tradeHistoryNext").disabled = appState.tradeHistoryPage >= pageCount;
  initIcons();
}

async function loadTradeHistory() {
  if (appState.tradeHistoryLoading || appState.maintenanceBusy) return;
  appState.tradeHistoryLoading = true;
  const params = historyParams();
  params.set("page", String(appState.tradeHistoryPage));
  params.set("page_size", String(appState.tradeHistoryPageSize));
  params.set("kind", appState.tradeHistoryKind);
  try {
    const page = await api(`/api/trade/history?${params}`);
    appState.tradeHistory = page.items || [];
    appState.tradeHistoryTotal = page.total || 0;
    appState.tradeHistorySummary = page.summary || null;
    appState.tradeHistoryStatus = { sync: page.summary?.sync || { status: "live" }, account_scope: page.summary?.account_scope };
    renderTradeHistory(page.summary || {}, page);
  } catch (error) {
    $("#tradeHistoryStatus").textContent = `读取历史失败 · ${error.message}`;
  } finally {
    appState.tradeHistoryLoading = false;
  }
}

async function refreshTradeHistory() {
  const button = $("#tradeHistorySync");
  button.disabled = true;
  try {
    await loadTradeHistory();
    toast("已刷新 Gate 官方历史");
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
}

async function saveTradeHistoryPrincipal() {
  const principal = $("#tradeHistoryPrincipal").value;
  try {
    await api("/api/trade/history/settings", { method: "PUT", body: JSON.stringify({ principal }) });
    toast("统计本金已保存");
    await loadTradeHistory();
  } catch (error) { toast(error.message, true); }
}

async function showTradeHistoryDetail(tradeId, eventTs = "") {
  try {
    const query = eventTs ? `?event_ts=${encodeURIComponent(eventTs)}` : "";
    const detail = await api(`/api/trade/history/detail/${encodeURIComponent(tradeId)}${query}`);
    const source = detail.exchange_data || {};
    $("#tradeHistoryDetailBody").innerHTML = `<dl class="history-detail-grid"><dt>成交编号</dt><dd>${escapeHTML(detail.trade_id)}</dd><dt>委托编号</dt><dd>${escapeHTML(detail.order_id)}</dd><dt>时间</dt><dd>${formatTime(new Date(Number(detail.event_ts) * 1000).toISOString(), true)}</dd><dt>合约</dt><dd>${escapeHTML(detail.contract)}</dd><dt>来源频道消息</dt><dd>${detail.message_id ? `#${escapeHTML(detail.message_id)} · ${escapeHTML(detail.source_message || "原始消息已清理")}` : "待核对"}</dd><dt>委托成交数量</dt><dd>${escapeHTML(detail.signed_size)}</dd><dt>成交价格</dt><dd>${fmtMoney(detail.price)}</dd><dt>交易盈亏</dt><dd>${fmtMoney(detail.realized_pnl)}</dd><dt>手续费</dt><dd>${fmtMoney(detail.fee)}</dd><dt>状态</dt><dd>${historyStatusText(detail.status)}</dd><dt>Gate 返回记录</dt><dd><code>${escapeHTML(JSON.stringify(source))}</code></dd></dl>`;
    $("#tradeHistoryDetail").showModal();
  } catch (error) { toast(error.message, true); }
}

function updateTradeRecordControls() {
  const busy = appState.tradeRecordsLoading || appState.tradeRecordsDeleting || appState.maintenanceBusy;
  const eligible = appState.tradeRecords.filter((record) => record.can_delete);
  const selected = eligible.filter((record) => appState.tradeRecordsSelected.has(Number(record.id))).length;
  const selectAll = $("#tradeRecordsSelectAll");
  selectAll.checked = eligible.length > 0 && selected === eligible.length;
  selectAll.indeterminate = selected > 0 && selected < eligible.length;
  selectAll.disabled = busy || eligible.length === 0;
  $("#tradeRecordsSelectionCount").textContent = `已选 ${appState.tradeRecordsSelected.size} 条`;
  $("#tradeRecordsBatchDelete").disabled = busy || appState.tradeRecordsSelected.size === 0;
  $("#tradeRecordsClearSelection").disabled = busy || appState.tradeRecordsSelected.size === 0;
  const pages = Math.max(1, Math.ceil(appState.tradeRecordsTotal / appState.tradeRecordsPageSize));
  const page = appState.tradeRecordsPage;
  const start = appState.tradeRecordsTotal ? (page - 1) * appState.tradeRecordsPageSize + 1 : 0;
  const end = Math.min(page * appState.tradeRecordsPageSize, appState.tradeRecordsTotal);
  $("#tradeRecordsPageSummary").textContent = `${start}–${end} 条，共 ${appState.tradeRecordsTotal} 条`;
  $("#tradeRecordsPageCount").textContent = String(pages);
  const pageInput = $("#tradeRecordsPage");
  pageInput.value = String(page);
  pageInput.max = String(pages);
  pageInput.disabled = busy || pages === 1;
  $("#tradeRecordsPageSize").value = String(appState.tradeRecordsPageSize);
  $("#tradeRecordsPageSize").disabled = busy;
  const visiblePages = new Set([1, pages]);
  for (let value = Math.max(1, page - 2); value <= Math.min(pages, page + 2); value += 1) visiblePages.add(value);
  const pageNumbers = [...visiblePages].sort((left, right) => left - right);
  const pageItems = [
    `<li class="page-item is-edge"><button class="page-link" id="tradeRecordsPrev" type="button" aria-label="上一页" title="上一页"${busy || page <= 1 ? " disabled" : ""}><i data-lucide="chevron-left"></i></button></li>`,
  ];
  let previous = 0;
  pageNumbers.forEach((value) => {
    if (previous && value - previous > 1) {
      pageItems.push('<li class="page-item disabled page-ellipsis"><span class="page-link" aria-hidden="true">…</span></li>');
    }
    const classes = ["page-item"];
    if (value === page) classes.push("active");
    if (value === 1 || value === pages) classes.push("is-edge");
    if (Math.abs(value - page) <= 1) classes.push("is-near");
    pageItems.push(`<li class="${classes.join(" ")}"><button class="page-link" type="button" data-record-page="${value}"${value === page ? ' aria-current="page"' : ""} aria-label="第 ${value} 页">${value}</button></li>`);
    previous = value;
  });
  pageItems.push(`<li class="page-item is-edge"><button class="page-link" id="tradeRecordsNext" type="button" aria-label="下一页" title="下一页"${busy || page >= pages ? " disabled" : ""}><i data-lucide="chevron-right"></i></button></li>`);
  $("#tradeRecordsPages").innerHTML = pageItems.join("");
  $$("[data-record-page]", $("#tradeRecordsPages")).forEach((button) => {
    button.disabled = busy || Number(button.dataset.recordPage) === page;
  });
  $$("[data-record-select], .trade-record-delete", $("#tradeRecordsBody")).forEach((control) => {
    control.disabled = busy || control.dataset.deletable !== "true";
  });
  initIcons($("#tradeRecordsPages"));
}

function selectTradeRecords(ids, checked) {
  if (appState.tradeRecordsLoading || appState.tradeRecordsDeleting || appState.maintenanceBusy) return;
  const selected = new Set(appState.tradeRecordsSelected);
  ids.forEach((id) => checked ? selected.add(id) : selected.delete(id));
  if (selected.size > 500) {
    toast("单次最多选择 500 条记录", true);
  } else {
    appState.tradeRecordsSelected = selected;
  }
  renderTradeRecords();
}

async function loadTradeRecords(page = appState.tradeRecordsPage, pageSize = appState.tradeRecordsPageSize) {
  if (appState.tradeRecordsLoading || appState.tradeRecordsDeleting || appState.maintenanceBusy) return;
  const request = ++appState.tradeRecordsRequest;
  const generation = appState.dataGeneration;
  appState.tradeRecordsLoading = true;
  updateTradeRecordControls();
  try {
    const result = await api(`/api/trade/records/page?page=${page}&page_size=${pageSize}`);
    if (request !== appState.tradeRecordsRequest || generation !== appState.dataGeneration || appState.maintenanceBusy) return;
    appState.tradeRecords = result.items;
    appState.tradeRecordsTotal = result.total;
    appState.tradeRecordsPage = result.page;
    appState.tradeRecordsPageSize = result.page_size;
    result.items.forEach((record) => {
      if (!record.can_delete) appState.tradeRecordsSelected.delete(Number(record.id));
    });
    renderTradeRecords();
  } catch (error) {
    if (request !== appState.tradeRecordsRequest || generation !== appState.dataGeneration) return;
    if (!appState.tradeRecords.length) $("#tradeRecordCount").textContent = "记录暂不可用";
    if (page !== appState.tradeRecordsPage || pageSize !== appState.tradeRecordsPageSize) toast(error.message, true);
    console.warn("频道消息记录加载失败", error);
  } finally {
    if (request === appState.tradeRecordsRequest) {
      appState.tradeRecordsLoading = false;
      updateTradeRecordControls();
    }
  }
}

function changeTradeRecordsPage(page) {
  const pages = Math.max(1, Math.ceil(appState.tradeRecordsTotal / appState.tradeRecordsPageSize));
  if (!Number.isInteger(page)) {
    updateTradeRecordControls();
    return;
  }
  return loadTradeRecords(Math.max(1, Math.min(page, pages)));
}

async function deleteTradeRecords(ids) {
  if (!ids.length || appState.tradeRecordsDeleting || appState.maintenanceBusy) return;
  if (!window.confirm(`确定删除选中的 ${ids.length} 条消息处理记录？Telegram 原始消息保留，已提交或有关联受管订单的记录将跳过。`)) return;
  const generation = appState.dataGeneration;
  appState.tradeRecordsRequest += 1;
  appState.tradeRecordsLoading = false;
  appState.tradeRecordsDeleting = true;
  updateTradeRecordControls();
  try {
    const result = await api("/api/trade/records/batch-delete", {
      method: "POST", body: JSON.stringify({ ids }),
    });
    if (generation !== appState.dataGeneration) return;
    ids.forEach((id) => appState.tradeRecordsSelected.delete(id));
    const deleted = new Set(result.deleted_ids);
    appState.tradeRecords = appState.tradeRecords.filter((record) => !deleted.has(Number(record.id)));
    appState.tradeRecordsTotal = Math.max(0, appState.tradeRecordsTotal - deleted.size);
    appState.tradeRecordsPage = Math.min(appState.tradeRecordsPage,
      Math.max(1, Math.ceil(appState.tradeRecordsTotal / appState.tradeRecordsPageSize)));
    renderTradeRecords();
    const skipped = result.skipped_ids.length;
    toast(`已删除 ${deleted.size} 条记录${skipped ? `，${skipped} 条记录已变化或不可删除，已跳过` : ""}`, skipped > 0);
  } catch (error) {
    toast(error.message, true);
  } finally {
    appState.tradeRecordsDeleting = false;
    await loadTradeRecords();
    updateTradeRecordControls();
  }
}

function deleteTradeRecord(recordId) {
  if (Number.isInteger(recordId) && recordId > 0) return deleteTradeRecords([recordId]);
}

function renderTradeRecords() {
  const body = $("#tradeRecordsBody");
  const empty = $("#tradeRecordsEmpty");
  const records = appState.tradeRecords || [];
  $("#tradeRecordCount").textContent = `${appState.tradeRecordsTotal} 条`;
  body.innerHTML = records.map((record) => {
    const direction = record.direction ? String(record.direction).toUpperCase() : "--";
    const takeProfits = tradeRecordTargets(record);
    const rawText = String(record.raw_text || "");
    const messageId = record.message_id == null ? "--" : `#${record.message_id}`;
    const leverage = record.leverage == null ? "--" : `${escapeHTML(record.leverage)}x`;
    const positionPct = record.position_pct == null ? "--" : `${escapeHTML(record.position_pct)}%`;
    const requested = record.requested_size == null ? "--" : escapeHTML(record.requested_size);
    const filled = record.filled_size == null ? "--" : escapeHTML(record.filled_size);
    const orderId = record.entry_order_id == null ? "--" : escapeHTML(record.entry_order_id);
    const canDelete = record.can_delete === true;
    const deleteLabel = record.execution_status === "error" ? "删除执行失败记录" : record.execution_status === "review" ? "删除未提交复核记录" : "删除未提交记录";
    const action = record.can_review
      ? `<button class="icon-button btn btn-icon btn-outline-secondary" data-review-fingerprint="${escapeHTML(record.managed_fingerprint)}" data-review-env="${escapeHTML(record.env)}" type="button" title="核对结案" aria-label="核对结案"><i data-lucide="clipboard-check"></i></button>`
      : canDelete ? `<button class="icon-button btn btn-icon btn-outline-danger trade-record-delete" data-record-id="${escapeHTML(record.id)}" data-deletable="true" type="button" title="${deleteLabel}" aria-label="${deleteLabel}"><i data-lucide="trash-2"></i></button>` : "--";
    const checked = appState.tradeRecordsSelected.has(Number(record.id));
    const selection = `<input class="trade-record-checkbox" type="checkbox" data-record-select="${escapeHTML(record.id)}" data-deletable="${canDelete}" aria-label="选择消息 ${escapeHTML(messageId)}" ${checked ? "checked" : ""} ${canDelete ? "" : 'disabled title="已提交或有关联受管订单，不能删除"'}>`;
    const reasonText = String(record.reason || "");
    const reason = reasonText ? `<span class="trade-record-reason" title="${escapeHTML(reasonText)}">${escapeHTML(reasonText)}</span>` : "";
    const raw = rawText ? `<details class="trade-record-raw"><summary>原始消息</summary><pre>${escapeHTML(rawText)}</pre></details>` : "";
    return `<tr${checked ? ' class="is-selected"' : ""}>
      <td class="trade-record-select-cell">${selection}</td>
      <td><time>${escapeHTML(tradeRecordTime(record.sent_at))}</time><span class="trade-record-sub">${escapeHTML(messageId)} · ${escapeHTML(record.signal_code || "消息")}</span>${raw}</td>
      <td><strong>${escapeHTML(record.contract || "--")}</strong><span class="trade-record-sub">${escapeHTML(direction)} · ${escapeHTML(record.action || "--")}</span></td>
      <td>${escapeHTML(tradeRecordEntry(record))}<span class="trade-record-sub">${escapeHTML(record.order_type || "--")}</span></td>
      <td>${escapeHTML(tradeRecordPrice(record.sl))}<span class="trade-record-sub">TP ${escapeHTML(takeProfits)}</span></td>
      <td>${leverage}<span class="trade-record-sub">${positionPct}</span></td>
      <td>${tradeRecordBadge(record.recognition_status, "recognition")}</td>
      <td>${tradeRecordBadge(record.execution_status, "execution")}<span class="trade-record-sub">${tradeRecordBadge(record.fill_status, "fill")}</span></td>
      <td>${requested}<span class="trade-record-sub">${filled}</span></td>
      <td>${orderId}${reason}</td>
      <td>${action}</td>
    </tr>`;
  }).join("");
  body.closest("table").classList.toggle("is-hidden", records.length === 0);
  empty.classList.toggle("is-hidden", records.length !== 0);
  updateTradeRecordControls();
  initIcons(body);
}

function renderMaintenanceStatus() {
  const status = appState.maintenanceStatus;
  const panel = $("#maintenanceStatus");
  const clearButton = $("#clearTgHistory");
  const resetButton = $("#resetDatabase");
  if (!status) {
    $("#managedReviewsBody").innerHTML = "";
    panel.className = "maintenance-status is-blocked";
    panel.textContent = "无法读取服务器安全状态；清理操作已禁用。刷新页面或检查监控台连接。";
    clearButton.disabled = true;
    resetButton.disabled = true;
    return;
  }
  const blockers = Array.isArray(status.reset_blockers) ? status.reset_blockers : [];
  const runtime = [
    `交易${status.trading_enabled ? "开启" : "关闭"}`,
    `自动跟单${status.auto_trade_enabled ? "开启" : "关闭"}`,
    `监听器${status.listener_running ? "运行中" : "已停止"}`,
    `当前频道 ${status.chat_id == null ? "未设置" : status.chat_id}`,
    `原始消息 ${Number(status.history_count) || 0} 条`,
  ];
  const blocked = blockers.length > 0;
  const warnings = Array.isArray(status.reset_warnings) ? status.reset_warnings : [];
  const notices = blocked ? blockers : warnings;
  panel.className = `maintenance-status ${blocked ? "is-blocked" : warnings.length ? "is-warning" : "is-ready"}`;
  panel.innerHTML = `<strong>${blocked ? "数据库尚不可用" : warnings.length ? "以下记录也将清空，确认后可直接重置" : "可确认重置数据库"}</strong><span>${escapeHTML(runtime.join(" · "))}</span>${notices.length ? `<ul>${notices.map((item) => `<li>${escapeHTML(item)}</li>`).join("")}</ul>` : ""}`;
  clearButton.disabled = appState.maintenanceBusy || !status.can_clear || status.chat_id == null;
  resetButton.disabled = appState.maintenanceBusy || !status.can_reset;
  const reviews = status.managed_reviews || [];
  $("#managedReviews").classList.toggle("is-hidden", !reviews.length);
  $("#managedReviewsBody").innerHTML = reviews.map((row) => {
    const currentEnv = row.env === status.review_env;
    return `<tr><td>${escapeHTML(row.env === "real" ? "真实盘" : row.env === "demo" ? "模拟盘" : row.env)}<span class="trade-record-sub">${escapeHTML(row.chat_id)} / #${escapeHTML(row.message_id)}</span></td><td><strong>${escapeHTML(row.contract)}</strong><span class="trade-record-sub">${escapeHTML(row.direction)}</span></td><td>${tradeRecordBadge(row.status, "execution")}<span class="review-reason">${escapeHTML(row.reason)}</span></td><td><button class="icon-button btn btn-icon btn-outline-secondary" data-review-fingerprint="${escapeHTML(row.fingerprint)}" data-review-env="${escapeHTML(row.env)}" type="button" title="${currentEnv ? "核对结案" : "切换至该交易环境后核对"}" aria-label="核对结案" ${currentEnv ? "" : "disabled"}><i data-lucide="clipboard-check"></i></button></td></tr>`;
  }).join("");
  initIcons($("#managedReviewsBody"));
}

async function openManagedReview(fingerprint, env) {
  if (appState.managedReviewBusy || appState.maintenanceBusy) return;
  appState.managedReview = { fingerprint, env, snapshot: null };
  $("#managedReviewTitle").textContent = "受管订单核对结案";
  $("#managedReviewTarget").textContent = `${env === "real" ? "真实盘" : "模拟盘"} · ${fingerprint}`;
  $("#managedReviewNote").value = "";
  $("#managedReviewPhrase").value = "";
  $("#managedReviewDialog").showModal();
  await checkManagedReview();
}

function updateManagedReviewConfirmation() {
  const busy = appState.managedReviewBusy;
  $("#managedReviewExecute").disabled = busy || !appState.managedReview?.snapshot?.can_resolve
    || !$("#managedReviewNote").value.trim() || $("#managedReviewPhrase").value !== "确认无持仓及挂单";
  $("#managedReviewCheck").disabled = busy;
  $$("[data-dialog-close]", $("#managedReviewDialog")).forEach((button) => { button.disabled = busy; });
}

async function checkManagedReview() {
  const review = appState.managedReview;
  if (!review || appState.managedReviewBusy) return;
  appState.managedReviewBusy = true;
  review.snapshot = null;
  const result = $("#managedReviewResult");
  result.className = "maintenance-status";
  result.textContent = "正在核对交易所持仓、普通挂单及止盈止损委托…";
  updateManagedReviewConfirmation();
  try {
    const snapshot = await api("/api/maintenance/managed-trades/check", {
      method: "POST", body: JSON.stringify({ fingerprint: review.fingerprint, env: review.env }),
    });
    if (appState.managedReview !== review) return;
    review.snapshot = snapshot;
    $("#managedReviewTitle").textContent = `${snapshot.contract} 核对结案`;
    result.className = `maintenance-status ${snapshot.can_resolve ? "is-ready" : "is-blocked"}`;
    result.innerHTML = `<strong>${snapshot.can_resolve ? "交易所已无持仓及挂单" : "暂不能结案"}</strong><span>持仓 ${escapeHTML(snapshot.position_size)} 张 · 普通挂单 ${snapshot.open_order_count} 条 · 条件委托 ${snapshot.price_order_count} 条</span>${snapshot.uncertain_operation_count ? `<span>关联未知操作 ${snapshot.uncertain_operation_count} 条，将随本次核对结案并保留原始记录。</span>` : ""}${snapshot.blockers.length ? `<ul>${snapshot.blockers.map((text) => `<li>${escapeHTML(text)}</li>`).join("")}</ul>` : ""}`;
  } catch (error) {
    result.className = "maintenance-status is-blocked";
    result.textContent = error.message;
  } finally {
    appState.managedReviewBusy = false;
    updateManagedReviewConfirmation();
  }
}

async function resolveManagedReview() {
  const review = appState.managedReview;
  if (!review?.snapshot?.can_resolve || appState.managedReviewBusy || $("#managedReviewExecute").disabled) return;
  appState.managedReviewBusy = true;
  updateManagedReviewConfirmation();
  try {
    const response = await api("/api/maintenance/managed-trades/resolve", {
      method: "POST", body: JSON.stringify({ fingerprint: review.fingerprint, env: review.env,
        note: $("#managedReviewNote").value.trim(), confirmation: $("#managedReviewPhrase").value }),
    });
    $("#managedReviewDialog").close();
    toast(response.message);
    await loadMaintenanceStatus();
    await loadTrade();
  } catch (error) {
    review.snapshot = null;
    $("#managedReviewResult").className = "maintenance-status is-blocked";
    $("#managedReviewResult").textContent = error.message;
  } finally {
    appState.managedReviewBusy = false;
    updateManagedReviewConfirmation();
  }
}

async function loadMaintenanceStatus() {
  try {
    appState.maintenanceStatus = await api("/api/maintenance/status");
  } catch (error) {
    appState.maintenanceStatus = null;
    console.warn("维护状态暂不可用", error);
  }
  renderMaintenanceStatus();
}

async function openMaintenanceDialog(action) {
  if (appState.maintenanceBusy) return;
  await loadMaintenanceStatus();
  if (!appState.maintenanceStatus) {
    toast("无法读取服务器安全状态，维护操作已禁用", true);
    return;
  }
  const status = appState.maintenanceStatus;
  if (action === "clear" && (!status.can_clear || status.chat_id == null)) {
    toast("服务器当前不允许清空本频道历史", true);
    return;
  }
  const blockers = Array.isArray(status.reset_blockers) ? status.reset_blockers : [];
  if (action === "reset" && !status.can_reset) {
    toast(blockers.join("；") || "服务器当前不允许重置数据库", true);
    return;
  }
  appState.maintenanceAction = action;
  const clear = action === "clear";
  $("#maintenanceDialogTitle").textContent = clear ? "清空本频道历史消息" : "重置本地数据库";
  $("#maintenanceDialogScope").textContent = clear
    ? `将清除频道 ${status.chat_id} 的原始 Telegram 消息，共 ${Number(status.history_count) || 0} 条。保留 Agent 交易记录、订单审计与防重记录。`
    : "确定重置数据库吗？所有本地频道消息、Agent 识别记录、交易记录、受管订单（包括待核对记录）及频道状态都将清空。监听和自动跟单任务将停止，交易所上的委托和持仓不会撤销或关闭。";
  $("#maintenancePhrase").closest("label").classList.toggle("is-hidden", !clear);
  $("#maintenancePhraseLabel").textContent = `输入「${clear ? "清空历史消息" : "重置数据库"}」以继续`;
  $("#maintenancePhrase").value = "";
  $("#maintenanceExecute").querySelector("span").textContent = clear ? "清空本频道历史" : "确认重置";
  updateMaintenanceConfirmation();
  $("#maintenanceDialog").showModal();
}

function updateMaintenanceConfirmation() {
  const action = appState.maintenanceAction;
  const required = action === "clear" ? "清空历史消息" : action === "reset" ? "重置数据库" : "";
  const status = appState.maintenanceStatus;
  const allowed = action === "clear"
    ? Boolean(status?.can_clear && status.chat_id != null)
    : action === "reset" && Boolean(status?.can_reset);
  const confirmed = action === "reset" || $("#maintenancePhrase").value === required;
  $("#maintenanceExecute").disabled = appState.maintenanceBusy || !allowed || !confirmed;
}

async function executeMaintenance() {
  if (appState.maintenanceBusy || !appState.maintenanceAction) return;
  const action = appState.maintenanceAction;
  const phrase = action === "clear" ? "清空历史消息" : "重置数据库";
  if (action === "clear" && $("#maintenancePhrase").value !== phrase) return;
  const button = $("#maintenanceExecute");
  appState.maintenanceBusy = true;
  appState.dataGeneration += 1;
  button.disabled = true;
  button.classList.add("is-spinning");
  renderMaintenanceStatus();
  try {
    const fresh = await api("/api/maintenance/status");
    appState.maintenanceStatus = fresh;
    const blockers = Array.isArray(fresh.reset_blockers) ? fresh.reset_blockers : [];
    if ((action === "clear" && (!fresh.can_clear || fresh.chat_id == null))
        || (action === "reset" && !fresh.can_reset)) {
      throw new Error(blockers.length ? blockers.join("；") : "服务器安全条件已变化，操作未执行");
    }
    const response = await api(action === "clear" ? "/api/maintenance/clear-history" : "/api/maintenance/reset", {
      method: "POST",
      body: JSON.stringify({ confirmation: phrase }),
    });
    appState.tgMessages = [];
    appState.tgHasMore = false;
    appState.tradeRecords = [];
    appState.tradeRecordsTotal = 0;
    appState.tradeRecordsPage = 1;
    appState.tradeRecordsSelected.clear();
    appState.tradeAuto = null;
    if (action === "reset") {
      appState.tradeLog = [];
      appState.tradePositions = [];
      appState.tradeOrders = [];
      appState.tradePriceOrders = [];
    }
    $("#maintenanceDialog").close();
    toast(response.message || (action === "clear" ? "本频道消息历史已清理" : "本地业务数据库已重置"));
    if (response.backup_file) toast(`备份：${response.backup_file}`);
    if (response.listener_restarted === false && action === "clear") {
      toast("清理完成；监听器未自动恢复，请在群消息页重启监听", true);
    }
  } catch (error) {
    toast(error.message || "维护操作失败，数据未确认清理", true);
  } finally {
    appState.maintenanceBusy = false;
    button.classList.remove("is-spinning");
    appState.maintenanceAction = null;
    await loadMaintenanceStatus();
    if (appState.tgStatus) await loadTg();
    await loadTrade();
    await refreshAll();
  }
}

function renderTradeEnv() {
  const status = appState.tradeStatus;
  const banner = $("#tradeEnvBanner");
  if (!status) { banner.innerHTML = ""; return; }
  const real = status.env === "real";
  banner.className = `trade-env ${real ? "is-real" : "is-demo"}`;
  const mode = status.enabled ? "交易写操作已开启" : status.key_configured ? "账户只读 · 交易关闭" : "未配置账户凭据 · 交易关闭";
  banner.textContent = `${real ? "真实资金环境" : "模拟环境（TestNet）"} · ${mode} · ${status.base_url}`;
  $("#tradeRealConfirm").classList.toggle("is-hidden", !real);
  setTradeWriteControls();
}

function setTradeWriteControls() {
  const disabled = !appState.tradeStatus?.enabled || appState.tradeStatus?.auto_trade_enabled;
  [$("#tradeNewOrder"), $("#tradeSubmit"), ...$$("[data-trade-add], [data-trade-close], [data-trade-tp], [data-trade-cancel], [data-trade-cancel-price]")]
    .filter(Boolean).forEach((button) => { button.disabled = Boolean(disabled); });
}

function renderTradeAccount() {
  const account = appState.tradeAccount;
  const strip = $("#tradeAccountStrip");
  if (!account) { strip.innerHTML = ""; return; }
  const cells = [
    ["合约余额（USDT）", account.total],
    ["可用余额（USDT）", account.available],
    ["未实现盈亏", account.unrealised_pnl],
    ["持仓保证金", account.position_margin],
    ["委托保证金", account.order_margin],
  ];
  strip.innerHTML = cells.map(([label, value]) =>
    `<div class="trade-account-cell"><span>${escapeHTML(label)}</span><strong>${fmtMoney(value)}</strong></div>`).join("");
}

function renderTradePositions() {
  const rows = appState.tradePositions || [];
  $("#tradePositionsBody").innerHTML = rows.map((position) => {
    const direction = tradeSide(position.size);
    const pnlClass = Number(position.unrealised_pnl) >= 0 ? "positive" : "negative";
    const cross = position.pos_margin_mode != null
      ? position.pos_margin_mode === "cross"
      : position.leverage != null && Number(position.leverage) === 0;
    const leverage = position.lever ?? (cross ? position.cross_leverage_limit : position.leverage);
    const margin = cross ? "全仓" : "逐仓";
    const splitMargin = position.position_mode === "dual_plus" ? position.pos_margin_mode : null;
    return `<tr data-margin-mode="${escapeHTML(splitMargin ?? "")}">
      <td>${escapeHTML(position.contract)}</td>
      <td><span class="direction-badge direction-${direction}">${direction === "long" ? "LONG" : "SHORT"}</span></td>
      <td>${escapeHTML(position.size)}</td><td>${fmtMoney(position.entry_price)}</td>
      <td>${fmtMoney(position.mark_price)}</td><td>${fmtMoney(position.liq_price)}</td>
      <td>${margin} · ${leverage == null ? "--" : `${escapeHTML(leverage)}x`}</td><td class="${pnlClass}">${fmtMoney(position.unrealised_pnl)}</td>
      <td class="trade-actions">
        <button class="text-button btn btn-sm btn-outline-secondary" type="button" data-trade-add data-contract="${escapeHTML(position.contract)}" data-dir="${direction}">加仓</button>
        <button class="text-button btn btn-sm btn-outline-secondary" type="button" data-trade-tp data-contract="${escapeHTML(position.contract)}" data-size="${escapeHTML(position.size)}">止盈止损</button>
        <button class="text-button btn btn-sm btn-outline-danger" type="button" data-trade-close data-contract="${escapeHTML(position.contract)}" data-dir="${direction}">平仓</button>
      </td></tr>`;
  }).join("");
}

function renderTradeOrders() {
  const rows = appState.tradeOrders || [];
  $("#tradeOrdersBody").innerHTML = rows.map((order) => {
    const direction = tradeSide(order.size);
    return `<tr>
      <td>${escapeHTML(order.contract)}</td>
      <td><span class="direction-badge direction-${direction}">${direction === "long" ? "LONG" : "SHORT"}</span></td>
      <td>${escapeHTML(order.size)}</td><td>${fmtMoney(order.price)}</td><td>${escapeHTML(order.left)}</td>
      <td><button class="text-button btn btn-sm btn-outline-danger" type="button" data-trade-cancel="${escapeHTML(order.id)}">撤单</button></td></tr>`;
  }).join("");
}

function renderTradePriceOrders() {
  const rows = appState.tradePriceOrders || [];
  $("#tradePriceOrdersBody").innerHTML = rows.map((order) => {
    const trigger = order.trigger || {};
    return `<tr>
      <td>${escapeHTML(order.contract)}</td><td>${fmtMoney(trigger.price)}</td>
      <td>${escapeHTML(trigger.rule === 1 ? "≥" : trigger.rule === 2 ? "≤" : trigger.rule)}</td>
      <td>${escapeHTML(order.size ?? "")}</td>
      <td><button class="text-button btn btn-sm btn-outline-danger" type="button" data-trade-cancel-price="${escapeHTML(order.id)}">撤销</button></td></tr>`;
  }).join("");
}

function renderTradeAuto() {
  const auto = appState.tradeAuto;
  const card = $("#tradeAutoCard");
  if (!auto) { card.innerHTML = ""; return; }
  const trader = auto.trader || {};
  const open = auto.open_trades || [];
  const statusLabels = {
    pending: "待成交", open: "持仓中", closed: "已平仓", cancelled: "已取消", missed: "踏空已撤单",
    review: "待人工核对", unknown: "结果未知", error: "执行失败",
    ignored: "已忽略", processing: "识别中", identified: "已识别", success: "已执行",
  };
  const chips = open.map((position) =>
    `<span class="trade-auto-chip">${escapeHTML(position.contract)} ${escapeHTML(position.direction)} · 最近确认 ${escapeHTML(position.filled_size ?? position.size ?? 0)} 张 · ${escapeHTML(statusLabels[position.status] || position.status)}${position.error || position.sync_error ? ` · ${escapeHTML(position.error || position.sync_error)}` : ""}</span>`).join("");
  const decisions = (auto.decisions || []).slice(0, 5).map((decision) => {
    let intent = {}, result = {};
    try { intent = JSON.parse(decision.intent || "{}") || {}; result = JSON.parse(decision.result || "{}") || {}; } catch (_) { /* show status even when a legacy row has no JSON */ }
    return `<span>#${escapeHTML(decision.message_id)} · ${escapeHTML(intent.action || "识别")} ${escapeHTML(intent.contract || "")} · ${escapeHTML(statusLabels[decision.status] || decision.status)}${result.reason || result.error ? ` · ${escapeHTML(result.reason || result.error)}` : ""}</span>`;
  }).join("");
  card.innerHTML = `<div class="trade-auto-head">
    <strong>频道 Agent：${auto.enabled ? "开启" : "关闭"}</strong>
    <span>Gate · 环境 ${auto.trading_env === "real" ? "真实" : "模拟"} · LLM ${auto.llm_configured ? "已配置" : "未配置"} · 已识别 ${trader.processed || 0}</span>
    ${trader.last_error ? `<span class="negative">最近错误：${escapeHTML(trader.last_error)}</span>` : ""}
    ${decisions}
  </div>
  ${chips ? `<div class="trade-auto-positions">${chips}</div>` : ""}`;
}

function renderTradeLog() {
  const rows = appState.tradeLog || [];
  $("#tradeLogBody").innerHTML = rows.map((row) =>
    `<tr><td>${escapeHTML(row.created_at)}</td><td>${escapeHTML(row.env)}</td>
    <td>${escapeHTML(row.action)}</td><td>${escapeHTML(row.contract)}</td>
    <td>${escapeHTML(row.order_id || "--")}</td>
    <td><span class="delivery-badge ${row.status === "success" ? "delivery-sent" : "delivery-failed"}">${escapeHTML(row.status)}</span></td></tr>`).join("");
}

async function loadTrade() {
  if (appState.tradeLoading || appState.maintenanceBusy) return;
  const generation = appState.dataGeneration;
  appState.tradeLoading = true;
  try {
    await loadTradeRecords();
    if (generation !== appState.dataGeneration || appState.maintenanceBusy) return;

    let status;
    try {
      status = await api("/api/trade/status");
      appState.tradeStatus = status;
      renderTradeEnv();
    } catch (error) {
      toast(error.message, true);
      return;
    }
    if (!status.enabled && !status.account_read_enabled && !status.key_configured) {
      appState.tradeAccount = null;
      renderTradeAccount();
      return;
    }

    const endpoints = [
      ["tradeAccount", "/api/trade/account", null],
      ["tradePositions", "/api/trade/positions", []],
      ["tradeOrders", "/api/trade/orders?status=open", []],
      ["tradePriceOrders", "/api/trade/price_orders?status=open", []],
      ["tradeAuto", "/api/trade/auto", null],
      ["tradeLog", "/api/trade/log?limit=100", []],
    ];
    const settled = await Promise.allSettled(endpoints.map(([, path]) => api(path)));
    if (generation !== appState.dataGeneration || appState.maintenanceBusy) return;
    let privateRequestFailed = false;
    settled.forEach((result, index) => {
      const [key, , empty] = endpoints[index];
      if (result.status === "fulfilled") {
        appState[key] = result.value;
      } else {
        appState[key] = empty;
        privateRequestFailed = true;
      }
    });
    renderTradeAccount();
    const accountReadErrors = settled.slice(0, 4).filter((result) => result.status === "rejected")
      .map((result) => result.reason?.message || "账户数据读取失败");
    $("#tradeAccountError").textContent = [...new Set(accountReadErrors)].join("；");
    if (appState.tradePositions) appState.tradePositions = appState.tradePositions.filter((position) => Number(position.size) !== 0);
    if (appState.tradePositions) renderTradePositions();
    if (appState.tradeOrders) renderTradeOrders();
    if (appState.tradePriceOrders) renderTradePriceOrders();
    if (appState.tradeAuto) renderTradeAuto();
    if (appState.tradeLog) renderTradeLog();
    setTradeWriteControls();
    if (privateRequestFailed) {
      $("#tradePollTime").textContent = `部分账户数据暂不可用 · ${formatTime(new Date().toISOString())}`;
    } else {
      $("#tradePollTime").textContent = `更新于 ${formatTime(new Date().toISOString())}`;
    }
  } finally {
    appState.tradeLoading = false;
  }
}

function startTradePolling() {
  stopTradePolling();
  loadTrade();
  appState.tradeTimer = setInterval(() => {
    const view = $("#view-trade");
    if (!document.hidden && view && view.classList.contains("is-active")) loadTrade();
  }, 5000);
}

function stopTradePolling() {
  if (appState.tradeTimer) {
    clearInterval(appState.tradeTimer);
    appState.tradeTimer = null;
  }
}

function openTradeOrderDialog() {
  $("#tradeContract").value = "";
  $("#tradeSize").value = "";
  $("#tradePrice").value = "0";
  $("#tradeTp").value = "";
  $("#tradeSl").value = "";
  renderTradeEnv();
  $("#tradeOrderDialog").showModal();
}

async function submitTradeOrder() {
  const contract = $("#tradeContract").value.trim().toUpperCase();
  const direction = $("#tradeDirection").value;
  const size = Number($("#tradeSize").value);
  const price = Number($("#tradePrice").value || 0);
  const tp = $("#tradeTp").value ? Number($("#tradeTp").value) : null;
  const sl = $("#tradeSl").value ? Number($("#tradeSl").value) : null;
  if (!contract || !Number.isFinite(size) || size === 0) {
    toast("请填写合约和张数", true);
    return;
  }
  const real = appState.tradeStatus && appState.tradeStatus.env === "real";
  if (real && !$("#tradeConfirmReal").checked) {
    toast("真实资金环境需勾选确认", true);
    return;
  }
  const signed = direction === "long" ? Math.abs(size) : -Math.abs(size);
  const marginMode = appState.tradeAccount?.position_mode === "dual_plus" ? "cross" : undefined;
  try {
    const result = await api("/api/trade/orders", {
      method: "POST",
      body: JSON.stringify({ contract, size: signed, price, pos_margin_mode: marginMode }),
    });
    toast(`下单成功 ${result.id || ""}`);
    const triggers = [
      [tp, direction === "long" ? 1 : 2],
      [sl, direction === "long" ? 2 : 1],
    ];
    for (const [trigger, rule] of triggers) {
      if (trigger) {
        await api("/api/trade/price_orders", {
          method: "POST",
          body: JSON.stringify({ contract, size: -signed, trigger_price: trigger, rule, close: true, pos_margin_mode: marginMode }),
        });
      }
    }
    $("#tradeOrderDialog").close();
    loadTrade();
  } catch (error) {
    toast(error.message, true);
  }
}

async function tradeRowAction(type, contract, extra) {
  const real = appState.tradeStatus && appState.tradeStatus.env === "real";
  try {
    if (type === "close") {
      if (real && !window.confirm(`确认平仓 ${contract}（真实资金环境）？`)) return;
      await api(`/api/trade/positions/${contract}/close`, {
        method: "POST", body: JSON.stringify({ direction: extra.direction, pos_margin_mode: extra.marginMode }),
      });
      toast("已平仓");
    } else if (type === "add") {
      const value = window.prompt(`加仓 ${contract}（${extra.direction}），张数：`);
      if (!value) return;
      const signed = extra.direction === "long" ? Math.abs(Number(value)) : -Math.abs(Number(value));
      if (!Number.isFinite(signed) || signed === 0) { toast("张数无效", true); return; }
      await api("/api/trade/orders", { method: "POST", body: JSON.stringify({ contract, size: signed, price: "0", pos_margin_mode: extra.marginMode }) });
      toast("加仓已提交");
    } else if (type === "tp") {
      const direction = tradeSide(extra.size);
      const size = Number(extra.size);
      const tp = window.prompt(`止盈触发价（留空跳过）：`);
      const sl = window.prompt(`止损触发价（留空跳过）：`);
      if (tp) await api("/api/trade/price_orders", { method: "POST", body: JSON.stringify({ contract, size: -size, trigger_price: Number(tp), rule: direction === "long" ? 1 : 2, close: true, pos_margin_mode: extra.marginMode }) });
      if (sl) await api("/api/trade/price_orders", { method: "POST", body: JSON.stringify({ contract, size: -size, trigger_price: Number(sl), rule: direction === "long" ? 2 : 1, close: true, pos_margin_mode: extra.marginMode }) });
      toast("止盈止损已提交");
    }
    loadTrade();
  } catch (error) {
    toast(error.message, true);
  }
}

async function cancelTradeOrder(orderId) {
  try {
    await api(`/api/trade/orders/${orderId}`, { method: "DELETE" });
    toast("已撤单");
    loadTrade();
  } catch (error) { toast(error.message, true); }
}

async function cancelTradePriceOrder(orderId) {
  try {
    await api(`/api/trade/price_orders/${orderId}`, { method: "DELETE" });
    toast("已撤销");
    loadTrade();
  } catch (error) { toast(error.message, true); }
}

function toast(message, isError = false) {
  const element = document.createElement("div");
  element.className = `toast ${isError ? "is-error" : ""}`;
  element.innerHTML = `<i data-lucide="${isError ? "circle-alert" : "circle-check"}"></i><span>${escapeHTML(message)}</span>`;
  $("#toastRegion").appendChild(element);
  initIcons(element);
  setTimeout(() => element.remove(), 4200);
}

async function refreshAll(showFeedback = false) {
  if (appState.refreshing) return;
  appState.refreshing = true;
  $("#refreshButton").classList.add("is-spinning");
  try {
    const [config, tgStatus] = await Promise.all([
      api("/api/config"), api("/api/tg/status"),
    ]);
    Object.assign(appState, { config, tgStatus });
    $("#syncTime").textContent = formatTime(new Date().toISOString());
    renderConfig();
    renderTgStatus();
    if (showFeedback) toast("数据已刷新");
  } catch (error) {
    toast(error.message, true);
    $("#processBadge").className = "process-status is-offline";
    $("#processBadge").innerHTML = '<span class="status-dot"></span><span>连接失败</span>';
  } finally {
    appState.refreshing = false;
    $("#refreshButton").classList.remove("is-spinning");
  }
}

function switchView(name, updateHash = true) {
  if (!["tg", "trade", "config"].includes(name)) name = "trade";
  const view = $(`#view-${name}`);
  $$(".view").forEach((item) => item.classList.toggle("is-active", item === view));
  $$(".nav-item").forEach((item) => {
    const active = item.dataset.view === name;
    item.classList.toggle("is-active", active);
    item.classList.toggle("active", active);
    if (active) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  });
  $("#pageTitle").textContent = view.dataset.title;
  $("#breadcrumbLabel").textContent = view.dataset.label;
  if (updateHash) history.replaceState(null, "", `#${name}`);
  if (name === "tg") {
    loadMaintenanceStatus();
    loadTg();
    startTgPolling();
  } else {
    stopTgPolling();
  }
  if (name === "trade") {
    startTradePolling();
  } else {
    stopTradePolling();
  }
  if (name === "config") loadMaintenanceStatus();
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function initEvents() {
  const sidebar = $("#sidebarMenu");
  const closeMobileNavigation = () => {
    sidebar.classList.remove("is-open");
    document.body.classList.remove("nav-open");
    $("#sidebarBackdrop").hidden = true;
    $("#sidebarToggle").setAttribute("aria-expanded", "false");
  };
  const toggleMobileNavigation = () => {
    const open = !sidebar.classList.contains("is-open");
    sidebar.classList.toggle("is-open", open);
    document.body.classList.toggle("nav-open", open);
    $("#sidebarBackdrop").hidden = !open;
    $("#sidebarToggle").setAttribute("aria-expanded", String(open));
  };
  $$('.nav-item').forEach((button) => button.addEventListener("click", () => {
    closeMobileNavigation();
    switchView(button.dataset.view);
  }));
  $("#sidebarToggle").addEventListener("click", toggleMobileNavigation);
  $("#sidebarClose").addEventListener("click", closeMobileNavigation);
  $("#sidebarBackdrop").addEventListener("click", closeMobileNavigation);
  window.addEventListener("keydown", (event) => { if (event.key === "Escape") closeMobileNavigation(); });
  $$('[data-trade-tab]').forEach((button) => button.addEventListener("click", () => switchTradeTab(button.dataset.tradeTab)));
  $("#tradeHistoryApply").addEventListener("click", () => { appState.tradeHistoryPage = 1; loadTradeHistory(); });
  $("#tradeHistorySync").addEventListener("click", refreshTradeHistory);
  $("#tradeHistorySavePrincipal").addEventListener("click", saveTradeHistoryPrincipal);
  $("#tradeHistoryExport").addEventListener("click", () => {
    const params = historyParams();
    window.location.href = `/api/trade/history/export?${params}`;
  });
  $("#tradeHistoryPageSize").addEventListener("change", (event) => {
    appState.tradeHistoryPageSize = Number(event.target.value);
    appState.tradeHistoryPage = 1;
    loadTradeHistory();
  });
  $("#tradeHistoryPrev").addEventListener("click", () => {
    appState.tradeHistoryPage = Math.max(1, appState.tradeHistoryPage - 1);
    loadTradeHistory();
  });
  $("#tradeHistoryNext").addEventListener("click", () => {
    appState.tradeHistoryPage += 1;
    loadTradeHistory();
  });
  $$('[data-history-metric]').forEach((button) => button.addEventListener("click", () => {
    appState.tradeHistoryMetric = button.dataset.historyMetric;
    $$('[data-history-metric]').forEach((item) => {
      const active = item === button;
      item.classList.toggle("btn-primary", active);
      item.classList.toggle("active", active);
      item.classList.toggle("btn-outline-secondary", !active);
      item.setAttribute("aria-pressed", String(active));
    });
    renderHistoryChart(appState.tradeHistorySummary);
  }));
  $$('[data-history-kind]').forEach((button) => button.addEventListener("click", () => {
    appState.tradeHistoryKind = button.dataset.historyKind;
    appState.tradeHistoryPage = 1;
    $$('[data-history-kind]').forEach((item) => {
      const active = item === button;
      item.classList.toggle("is-active", active);
      item.classList.toggle("active", active);
      item.setAttribute("aria-selected", String(active));
    });
    loadTradeHistory();
  }));
  $("#tradeHistoryBody").addEventListener("click", (event) => {
    const button = event.target.closest("[data-history-detail]");
    if (button) showTradeHistoryDetail(button.dataset.historyDetail, button.dataset.historyEventTs);
  });
  $("#tradeRecordsBody").addEventListener("click", (event) => {
    const review = event.target.closest("[data-review-fingerprint]");
    if (review) openManagedReview(review.dataset.reviewFingerprint, review.dataset.reviewEnv);
    const button = event.target.closest(".trade-record-delete");
    if (button) deleteTradeRecord(Number(button.dataset.recordId));
  });
  $("#tradeRecordsBody").addEventListener("change", (event) => {
    const checkbox = event.target.closest("[data-record-select]");
    if (checkbox && !checkbox.disabled) selectTradeRecords([Number(checkbox.dataset.recordSelect)], checkbox.checked);
  });
  $("#tradeRecordsSelectAll").addEventListener("change", (event) => {
    selectTradeRecords(appState.tradeRecords.filter((record) => record.can_delete).map((record) => Number(record.id)), event.target.checked);
  });
  $("#tradeRecordsClearSelection").addEventListener("click", () => {
    appState.tradeRecordsSelected.clear();
    renderTradeRecords();
  });
  $("#tradeRecordsBatchDelete").addEventListener("click", () => deleteTradeRecords([...appState.tradeRecordsSelected]));
  $("#tradeRecordsPageSize").addEventListener("change", (event) => loadTradeRecords(1, Number(event.target.value)));
  $("#tradeRecordsPage").addEventListener("change", (event) => changeTradeRecordsPage(Number(event.target.value)));
  $("#tradeRecordsPages").addEventListener("click", (event) => {
    const button = event.target.closest("#tradeRecordsPrev, #tradeRecordsNext, [data-record-page]");
    if (!button || button.disabled) return;
    const page = button.id === "tradeRecordsPrev"
      ? appState.tradeRecordsPage - 1
      : button.id === "tradeRecordsNext"
        ? appState.tradeRecordsPage + 1
        : Number(button.dataset.recordPage);
    changeTradeRecordsPage(page);
  });
  $$('[data-view-jump]').forEach((button) => button.addEventListener("click", () => switchView(button.dataset.viewJump)));
  $("#refreshButton").addEventListener("click", () => refreshAll(true));
  $("#tgSearch").addEventListener("input", renderTgMessages);
  $("#tgRestart").addEventListener("click", restartTgListener);
  $("#clearTgHistory").addEventListener("click", () => openMaintenanceDialog("clear"));
  $("#resetDatabase").addEventListener("click", () => openMaintenanceDialog("reset"));
  $("#maintenancePhrase").addEventListener("input", updateMaintenanceConfirmation);
  $("#maintenanceExecute").addEventListener("click", executeMaintenance);
  $("#managedReviewsBody").addEventListener("click", (event) => {
    const button = event.target.closest("[data-review-fingerprint]");
    if (button && !button.disabled) openManagedReview(button.dataset.reviewFingerprint, button.dataset.reviewEnv);
  });
  $("#managedReviewNote").addEventListener("input", updateManagedReviewConfirmation);
  $("#managedReviewPhrase").addEventListener("input", updateManagedReviewConfirmation);
  $("#managedReviewCheck").addEventListener("click", checkManagedReview);
  $("#managedReviewExecute").addEventListener("click", resolveManagedReview);
  $("#managedReviewDialog").addEventListener("cancel", (event) => {
    if (appState.managedReviewBusy) event.preventDefault();
  });
  $("#managedReviewDialog").addEventListener("close", () => { appState.managedReview = null; });
  $("#maintenanceDialog").addEventListener("close", () => {
    appState.maintenanceAction = null;
    $("#maintenancePhrase").value = "";
    updateMaintenanceConfirmation();
  });
  $("#tgLoadMore").addEventListener("click", () => loadTg({ older: true }));
  const modeStatus = $("#rangeModeStatus");
  if (modeStatus) modeStatus.textContent = "中点一笔限价";
  $("#tradeRefreshBtn").addEventListener("click", loadTrade);
  $("#tradeSubmit").addEventListener("click", submitTradeOrder);
  $("#tradePositionsBody").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    const { contract, dir: direction, size } = button.dataset;
    const marginMode = button.closest("tr").dataset.marginMode || undefined;
    if (button.hasAttribute("data-trade-close")) tradeRowAction("close", contract, { direction, marginMode });
    else if (button.hasAttribute("data-trade-add")) tradeRowAction("add", contract, { direction, marginMode });
    else if (button.hasAttribute("data-trade-tp")) tradeRowAction("tp", contract, { size, marginMode });
  });
  $("#tradeOrdersBody").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (button && button.dataset.tradeCancel) cancelTradeOrder(button.dataset.tradeCancel);
  });
  $("#tradePriceOrdersBody").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (button && button.dataset.tradeCancelPrice) cancelTradePriceOrder(button.dataset.tradeCancelPrice);
  });
  $$('[data-dialog-close]').forEach((button) => button.addEventListener("click", () => button.closest("dialog").close()));
  $$("dialog").forEach((dialog) => dialog.addEventListener("click", (event) => {
    if (event.target === dialog && !(dialog.id === "managedReviewDialog" && appState.managedReviewBusy)) dialog.close();
  }));
  window.addEventListener("hashchange", () => switchView(location.hash.slice(1) || "trade", false));
  window.addEventListener("resize", closeMobileNavigation);
}

document.addEventListener("DOMContentLoaded", async () => {
  initIcons();
  initEvents();
  switchView(location.hash.slice(1) || "trade", false);
  await refreshAll();
  setInterval(() => {
    if (!document.hidden) refreshAll();
  }, 15000);
});

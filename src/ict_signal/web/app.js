const appState = {
  overview: null,
  states: [],
  signals: [],
  market: {},
  config: {},
  logs: [],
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
  dataGeneration: 0,
  contractFilter: "ALL",
  directionFilter: "ALL",
  logFilter: "ALL",
  refreshing: false,
};

const stateLabels = {
  IDLE: "等待条件",
  LIQUIDITY_TOUCHED: "流动性触及",
  BOS_CONFIRMED: "BOS 已确认",
  SIGNAL_FIRED: "信号触发",
  COOLDOWN: "冷却中",
};

const configLabels = {
  market_data_source: "行情数据源",
  universe: "扫描范围",
  top_n: "自动选币数量",
  min_quote_volume_usdt: "最低 24H 成交额",
  poll_seconds: "轮询间隔",
  max_concurrency: "最大并发数",
  fvg_definition: "FVG 方向定义",
  fvg_max_age_hours: "FVG 有效期",
  mitigation_use_close: "回补使用收盘价",
  liquidity_tolerance_pct: "流动性触及容差",
  bos_swing_window: "摆动点窗口",
  bos_atr_period: "ATR 周期",
  bos_min_atr_mult: "最小摆动距离",
  bos_timeout_bars_15m: "等待 BOS 超时",
  entry_timeout_bars_15m: "等待回踩超时",
  cooldown_bars_15m: "全局冷却",
  stale_signal_minutes: "旧信号抑制",
  telegram_enabled: "Telegram 开关",
  telegram_token_configured: "Bot Token",
  telegram_chat_configured: "目标 Chat",
  tg_listen_enabled: "群监听开关",
  tg_chat: "监听群组",
  tg_api_configured: "TG API 凭据",
  tg_session_configured: "TG 登录会话",
  tg_proxy_configured: "TG 代理",
  trading_enabled: "交易开关",
  trading_env: "交易环境",
  trading_api_configured: "交易 API 凭据",
  auto_trade_size_mode: "跟单仓位模式",
  auto_trade_leverage: "默认跟单杠杆",
  auto_trade_default_margin_usdt: "缺少仓位时默认保证金",
  auto_trade_max_leverage: "最大跟单杠杆",
  llm_configured: "LLM 凭据",
  auto_trade_enabled: "自动跟单",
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
  if (path.startsWith("/api/trade/") && !path.startsWith("/api/trade/records/") && options.method && options.method !== "GET" && appState.tradeStatus?.env === "real") {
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

function formatCompact(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "--";
  if (Math.abs(number) >= 100_000_000) return `${(number / 100_000_000).toFixed(2)} 亿`;
  if (Math.abs(number) >= 10_000) return `${(number / 10_000).toFixed(1)} 万`;
  return number.toLocaleString("zh-CN", { maximumFractionDigits: 0 });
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

function formatDuration(seconds) {
  const value = Math.max(0, Number(seconds) || 0);
  const days = Math.floor(value / 86400);
  const hours = Math.floor((value % 86400) / 3600);
  const minutes = Math.floor((value % 3600) / 60);
  if (days) return `${days}天 ${hours}小时`;
  if (hours) return `${hours}小时 ${minutes}分钟`;
  return `${minutes}分钟`;
}

function effectiveState(item) {
  if (item.state === "IDLE" && item.cooldown_bars > 0) return "COOLDOWN";
  return item.state;
}

function stateBadge(item) {
  const state = typeof item === "string" ? item : effectiveState(item);
  return `<span class="status-badge status-${escapeHTML(state)}">${escapeHTML(stateLabels[state] || state)}</span>`;
}

function symbolCell(symbol) {
  const clean = String(symbol || "").replace(/USDT$/, "");
  return `<span class="symbol-cell"><span class="symbol-mark">${escapeHTML(clean.slice(0, 2))}</span>${escapeHTML(symbol)}</span>`;
}

function changeCell(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return `<span class="muted">--</span>`;
  const className = number > 0 ? "positive" : number < 0 ? "negative" : "muted";
  const sign = number > 0 ? "+" : "";
  return `<span class="${className}">${sign}${number.toFixed(2)}%</span>`;
}

function deliveryBadge(status) {
  const labels = { sent: "已发送", failed: "失败", pending: "等待", disabled: "未启用", stale: "已过期" };
  const key = status || "pending";
  return `<span class="delivery-badge delivery-${escapeHTML(key)}">${escapeHTML(labels[key] || key)}</span>`;
}

function showEmpty(tableBody, emptyElement, isEmpty) {
  tableBody.closest("table").classList.toggle("is-hidden", isEmpty);
  emptyElement.classList.toggle("is-hidden", !isEmpty);
}

function renderOverview() {
  const overview = appState.overview;
  if (!overview) return;
  const active = (overview.state_counts.LIQUIDITY_TOUCHED || 0) + (overview.state_counts.BOS_CONFIRMED || 0);
  $("#metricContracts").textContent = overview.contract_count;
  $("#metricActive").textContent = active;
  $("#metricToday").textContent = overview.signals_today;
  $("#metricTotal").textContent = `累计 ${overview.signal_count}`;
  $("#metricTelegram").textContent = overview.telegram_configured ? "已连接" : "未配置";
  $("#metricTelegram").className = `metric-word ${overview.telegram_configured ? "positive" : "negative"}`;
  $("#metricUniverse").textContent = `${String(overview.source).toUpperCase()} / 成交额筛选`;
  $("#sidebarSource").textContent = String(overview.source).toUpperCase();
  $("#syncTime").textContent = formatTime(new Date().toISOString());

  const scanner = overview.scanner;
  const badge = $("#processBadge");
  badge.className = `process-status ${scanner.running ? "is-online" : "is-offline"}`;
  badge.innerHTML = `<span class="status-dot"></span><span>${scanner.running ? "扫描运行中" : "扫描已停止"}</span>`;
  const strip = $("#systemStrip");
  strip.classList.toggle("is-offline", !scanner.running);
  $("#systemTitle").textContent = scanner.running ? "实时扫描器运行正常" : "实时扫描器已停止";
  $("#systemMeta").textContent = scanner.running
    ? `PID ${scanner.pid} · 已运行 ${formatDuration(scanner.uptime_seconds)} · 最近数据 ${formatTime(overview.last_update)}`
    : "启动扫描器后将继续处理 Gate 行情与 Telegram 信号";
  $("#startScanner").disabled = scanner.running;
  $("#stopScanner").disabled = !scanner.running;
  $("#restartScanner").disabled = !scanner.running;

  const counts = overview.state_counts;
  const total = Math.max(overview.contract_count, 1);
  const pipeline = [
    ["Idle", counts.IDLE || 0],
    ["Touched", counts.LIQUIDITY_TOUCHED || 0],
    ["Bos", counts.BOS_CONFIRMED || 0],
    ["Cooldown", counts.COOLDOWN || 0],
  ];
  $("#pipelineTotal").textContent = `${overview.contract_count} 个合约`;
  pipeline.forEach(([name, count]) => {
    $(`#count${name}`).textContent = count;
    $(`#bar${name}`).style.width = `${Math.max(count ? 2 : 0, (count / total) * 100)}%`;
  });
  renderActivity();
  renderOverviewStates();
  renderOverviewSignals();
  initIcons();
}

function renderActivity() {
  const days = [];
  const counts = new Map();
  const now = new Date();
  for (let offset = 13; offset >= 0; offset -= 1) {
    const date = new Date(now.getTime() - offset * 86400000);
    const key = date.toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" });
    const label = date.toLocaleDateString("zh-CN", { timeZone: "Asia/Shanghai", month: "numeric", day: "numeric" });
    days.push({ key, label });
    counts.set(key, 0);
  }
  appState.signals.forEach((signal) => {
    if (!signal.signal_at) return;
    const key = new Date(signal.signal_at).toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" });
    if (counts.has(key)) counts.set(key, counts.get(key) + 1);
  });
  const max = Math.max(1, ...counts.values());
  $("#activityChart").innerHTML = days.map(({ key, label }) => {
    const count = counts.get(key);
    const height = count ? Math.max(10, (count / max) * 130) : 2;
    return `<div class="activity-column ${count ? "" : "is-zero"}" title="${escapeHTML(label)}：${count} 个信号"><strong>${count || ""}</strong><span class="activity-bar" style="height:${height}px"></span><span>${escapeHTML(label)}</span></div>`;
  }).join("");
}

function stateRow(item, detailed = false) {
  const market = appState.market[item.symbol] || {};
  const fvg = item.fvg ? `${item.fvg.direction} ${formatPrice(item.fvg.lower)}–${formatPrice(item.fvg.upper)}` : "--";
  const range = item.day_low != null && item.day_high != null
    ? `${formatPrice(item.day_low)} – ${formatPrice(item.day_high)}` : "--";
  if (detailed) {
    return `<tr data-clickable data-symbol="${escapeHTML(item.symbol)}">
      <td>${symbolCell(item.symbol)}</td><td>${formatPrice(market.price)}</td><td>${changeCell(market.change_24h)}</td>
      <td>${formatCompact(market.volume_24h)}</td><td>${stateBadge(item)}</td>
      <td>${escapeHTML(item.liquidity_level || "--")}</td><td>${escapeHTML(range)}</td><td>${formatTime(item.updated_at)}</td>
    </tr>`;
  }
  return `<tr data-clickable data-symbol="${escapeHTML(item.symbol)}">
    <td>${symbolCell(item.symbol)}</td><td>${formatPrice(market.price)}</td><td>${changeCell(market.change_24h)}</td>
    <td>${stateBadge(item)}</td><td>${escapeHTML(item.liquidity_level || "--")}</td><td>${escapeHTML(fvg)}</td><td>${formatTime(item.updated_at)}</td>
  </tr>`;
}

function renderOverviewStates() {
  const priority = { BOS_CONFIRMED: 0, LIQUIDITY_TOUCHED: 1, COOLDOWN: 2, IDLE: 3 };
  const states = [...appState.states].sort((a, b) => {
    const stateDiff = (priority[effectiveState(a)] ?? 9) - (priority[effectiveState(b)] ?? 9);
    if (stateDiff) return stateDiff;
    return (appState.market[b.symbol]?.volume_24h || 0) - (appState.market[a.symbol]?.volume_24h || 0);
  }).slice(0, 8);
  const body = $("#overviewStatesBody");
  body.innerHTML = states.map((item) => stateRow(item)).join("");
  showEmpty(body, $("#overviewStatesEmpty"), states.length === 0);
  bindStateRows(body);
}

function signalRow(signal, detailed = false) {
  const direction = signal.direction || "--";
  const row = `<tr data-clickable data-fingerprint="${escapeHTML(signal.fingerprint)}">
    <td>${formatTime(signal.signal_at, true)}</td><td>${symbolCell(signal.symbol)}</td>
    <td><span class="direction-badge direction-${escapeHTML(direction)}">${escapeHTML(direction)}</span></td>
    <td>${escapeHTML(signal.liquidity_level)}</td>${detailed ? `<td>${escapeHTML(signal.fvg_id)}</td>` : ""}
    <td>${formatPrice(signal.signal_price)}</td><td>${deliveryBadge(signal.delivery_status)}</td>
  </tr>`;
  return row;
}

function renderOverviewSignals() {
  const signals = appState.signals.slice(0, 6);
  const body = $("#overviewSignalsBody");
  body.innerHTML = signals.map((item) => signalRow(item)).join("");
  showEmpty(body, $("#overviewSignalsEmpty"), signals.length === 0);
  bindSignalRows(body);
}

function renderContracts() {
  const query = $("#contractSearch").value.trim().toUpperCase();
  const filtered = appState.states.filter((item) => {
    const state = effectiveState(item);
    const stateMatch = appState.contractFilter === "ALL"
      || (appState.contractFilter === "ACTIVE" && ["LIQUIDITY_TOUCHED", "BOS_CONFIRMED"].includes(state))
      || appState.contractFilter === state;
    return stateMatch && (!query || item.symbol.includes(query));
  }).sort((a, b) => (appState.market[b.symbol]?.volume_24h || 0) - (appState.market[a.symbol]?.volume_24h || 0));
  const body = $("#contractsBody");
  body.innerHTML = filtered.map((item) => stateRow(item, true)).join("");
  $("#contractCount").textContent = `${filtered.length} 个合约`;
  showEmpty(body, $("#contractsEmpty"), filtered.length === 0);
  bindStateRows(body);
}

function renderSignals() {
  const query = $("#signalSearch").value.trim().toUpperCase();
  const filtered = appState.signals.filter((item) => {
    const directionMatch = appState.directionFilter === "ALL" || item.direction === appState.directionFilter;
    const textMatch = !query || `${item.symbol} ${item.liquidity_level} ${item.fvg_id}`.toUpperCase().includes(query);
    return directionMatch && textMatch;
  });
  const body = $("#signalsBody");
  body.innerHTML = filtered.map((item) => signalRow(item, true)).join("");
  showEmpty(body, $("#signalsEmpty"), filtered.length === 0);
  $("#signalTotal").textContent = appState.signals.length;
  $("#signalLong").textContent = appState.signals.filter((item) => item.direction === "LONG").length;
  $("#signalShort").textContent = appState.signals.filter((item) => item.direction === "SHORT").length;
  $("#signalSent").textContent = appState.signals.filter((item) => item.delivery_status === "sent").length;
  bindSignalRows(body);
}

function renderLogs() {
  const consoleElement = $("#logConsole");
  const parsed = appState.logs.map((line) => {
    const match = line.trimEnd().match(/^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2},\d+)\s+(INFO|WARNING|ERROR|DEBUG)\s+([^:]+):\s?(.*)$/);
    if (!match) return { level: "INFO", time: "", message: line.trimEnd() };
    return { level: match[2], time: match[1], message: `${match[3]} · ${match[4]}` };
  }).filter((item) => appState.logFilter === "ALL" || item.level === appState.logFilter);
  if (!parsed.length) {
    consoleElement.innerHTML = `<div class="log-empty">暂无匹配日志</div>`;
    return;
  }
  consoleElement.innerHTML = parsed.map((item) => `<div class="log-line log-${escapeHTML(item.level)}">
    <span class="log-line-time">${escapeHTML(item.time)}</span><span class="log-line-level">${escapeHTML(item.level)}</span><span class="log-line-message">${escapeHTML(item.message)}</span>
  </div>`).join("");
  if ($("#logAutoScroll").checked) consoleElement.scrollTop = consoleElement.scrollHeight;
}

function configValue(key, value) {
  if (["telegram_token_configured", "telegram_chat_configured", "tg_api_configured", "tg_session_configured", "tg_proxy_configured", "trading_api_configured", "llm_configured"].includes(key)) {
    return { text: value ? "已配置" : "未配置", className: value ? "is-ok" : "is-warn" };
  }
  if (["telegram_enabled", "mitigation_use_close", "tg_listen_enabled", "trading_enabled", "auto_trade_enabled"].includes(key)) {
    return { text: value ? "开启" : "关闭", className: value ? "is-ok" : "is-warn" };
  }
  if (key === "trading_env") return { text: value === "real" ? "真实" : "模拟", className: value === "real" ? "is-warn" : "is-ok" };
  if (key === "universe") return { text: Array.isArray(value) ? value.join(", ") : "自动选择", className: "" };
  if (key === "min_quote_volume_usdt") return { text: `${formatCompact(value)} USDT`, className: "" };
  if (key === "auto_trade_default_margin_usdt") return { text: `${fmtMoney(value)} USDT`, className: "" };
  if (key === "auto_trade_leverage") return { text: `${value}x`, className: "" };
  if (["poll_seconds"].includes(key)) return { text: `${value} 秒`, className: "" };
  if (["fvg_max_age_hours"].includes(key)) return { text: `${value} 小时`, className: "" };
  if (["bos_timeout_bars_15m", "entry_timeout_bars_15m", "cooldown_bars_15m"].includes(key)) return { text: `${value} 根 15M`, className: "" };
  if (key === "liquidity_tolerance_pct") return { text: `${(Number(value) * 100).toFixed(3)}%`, className: "" };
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
  const target = status.chat_title || status.chat || "未指定群组";
  $("#tgStatusTitle").textContent = status.enabled
    ? `${target} · ${stateLabel}`
    : "群监听未启用";
  const bits = [];
  if (status.chat_id) bits.push(`ID ${status.chat_id}`);
  if (!status.enabled) bits.push("在 .env 设置 TG_LISTEN_ENABLED=true 并重启监控台");
  else if (!status.configured) bits.push("缺少 TG_API_ID / TG_API_HASH / TG_LISTEN_CHAT");
  else if (!status.session_present) bits.push("请先在终端运行 ict-signal tg-login");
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
  const reply = message.reply_to
    ? `<span class="tg-reply">回复 #${escapeHTML(message.reply_to)}</span>`
    : "";
  const text = message.text
    ? `<p class="tg-text">${escapeHTML(message.text)}</p>`
    : `<p class="tg-text tg-text-muted">（无文本内容）</p>`;
  return `<article class="tg-message${message.is_outgoing ? " is-outgoing" : ""}">
    <div class="tg-message-meta">
      <strong>${escapeHTML(message.sender_name || "匿名")}</strong>
      ${message.sender_username ? `<span class="tg-username">@${escapeHTML(message.sender_username)}</span>` : ""}
      <time>${escapeHTML(formatTgTime(message.sent_at))}</time>
      ${reply}
    </div>
    ${media}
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
  $("#tgList").innerHTML = items.map(tgMessageCard).join("");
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
      pending_model: "待 Agent 确认", processing: "识别中", identified: "已识别", review: "待核对", error: "识别失败",
    },
    execution: {
      not_submitted: "未提交", disabled: "已关闭", pending: "待成交", open: "持仓中",
      closed: "已平仓", cancelled: "入场单已取消", review: "待核对", unknown: "结果未知", error: "执行失败",
    },
    fill: {
      not_submitted: "未提交", unfilled: "未成交", partial: "部分成交", filled: "已成交", unknown: "未知",
    },
  };
  const normalized = value || "unknown";
  const label = labels[kind]?.[normalized] || normalized;
  const warning = ["review", "error", "unknown", "pending_model"].includes(normalized);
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
    const deleteLabel = record.execution_status === "error" ? "删除执行失败记录" : "删除未提交记录";
    const action = canDelete ? `<button class="icon-button btn btn-icon btn-outline-danger trade-record-delete" data-record-id="${escapeHTML(record.id)}" data-deletable="true" type="button" title="${deleteLabel}" aria-label="${deleteLabel}"><i data-lucide="trash-2"></i></button>` : "--";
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
    `扫描器${status.scanner_running ? "运行中" : "已停止"}`,
    `监听器${status.listener_running ? "运行中" : "已停止"}`,
    `当前频道 ${status.chat_id == null ? "未设置" : status.chat_id}`,
    `原始消息 ${Number(status.history_count) || 0} 条`,
  ];
  const blocked = blockers.length > 0;
  panel.className = `maintenance-status ${blocked ? "is-blocked" : "is-ready"}`;
  panel.innerHTML = `<strong>${blocked ? "完整重置暂不可用" : "安全状态已读取"}</strong><span>${escapeHTML(runtime.join(" · "))}</span>${blocked ? `<ul>${blockers.map((item) => `<li>${escapeHTML(item)}</li>`).join("")}</ul>` : ""}`;
  clearButton.disabled = appState.maintenanceBusy || !status.can_clear || status.chat_id == null;
  resetButton.disabled = appState.maintenanceBusy || !status.can_reset || blocked;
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
  if (action === "reset" && (!status.can_reset || blockers.length)) {
    toast(blockers.join("；") || "服务器当前不允许重置数据库", true);
    return;
  }
  appState.maintenanceAction = action;
  const clear = action === "clear";
  $("#maintenanceDialogTitle").textContent = clear ? "清空本频道历史消息" : "重置本地数据库";
  $("#maintenanceDialogScope").textContent = clear
    ? `将清除频道 ${status.chat_id} 的原始 Telegram 消息，共 ${Number(status.history_count) || 0} 条。保留 Agent 交易记录、订单审计与防重记录。`
    : "将清除本地业务数据库，包括频道原始消息、Agent 识别记录、交易记录及策略状态。仅允许在后端确认扫描器/交易全部停止且无未解决订单时执行。";
  $("#maintenancePhraseLabel").textContent = `输入「${clear ? "清空历史消息" : "重置数据库"}」以继续`;
  $("#maintenancePhrase").value = "";
  $("#maintenanceExecute").disabled = true;
  $("#maintenanceExecute").querySelector("span").textContent = clear ? "清空本频道历史" : "重置数据库";
  $("#maintenanceDialog").showModal();
}

function updateMaintenanceConfirmation() {
  const action = appState.maintenanceAction;
  const required = action === "clear" ? "清空历史消息" : action === "reset" ? "重置数据库" : "";
  const status = appState.maintenanceStatus;
  const blockers = Array.isArray(status?.reset_blockers) ? status.reset_blockers : [];
  const allowed = action === "clear"
    ? Boolean(status?.can_clear && status.chat_id != null)
    : Boolean(status?.can_reset && blockers.length === 0);
  $("#maintenanceExecute").disabled = appState.maintenanceBusy || !allowed || $("#maintenancePhrase").value !== required;
}

async function executeMaintenance() {
  if (appState.maintenanceBusy || !appState.maintenanceAction) return;
  const action = appState.maintenanceAction;
  const phrase = action === "clear" ? "清空历史消息" : "重置数据库";
  if ($("#maintenancePhrase").value !== phrase) return;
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
        || (action === "reset" && (!fresh.can_reset || blockers.length))) {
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
      appState.signals = [];
      appState.states = [];
      appState.overview = null;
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
    if (action === "reset" || !appState.overview) await refreshAll();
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
    return `<tr>
      <td>${escapeHTML(position.contract)}</td>
      <td><span class="direction-badge direction-${direction}">${direction === "long" ? "LONG" : "SHORT"}</span></td>
      <td>${escapeHTML(position.size)}</td><td>${fmtMoney(position.entry_price)}</td>
      <td>${fmtMoney(position.mark_price)}</td><td>${fmtMoney(position.liq_price)}</td>
      <td>${escapeHTML(position.leverage)}</td><td class="${pnlClass}">${fmtMoney(position.unrealised_pnl)}</td>
      <td class="trade-actions">
        <button class="text-button btn btn-sm btn-outline-secondary" type="button" data-trade-add data-contract="${escapeHTML(position.contract)}" data-dir="${direction}">加仓</button>
        <button class="text-button btn btn-sm btn-outline-secondary" type="button" data-trade-tp data-contract="${escapeHTML(position.contract)}" data-size="${escapeHTML(position.size)}">止盈止损</button>
        <button class="text-button btn btn-sm btn-outline-danger" type="button" data-trade-close data-contract="${escapeHTML(position.contract)}">平仓</button>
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
  const chips = open.map((position) =>
    `<span class="trade-auto-chip">${escapeHTML(position.contract)} ${escapeHTML(position.direction)} · ${escapeHTML(position.filled_size ?? position.size ?? 0)} 张 · ${escapeHTML(position.status)}${position.error ? ` · ${escapeHTML(position.error)}` : ""}</span>`).join("");
  const decisions = (auto.decisions || []).slice(0, 5).map((decision) => {
    let intent = {}, result = {};
    try { intent = JSON.parse(decision.intent || "{}") || {}; result = JSON.parse(decision.result || "{}") || {}; } catch (_) { /* show status even when a legacy row has no JSON */ }
    return `<span>#${escapeHTML(decision.message_id)} · ${escapeHTML(intent.action || "识别")} ${escapeHTML(intent.contract || "")} · ${escapeHTML(decision.status)}${result.reason || result.error ? ` · ${escapeHTML(result.reason || result.error)}` : ""}</span>`;
  }).join("");
  card.innerHTML = `<div class="trade-auto-head">
    <strong>频道 Agent：${auto.enabled ? "开启" : "关闭"}</strong>
    <span>环境 ${auto.trading_env === "real" ? "真实" : "模拟"} · LLM ${auto.llm_configured ? "已配置" : "未配置"} · 已识别 ${trader.processed || 0}</span>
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
  try {
    const result = await api("/api/trade/orders", {
      method: "POST",
      body: JSON.stringify({ contract, size: signed, price }),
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
          body: JSON.stringify({ contract, size: -signed, trigger_price: trigger, rule, close: true }),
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
      await api(`/api/trade/positions/${contract}/close`, { method: "POST", body: JSON.stringify({}) });
      toast("已平仓");
    } else if (type === "add") {
      const value = window.prompt(`加仓 ${contract}（${extra.direction}），张数：`);
      if (!value) return;
      const signed = extra.direction === "long" ? Math.abs(Number(value)) : -Math.abs(Number(value));
      if (!Number.isFinite(signed) || signed === 0) { toast("张数无效", true); return; }
      await api("/api/trade/orders", { method: "POST", body: JSON.stringify({ contract, size: signed, price: "0" }) });
      toast("加仓已提交");
    } else if (type === "tp") {
      const direction = tradeSide(extra.size);
      const size = Number(extra.size);
      const tp = window.prompt(`止盈触发价（留空跳过）：`);
      const sl = window.prompt(`止损触发价（留空跳过）：`);
      if (tp) await api("/api/trade/price_orders", { method: "POST", body: JSON.stringify({ contract, size: -size, trigger_price: Number(tp), rule: direction === "long" ? 1 : 2, close: true }) });
      if (sl) await api("/api/trade/price_orders", { method: "POST", body: JSON.stringify({ contract, size: -size, trigger_price: Number(sl), rule: direction === "long" ? 2 : 1, close: true }) });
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

function bindStateRows(root) {
  $$('tr[data-symbol]', root).forEach((row) => row.addEventListener("click", () => openContract(row.dataset.symbol)));
}

function bindSignalRows(root) {
  $$('tr[data-fingerprint]', root).forEach((row) => row.addEventListener("click", () => openSignal(row.dataset.fingerprint)));
}

function openContract(symbol) {
  const item = appState.states.find((entry) => entry.symbol === symbol);
  if (!item) return;
  const market = appState.market[symbol] || {};
  $("#dialogSymbol").textContent = symbol;
  const fvg = item.fvg;
  $("#contractDialogBody").innerHTML = `
    <div class="detail-price"><strong>${formatPrice(market.price)}</strong>${changeCell(market.change_24h)}</div>
    <div class="detail-grid">
      <div class="detail-item"><span>状态</span><strong>${stateLabels[effectiveState(item)] || effectiveState(item)}</strong></div>
      <div class="detail-item"><span>关键流动性</span><strong>${escapeHTML(item.liquidity_level || "--")}</strong></div>
      <div class="detail-item"><span>日内高点</span><strong>${formatPrice(item.day_high)}</strong></div>
      <div class="detail-item"><span>日内低点</span><strong>${formatPrice(item.day_low)}</strong></div>
      <div class="detail-item"><span>FVG 方向</span><strong>${escapeHTML(fvg?.direction || "--")}</strong></div>
      <div class="detail-item"><span>FVG 区间</span><strong>${fvg ? `${formatPrice(fvg.lower)} – ${formatPrice(fvg.upper)}` : "--"}</strong></div>
      <div class="detail-item"><span>流动性等待</span><strong>${item.liquidity_wait_bars} / ${appState.config.bos_timeout_bars_15m || "--"} 根</strong></div>
      <div class="detail-item"><span>回踩等待</span><strong>${item.entry_wait_bars} / ${appState.config.entry_timeout_bars_15m || "--"} 根</strong></div>
      <div class="detail-item"><span>今日已触及</span><strong>${escapeHTML(item.touched_levels.join(", ") || "--")}</strong></div>
      <div class="detail-item"><span>已失效水平</span><strong>${escapeHTML(item.invalidated_levels.join(", ") || "--")}</strong></div>
      <div class="detail-item"><span>24H 高点</span><strong>${formatPrice(market.high_24h)}</strong></div>
      <div class="detail-item"><span>24H 低点</span><strong>${formatPrice(market.low_24h)}</strong></div>
    </div>`;
  $("#contractDialog").showModal();
}

function openSignal(fingerprint) {
  const signal = appState.signals.find((item) => item.fingerprint === fingerprint);
  if (!signal) return;
  $("#signalDialogTitle").textContent = `${signal.symbol} · ${signal.direction}`;
  $("#signalMessage").textContent = signal.message || "";
  $("#signalDialog").showModal();
}

function toast(message, isError = false) {
  const element = document.createElement("div");
  element.className = `toast ${isError ? "is-error" : ""}`;
  element.innerHTML = `<i data-lucide="${isError ? "circle-alert" : "circle-check"}"></i><span>${escapeHTML(message)}</span>`;
  $("#toastRegion").appendChild(element);
  initIcons(element);
  setTimeout(() => element.remove(), 4200);
}

async function loadLogs() {
  try {
    const result = await api("/api/logs?lines=300");
    appState.logs = result.lines || [];
    renderLogs();
  } catch (error) {
    toast(error.message, true);
  }
}

async function refreshAll(showFeedback = false) {
  if (appState.refreshing) return;
  appState.refreshing = true;
  $("#refreshButton").classList.add("is-spinning");
  try {
    const [overview, states, signals, market, config, logs] = await Promise.all([
      api("/api/overview"), api("/api/states"), api("/api/signals?limit=500"),
      api("/api/market"), api("/api/config"), api("/api/logs?lines=300"),
    ]);
    Object.assign(appState, { overview, states, signals, market, config, logs: logs.lines || [] });
    appState.tgStatus = overview.tg || appState.tgStatus;
    renderOverview();
    renderContracts();
    renderSignals();
    renderLogs();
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
  const view = $(`#view-${name}`);
  if (!view) return;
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
  if (name === "logs") loadLogs();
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

async function scannerAction(action) {
  if (action === "stop" && !window.confirm("确认停止实时扫描器？")) return;
  if (action === "restart" && !window.confirm("确认重启实时扫描器？")) return;
  const buttons = $$(".command-button");
  buttons.forEach((button) => { button.disabled = true; });
  try {
    await api(`/api/scanner/${action}`, { method: "POST" });
    toast({ start: "扫描器已启动", stop: "扫描器已停止", restart: "扫描器已重启" }[action]);
    await new Promise((resolve) => setTimeout(resolve, 800));
    await refreshAll();
  } catch (error) {
    toast(error.message, true);
  } finally {
    buttons.forEach((button) => { button.disabled = false; });
  }
}

async function testTelegram() {
  const button = $("#testTelegram");
  const label = $("span", button);
  const originalLabel = label.textContent;
  button.disabled = true;
  label.textContent = "发送中";
  try {
    const result = await api("/api/telegram/test", { method: "POST" });
    toast(result.message || "Telegram 测试消息已发送");
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
    label.textContent = originalLabel;
  }
}

function bindSegmented(containerSelector, stateKey, render) {
  $$("button", $(containerSelector)).forEach((button) => button.addEventListener("click", () => {
    $$("button", $(containerSelector)).forEach((item) => item.classList.remove("is-active", "active"));
    button.classList.add("is-active", "active");
    appState[stateKey] = button.dataset.filter;
    render();
  }));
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
  $("#tradeRecordsBody").addEventListener("click", (event) => {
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
  $("#refreshLogs").addEventListener("click", loadLogs);
  $("#contractSearch").addEventListener("input", renderContracts);
  $("#signalSearch").addEventListener("input", renderSignals);
  $("#startScanner").addEventListener("click", () => scannerAction("start"));
  $("#stopScanner").addEventListener("click", () => scannerAction("stop"));
  $("#restartScanner").addEventListener("click", () => scannerAction("restart"));
  $("#testTelegram").addEventListener("click", testTelegram);
  $("#tgSearch").addEventListener("input", renderTgMessages);
  $("#tgRestart").addEventListener("click", restartTgListener);
  $("#clearTgHistory").addEventListener("click", () => openMaintenanceDialog("clear"));
  $("#resetDatabase").addEventListener("click", () => openMaintenanceDialog("reset"));
  $("#maintenancePhrase").addEventListener("input", updateMaintenanceConfirmation);
  $("#maintenanceExecute").addEventListener("click", executeMaintenance);
  $("#maintenanceDialog").addEventListener("close", () => {
    appState.maintenanceAction = null;
    $("#maintenancePhrase").value = "";
    updateMaintenanceConfirmation();
  });
  $("#tgLoadMore").addEventListener("click", () => loadTg({ older: true }));
  const modeSelect = $("#rangeEntryMode");
  const modeStatus = $("#rangeModeStatus");
  if (modeSelect) {
    const saved = localStorage.getItem("ict-range-entry-mode") || "first";
    modeSelect.value = saved;
    modeSelect.addEventListener("change", () => {
      localStorage.setItem("ict-range-entry-mode", modeSelect.value);
      if (modeStatus) modeStatus.textContent = `本地选择：${modeSelect.options[modeSelect.selectedIndex].text}`;
    });
    if (modeStatus) modeStatus.textContent = `本地选择：${modeSelect.options[modeSelect.selectedIndex].text}`;
  }
  $("#tradeRefreshBtn").addEventListener("click", loadTrade);
  $("#tradeSubmit").addEventListener("click", submitTradeOrder);
  $("#tradePositionsBody").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.tradeClose) tradeRowAction("close", button.dataset.tradeClose, {});
    else if (button.dataset.tradeAdd) tradeRowAction("add", button.dataset.tradeAdd, { direction: button.dataset.dir });
    else if (button.dataset.tradeTp) tradeRowAction("tp", button.dataset.tradeTp, { size: button.dataset.size });
  });
  $("#tradeOrdersBody").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (button && button.dataset.tradeCancel) cancelTradeOrder(button.dataset.tradeCancel);
  });
  $("#tradePriceOrdersBody").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (button && button.dataset.tradeCancelPrice) cancelTradePriceOrder(button.dataset.tradeCancelPrice);
  });
  bindSegmented("#stateFilters", "contractFilter", renderContracts);
  bindSegmented("#directionFilters", "directionFilter", renderSignals);
  bindSegmented("#logFilters", "logFilter", renderLogs);
  $$('[data-dialog-close]').forEach((button) => button.addEventListener("click", () => button.closest("dialog").close()));
  $$("dialog").forEach((dialog) => dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  }));
  window.addEventListener("hashchange", () => switchView(location.hash.slice(1) || "overview", false));
  window.addEventListener("resize", closeMobileNavigation);
}

document.addEventListener("DOMContentLoaded", async () => {
  initIcons();
  initEvents();
  switchView(location.hash.slice(1) || "overview", false);
  await refreshAll();
  setInterval(() => {
    if (!document.hidden) refreshAll();
  }, 15000);
});

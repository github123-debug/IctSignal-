# ICT Telegram 信号选币程序

按以下不可跳步的顺序扫描 USDT 永续合约，并在序列完整时发送 Telegram：

```text
流动性触及 -> 15M 收盘 BOS -> 回踩仍有效的 1H FVG -> Telegram
```

程序只发信号，不下单。实时扫描和历史回放共用同一套 FVG、摆动点、BOS、超时、冷却及去重逻辑。

## 已实现规则

- 只用已收盘 K 线识别 1H FVG、15M 摆动点和 BOS。
- PDH/PDL、PWH/PWL 和动态 Day High/Day Low 流动性水平。
- 左右各 2 根的严格摆动点，以及 ATR(14) 同向摆动点距离过滤。
- 每个币对独立的 `IDLE -> LIQUIDITY_TOUCHED -> BOS_CONFIRMED -> SIGNAL_FIRED` 状态机。
- 等待 BOS 16 根 15M、等待回踩 8 根 15M、信号后 5 根 15M 冷却。
- FVG、信号指纹和流动性水平三层去重，SQLite 持久化，重启不重发。
- 首次上线只建立实时基线，不把启动前的历史形态当成新信号补发。
- 默认扫描 Gate USDT 永续合约 24h 成交额前 50 名，也可固定合约。
- 支持 Gate 或 Binance 历史行情回放，不发送 Telegram。

## FVG 方向说明

交付规格中的方向公式与常见 ICT 命名相反。程序支持两种模式：

- `FVG_DEFINITION=document`：严格遵循交付规格，`C.high < A.low` 记为 Bullish/Long；这是默认值。
- `FVG_DEFINITION=classic`：常见 ICT 命名，`C.low > A.high` 记为 Bullish/Long。

上线前必须确认使用哪一种，修改 `.env` 后即可切换，其他逻辑不变。

## 安装

需要 Python 3.11 或更高版本。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install ".[dev]"
Copy-Item .env.example .env
```

## 配置

编辑 `.env`。固定扫描币对时填写：

```dotenv
MARKET_DATA_SOURCE=gate
SYMBOLS=BTCUSDT,ETHUSDT,SOLUSDT
```

自动选币时让 `SYMBOLS` 留空，并设置：

```dotenv
TOP_N=50
MIN_QUOTE_VOLUME_USDT=10000000
```

启用 Telegram：

```dotenv
TELEGRAM_ENABLED=true
TG_BOT_TOKEN=从_BotFather_取得的_token
TG_CHAT_ID=目标用户_群组或频道_ID
```

私聊场景中，接收者必须先给 Bot 发过消息。群组/频道场景中，需要先把 Bot 加入目标并赋予发消息权限。不要把真实 Token 提交到版本库。

## 使用

连接检查并执行一轮扫描：

```powershell
ict-signal live --once
```

持续扫描：

```powershell
ict-signal live
```

启动可视化监控台：

```powershell
ict-signal dashboard --host 127.0.0.1 --port 8000
```

当前这台机器的全局 Python 与中文路径的 editable 安装不兼容，请改用项目 `.venv` 启动（依赖在全局 site-packages，源码通过 `PYTHONPATH` 引入）：

```powershell
$env:PYTHONPATH = "$PWD\src;D:\python3_12\Lib\site-packages"
.\.venv\Scripts\python.exe -m ict_signal dashboard --host 127.0.0.1 --port 8000
```

也可运行 `start-dashboard.cmd`。启动时必须优先加载当前 `src`，否则 `.venv` 中以前安装的包可能覆盖源码改动。`/api/trade/auto` 的 `trader.llm_runtime` 会显示运行中 Agent 的提示词版本及支持动作，可用于核对修复是否生效。

浏览器打开 `http://127.0.0.1:8000`。监控台提供扫描状态、合约状态机、信号历史、群消息、运行日志、安全配置视图，以及扫描器启动、停止和重启控制。默认只监听本机地址，不会向局域网或公网暴露 Telegram 配置。

## 监听 Telegram 群消息

「群消息」页用你自己的 Telegram 账号（MTProto / Telethon）实时接收一个指定群组的新消息，写入本地 SQLite 作为历史，与发信号的 Bot 通道相互独立。

### 1. 申请 api_id / api_hash

打开 <https://my.telegram.org> → API development tools，创建一个应用，得到 `api_id` 和 `api_hash`。

### 2. 填写 `.env`

```dotenv
TG_LISTEN_ENABLED=false
TG_API_ID=123456
TG_API_HASH=0123456789abcdef0123456789abcdef
# @公开群用户名，或 tg-chats 列出的数字群 ID（如 -1001234567890）
TG_LISTEN_CHAT=@yourgroup
# 不能直连 Telegram 的网络填写代理
TG_PROXY=http://127.0.0.1:7890
```

### 3. 登录（只需一次）

在项目目录执行（需要输入手机号、验证码，可能还有两步验证密码）：

```powershell
$env:PYTHONPATH = "D:\python3_12\Lib\site-packages;src"
.\.venv\Scripts\python.exe -m ict_signal tg-login
```

也可以直接双击项目根目录的 `login-telegram.cmd`（已封装同样的命令）。

登录态保存在 `data/tg_listener.session`。该文件等同于账号登录权限，**不要提交、不要外发**；`data/` 已被 `.gitignore` 忽略。

### 4. 查群 ID（可选）

```powershell
.\.venv\Scripts\python.exe -m ict_signal tg-chats
```

输出每个群/频道的 ID、类型、标题和 `@用户名`，把 ID 或用户名填入 `TG_LISTEN_CHAT`。

### 5. 启用

把 `TG_LISTEN_ENABLED=true` 后重启监控台，打开「群消息」页即可。页面每 3 秒刷新，支持搜索和加载更早的消息，包含连接状态、群名、累计/今日条数。

### 行为与限制

- 账号必须已加入目标群；私密群请用 `tg-chats` 得到的数字 ID。
- 启动、重启监听和断线重连均不拉取频道历史，也不补收停机期间的消息；页面历史、搜索和“加载更早”只读取本地 SQLite 中已保存的消息。旧 `.env` 中的 `TG_BACKFILL_LIMIT` 不再生效。
- 只保存本次监听启动后的新消息；图片、视频、文件只记录类型和文件名，不下载内容。编辑仅更新本地已有记录，不补入未记录的旧消息；删除不同步。
- 一个登录会话同一时间只能被一个进程使用；重新登录前先在页面点「停止监听」。
- 修改 `.env` 后需要重启监控台才生效。

## Gate 合约交易

监控台新增「交易」页，接入 Gate USDT 永续合约：余额、持仓、挂单、止盈/止损委托的只读展示，以及下单、加仓、平仓、撤单、改单、设置杠杆、止盈止损的手动操作。交易模块默认关闭，且默认指向模拟盘。

### 配置

```dotenv
TRADING_ENABLED=false       # 总开关
TRADING_ENV=demo            # demo=TestNet 模拟盘，real=生产
GATE_DEMO_API_KEY=          # TestNet Key（在 Gate 测试网申请，Futures 只读+交易）
GATE_DEMO_API_SECRET=
GATE_REAL_API_KEY=          # 生产 Key（真实资金，务必谨慎）
GATE_REAL_API_SECRET=
```

两个环境使用各自独立 Key，避免误把真实资金当成模拟。配置后重启监控台，打开「交易」页。读取 USDT 合约余额、可用余额、未实现盈亏、持仓和挂单不需要开启 `TRADING_ENABLED`：Key/Secret 配置齐全即创建只读客户端，交易按钮和服务端写接口仍禁止操作。这里只查询合约账户，不读取身份证等身份资料，也不代表现货或理财余额。

如提示 `401 INVALID_KEY`，当前环境的 Key 未被接受：请核对 Key 是否有效及是否属于 `TRADING_ENV` 对应环境，不要把生产 Key 填进 `GATE_DEMO_*`。系统不会自动换环境试 Key。只需查看真实账户时，也应保持 `TRADING_ENABLED=false`、`AUTO_TRADE_ENABLED=false`。权限或 IP 错误按页面提示排查；读取失败显示错误，不把旧余额或零当作成功结果。

### 本地数据维护

- 「群消息」页的“清空历史消息”只删除当前频道的本地消息；不删除频道在 Telegram 上的消息，不清交易信号表、交易审计或防重复记录。操作前输入 `清空历史消息`；监听器会暂停、清理后恢复。
- 「配置」页的“重置数据库”清空本地业务表：扫描状态与信号、频道消息和信号记录、Agent 决策、交易日志、旧版自动订单、受管订单、操作记录与频道状态。操作前输入 `重置数据库`；成功后监听器保持停止，需手动重新启动。
- 两种操作均要求本地交易和自动跟单开关关闭。重置还要求扫描器已停止、没有未结束/待核对的受管订单、没有提交中或结果未知的变更记录；本机无法验证进程状态时拒绝重置。页面会显示阻止原因，不会自动平仓或撤销 Gate 委托。
- 清理前通过 SQLite backup API 自动备份到数据库同目录的 `backups/`（默认 `data/backups/`）。备份失败时不删除；清空在事务内执行，不直接删除 `.db`、WAL或SHM文件。备份含消息和审计数据，注意本机保密与磁盘空间；本功能不自动恢复备份。
- 保留极少量清理边界安全表，防止 Telegram 重连回填刚清理的消息或重新执行旧指令；因此“重置”并非删除整个数据库文件。新消息正常接收。
- 不修改 `.env`、API密钥、Telegram会话文件、源代码或日志文件；旧备份也不删除。清空消息后，交易记录里的原文可能仍在（这是保留审计记录的预期行为）。
- 接口：`GET /api/maintenance/status`、`POST /api/maintenance/clear-history`、`POST /api/maintenance/reset`。写入仅允许本机同源调用，并由服务端校验确认文字；测试只操作临时数据库，不清理当前数据。

### 频道消息 Agent Skill 与用量

运行时 Agent 的规则集中在 `src/ict_signal/skills/channel-trade/SKILL.md`，由 `agent_skill.py` 加载为固定系统提示，不是只供开发助手阅读的说明。修改规则后需重启监控台。Agent 只分类当前频道消息：市价下单、限价挂单、原单加仓/减仓/平仓/移动止损，以及忽略或待核对；实际下单、数量计算和风控由本地代码执行。

节省请求上下文的方式：

- 单次请求仅带最近6条历史摘要，每条最多600字符；完整消息原文仍保存在 `tg_messages`，不会删减历史记录。
- 被回复的原消息单独按同频道消息ID查询，即使不在最近20条内也能关联，不必附带中间所有消息。
- 受管订单只携带关联所需字段和实时持仓摘要，不重复发送整个账户/API响应。候选超过32个转人工核对，不能截断后猜单。
- JSON使用紧凑格式，模型省略空字段，不输出长篇分析。当前消息超过12000字符拒绝自动处理，不静默截断交易指令。
- Skill保持固定前缀；仅将文件缓存到本地内存不等于省掉API输入token。普通兼容接口仍每次发送规则，不假定服务端记忆；未实现供应商专用缓存协议，也不承诺缓存命中或固定省费比例。
- 每次识别在 `agent_decisions.llm_metadata` 记录模型、Skill内容哈希、发送前后字符数，以及供应商实际返回的输入/输出/缓存token数；未返回的计费字段保持缺失，不伪造估算。通过 `/api/trade/auto` 的 `decisions` 可查看。字符数用于比较请求大小，不等同于token数。

所有频道消息仍先入库，识别后的意图和执行结果单独保存。重复消息仍在调用模型之前被去重；不复用旧消息的交易决策，避免将旧上下文的结论套用到新仓位。

### 监控台前端

监控台使用 Tabler 1.8.1（MIT 许可，基于 Bootstrap）统一导航、卡片、表格、表单、状态标签、分页和弹窗样式。Tabler CSS 和许可文件随项目保存在 `src/ict_signal/web/vendor/`，不依赖外部 CDN；页面交互仍由本地原生 JavaScript 管理。

### 频道交易记录（不等于成交）

「交易」页顶部的表格独立展示频道交易信号：原始消息/编号、合约方向、入场价格或区间、止损止盈、杠杆/仓位、识别状态、执行状态、成交状态、委托/已成交张数及订单号。`GET /api/trade/records` 不依赖交易开关或 Gate 账户接口，关闭交易或账户连接失败也能查看。

- 表格按服务端分页，可选每页10/20/50/100条，支持首页、上一页、下一页、末页和页码跳转。勾选支持当前页全选与跨页保留，单次最多500条。
- 单条或批量删除仅清理当前交易环境中未提交或执行失败、且没有关联受管订单的处理记录。Telegram原始消息与交易审计保留，删除标记防止启动回填重新创建记录；服务端会跳过状态已变化或不可删除的记录。分页接口为 `GET /api/trade/records/page`，批量删除接口为 `POST /api/trade/records/batch-delete`。
- 频道消息先入库。标准交易模板会登记为“待 Agent 确认 / 未提交”；这是只读模板预览，不是模型已确认，也不会触发订单。
- 配好 LLM 后，即使自动交易关闭，也可识别新消息并保存结果，仍不提交 Gate。未配置模型时保留模板预览。
- 已保存的最近500条消息在启动时仅补建记录，不回放下单；重复启动不会重复创建同一环境/频道/消息的记录。
- 示例 `1203-01 BTC多 入场59400-59000 止损58500 目标60000/61000/62000 100X+2%` 会记录为 `59000–59400` 区间。没有明确单一委托价或分批规则时仅记录/待核对，不能由模型任选端点或均价下单。
- “未提交”“挂单未成交”“部分成交”“已成交”“结果未知”分开显示；没有交易所订单号或成交证据，不能展示为已成交。平仓后保留原开仓成交数量，而不是用当前持仓0张覆盖历史。

### 频道消息 Agent 自动跟单

监听器只将上线之后的频道新消息交给 Agent。Agent 读取同频道历史、回复的原消息、当前环境下受管订单和实时持仓，输出结构化意图，再由本地执行器核对：开仓、加仓、减仓、平仓、移动止损或忽略/待核对。不是由 ICT 扫描信号触发，也不是让模型直接调用任意工具。

```dotenv
AUTO_TRADE_ENABLED=false
LLM_BASE_URL=               # OpenAI 兼容接口，如 https://api.deepseek.com/v1
LLM_API_KEY=
LLM_MODEL=
AUTO_TRADE_SIZE_MODE=message_margin # 消息中的保证金比例换算数量
AUTO_TRADE_DEFAULT_MARGIN_USDT=50   # 未明确张数/仓位比例时默认保证金
AUTO_TRADE_SIZE=0           # 仅 fixed 模式使用备用张数
AUTO_TRADE_LEVERAGE=100     # 消息未明确杠杆时的默认值
AUTO_TRADE_MAX_LEVERAGE=100 # 本地上限，频道不能更改
AUTO_TRADE_MAX_POSITION_PCT=10
AUTO_TRADE_MIN_CONFIDENCE=0.9
AUTO_TRADE_TP1_REDUCE_PCT=80
AUTO_TRADE_MONITOR_SECONDS=3
AUTO_TRADE_TP_PCT=0         # 消息未给止盈价时的备用百分比
AUTO_TRADE_SL_PCT=0         # 消息未给止损价时的备用百分比
AUTO_TRADE_MAX_POSITIONS=1
```

示例「ETH 多单、100x、仓位5-10%、限价1620（价差3 USDT）、SL1590、TP1650/1680/1720」提取为 ETH_USDT、多、100倍、保证金占比下限5%、限价1620、止损1590与三个止盈价。消息参数优先，但超出本地上限就待核对，不能自行打开自动交易开关。`message_margin` 模式下，消息未给张数或仓位比例时，按 `AUTO_TRADE_DEFAULT_MARGIN_USDT` 使用默认保证金（默认50 USDT），不让模型猜测仓位。默认保证金超过可用余额、价格无效或换算张数低于合约最小值时转人工核对；`fixed` 模式仍使用固定张数。

区间入场按频道确认的实时价格规则处理，区间上下沿不另扩展百分比：多单当前价在区间内或低于下沿时直接市价进场（区间下方视为更优价），高于上沿则不追价、转待核对；空单当前价在区间内或高于上沿时直接市价进场，低于下沿则不追价、转待核对。系统不会自行选区间端点或中间价。实时行情查询失败时不提交订单；会用实际入场价格重新计算张数并检查止损/止盈方向。

- 消息给出比例时，张数 = 可用 USDT × 保证金比例 × 杠杆 ÷（进场价 × Gate 合约乘数）；未给张数或比例时，张数 = 默认保证金 USDT × 杠杆 ÷（进场价 × Gate 合约乘数）。两种方式都使用 Decimal 向下取整并检查余额、数量和价格规格。本版本保守地只支持整张；Gate 虽支持部分合约的小数张数，这里不会自动放大数量满足最小值。
- 限价使用 GTC。提交成功不等于成交；未成交订单不能当作已开仓，部分成交也需核对实际张数与均价后才挂保护单。
- 第一止盈按实际仓位减仓80%，只减仓、不会反向开仓；整张取整可能产生比例误差。无法保留至少1张剩余仓位时不自动开仓。
- 第一止盈的普通订单确认实际成交后，剩余仓位的止损移到实际开仓均价。第二、第三止盈仅记录，剩余20%等待后续减仓或平仓消息。
- 后续指令只能作用于同频道、同环境、唯一关联的受管订单。不能拿“之前那单”随意猜最新持仓；无法关联、字段缺失、纯盈利播报、模型低置信度均不自动交易。
- 历史回填、编辑消息不自动触发；消息决策与每次变更请求在提交前持久化防重。请求超时或进程中断后结果未知时不重发，需人工核对交易所订单。
- 决策和订单状态可通过 `/api/trade/auto` 查询；默认交易和自动跟单都关闭。监控台需常驻才能执行成交跟踪和保本调整；条件单有有效期，保护单过期或失败需人工处理。

> 风险提示：100倍杠杆风险极高，保本价格不保证扣除手续费和滑点后不亏损。模型解析也可能出错。自动交易必须先在模拟盘验证；测试使用假客户端，不会向 Gate 或模型供应商发送订单或消息。

查看最近持久化的信号：

```powershell
ict-signal signals --limit 20
```

回放一段 UTC 历史数据：

```powershell
ict-signal replay --symbol BTCUSDT --start 2026-07-01T00:00:00Z --end 2026-07-03T00:00:00Z
```

回放只打印信号，不写入生产数据库，也不会发送 Telegram。

## 测试

```powershell
python -m pytest
```

测试覆盖 FVG 定义/回补/过期、流动性容差、ATR 摆动点、收盘 BOS、严格事件顺序、两段超时、全局冷却、日内水平冷却、消息字段以及 SQLite 重启去重。

## 部署注意

- 当前机器可直接访问 Gate 公开行情接口；Gate 数据源无需 API Key，也没有下单权限。
- Gate 自动选币包含其全部 USDT 永续合约，包括 `NVDA`、`XAU`、`SOXL` 等代币化合约。
- 当前运行机器访问 Binance 返回 HTTP 451；如切回 Binance，需使用能够合法访问该接口的网络环境。
- 一分钟扫描 50 个币对会持续访问公开行情接口。若扩大范围，应同步调整 `POLL_SECONDS` 和 `MAX_CONCURRENCY`，并观察限流响应。
- 同一根 1M K 线同时触及上下流动性时，OHLC 数据无法还原真实先后顺序；程序以距该 K 线开盘价较近的一侧作为确定性起点。若必须获得逐笔先后顺序，需要增加 WebSocket 成交流适配器。
- 所有业务时间边界使用 UTC；日志时间由部署主机时区决定。

"# IctSignal-" 

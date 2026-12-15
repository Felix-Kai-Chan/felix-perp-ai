# felix-perp-ai（LLM 交易助理旁路服务）

纯标准库（Python 3.9+），零第三方运行时依赖，与 `felix-perp-engine/python/market_data` 保持一致的工程约定。

## 定位
- 旁路消费者：不侵入撮合 / 结算 / 合约核心，只读调用现有 Go API。
- 唯一职责：把自然语言转成受控意图（JSON），配合“草稿 → 确认”闸门执行。
- AI 永不持有私钥；所有写动作必须用户显式确认。

## 架构
- `felix_ai/server.py`：标准库 HTTP + 原生 WebSocket（RFC6455）服务。
- `felix_ai/contracts.py`：工具 / 意图 JSON 契约（白名单，写操作强制 `user` 归属）。
- `felix_ai/tools/`：只读工具（查价、查账户、查持仓、查强平）与 API 客户端。
- `felix_ai/drafts.py` + `state.py`：草稿状态机、幂等键、乐观锁迁移、审计。
- `felix_ai/providers/`：LLM Provider（mock / OpenAI 兼容 / Gemini / OpenRouter），输出统一意图结构。
- `felix_ai/narrate.py`：叙事层（事实 → 人话，数字白名单校验，按句流式）。
- `felix_ai/wsproto.py`：RFC6455 帧编解码 + 每连接发送锁（防告警/对话线程帧交错）。
- `felix_ai/schema.sql`：`ai_sessions`、`ai_drafts`、`ai_audit` 表结构。

## 批次进度
- 批次1（已完成）：服务骨架、工具/意图契约、mock provider、建表、WS 回声、健康检查。
- 批次2（已完成）：只读工具（查价/查账户/查仓/查强平）与 API 错误映射。
- 批次3（已完成）：草稿状态机 + 确认闸门 + 幂等 + 审计，WS 确认/取消闭环。
- 批次4（已完成）：前端「AI 交易助理」浮层面板（Siri 风格光球、草稿卡片确认/取消）。
- 批次5（已完成）：接入真实 LLM（OpenAI 兼容 / Gemini / OpenRouter）+ `.env` 自动加载 + JSON 校验重试 + mock 兜底 + `/healthz` 暴露降级。
- 批次6（已完成）：流式对话（`ack` → `delta`* → `done`）+ 句子级叙事 + 数字白名单 + 前端增量渲染与按句播报。
- 批次7（已完成）：会话与鉴权 —— token 绑定登录地址、`user` 强制覆盖、草稿归属校验、日志打码；`./dev start/stop` 已把 AI 助理并入一键启动。
- 批次8（已完成）：写路径真执行 —— `AI_WRITE_MODE=dry_run|live`：默认只出草稿；`live` 时 `confirm` 把草稿 POST 到 Go `/api/orders`（`Idempotency-Key`），EIP-712 签名由前端钱包在 confirm 时带入，未签名订单被 Go 拒绝并标记 failed。
- 批次9（已完成）：对话式能力扩展 —— ① `update_bot_config` 写工具（对话配置 Bot 开关/触发价/阈值，GET 合并后 PUT `/api/bots/{id}`，人读价自动转 1e18）；② 下单前预检（草稿附带名义价值/预估保证金/下单后合并仓位与均价/预计强平价/强平变化/可用余额/能否开仓；强平价复刻 `orderbook/pkg/margin.LiquidationPrice` 逐仓公式，加仓摊均价、减仓不新增保证金）；③ 执行回执卡片（`executed` 结果结构化渲染）；④ `health_check` 聚合体检（余额 + 全部持仓浮盈/强平/距强平%，账户与行情两路分别容错）；⑤ 用户界面去除 `get_account`/`USDT_1e18` 等技术标签。
- 批次10（待开始）：`session_id` 多轮上下文与澄清追问。

> 用户向使用说明见 `docs/AI_ASSISTANT_GUIDE.md`。

## 端点
- `GET /healthz`：健康检查（provider / `llm_degraded` / `llm_error_count` / `llm_streaming` / store）。
- `GET /api/ai/tools`：工具与意图契约（白名单）。
- `GET /api/ai/intent?text=...`：调试，自然语言 → 当前 provider 的意图。
- `WS /ws/chat`：对话通道。

## WS 消息协议
客户端 → 服务端：
```json
{"type":"chat","text":"查价"}
{"type":"chat","text":"查价","stream":true}
{"type":"confirm","draft_id":12}
{"type":"cancel","draft_id":12}
{"type":"auth","token":"<Bearer>"}
```
token 也可以直接放在 query：`/ws/chat?token=<Bearer>`（前端走这条）。

服务端 → 客户端（不走流式时，一条消息只回一帧）：
```json
{"type":"authed","address":"0x...","verified":true,"ts":...}
{"type":"message","text":"...","ts":1700000000}
{"type":"result","action":"get_price","result":{...},"say":"...","ts":...}
{"type":"draft","action":"place_order","draft":{"id":12,"status":"pending_confirm",...},"ts":...}
{"type":"executed","draft":{...},"result":{"ok":true},"ts":...}
{"type":"cancelled","draft":{...},"ts":...}
{"type":"alert","alert":{...},"ts":...}
{"type":"error","error":"...","ts":...}
```

服务端 → 客户端（`"stream":true` 时，同一 `id` 串起整套回答）：
```json
{"type":"ack","id":"r7","action":"thinking","text":"收到，我看一下最新行情…","ts":...}
{"type":"delta","id":"r7","text":"BTC 标记价 44975.65。","ts":...}
{"type":"delta","id":"r7","text":"指数源 binance。","ts":...}
{"type":"done","id":"r7","action":"get_price","result":{...},"say":"...","ts":...}
```

`ack` 不经过 LLM：用户必须在模型开口前就看到反馈（实测 ~0ms，首个 `delta` ~600ms）。

## 叙事层（narrate）
- `registry.summarize` 是**事实层**（确定性、可单测）；`narrate` 只负责把事实讲成人话。
- 事实以 `<data>` 包裹后注入，模型被明确禁止宣称已执行。
- **数字白名单硬校验**：回复里出现的每个数字必须能在 facts 或用户原话里找到，
  否则该句丢弃、整段落回模板 —— 宁可少说，不可说错。
- 流式按**句**切分：既满足"边说边吐字"，也让每一句都能在发出前完成校验。

## 鉴权（D3）
浏览器无法给 WebSocket 加请求头，所以 token 走 query：`/ws/chat?token=<Bearer>`。
服务端**不信任**本地解出的 token payload（HMAC 密钥只在 Go 进程里），一律回源
`GET /api/account`（不带 `user`）换取权威地址，响应里的 `user` 即登录地址。

- `AI_AUTH_MODE=auto`：跟随 Go `/api/auth/status`；Go 要求登录就必须验，否则可选。
- `AI_AUTH_MODE=required`：无论 Go 怎么配都必须拿到有效 token，失败即拒连（fail closed）。
- `AI_AUTH_MODE=off`：不校验，仅本地调试。

地址绑定规则（`authbind.bind_user`）：
- 登录后，任何带 `user` 参数的动作都会被**强制改写成登录地址**；
- 模型从话里抽出的地址若与登录地址不同，会在回复末尾显式说明"已按登录账户处理"，
  绝不静默替换；
- `confirm` / `cancel` 会校验草稿归属，别人的草稿一律拒绝；
- 访问日志里 `token=` 一律打码。

## 状态机
`draft → pending_confirm → confirmed → submitted → done / failed`，另有 `cancelled`。
只有 `pending_confirm` 收到显式确认才会推进；重复确认会失败而不是重复执行。

## 运行
```bash
cd felix-perp-ai
cp .env.example .env   # 填 OPENAI_API_KEY 等
FELIX_API_BASE=http://127.0.0.1:8081 PYTHONPATH=. python3 -m felix_ai.server
```
默认监听 `0.0.0.0:8095`。`.env` 会被自动加载（进程环境变量优先，文件只补空缺）。
`dev start` 也会自动带上 `.env`，不再强制覆盖成 mock。

## 测试
```bash
cd felix-perp-ai
python3 -m unittest discover -s tests -t .
```

## 环境变量
| 变量 | 说明 | 默认 |
| --- | --- | --- |
| `AI_HOST` / `AI_PORT` | 服务监听地址 | `0.0.0.0` / `8095` |
| `FELIX_API_BASE` | 上游 Go API 基址 | `http://127.0.0.1:8081` |
| `FELIX_API_TOKEN` | Go 侧开启鉴权后的 Bearer token | 空 |
| `DATABASE_URL` / `PG_DSN` | PostgreSQL DSN（缺失时用内存草稿库） | 空 |
| `PSQL_BIN` | psql 可执行文件 | `psql` |
| `AI_LLM_PROVIDER` | `mock` / `openai` / `gemini` / `openrouter` | `mock` |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` | OpenAI 及任何兼容网关 | 空 / `https://api.openai.com/v1` |
| `GEMINI_API_KEY` / `OPENROUTER_API_KEY` | 对应 provider 的密钥 | 空 |
| `AI_LLM_MODEL` | 模型名覆盖 | provider 默认（openai→`gpt-4o-mini`） |
| `AI_LLM_TIMEOUT` | 单次 LLM 请求超时（秒） | `8` |
| `AI_STREAMING` | 是否允许 WS 流式（客户端仍需传 `"stream":true`） | `1` |
| `AI_AUTH_MODE` | `auto`（跟随 Go `/api/auth/status`）/ `required` / `off` | `auto` |
| `AI_WRITE_MODE` | `dry_run`（只出草稿）/ `live`（confirm 后 POST `/api/orders`） | `dry_run` |
| `FELIX_API_TOKEN` | Go 开启读鉴权后的服务端 Bearer | 空 |
| `AI_API_TIMEOUT` | 单次 Go API 超时（秒） | `12` |

## 安全约束
- 意图白名单：未登记的工具一律拒绝。
- 写操作必须带 `user` 地址，并与确认上下文绑定。
- 所有关键事件写 `ai_audit`，便于回溯。
- LLM 输出永远视为不可信输入：先 JSON 解析，再契约校验，失败降级 mock。

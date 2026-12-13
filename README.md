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
- `felix_ai/providers/`：LLM Provider（mock / 真实模型），输出统一意图结构。
- `felix_ai/schema.sql`：`ai_sessions`、`ai_drafts`、`ai_audit` 表结构。

## 批次进度
- 批次1（已完成）：服务骨架、工具/意图契约、mock provider、建表、WS 回声、健康检查。
- 批次2（已完成）：只读工具（查价/查账户/查仓/查强平）与 API 错误映射。
- 批次3（已完成）：草稿状态机 + 确认闸门 + 幂等 + 审计，WS 确认/取消闭环。
- 批次4（已完成）：前端「AI 交易助理」浮层面板（Siri 风格光球、草稿卡片确认/取消）。
- 批次5（进行中）：接入真实 LLM（Gemini / OpenRouter），JSON 校验 + 重试 + mock 兜底。
- 批次6（待开始）：主动播报（规则引擎 + WS 推送）。

## 端点
- `GET /healthz`：健康检查（含 provider / store 类型）。
- `GET /api/ai/tools`：工具与意图契约（白名单）。
- `GET /api/ai/intent?text=...`：调试，自然语言 → 当前 provider 的意图。
- `WS /ws/chat`：对话通道。

## WS 消息协议
客户端 → 服务端：
```json
{"type":"chat","text":"查价"}
{"type":"confirm","draft_id":12}
{"type":"cancel","draft_id":12}
```

服务端 → 客户端：
```json
{"type":"message","text":"...","ts":1700000000}
{"type":"result","action":"get_price","result":{...},"say":"...","ts":...}
{"type":"draft","action":"place_order","draft":{"id":12,"status":"pending_confirm",...},"ts":...}
{"type":"executed","draft":{...},"result":{"ok":true},"ts":...}
{"type":"cancelled","draft":{...},"ts":...}
{"type":"error","error":"...","ts":...}
```

## 状态机
`draft → pending_confirm → confirmed → submitted → done / failed`，另有 `cancelled`。
只有 `pending_confirm` 收到显式确认才会推进；重复确认会失败而不是重复执行。

## 运行
```bash
cd felix-perp-ai
FELIX_API_BASE=http://127.0.0.1:8081 PYTHONPATH=. python3 -m felix_ai.server
```
默认监听 `0.0.0.0:8095`。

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
| `DATABASE_URL` / `PG_DSN` | PostgreSQL DSN（缺失时用内存草稿库） | 空 |
| `PSQL_BIN` | psql 可执行文件 | `psql` |
| `AI_LLM_PROVIDER` | `mock` / `gemini` / `openrouter` | `mock` |
| `GEMINI_API_KEY` / `OPENROUTER_API_KEY` | 对应 provider 的密钥 | 空 |
| `AI_LLM_MODEL` | 模型名覆盖 | 各 provider 默认 |
| `AI_LLM_TIMEOUT` | 单次请求超时（秒） | `20` |

## 安全约束
- 意图白名单：未登记的工具一律拒绝。
- 写操作必须带 `user` 地址，并与确认上下文绑定。
- 所有关键事件写 `ai_audit`，便于回溯。
- LLM 输出永远视为不可信输入：先 JSON 解析，再契约校验，失败降级 mock。
